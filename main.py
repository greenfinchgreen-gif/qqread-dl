# -*- coding: utf-8 -*-
"""QQ阅读（book.qq.com）小说爬虫 —— 纯协议还原，浏览器无关，右键直接运行。

用法：直接运行，按提示输入关键词，选择要下载的书即可。
     未输入关键词时不会发起搜索，程序会提示后退出。

    python main.py

协议结论（本项目逆向实测得出）：
  搜索   GET /api/booksearch/query?keyWord=&pageNo=&pageSize=   前 10 条
  详情   GET /api/book/detail?bid=
  目录   GET /api/book/detail/chapters?bid=                      一次全量
  正文   GET /api/book/read?bid=&cid=

  免费章：data.content 即明文全文（无加密）。
  账号有权阅读的 VIP 章：data 同时带两重反爬
      1) encrypt=true      content 是 base64 密文 → Fock（wasm2js）解密
      2) fontEncrypt=true  解出的 HTML 字符是伪码位 → 字体字形还原
  账号无权/未购买的 VIP 章：authStatus=0，服务端固定截 203 字试读（不可伪造绕过）。

【权限边界】
本脚本只下载当前账号**本身有权阅读**的章节（逐章预检后按章取舍）：
  free（免费章）              → 明文直接下载
  authStatus=1 + encrypt=true → 账号有权限的 VIP/付费章，解密后下载
  authStatus=0              → 判定无权限：跳过该章、不写正文（绝不把试读当正文）
下载整本前先逐章预检（qqread_precheck.py），明确区分可抓取 / 不可抓取章节，
明细写入 output/<书名>_预检.json；不再因某一章无权限而终止整本。
不实现任何绕过付费/试读截断的手段。

【依赖自举】
字体还原层需要 numpy + Pillow，而常见 venv 里通常没有。
脚本启动时自检，若当前解释器缺依赖，会自动切换到带依赖的运行时解释器
（可用环境变量 QQREAD_PY 指定）。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import qqread_config as cfg  # noqa: E402  凭据/密钥隔离层
from qqread_output import StreamWriter, book_stem, save_json

# ---------------- 可调参数 ----------------
TOP_N = 10                 # 搜索返回条数
THREADS = 5                # 下载线程数
SLEEP = 0.15               # 单章请求后限速秒数
RETRIES = 3                # 单章重试次数
RETRY_WAIT = 1.5           # 重试退避秒数
FREE_CORPUS_MAX = 60       # 最多抓多少免费章当语言模型语料
# ------------------------------------------

ROOT = HERE
# 输出目录放在可写根目录（源码运行=项目目录；冻结 exe=exe 所在目录，输出不随临时解压目录丢失）
OUT_DIR = os.path.join(cfg.app_dir(), "output")
SEARCH_JSON = os.path.join(OUT_DIR, "搜索结果.json")
CORPUS_LIVE = os.path.join(cfg.cache_dir(), "_corpus_live.txt")


def _candidate_pythons() -> list[str]:
    """列出「可能已装好 numpy/Pillow」的其它解释器（不含当前解释器）。

    不硬编码任何机器专属路径：开源项目里写死开发者的安装目录既暴露隐私，
    也让别人跑不起来。查找顺序：
      1. 环境变量 QQREAD_PY（显式指定，优先级最高）
      2. PATH 里的 python / python3
      3. Windows 常见安装位置（仅用环境变量拼路径，不含用户名硬编码）
    """
    from shutil import which

    out: list[str] = []
    env_py = os.environ.get("QQREAD_PY")
    if env_py:
        out.append(env_py)
    for name in ("python", "python3", "python.exe"):
        w = which(name)
        if w:
            out.append(w)
    import glob
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out += sorted(glob.glob(os.path.join(
            local, "Programs", "Python", "Python3*", "python.exe")), reverse=True)
    out += ["/usr/bin/python3", "/usr/local/bin/python3"]

    # 去重、排除当前解释器、过滤不存在或不可执行的项
    seen: set[str] = set()
    me = os.path.normcase(os.path.abspath(sys.executable))
    uniq: list[str] = []
    for p in out:
        if not p:
            continue
        ap = os.path.abspath(p)
        k = os.path.normcase(ap)
        if k in seen or k == me or not os.path.exists(ap):
            continue
        seen.add(k)
        uniq.append(ap)
    return uniq


DEPS_PY = _candidate_pythons()


def _log(msg: str) -> None:
    """日志走 stderr，保持 stdout 机器可读。"""
    print(msg, file=sys.stderr, flush=True)


# ---------------- 依赖自举 ----------------

def _deps_ok() -> bool:
    try:
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _bootstrap() -> None:
    """缺 numpy/Pillow 时切换到带依赖的解释器重新执行自己。

    这样用户用任何 python（含裸 venv）右键运行都能跑通字体还原层。
    注意：Windows 上 os.execve 不可靠（实测进程直接退出且无输出），
    所以用 subprocess 起子进程并转发返回码。
    """
    if _deps_ok():
        return
    me = os.path.abspath(__file__)
    if os.environ.get("QQREAD_BOOTSTRAPPED") == "1":
        raise SystemExit(
            "缺少依赖 numpy / Pillow，且自动切换失败。\n"
            "请安装：pip install numpy pillow\n"
            "或设置环境变量 QQREAD_PY 指向已装好依赖的 python。")
    import subprocess
    for p in DEPS_PY:
        if not p or not os.path.exists(p):
            continue
        _log(f"[自举] 当前解释器缺 numpy/Pillow，切换到 {p}")
        env = dict(os.environ)
        env["QQREAD_BOOTSTRAPPED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            rc = subprocess.run([p, me] + sys.argv[1:], env=env).returncode
        except Exception as e:  # noqa: BLE001
            _log(f"[自举] 启动 {p} 失败: {e}")
            continue
        raise SystemExit(rc)
    raise SystemExit(
        "缺少依赖 numpy / Pillow，且未找到其它可用的解释器。\n"
        "请安装：pip install numpy pillow\n"
        "或设置环境变量 QQREAD_PY 指向已装好依赖的 python。")


# ---------------- 一、搜索 ----------------

def search_rows(client, keyword: str, limit=TOP_N) -> list[dict]:
    """GUI 和 CLI 共用的搜索结果，始终让书名、作者、书号一一对应。"""
    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("搜索关键词不能为空")
    j = client.get_json("booksearch/query",
                        {"keyWord": keyword, "pageNo": 1, "pageSize": limit})
    if j.get("code") != 0:
        from qqread_vip import _api_error
        raise _api_error("booksearch/query", j)
    books = (j.get("data") or {}).get("bookList") or []
    return [{"bid": str(b["bid"]) if b.get("bid") is not None else "",
             "title": b.get("title") or "", "author": b.get("author") or ""}
            for b in books[:limit] if isinstance(b, dict)]


def search(client, keyword: str) -> tuple[dict, list[str]]:
    """保留 CLI 的列式 JSON 和书号列表。"""
    rows = search_rows(client, keyword, TOP_N)
    bids = [row["bid"] for row in rows]
    return {"小说名称": [row["title"] for row in rows],
            "小说作者名称": [row["author"] for row in rows],
            "小说链接": [f"https://book.qq.com/book-detail/{bid}" if bid else "" for bid in bids]}, bids


def save_search_json(result: dict) -> str:
    return save_json(SEARCH_JSON, result, replace=True)


# ---------------- 二、语料（语言模型纠错用） ----------------

def _corpus_from_output(exclude_names: tuple[str, ...] = ()) -> list[tuple[str, float]]:
    """把 output 目录里已下载的小说当语料（不同书权重 1）。

    exclude_names：必须排除的文件名。**本书自己上一轮解码出的 txt 绝不能进语料**——
    它是解码结果，里面已经带着同样的错字（实测「那可」「唐炼」「很几酒」），
    再喂回 bigram 会把错字权重放大，形成自我强化的污染闭环（实测错字从 1 处涨到 9 处）。
    本书语料只允许用「免费章明文」（服务端下发、绝对正确）另存为 CORPUS_LIVE。
    """
    out: list[tuple[str, float]] = []
    if not os.path.isdir(OUT_DIR):
        return out
    for name in os.listdir(OUT_DIR):
        if not name.endswith(".txt"):
            continue
        if name in exclude_names or any(name.startswith(n) for n in exclude_names):
            continue
        p = os.path.join(OUT_DIR, name)
        try:
            if os.path.getsize(p) > 2000:
                out.append((p, 1.0))
        except OSError:
            pass
    return out


def prepare_corpus(client, chapters: list[dict], bid: str, plan_all: bool,
                   title: str = "") -> list[tuple[str, float]]:
    """组语料：其它书 + 本书免费章明文（权重最高）。

    字体字形识别只能区分「骨架」，形近字（犬/大、绐/给）必须靠语言模型。
    实测带上同书语料后，203 字 GT 的逐字准确率从 ~92% 提升到 100%。
    注意：本书语料只能用免费章明文，不能用上一轮解码结果（会自我强化错字）。
    """
    # 排除本书自己的输出文件（含 _全本 变体）
    excludes = (f"{title}.txt", f"{title}_全本.txt") if title else ()
    corpus = [x for x in _corpus_from_output(excludes)]
    if excludes:
        _log(f"  语料：排除本书自身输出 {list(excludes)}（防自污染）")
    free = [c for c in chapters if c.get("free") == 1]
    # 本书自己的语料最有效，但只抓前面若干章（避免为了语料把整本免费书都下两遍）
    picked = free[:FREE_CORPUS_MAX]
    if not picked:
        return corpus
    texts: list[str] = []
    for c in picked:
        try:
            d = client.read(bid, c["cid"])
            if not d.get("encrypt"):
                texts.append(d.get("content") or "")
        except Exception:  # noqa: BLE001
            continue
    if texts:
        os.makedirs(os.path.dirname(CORPUS_LIVE), exist_ok=True)
        body = "\n".join(texts)
        with open(CORPUS_LIVE, "w", encoding="utf-8") as f:
            f.write(body)
        corpus.append((CORPUS_LIVE, 6.0))     # 同书免费章明文，权重 6
        _log(f"  语料：本书免费章 {len(texts)} 章 {len(body)} 字（权重 6，明文权威）")
    return corpus


# ---------------- 三、VIP 解密流水线 ----------------

class VipPipeline:
    """账号有权限的 VIP 章：Fock 解密 → 字体字形还原。

    线程安全性：
      * FockUnlocker.unlock 每次用 uuid 临时文件，可并发；
      * FontDecoder 的大索引（216MB）只加载一次并被 fork 出来的副本共享，
        每章各持一套伪字体（randomFont 每请求都变，不能共用）；
      * 字体下载/落盘有锁保护。
    """

    def __init__(self, client, bid: str, corpus) -> None:
        from qqread_vip import FockUnlocker, fetch_fkp
        from qqread_font import FontDecoder

        self.client = client
        self.corpus = corpus
        self.fkp = fetch_fkp(client, bid, 1)
        self.unlocker = FockUnlocker(self.fkp)
        t0 = time.time()
        self.master = FontDecoder(verbose=False)
        self._font_lock = threading.Lock()
        self._font_cache: dict[str, str] = {}
        _log(f"  [VIP] 解密流水线就绪 {time.time() - t0:.2f}s "
             f"(node={os.path.basename(self.unlocker.node)})")

    # ---- fixedFont 下载（URL 带版本号，每章可能不同，按 URL 缓存）----
    def _fixed_font_path(self, url: str | None) -> str | None:
        if not url:
            return None
        with self._font_lock:
            if url in self._font_cache:
                return self._font_cache[url]
        import hashlib
        # 缓存目录统一由 cfg.cache_dir 给出（cache/，已 gitignore；不可写时自动退系统临时目录）
        cache_dir = cfg.cache_dir("fixed_font")
        p = os.path.join(cache_dir, f"_fixed_{hashlib.sha1(url.encode()).hexdigest()[:12]}.ttf")
        if not os.path.exists(p):
            try:
                data = self.client.get_bytes(url)
                with self._font_lock:
                    os.makedirs(cache_dir, exist_ok=True)
                    with open(p, "wb") as f:
                        f.write(data)
            except Exception as e:  # noqa: BLE001
                _log(f"  [VIP] fixedFont 下载失败（退化为本地样本）: {e}")
                return None
        with self._font_lock:
            self._font_cache[url] = p
        return p

    def _decode_font(self, html: str, data: dict, cid: int) -> str:
        """Fock 解出的 HTML → 正文纯文本（字体还原部分；无字体反爬时直接去标签）。"""
        from qqread_vip import _html_to_text

        if not data.get("fontEncrypt"):
            return _html_to_text(html)
        fr = data.get("fontResponse") or {}
        rbytes = bytes((fr.get("randomFont") or {}).get("data") or [])
        if not rbytes:
            _log("  [VIP] 警告：fontEncrypt=true 但没拿到 randomFont，退回原样")
            return _html_to_text(html)
        fpath = self._fixed_font_path(fr.get("fixedFontTtf") or fr.get("fixedFontWoff2"))
        fbytes = None
        if fpath:
            try:
                with open(fpath, "rb") as f:
                    fbytes = f.read()
            except OSError:
                fbytes = None
        dec = self.master.fork(rbytes, fbytes, tag=f"c{cid}")
        txt, _stat = dec.decode(html, fr.get("css") or "", corpus_files=self.corpus)
        return txt

    def decode(self, data: dict, cid: int) -> str:
        """VIP 章 data → 正文纯文本（单章；批量失败时的回退也走这里）。"""
        html = self.unlocker.unlock(data.get("content") or "", cid)
        return self._decode_font(html, data, cid)

    def close(self) -> None:
        """收尾：关掉常驻 Node worker 池，并把跨章字形缓存落盘（下次运行直接命中）。"""
        try:
            self.unlocker.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            n = self.master.save_glyph_cache()
            if n:
                _log(f"  [VIP] 跨章字形缓存已保存 {n} 条")
        except Exception:  # noqa: BLE001
            pass

    def decode_many(self, items: list[tuple], batch_size: int = 50) -> dict:
        """批量解多章：Fock 解密走常驻 worker 池并发（无则回退一次性 Node 进程），字体还原仍逐章做。

        items: [(pos, cid, data), ...]，pos 是章节在 plan 中的序号。
        返回 {pos: 正文}；批量里失败的章不出现在结果中，
        调用方用 decode() 逐章回退重试。
        """
        out: dict[int, str] = {}
        by_pos = {pos: (cid, data) for pos, cid, data in items}
        for i in range(0, len(items), batch_size):
            chunk = items[i:i + batch_size]
            jobs = [(pos, cid, (data.get("content") or ""))
                    for pos, cid, data in chunk]
            try:
                unlocked = self.unlocker.unlock_many(jobs)
            except Exception as e:  # noqa: BLE001
                _log(f"  [VIP] 批量解密整组失败（{len(chunk)} 章），回退逐章: {e}")
                unlocked = {}
            for pos, cid, _data in chunk:
                html = unlocked.get(pos)
                if not html:
                    continue
                try:
                    out[pos] = self._decode_font(html, by_pos[pos][1], cid)
                except Exception as e:  # noqa: BLE001
                    _log(f"  [VIP] 第 {pos + 1} 章字体还原失败（回退逐章）: {e}")
        return out


# ---------------- 四、下载整本 ----------------

def _close_pipeline(pipeline):
    try:
        close = getattr(pipeline, "close", None)
        if callable(close):
            close()
    except Exception as e:
        _log(f"  [VIP] 流水线收尾异常（忽略）: {e}")


def download_book(client, bid: str, title: str, max_chapters: int = 0, *, notify=None) -> str:
    """下载整本书：先逐章预检权限，再取可抓取章节，按章序写入 output/<书名>.txt。

    预检（qqread_precheck.precheck_book）逐章调 /api/book/read 判定，明确区分：
      free    免费章（明文）             → 可抓取
      vip     账号有权限的 VIP/付费章    → 可抓取（Fock 解密 + 字体还原）
      denied  无权限（未购买/未订阅）     → 不可抓取：跳过、不写正文（绝不写 203 字试读）
      error   请求失败                  → 不可抓取：跳过并记入错误
    逐章明细写入 output/<书名>_预检.json；下载计划只包含可抓取的章节，
    不再因某一章无权限而整本终止，也不再拿首个非免费章的结果代表整本。
    """
    with ExitStack() as resources:
        return _run_download(client, bid, title, max_chapters, resources, notify)


def _download_scope(chapters, max_chapters):
    if not chapters:
        raise RuntimeError("目录为空")
    scope = chapters[:max_chapters] if max_chapters > 0 else chapters
    if len({c["cid"] for c in scope}) != len(scope):
        raise ValueError("目录中有重复的章节 ID，无法核对章节和报告")
    return scope


def _prepare_download(client, bid, title, chapters, vip_n, resources):
    # 有没有登录态（决定 VIP 章能不能下）
    pipeline = None
    home: dict = {}
    if client.cookies:
        try:
            home = client.homepage()
        except Exception as e:  # noqa: BLE001
            _log(f"  [会话] homepage 探测失败，继续尝试读取章节: {e}")
    nick = home.get("nickname")
    if nick:
        _log(f"  [会话] 已登录：{nick} memberType={home.get('memberType')} "
             f"到期={home.get('content')} 书券={home.get('tickets')}")
        if home.get("memberType") in (0, None) and vip_n:
            _log("  [会话] 注意：该账号当前没有有效会员（memberType=%s），VIP 章会读不到"
                 % home.get("memberType"))
    elif client.cookies and home.get("code") == -4:
        # homepage 与正文接口的鉴权口径不同：实测仅带 uid/fuid/usid 时
        # homepage 仍可能返回 -4，但 detail/read 可以正常鉴权。只在探测
        # 结果确为鉴权失败时提示，不擅自把有效 Cookie 判定为失效。
        _log("  [会话] ⚠ homepage 鉴权失败，无法显示账号昵称/会员信息；"
             "将继续尝试读取章节")
    elif client.cookies:
        _log("  [会话] homepage 未返回用户信息，将继续尝试读取章节")
    else:
        _log("  [会话] 未配置 Cookie（匿名模式）")

    can_try_vip = bool(client.cookies)
    if vip_n and can_try_vip:
        try:
            corpus = prepare_corpus(client, chapters, bid, True, title=title)
            pipeline = VipPipeline(client, bid, corpus)
            resources.callback(_close_pipeline, pipeline)
        except Exception as e:  # noqa: BLE001
            _log(f"  [VIP] 流水线初始化失败，VIP 章将无法解密: {e}")
            pipeline = None
    elif vip_n and not can_try_vip:
        _log(f"  [VIP] 共 {vip_n} 章付费/VIP，当前未配置登录态 → 只能下免费部分")
    session = f"已登录 {nick}（memberType={home.get('memberType')}）" if nick else "匿名"
    return pipeline, session


def _precheck_download(client, bid, title, scope, emit):
    # 逐章预检：整本下载前先逐章调 /api/book/read 判定权限，明确区分
    # 「可抓取（free / 有权限的 vip）」与「不可抓取（denied / error）」。
    # 旧逻辑只看首个非免费章、且遇 denied 就整本停 —— 对「只买了部分章节」的
    # 账号会把已购章连坐丢掉；逐章预检后按章取舍，无权限章绝不写入正文。
    from qqread_precheck import precheck_book, save_report, summary_line

    _log(f"  [预检] 逐章检查 {len(scope)} 章权限（只读，不下载正文）…")
    t_pre = time.time()

    def _pre_progress(done: int, total: int) -> None:
        emit("progress", (done, total, "预检 "))
        if done % 100 == 0 or done == total:
            _log(f"  [预检] {done}/{total}")

    pre = precheck_book(client, bid, scope, title=title, progress=_pre_progress)
    _log(f"  [预检] 完成（{time.time() - t_pre:.1f}s）：{summary_line(pre)}")
    report_path = save_report(pre)
    emit("report", report_path)
    _log(f"  [预检] 逐章明细已写入 {report_path}")
    return pre


def _download_plan(scope, pre, pipeline):
    # 下载计划 = 预检判定为可抓取的章节（保持章序）：
    #   free → 直接写；vip → 有解密流水线时进入批量解密；
    #   denied / error → 不进入计划（无权限章连占位都不写正文，只在预检报告里列出）
    if pipeline is None and pre["counts"]["vip"]:
        _log(f"  [预检] 注意：{pre['counts']['vip']} 章 VIP 章服务端判定账号有权限，"
             "但本机无解密流水线（未登录或初始化失败），本次跳过")

    states = ("free",) if pipeline is None else ("free", "vip")
    fetchable_cids = {row["cid"] for row in pre["chapters"] if row["state"] in states}
    plan = [c for c in scope if c["cid"] in fetchable_cids]
    if not plan:
        raise RuntimeError("没有可下载的章节（逐章预检未发现可抓取的章节）")
    return plan


def _write_chapters(client, bid, plan, prefetch, pipeline, writer):
    from qqread_vip import chapter_rights, _html_to_text

    errors: list[str] = []
    counters = {"free": 0, "vip": 0}
    vip_pending: list[tuple] = []  # 抓到的 VIP 章 (pos, cid, data)，第二阶段批量解密

    def fail(pos, error, action="解密"):
        errors.append(f"cid={plan[pos]['cid']}: {error}")
        writer.put(pos, f"\n【第 {pos + 1} 章{action}失败：{error}】\n")

    def write(pos, text, state, words=0):
        name = plan[pos].get("chapterName", f"第{pos + 1}章")
        n = len("".join(text.split()))
        flag = f"！（字数偏少 {n}/{words}）" if words and n < words * 0.5 else ""
        writer.put(pos, f"\n{name}\n\n{text}\n")
        counters[state] += 1
        _log(f"  [{writer.written}/{len(plan)}] {name} ({n} 字, {state}){flag}")

    def process(pos, cid, data):
        state, why = chapter_rights(data)
        if state not in ("free", "vip"):
            # 预检后可抓的章，正常不会走到这里；万一数据有变（会话中途失效等），
            # 只跳过这一章并记录，不再把其它已购章连坐停掉。
            writer.put(pos, f"\n【第 {pos + 1} 章本次不可抓取（{why}），跳过】\n")
            _log(f"  cid={cid} 预检后可抓但本次判定 {state}（{why}），跳过该章")
            return
        if state == "vip":
            # 只抓回来攒着，第二阶段一次 Node 进程批量解密（见本函数末尾）
            if pipeline is None:
                return fail(pos, "无 VIP 解密能力")
            vip_pending.append((pos, cid, data))
            return
        # 免费章：明文直接写
        try:
            text = _html_to_text(data.get("content") or "")
        except Exception as e:  # noqa: BLE001
            return fail(pos, e)
        write(pos, text, "free")

    def fetch(pos, cid):
        time.sleep(SLEEP * (pos % THREADS))  # 仅补发请求需要错峰限速
        try:
            return client.read(bid, cid), None
        except Exception as e:  # noqa: BLE001
            return None, e

    # 预检已拿到的响应，下载阶段直接复用，不二次请求。只有补读才交给线程池。
    # 按计划取结果，写入、计数和收集错误都在调用线程。异常退出时取消尚未开始的补读。
    pool = ThreadPoolExecutor(max_workers=THREADS)
    try:
        pending = {pos: pool.submit(fetch, pos, c["cid"]) for pos, c in enumerate(plan)
                   if not prefetch.get(c["cid"])}
        for pos, chapter in enumerate(plan):
            cid = chapter["cid"]
            data = prefetch.pop(cid, None)
            if pos in pending:
                data, error = pending.pop(pos).result()
                if error is not None:
                    fail(pos, error, "获取")
                    continue
            process(pos, cid, data)
    finally:
        pool.shutdown(cancel_futures=True)

    # ---- 第二阶段：VIP 章批量解密 ----
    # 免费章已在第一阶段按序写入；VIP 章攒在这里一次 Node 进程解多章，
    # 避免每章 spawn 一次 Node（约 2s/次）。字体还原仍逐章做。
    if vip_pending:
        _log(f"  [VIP] 批量解密 {len(vip_pending)} 章…")
        t0 = time.time()
        texts = pipeline.decode_many(vip_pending)
        _log(f"  [VIP] 批量解密完成 {len(texts)}/{len(vip_pending)} 章，"
             f"耗时 {time.time() - t0:.1f}s")
        for pos, cid, data in vip_pending:
            text = texts.get(pos)
            if text is None:
                # 批量里失败的章回退单章解密
                try:
                    text = pipeline.decode(data, cid)
                except Exception as e:  # noqa: BLE001
                    fail(pos, e)
                    continue
            write(pos, text, "vip", data.get("totalWords"))
    return counters, errors


def _run_download(client, bid, title, max_chapters, resources, notify):
    def emit(kind, payload):
        if notify:
            notify((kind, payload))

    title = client.detail(bid).get("title") or title
    chapters = client.chapters(bid)
    scope = _download_scope(chapters, max_chapters)
    free_n = sum(1 for c in chapters if c.get("free") == 1)
    vip_n = len(chapters) - free_n
    pipeline, session = _prepare_download(client, bid, title, chapters, vip_n, resources)
    pre = _precheck_download(client, bid, title, scope, emit)
    plan = _download_plan(scope, pre, pipeline)
    out_path = os.path.join(OUT_DIR, f"{book_stem(title, bid)}.txt")
    _log(f"《{title}》 共 {len(chapters)} 章（免费 {free_n} / VIP {vip_n}），"
         f"预检可抓取 {len(plan)} 章 / 不可抓取 {len(pre['blocked'])} 章")

    def progress(done, total):
        emit("progress", (done, total, "下载 "))

    counts = pre["counts"]
    head = (f"《{title}》（bid={bid}）\n"
            f"目录共 {len(chapters)} 章：免费 {free_n} 章，VIP/付费 {vip_n} 章\n"
            f"预检：可抓取 {len(pre['fetchable'])} 章"
            f"（免费 {counts['free']} / 有权限VIP {counts['vip']}），"
            f"不可抓取 {len(pre['blocked'])} 章"
            f"（无权限 {counts['denied']} / 请求失败 {counts['error']}）\n"
            f"本次下载 {len(plan)} 章（逐章预检后仅取可抓取章节）\n"
            f"会话：{session}\n"
            f"策略：逐章预检；只下载免费章与账号有权限的 VIP/付费章；"
            f"无权限章跳过，不写入正文。\n"
            + "=" * 40 + "\n\n")
    with StreamWriter(out_path, expected=len(plan), progress=progress) as writer:
        writer.put(-1, head)
        counters, errors = _write_chapters(client, bid, plan, pre["data"], pipeline, writer)

    missing = len(pre["fetchable"]) - sum(counters.values()) + counts["error"]
    if missing:
        _log(f"部分完成：{missing} 章出错或未写入正文，请检查预检报告和日志")
        emit("partial", missing)
    _log(f"{'部分完成' if missing else '完成'}：写入 {writer.written} 章"
         f"（免费 {counters['free']} / VIP {counters['vip']}） -> {writer.path}")
    if errors:
        _log(f"存在 {len(errors)} 个错误：{errors[:3]}")
    return writer.path


# ---------------- 交互主流程 ----------------

def _ask(prompt: str, default: str) -> str:
    """交互式输入；非 TTY / EOF 时自动用默认值，保证可无参运行。"""
    if not sys.stdin.isatty():
        _log(f"[非交互] {prompt} 使用默认值: {default}")
        return default
    try:
        s = input(prompt).strip()
        return s or default
    except EOFError:
        return default


def _ask_required(prompt: str) -> str:
    """读取必填输入；支持管道传入，只有 EOF 或空白时返回空串。"""
    while True:
        try:
            s = input(prompt).strip()
        except EOFError:
            _log(f"[非交互] {prompt} 未提供输入")
            return ""
        if s:
            return s
        _log("关键词不能为空，请重新输入。")


def main() -> None:
    _bootstrap()
    from qqread_vip import Client, load_cookies

    cookies = load_cookies()
    client = Client(cookies)
    if not cookies:
        _log("提示：未找到任何凭据，将按匿名模式运行（只能下免费章）。")
        _log("      VIP 章下载需先登录 book.qq.com 并配置凭据，方法见 README「使用方法」。")
        _log("      查看当前配置状态：python qqread_config.py")

    keyword = _ask_required("请输入搜索关键词: ")
    if not keyword:
        raise SystemExit("未提供搜索关键词，已取消搜索。")
    _log(f"搜索: {keyword} ...")
    result, bids = search(client, keyword)
    path = save_search_json(result)
    n = len(result["小说名称"])
    if n == 0:
        _log("无搜索结果")
        return
    _log(f"搜索完成，前 {n} 条已写入 {path}")
    for i in range(n):
        _log(f"  [{i + 1}] {result['小说名称'][i]} —— {result['小说作者名称'][i]}")

    pick = _ask(f"输入要下载的序号 1-{n}（回车默认 1）: ", "1")
    try:
        idx = int(pick) - 1
    except ValueError:
        idx = 0
    if not (0 <= idx < n):
        idx = 0
    bid = bids[idx]
    if not bid.strip():
        raise SystemExit("选中的书缺少书号，已取消操作。")
    _log(f"开始下载 [{idx + 1}] {result['小说名称'][idx]} (bid={bid})")
    out = download_book(client, bid, result["小说名称"][idx])
    _log(f"输出文件: {out}")


if __name__ == "__main__":
    main()
