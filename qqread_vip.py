# -*- coding: utf-8 -*-
"""qqread_vip.py —— QQ阅读 VIP 章节协议层（第 3 层，自包含）。

【这一层解决什么】
main.py 原先只下免费章，遇到 free!=1 就停。VIP 版要下账号**有权阅读**的章节，
而那些章节的正文是双重加密的：

  第 1 层  Fock 加密        data.encrypt == true
           content 是 base64 密文，必须用 fkConfig 里的 (fkp 密钥, fuid, cid)
           在 Fock 的 wasm2js 内核里解 → Node 侧 fock_unlock.js 负责。

  第 2 层  字体反爬         data.fontEncrypt == true
           解出来的 HTML 里字符是伪码位，必须按 fontResponse 还原
           → 由 qqread_font.py 负责。

【本模块的职责】
  * 会话 Cookie 加载（session_cookies.json，多种格式兼容）
  * 纯标准库 http.client 发请求（每线程持久连接，实测不需要 curl_cffi 的 TLS 指纹伪装）
  * 拉 SSR 阅读页拿 fkp 密钥（全局固定，取一次缓存到磁盘）
  * 调 Node 跑 fock_unlock.js 做 Fock 解密
  * 判定「有权限 / 无权限」，无权限就停，绝不尝试绕过付费

【权限边界（重要）】
只能下载账号本身有权阅读的章节。判定依据是服务端返回的 authStatus：
  authStatus=1 + encrypt=true   → 有权限，正常解密下载
  authStatus=0 + content 203 字  → 无权限（未购买/未订阅），立即停止整本
本模块不实现任何绕过付费的手段。
"""
from __future__ import annotations

import atexit
import base64
import gzip
import http.client
import json
import os
import queue
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import qqread_config as cfg  # noqa: E402  凭据/密钥隔离层

OUTPUT = os.path.join(HERE, "output")
# 运行期临时文件（Fock 输入输出 JSON）放在 cache/：都是可重建的中间产物，
# 不该混进源码目录，更不该留在仓库里。
TMP_DIR = cfg.cache_dir("tmp")

BASE = "https://book.qq.com"
BASE_HOST = "book.qq.com"
API = BASE + "/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36 Edg/146.0.0.0")

# 凭据不落在项目目录：加载逻辑全部委托给 qqread_config（见该模块文档）。
# Fock 胶水是解密必需的二进制产物，随仓库分发，放在 lib/（不可重建，必须入库）
FOCK_GLUE = os.path.join(HERE, "lib", "fock_glue.js")
FOCK_JS = os.path.join(HERE, "fock_unlock.js")
# 批量模式复用同一个脚本（见 fock_unlock.js 的 inp.items 分支），不需要第二个文件
FOCK_JS_BATCH = FOCK_JS
# 常驻 worker（NDJSON 长连接）：内存加载 patched glue、无 2.5s+0.6s 固定 sleep，
# 单章 ~7ms（旧 subprocess 方式 ~3.5s/章、批量 30 章 3.8s）。缺失时自动回退旧模式。
FOCK_WORKER = os.path.join(HERE, "lib", "fock_worker.js")

TIMEOUT = 30
RETRIES = 3
RETRY_WAIT = 1.5

# 无权限/付费的哨兵：试读固定截断到 203 字
TRIAL_LEN = 300


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _api_error(path: str, j: dict) -> RuntimeError:
    """把接口 code 转成可操作的异常，未知 code 保留原始响应。"""
    code = j.get("code")
    msg = j.get("msg") or j.get("message") or ""
    if code == -4:
        return RuntimeError(
            f"{path} 登录态已失效（code=-4，{msg or '登录鉴权失败'}），"
            "请重新登录 book.qq.com 并更新凭据文件")
    detail = f"：{msg}" if msg else ""
    return RuntimeError(f"{path} 失败 code={code}{detail}")


# ---------------------------------------------------------------- 会话 Cookie


def load_cookies(path: str | None = None) -> dict:
    """读取会话 Cookie（委托给 qqread_config 的隔离加载层）。

    兼容三种格式：
      1) {"uid": "<你的uid>", "fuid": "<你的fuid>", "usid": "<你的usid>"}  —— 扁平字典
      2) {"cookie": "a=b; c=d"}                              —— Cookie 串
      3) {"cookies": [{"name": "...", "value": "..."}, ...]} —— Playwright storage_state
    凭据来源优先级见 qqread_config 模块文档；找不到返回空 dict
    （= 匿名模式，只能下免费章）。项目目录内不保存真实凭据。
    """
    if path:
        # 显式指定路径时只读该文件（保持旧调用方式可用）
        if not os.path.exists(path):
            _log(f"  [会话] 指定凭据文件不存在：{path}")
            return {}
        raw = json.load(open(path, encoding="utf-8"))
        jar = cfg.parse_credentials(raw)
        if jar:
            return jar
        _log(f"  [会话] {os.path.basename(path)} 内容无法解析为 Cookie")
        return {}
    return cfg.load_credentials(verbose=True)


# ---------------------------------------------------------------- HTTP


class Client:
    """最小 HTTP 客户端：标准库 + 会话 Cookie，连接复用。

    每线程每 host 一条持久 HTTPS 连接，避免每章都重新 TCP+TLS 握手；
    必须走出口代理的环境（如本沙箱）自动经 https_proxy 做 CONNECT 隧道，
    代理带账号时按 URL 里的 userinfo 发 Proxy-Authorization（只进内存，不记日志）。
    连接被服务端/代理掐断时自动重建一次再试。
    """

    def __init__(self, cookies: dict | None = None) -> None:
        self.cookies = dict(cookies or {})
        # 每线程每 host 一条持久连接，线程间不共享（见 _conn_for）
        self._local = threading.local()

    def _headers(self, referer: str = "https://book.qq.com/") -> dict:
        h = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            # 声明 gzip：服务端回压缩体（带 Content-Length）而非 chunked 明文，
            # 某些出口代理传输 chunked 明文会中途截断（见 _decode_body 说明）。
            "Accept-Encoding": "gzip",
            "Referer": referer,
        }
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return h

    # ---- 持久连接（每线程每 host 一条） ----
    @staticmethod
    def _proxy_info() -> tuple[str, int, str | None] | None:
        """读 https 代理配置（urllib 同款环境变量）。

        返回 (代理 host, 端口, Proxy-Authorization 值或 None)。
        """
        for key in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            v = os.environ.get(key)
            if not v:
                continue
            p = urllib.parse.urlparse(v)
            if p.hostname:
                auth = None
                if p.username:
                    raw = (f"{urllib.parse.unquote(p.username)}:"
                           f"{urllib.parse.unquote(p.password or '')}")
                    auth = "Basic " + base64.b64encode(
                        raw.encode("utf-8")).decode("ascii")
                return p.hostname, p.port or 8080, auth
        return None

    def _new_connection(self, host: str, port: int) -> http.client.HTTPSConnection:
        """建一条到 host:port 的 HTTPS 连接；有代理时先 CONNECT 建隧道。"""
        proxy = self._proxy_info()
        if proxy is None:
            return http.client.HTTPSConnection(host, port, timeout=TIMEOUT)
        phost, pport, auth = proxy
        sock = socket.create_connection((phost, pport), timeout=TIMEOUT)
        try:
            lines = [f"CONNECT {host}:{port} HTTP/1.1",
                     f"Host: {host}:{port}"]
            if auth:
                lines.append(f"Proxy-Authorization: {auth}")
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("代理 CONNECT 未返回完整响应")
                buf += chunk
            status_line = buf.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
            parts = status_line.split()
            if len(parts) < 2 or parts[1] != "200":
                raise ConnectionError(f"代理 CONNECT 失败: {status_line}")
            tls = ssl.create_default_context().wrap_socket(
                sock, server_hostname=host)
        except Exception:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        conn = http.client.HTTPSConnection(host, port, timeout=TIMEOUT)
        conn.sock = tls  # 隧道已建好，request() 会直接用这个 socket
        return conn

    def _conn_for(self, host: str, port: int) -> http.client.HTTPSConnection:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        conn = conns.get((host, port))
        if conn is None:
            conn = self._new_connection(host, port)
            conns[(host, port)] = conn
        return conn

    def _drop_conn(self, host: str, port: int) -> None:
        conns = getattr(self._local, "conns", None)
        if not conns:
            return
        conn = conns.pop((host, port), None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _request(self, method: str, url: str,
                 headers: dict) -> tuple[int, "http.client.HTTPMessage", bytes]:
        """一次请求，走本线程的持久连接；连接已断时重建一次再试。

        返回 (状态码, 响应头, 原始响应体)。
        非 https 的 URL 沿用 urllib 老行为（代理仍由环境变量处理）。
        """
        p = urllib.parse.urlparse(url)
        if p.scheme != "https":
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.status, r.headers, r.read()
        host = p.hostname or BASE_HOST
        port = p.port or 443
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        last_err: Exception | None = None
        for _ in range(2):  # 首次 + 断线重建后重试一次
            conn = self._conn_for(host, port)
            try:
                conn.request(method, path, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.headers, resp.read()
            except (http.client.HTTPException, ConnectionError,
                    OSError, ssl.SSLError) as e:
                last_err = e
                self._drop_conn(host, port)
        raise last_err  # type: ignore[misc]

    @staticmethod
    def _decode_body(headers, raw: bytes) -> bytes:
        """解响应体；Content-Encoding 是 gzip 时用标准库解压。

        背景：不声明 Accept-Encoding 时服务端回 chunked 明文，
        经某些出口代理传输会被中途截断（IncompleteRead）；
        声明 gzip 后响应是带 Content-Length 的压缩体，传输稳定。
        服务端不支持 gzip 时照原样返回，业务逻辑不变。
        """
        if (headers.get("Content-Encoding") or "").lower() == "gzip":
            return gzip.decompress(raw)
        return raw

    def get_json(self, path: str, params: dict | None = None) -> dict:
        """GET /api/... 返回 body JSON；HTTP 非 200 或网络异常重试。"""
        url = f"{API}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        last: Exception | None = None
        for attempt in range(1, RETRIES + 1):
            try:
                status, headers, raw = self._request("GET", url, self._headers())
                body = self._decode_body(headers, raw).decode("utf-8", "replace")
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                j = json.loads(body)
                if not isinstance(j, dict) or "code" not in j:
                    raise RuntimeError(f"响应结构异常: {body[:160]}")
                return j
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt < RETRIES:
                    time.sleep(RETRY_WAIT * attempt)
        raise RuntimeError(f"请求失败 {path}: {last}")

    def get_text(self, url: str, referer: str = "https://book.qq.com/") -> str:
        headers = {**self._headers(referer), "Accept": "text/html,*/*"}
        last: Exception | None = None
        for attempt in range(1, RETRIES + 1):
            try:
                status, resp_headers, raw = self._request("GET", url, headers)
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                return self._decode_body(resp_headers, raw).decode("utf-8", "replace")
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt < RETRIES:
                    time.sleep(RETRY_WAIT * attempt)
        raise RuntimeError(f"请求失败 {url}: {last}")

    def get_bytes(self, url: str, referer: str = "https://book.qq.com/") -> bytes:
        """下载二进制资源（字体等）。fixedFont 不走 /api，是独立 CDN。"""
        headers = {**self._headers(referer), "Accept": "*/*"}
        for attempt in range(1, RETRIES + 1):
            try:
                status, resp_headers, raw = self._request("GET", url, headers)
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                return self._decode_body(resp_headers, raw)
            except Exception:  # noqa: BLE001
                if attempt >= RETRIES:
                    raise
                time.sleep(RETRY_WAIT * attempt)
        raise RuntimeError("unreachable")

    # ---- 业务接口 ----
    def homepage(self) -> dict:
        j = self.get_json("user/homepage")
        return j.get("data") or {}

    def detail(self, bid: str) -> dict:
        j = self.get_json("book/detail", {"bid": bid})
        if j.get("code") != 0:
            # 详情接口对匿名用户开放。登录 Cookie 失效时直接用会返回 -4，
            # 导致免费章也下不了；这里仅在登录态下回退匿名查询，
            # 不改变正文接口的权限判定。
            if j.get("code") == -4 and self.cookies:
                _log("  [会话] ⚠ 详情接口登录鉴权失败，改用匿名请求查询元数据")
                anon = Client()
                j = anon.get_json("book/detail", {"bid": bid})
            if j.get("code") != 0:
                raise _api_error("book/detail", j)
        return j.get("data") or {}

    def chapters(self, bid: str) -> list[dict]:
        j = self.get_json("book/detail/chapters", {"bid": bid})
        if j.get("code") != 0:
            raise _api_error("book/detail/chapters", j)
        return j.get("data") or []

    def read(self, bid: str, cid: int) -> dict:
        j = self.get_json("book/read", {"bid": bid, "cid": cid})
        if j.get("code") != 0:
            raise _api_error("book/read", j)
        return j.get("data") or {}


# ---------------------------------------------------------------- fkp 密钥


def fetch_fkp(client: Client, bid: str, cid: int = 1) -> dict:
    """从 SSR 阅读页现取 fkConfig（fuid + fkp 密钥 + 时间戳），并写回客户端 Cookie。

    返回 {"fuid": str, "key": str, "ts": int}。

    2026-12-26 实测（真实登录账号的已购章解密）：
    * 网页版阅读器 JS 的 initFock 逻辑是：
        fuid = cookie.fuid || (setCookie("fuid", fkConfig.fuid, session, "/", ".qq.com"), fuid)
        Fock.setupUserKey(fuid); eval(atob(fkConfig.fkp))
      即 **fuid 必须作为 Cookie 随 /api/book/read 一起发送**，服务端按它给密文加密。
      不带这个 fuid 去 read，Fock 解锁返回 code=-2（unlock code=-2）。
      之前这里只把 fkp 存缓存、没把 fuid 灌回 client.cookies —— 登录 Cookie 里又
      没有 fuid，于是所有 VIP 章都会解出 -2。
    * 每次 SSR 响应的 fkConfig.fuid 与 fkp 密钥都会变化（并非"全局固定"），
      所以不能直接复用旧缓存；每次建解密流水线都重新取一次 SSR 页（每本书 1 次），
      现取现用，并覆盖保存缓存文件。

    缓存写到项目外的凭据目录（%USERPROFILE%\\.qqread\\fkp_cache.json 等），
    绝不落在项目里 —— 否则密钥会随 git 提交泄漏。
    """
    url = f"{BASE}/book-read/{bid}/{cid}/"
    html = client.get_text(url)
    m = re.search(r'fkp\s*:\s*"([A-Za-z0-9+/=]+)"', html)
    if not m:
        raise RuntimeError("SSR 页面里没找到 fkp 密钥（可能需要登录态）")
    decoded = base64.b64decode(m.group(1)).decode("utf-8", "replace")
    # 形如：window.onkeyfocus("3W/1i...", 1642763424)
    mm = re.search(r'onkeyfocus\(\s*"([^"]+)"\s*,\s*(\d+)\s*\)', decoded)
    if not mm:
        raise RuntimeError(f"fkp 内容无法解析: {decoded[:120]}")
    fuid_m = re.search(r'fuid\s*:\s*"([^"]+)"', html)
    fuid = fuid_m.group(1) if fuid_m else client.cookies.get("fuid", "")
    if not fuid:
        raise RuntimeError("SSR 页面 fkConfig 里没有 fuid，且 Cookie 里也没有 fuid")
    out = {"fuid": fuid, "key": mm.group(1), "ts": int(mm.group(2))}
    # 关键：把 fuid 写回客户端 Cookie，后续 /api/book/read 才会带着它（密文按 fuid 加密）
    client.cookies["fuid"] = out["fuid"]
    cfg.save_fkp_cache(out)
    # 密钥本身绝不进日志，只记录长度与时间戳
    _log(f"  [fkp] 已取得密钥（fuid={cfg.mask(out['fuid'])} "
         f"key=len{len(out['key'])} ts={out['ts']}）")
    return out


# ---------------------------------------------------------------- Fock 解密


def find_node() -> str:
    """定位 node 可执行文件。

    不硬编码任何机器专属路径（开源项目里写死开发者的安装目录会暴露隐私、
    也让别人跑不起来）。查找顺序：
      1. 环境变量 NODE_EXE（显式指定）
      2. PATH 里的 node
      3. 常见安装位置（Windows / macOS / Linux）
    """
    from shutil import which

    env_node = os.environ.get("NODE_EXE")
    if env_node:
        if os.path.isabs(env_node) and os.path.exists(env_node):
            return env_node
        w = which(env_node)
        if w:
            return w
        _log(f"  [Node] 环境变量 NODE_EXE 指向的路径不可用：{env_node}")

    # 冻结构建（便携 exe）：优先用随包内置的 node（目标机器无需安装 Node.js）。
    # 源码运行时这些路径不存在，自动跳过。
    for cand in (os.path.join(HERE, "bin", "node.exe"),
                 os.path.join(HERE, "playwright", "driver", "node.exe")):
        if os.path.exists(cand):
            return cand

    w = which("node") or which("node.exe")
    if w:
        return w

    import glob
    candidates = [
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
        "/usr/local/bin/node",
        "/usr/bin/node",
        "/opt/homebrew/bin/node",
    ]
    # 兼容用 nvm-windows 的用户（只匹配版本目录，不涉及任何个人标识）
    up = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    if up:
        candidates += sorted(glob.glob(os.path.join(
            up, "AppData", "Roaming", "nvm", "v*", "node.exe")), reverse=True)
    for p in candidates:
        if os.path.exists(p):
            return p

    raise RuntimeError(
        "未找到 node 可执行文件；VIP 章解密需要 Node.js。\n"
        "  安装：https://nodejs.org/  （或 winget install OpenJS.NodeJS）\n"
        "  已装但找不到时，设置环境变量 NODE_EXE 指向 node.exe")


class _FockWorkerDead(RuntimeError):
    """常驻 worker 进程失联/崩溃（可换一个 worker 重试）。"""


class _FockWorker:
    """一个常驻 Node worker 的 Python 句柄（NDJSON 长连接，见 lib/fock_worker.js）。

    协议：每次请求写一行 JSON、读一行 JSON（响应里有 id 与之对应）。
    读由后台线程完成：请求线程只等 Condition，可设超时；管道读写本身受 self._lock 保护。
    """

    def __init__(self, node: str, worker_js: str, glue_js: str, fkp: dict,
                 init_timeout: float = 30.0) -> None:
        self.proc = subprocess.Popen(
            [node, "--no-warnings", worker_js, glue_js],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # GUI 下不弹黑框
        )
        self._id = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._replies: dict[int, dict] = {}
        self._dead = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        # init：setupUserKey + onkeyfocus 在 worker 内连发（glue 内部有就绪队列，无需 sleep）
        r = self._call({"op": "init", "fuid": fkp["fuid"], "key": fkp["key"],
                        "ts": int(fkp["ts"])}, timeout=init_timeout)
        if not r.get("ok"):
            self.close()
            raise RuntimeError(f"Fock worker init 失败: {r.get('error')}")

    def _read_loop(self) -> None:
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                rid = msg.get("id")
                with self._cond:
                    self._replies[rid] = msg
                    self._cond.notify_all()
        except Exception:  # noqa: BLE001
            pass
        finally:
            with self._cond:
                self._dead = True
                self._cond.notify_all()

    def _call(self, req: dict, timeout: float = 60.0) -> dict:
        with self._lock:
            self._id += 1
            rid = self._id
            req["id"] = rid
            try:
                self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
            except Exception as e:  # noqa: BLE001
                raise _FockWorkerDead(f"worker 写入失败: {e}") from e
            deadline = time.time() + timeout
            with self._cond:
                while rid not in self._replies:
                    if self._dead:
                        raise _FockWorkerDead("worker 进程已退出")
                    remain = deadline - time.time()
                    if remain <= 0:
                        raise _FockWorkerDead(f"worker 响应超时（{timeout}s）")
                    self._cond.wait(min(remain, 0.5))
                return self._replies.pop(rid)

    def unlock(self, cid, content_b64: str, timeout: float = 120.0) -> str:
        r = self._call({"op": "unlock", "cid": str(cid), "content": content_b64}, timeout=timeout)
        if not r.get("ok"):
            raise RuntimeError(f"Fock 解密失败: {r.get('error')}")
        return r.get("text") or ""

    def close(self) -> None:
        try:
            self.proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:  # noqa: BLE001
                pass


class FockWorkerPool:
    """N 个常驻 Node worker 的对象池：并发调用按空闲队列分发（一个 worker 同时只处理一个请求）。"""

    def __init__(self, fkp: dict, size: int, node: str | None = None,
                 worker_js: str | None = None, glue_js: str | None = None) -> None:
        self._fkp = {"fuid": fkp["fuid"], "key": fkp["key"], "ts": int(fkp["ts"])}
        self._node = node or find_node()
        self._worker_js = worker_js or FOCK_WORKER
        self._glue = glue_js or FOCK_GLUE
        self._lock = threading.Lock()
        self._workers: list[_FockWorker] = []
        self._idle: queue.Queue = queue.Queue()
        size = max(1, int(size))
        # 并行拉起所有 worker：每个 init 含 node 启动 + 内存编译 191KB glue（约 0.1–0.2s）
        try:
            with ThreadPoolExecutor(max_workers=size) as ex:
                ws = list(ex.map(lambda _: self._spawn(), range(size)))
        except Exception:
            for w in self._workers:
                w.close()
            raise
        for w in ws:
            self._workers.append(w)
            self._idle.put(w)
        # 进程退出兜底：若调用方忘了 close()，atexit 也会结束这些 node 子进程
        atexit.register(self.close)

    def _spawn(self) -> _FockWorker:
        return _FockWorker(self._node, self._worker_js, self._glue, self._fkp)

    def unlock(self, cid, content_b64: str, timeout: float = 120.0) -> str:
        w = self._idle.get()
        try:
            txt = w.unlock(cid, content_b64, timeout=timeout)
        except _FockWorkerDead:
            # worker 死了：关掉它并尝试补一个新的（补不上就减员），异常抛给上层回退旧模式
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                nw = self._spawn()
                with self._lock:
                    self._workers.append(nw)
                self._idle.put(nw)
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception:
            self._idle.put(w)
            raise
        else:
            self._idle.put(w)
            return txt

    def unlock_many(self, jobs: list[tuple], timeout: float = 300.0) -> dict:
        """并发解密多章：jobs=[(id, cid, content_b64), ...] → {id: html}（失败章不出现）。"""
        out: dict = {}

        def one(job):
            j, cid, content = job
            try:
                return j, self.unlock(cid, content, timeout=min(timeout, 120.0))
            except Exception:  # noqa: BLE001
                return j, None

        n_workers = max(1, len(self._workers))
        with ThreadPoolExecutor(max_workers=n_workers) as ex:
            for j, txt in ex.map(one, jobs):
                if txt:
                    out[j] = txt
        return out

    def close(self) -> None:
        try:
            atexit.unregister(self.close)
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            ws, self._workers = self._workers, []
        for w in ws:
            w.close()


class FockUnlocker:
    """调 Node 侧 fock_unlock.js 做 Fock 解密（进程级缓存密钥与胶水文件）。"""

    def __init__(self, fkp: dict, workers: int = 0) -> None:
        self.fuid = fkp["fuid"]
        self.key = fkp["key"]
        self.ts = int(fkp["ts"])
        self.node = find_node()
        if not os.path.exists(FOCK_GLUE):
            raise RuntimeError(f"缺少 Fock 胶水文件: {FOCK_GLUE}")
        self._fkp = {"fuid": self.fuid, "key": self.key, "ts": self.ts}
        # 常驻 worker 池：首次 unlock 时懒启动（没有 VIP 章的免费书不会多起 node 进程）
        self._pool: FockWorkerPool | None = None
        self._pool_failed = False
        self._pool_lock = threading.Lock()
        n = int(workers or os.environ.get("QQREAD_FOCK_WORKERS", "0") or 0)
        if n <= 0:
            n = max(1, min(4, (os.cpu_count() or 4) // 4))   # 20 逻辑核 → 4 个 worker
        self.pool_size = n

    # ---- 常驻 worker 池管理 ----
    def _get_pool(self) -> "FockWorkerPool | None":
        if self._pool is not None or self._pool_failed:
            return self._pool
        with self._pool_lock:
            if self._pool is None and not self._pool_failed:
                if not os.path.exists(FOCK_WORKER):
                    self._pool_failed = True     # 没有 worker 脚本：静默走旧模式
                else:
                    try:
                        t0 = time.time()
                        self._pool = FockWorkerPool(self._fkp, self.pool_size, node=self.node)
                        _log(f"  [Fock] 常驻 worker 池就绪：{self.pool_size} 个（{time.time() - t0:.2f}s）")
                    except Exception as e:  # noqa: BLE001
                        self._pool_failed = True
                        _log(f"  [Fock] 常驻 worker 启动失败，回退临时进程模式：{e}")
        return self._pool

    def close(self) -> None:
        """收尾：结束全部常驻 node worker（download_book 结束时调用；否则子进程会常驻）。"""
        pool, self._pool = self._pool, None
        if pool is not None:
            try:
                pool.close()
            except Exception:  # noqa: BLE001
                pass

    def unlock(self, content_b64: str, cid: int, timeout: int = 90) -> str:
        """解密单章 → HTML 字符串（优先走常驻 worker，失败回退临时进程）。cid 是章节号，不是 ccid。"""
        pool = self._get_pool()
        if pool is not None:
            try:
                return pool.unlock(cid, content_b64, timeout=min(float(timeout), 120.0))
            except Exception as e:  # noqa: BLE001
                _log(f"  [Fock] 常驻 worker 解密失败（cid={cid}），回退临时进程：{e}")
        return self._unlock_subprocess(content_b64, cid, timeout)

    def unlock_many(self, jobs: list[tuple], timeout: int = 1200) -> dict:
        """批量解密（优先常驻 worker 池并发；整池不可用则回退旧的一次性批量进程）。"""
        if not jobs:
            return {}
        pool = self._get_pool()
        if pool is not None:
            try:
                out = pool.unlock_many(jobs, timeout=min(float(timeout), 300.0))
                if out:
                    return out
                _log("  [Fock] 常驻 worker 全部失败，回退临时进程批量模式")
            except Exception as e:  # noqa: BLE001
                _log(f"  [Fock] 常驻 worker 批量失败，回退临时进程模式：{e}")
        return self._unlock_many_subprocess(jobs, timeout)

    # ---- 旧实现（一次性 Node 进程 + 临时 JSON）：保留作回退与对照 ----
    def _unlock_subprocess(self, content_b64: str, cid: int, timeout: int = 90) -> str:
        """旧单章实现：subprocess.run(fock_unlock.js)，每章 ~3.5s（含 2.5s+0.6s sleep）。

        多线程安全：临时文件名带 uuid，避免 5 个线程同 pid 互相覆盖。
        """
        inp = {"glue": FOCK_GLUE, "content": content_b64, "cid": str(cid),
               "fuid": self.fuid, "key": self.key, "ts": self.ts}
        tag = f"{os.getpid()}_{uuid.uuid4().hex[:10]}"
        tmp_in = os.path.join(TMP_DIR, f"_fock_io_{tag}.in.json")
        tmp_out = os.path.join(TMP_DIR, f"_fock_io_{tag}.out.json")
        os.makedirs(TMP_DIR, exist_ok=True)
        with open(tmp_in, "w", encoding="utf-8") as f:
            json.dump(inp, f, ensure_ascii=False)
        try:
            proc = subprocess.run([self.node, FOCK_JS, tmp_in, tmp_out],
                                  capture_output=True, timeout=timeout)
            if not os.path.exists(tmp_out):
                raise RuntimeError(f"Node 无输出: {proc.stderr.decode('utf-8', 'replace')[:300]}")
            res = json.load(open(tmp_out, encoding="utf-8"))
            if not res.get("ok"):
                raise RuntimeError(f"Fock 解密失败: {res.get('error')}")
            return res.get("text") or ""
        finally:
            for p in (tmp_in, tmp_out):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _unlock_many_subprocess(self, jobs: list[tuple], timeout: int = 1200) -> dict:
        """旧批量实现：一次 Node 进程解开多章，避免每章 spawn 一次（约 2s/次）。

        jobs: [(id, cid, content_b64), ...]，id 任意可哈希标记（一般就用 cid）。
        返回 {id: html_str}，键类型与传入的 id 一致（JS 侧统一转字符串，这里映射回来）；
        失败章不出现，调用方可回退到 unlock 单章重试。
        """
        if not jobs:
            return {}
        items = []
        back = {}  # JS 侧字符串 id -> 调用方原始 id
        for j, cid, c in jobs:
            sid = str(j)
            back[sid] = j
            items.append({"id": sid, "cid": str(cid), "content": c})
        payload = {"glue": FOCK_GLUE, "fuid": self.fuid, "key": self.key,
                   "ts": self.ts, "items": items}
        tag = f"{os.getpid()}_{uuid.uuid4().hex[:10]}"
        tmp_in = os.path.join(TMP_DIR, f"_fock_batch_{tag}.in.json")
        tmp_out = os.path.join(TMP_DIR, f"_fock_batch_{tag}.out.json")
        os.makedirs(TMP_DIR, exist_ok=True)
        with open(tmp_in, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        try:
            proc = subprocess.run([self.node, FOCK_JS_BATCH, tmp_in, tmp_out],
                                  capture_output=True, timeout=timeout)
            if not os.path.exists(tmp_out):
                raise RuntimeError(f"Node 无输出: {proc.stderr.decode('utf-8', 'replace')[:500]}")
            res = json.load(open(tmp_out, encoding="utf-8"))
            out = {}
            for r in res.get("results") or []:
                if r.get("ok") and r.get("text"):
                    key = str(r["id"])
                    out[back.get(key, key)] = r["text"]
            return out
        finally:
            for p in (tmp_in, tmp_out):
                try:
                    os.remove(p)
                except OSError:
                    pass


def chapter_rights(data: dict) -> tuple[str, str]:
    """判断一章的权限状态。

    返回 (状态, 说明)，状态取值：
      "free"    免费章，content 即明文正文
      "vip"     账号有权限的 VIP 章，encrypt/fontEncrypt 需解密
      "denied"  无权限（未购买/未订阅/会话失效），必须停止
    """
    # 空 data 必须先拦下：会话失效时 /api/book/read 会返回 code=0 但 data={}，
    # 此时 chapterVipFlag/authStatus 全是 None。若不先判空，就会命中下面的
    # 「免费章」分支，把 VIP 章当成免费章一路下下去——那是危险的误判（会把
    # 203 字试读当正文写进 txt）。宁可判 denied 停下，也不能静默降级。
    if not isinstance(data, dict) or not data:
        return "denied", "响应 data 为空（会话可能已失效，需重新导出 Cookie）"

    ctype = data.get("chapterVipFlag")
    auth = data.get("authStatus")
    content = data.get("content") or ""
    encrypt = bool(data.get("encrypt"))
    font_enc = bool(data.get("fontEncrypt"))

    # 关键字段缺失同样不能当免费章
    if ctype is None and auth is None:
        return "denied", f"响应缺 chapterVipFlag/authStatus（{list(data)[:6]}）"

    if ctype != 1 and (auth in (None, 0, 1)) and not encrypt:
        return "free", "免费章"
    if auth == 1 and encrypt:
        layers = "Fock" + ("+字体反爬" if font_enc else "")
        return "vip", f"VIP章（有权限，需解 {layers}）"
    if auth == 0 or (ctype == 1 and not encrypt):
        return "denied", f"无权限（authStatus={auth}, 试读 {len(content)} 字）"
    return "denied", f"状态不明（chapterVipFlag={ctype}, authStatus={auth}, encrypt={encrypt}）"


def fetch_and_decode(client: Client, unlocker: FockUnlocker | None,
                     bid: str, cid: int, decoder=None, corpus=None) -> tuple[str, str, dict]:
    """取一章并还原成正文。

    返回 (状态, 正文, 原始 data)。状态同 chapter_rights。
    """
    data = client.read(bid, cid)
    state, why = chapter_rights(data)
    if state != "vip":
        if state == "free":
            txt = _html_to_text(data.get("content") or "")
            return state, txt, data
        return state, "", data
    if unlocker is None:
        raise RuntimeError("遇到 VIP 章但没有可用会话/密钥，无法解密")
    html = unlocker.unlock(data.get("content") or "", cid)
    if data.get("fontEncrypt"):
        if decoder is None:
            raise RuntimeError("遇到字体反爬章但解码器未就绪")
        css = (data.get("fontResponse") or {}).get("css") or ""
        txt, _stat = decoder.decode(html, css, corpus)
        return state, txt, data
    return state, _html_to_text(html), data


def _html_to_text(html: str) -> str:
    """明文/已还原 HTML → 纯文本（保留段落换行与全角缩进）。"""
    s = re.sub(r"</p\s*>", "\n", html or "", flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&")
          .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"'))
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    # 只丢掉「整行都是空白」的行，不能用 strip()，否则会吃掉段首的全角缩进
    lines = [ln for ln in s.split("\n") if ln.strip("\u3000 \t")]
    return "\n".join(lines).strip("\n")


# ---------------------------------------------------------------- 自检


if __name__ == "__main__":
    _log("== qqread_vip 自检 ==")
    _log(cfg.describe())
    ck = load_cookies()
    cli = Client(ck)
    if ck:
        try:
            home = cli.homepage()
            _log(f"  账号: {home.get('nickname')} memberType={home.get('memberType')} "
                 f"tickets={home.get('tickets')} content={home.get('content')}")
        except Exception as e:  # noqa: BLE001
            _log(f"  homepage 失败（凭据可能已失效）: {e}")
    else:
        _log("  未配置凭据 -> 匿名模式，只能下免费章")

    # 探测一个已知免费章与一个付费章，确认接口连通性与权限判定
    bid = "56858498"
    for cid in (1, 22):
        try:
            d = cli.read(bid, cid)
            st, why = chapter_rights(d)
            _log(f"  cid={cid}: {st} —— {why}; content len={len(d.get('content') or '')}")
        except Exception as e:  # noqa: BLE001
            _log(f"  cid={cid} 失败: {e}")

    # Node 与 Fock 胶水是否就绪（VIP 解密的前提）
    try:
        node = find_node()
        ver = ""
        try:
            r = subprocess.run([node, "-v"], capture_output=True, text=True, timeout=10)
            ver = f" 版本 {r.stdout.strip()}" if r.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            pass
        _log(f"  Node: {node}{ver}")
    except Exception as e:  # noqa: BLE001
        _log(f"  Node 不可用（VIP 章将无法解密）: {e}")
    _log(f"  Fock 胶水: {'就绪 ' + FOCK_GLUE if os.path.exists(FOCK_GLUE) else '缺失 ' + FOCK_GLUE}")
    _log("== 自检结束 ==")
