# -*- coding: utf-8 -*-
"""tests/helpers.py —— qqread-dl 书架 / 已购章测试套件的公共工具（仅标准库）。

约定：
  * 所有网络测试开始前调用 clear_proxy_env()（宿主注入的 HTTP(S)_PROXY 已失效）。
  * 任何日志 / 证据 / 报告都不得出现 Cookie 值：本模块只暴露「字段名 / 长度」。
  * 测试产物（日志、JSON 摘录）统一写到 tests/_out/，不污染项目 output/、cache/。
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)  # 项目根目录 C:\Users\53699\Desktop\qqread-dl
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

ARTIFACT_DIR = os.path.join(TESTS_DIR, "_out")
PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")
BOOK_BID_JIANLAI = "22261199"
OPENER = None  # set by project modules on import; kept for clarity


# ---------------------------------------------------------------- 环境 / 凭据状态

def clear_proxy_env() -> None:
    """清空宿主注入的代理环境变量（失效代理会让 http.client / Playwright 全部超时）。"""
    for k in PROXY_KEYS:
        os.environ.pop(k, None)


def artifact_path(name: str) -> str:
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    return os.path.join(ARTIFACT_DIR, name)


def save_json(name: str, obj) -> str:
    p = artifact_path(name)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    return p


def save_text(name: str, text: str) -> str:
    p = artifact_path(name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    return p


def credentials_path() -> str:
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, ".qqread", "credentials.json")


def credentials_state() -> dict:
    """登录态判定（只读字段名 / 长度，绝不返回 Cookie 值）。"""
    p = credentials_path()
    info = {
        "path": p, "exists": os.path.exists(p), "cookie_len": 0, "ready": False,
        "keys": [], "login_stage": None, "login_updated_at": None,
    }
    if info["exists"]:
        try:
            with open(p, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                info["keys"] = list(raw.keys())
                ck = raw.get("cookie")
                info["cookie_len"] = len(ck) if isinstance(ck, str) else 0
                info["ready"] = info["cookie_len"] > 0
        except Exception as e:  # noqa: BLE001
            info["read_error"] = f"{type(e).__name__}: {e}"
    st_path = os.path.join(ROOT, "cache", "login_status.json")
    if os.path.exists(st_path):
        try:
            with open(st_path, encoding="utf-8") as f:
                st = json.load(f)
            info["login_stage"] = st.get("stage")
            info["login_updated_at"] = st.get("updated_at")
        except Exception:  # noqa: BLE001
            pass
    return info


LOGIN_BLOCK_REASON = "阻塞：凭据为空，等待扫码登录"


def require_login() -> dict:
    """B 类用例前置：凭据 cookie 长度 > 0 才算 READY，否则 SKIP（阻塞）。"""
    st = credentials_state()
    if not st["ready"]:
        raise unittest.SkipTest(LOGIN_BLOCK_REASON)
    return st


# ---------------------------------------------------------------- 临时输出目录 / 日志捕获

@contextlib.contextmanager
def patched_out_dirs(prefix: str = "qqread_test_", patch_main: bool = True,
                     patch_precheck: bool = True):
    """把 main / qqread_precheck 的输出目录改到临时目录，避免覆盖项目 output/ 里已有文件。

    同时把 main.SEARCH_JSON / main.CORPUS_LIVE 也指到临时目录（登录态下载会写语料缓存）。
    """
    import main
    import qqread_precheck

    tmp = tempfile.mkdtemp(prefix=prefix)
    patches = []
    try:
        if patch_main:
            patches += [
                mock.patch.object(main, "OUT_DIR", tmp),
                mock.patch.object(main, "SEARCH_JSON", os.path.join(tmp, "搜索结果.json")),
                mock.patch.object(main, "CORPUS_LIVE", os.path.join(tmp, "_corpus_live.txt")),
            ]
        if patch_precheck:
            patches.append(mock.patch.object(qqread_precheck, "OUT_DIR", tmp))
        for p in patches:
            p.start()
        yield tmp
    finally:
        for p in reversed(patches):
            p.stop()
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def capture_logs():
    """捕获 main._log / qqread_precheck._log 写往 stderr 的日志（print(file=sys.stderr)）。"""
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        yield buf


def main_module():
    """延迟导入项目 main 模块（避免测试收集阶段就加载 main.py）。"""
    import main
    return main


def snapshot_file(path: str) -> dict:
    if not os.path.exists(path):
        return {"exists": False}
    st = os.stat(path)
    return {"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


# ---------------------------------------------------------------- 浏览器渲染（匿名 / 注入 Cookie）

class PlaywrightUnavailable(RuntimeError):
    """当前解释器没有 playwright（或浏览器起不来）——测试应据此 SKIP 而不是 FAIL。"""


def render_page(url: str, cookies: dict | None = None, wait_ms: int = 4000,
                wait_text: str | None = None, timeout: int = 45000,
                headless: bool = True) -> dict:
    """用系统 Edge（headless）打开页面，返回渲染结果摘要。

    cookies：可选 {name: value}（只用于注入到 .book.qq.com，绝不写入返回值 / 日志）。
    wait_text：若给出，等待页面正文出现该文本（最多 15s），结果记在 wait_text_found。
    """
    clear_proxy_env()
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:  # noqa: BLE001
        raise PlaywrightUnavailable(f"playwright 不可用: {type(e).__name__}: {e}") from e

    out = {
        "url": url, "status": None, "final_url": None, "title": None,
        "body_text": "", "html_len": 0, "is_login": None, "nuxt_error": None,
        "wait_text_found": None, "cookies_injected": len(cookies or {}),
    }
    try:
        pw = sync_playwright().start()
    except Exception as e:  # noqa: BLE001
        raise PlaywrightUnavailable(f"playwright 启动失败: {type(e).__name__}: {e}") from e
    try:
        try:
            browser = pw.chromium.launch(channel="msedge", headless=headless,
                                         args=["--ignore-certificate-errors"])
        except Exception as e:  # noqa: BLE001
            raise PlaywrightUnavailable(f"Edge 启动失败: {type(e).__name__}: {e}") from e
        try:
            ctx = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 900})
            if cookies:
                ctx.add_cookies([
                    {"name": str(k), "value": str(v), "domain": ".book.qq.com", "path": "/"}
                    for k, v in cookies.items()
                ])
            page = ctx.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            out["status"] = resp.status if resp is not None else None
            try:
                page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:  # noqa: BLE001
                pass
            if wait_text:
                try:
                    page.wait_for_function(
                        "(t) => !!(document.body && document.body.innerText.includes(t))",
                        arg=wait_text, timeout=15000)
                    out["wait_text_found"] = True
                except Exception:  # noqa: BLE001
                    out["wait_text_found"] = False
                page.wait_for_timeout(800)
            else:
                page.wait_for_timeout(wait_ms)
            out["final_url"] = page.url
            try:
                out["title"] = page.title()
            except Exception:  # noqa: BLE001
                out["title"] = None
            try:
                out["body_text"] = page.inner_text("body")
            except Exception:  # noqa: BLE001
                out["body_text"] = ""
            try:
                out["html_len"] = len(page.content())
            except Exception:  # noqa: BLE001
                out["html_len"] = 0
            try:
                out["is_login"] = page.evaluate(
                    "() => { const n = window.__NUXT__; if (!n || !n.state) return null;"
                    " const v = n.state.isLogin; return (typeof v === 'boolean') ? v : null; }")
            except Exception as e:  # noqa: BLE001
                out["nuxt_error"] = str(e)
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
    finally:
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass
    return out


# ---------------------------------------------------------------- 书架 / 目录纯逻辑（B 类与离线逻辑测试共用）

def fetch_all_bookshelf(client, page_size: int = 100, max_pages: int = 50) -> dict:
    """翻页拉完整个书架（data.topBookList + data.bookList，hasNext 为真继续翻）。

    client 只需实现 get_json(path, params) -> dict。返回：
      {"books": [...合并去重后的条目...], "pages": [{pageNo, code, msg, top, book, hasNext, new}],
       "data_keys": [...首页 data 顶层键...], "has_next_stop": bool, "stopped_reason": str}
    失败（code != 0）直接抛 RuntimeError（带 code/msg，不含 Cookie）。
    """
    books: list[dict] = []
    seen: set[str] = set()
    pages: list[dict] = []
    data_keys: list[str] = []
    stopped_reason = "hasNext=false"
    for page_no in range(1, max_pages + 1):
        j = client.get_json("bookshelf/query", {"pageNo": page_no, "pageSize": page_size})
        code = j.get("code")
        data = j.get("data") or {}
        if code != 0:
            raise RuntimeError(f"bookshelf/query pageNo={page_no} 返回 code={code} msg={j.get('msg')}")
        if page_no == 1:
            data_keys = list(data.keys()) if isinstance(data, dict) else []
        top = data.get("topBookList") or []
        book = data.get("bookList") or []
        new = 0
        for item in list(top) + list(book):
            if not isinstance(item, dict):
                continue
            bid = str(item.get("bid") if item.get("bid") not in (None, "") else f"__nobid_{len(books)}")
            if bid in seen:
                continue
            seen.add(bid)
            books.append(item)
            new += 1
        has_next = bool(data.get("hasNext"))
        pages.append({
            "pageNo": page_no, "code": code, "msg": j.get("msg"),
            "topBookList": len(top), "bookList": len(book),
            "hasNext": has_next, "new_books": new,
        })
        if not has_next:
            stopped_reason = "hasNext=false"
            break
        if new == 0 and page_no >= 1:
            # 接口说还有下一页但本页全是重复条目：防止死循环，如实记录异常
            stopped_reason = f"hasNext=true 但第 {page_no} 页没有新条目，停止翻页（防死循环）"
            break
    else:
        stopped_reason = f"达到 max_pages={max_pages} 上限仍未结束"
    return {"books": books, "pages": pages, "data_keys": data_keys,
            "has_next_stop": stopped_reason == "hasNext=false", "stopped_reason": stopped_reason}


def _is_scalar(v) -> bool:
    return isinstance(v, (str, int, float, bool)) or v is None


SENSITIVE_KEY_HINTS = ("cookie", "token", "session", "passport", "credential")
SESSION_KEY_NAMES = {"uid", "fuid", "usid"}


def sanitize_book(book: dict) -> dict:
    """提取书条目里要落盘 / 入报告的字段：只留标量字段；凭据类字段（cookie/token/session/uid/fuid/usid）一律丢弃。"""
    out: dict = {}
    for k, v in book.items():
        kl = str(k).lower()
        if kl in SESSION_KEY_NAMES or any(h in kl for h in SENSITIVE_KEY_HINTS):
            continue
        if _is_scalar(v):
            out[k] = v
    if "bid" in out and out["bid"] is not None:
        out["bid"] = str(out["bid"])
    return out


def summarize_catalog(chapters: list[dict]) -> dict:
    """目录统计：总章数 / 免费 / VIP / 已购（purchased==1）/ 已购且免费(异常) / 已购 cid 列表。"""
    total = len(chapters)
    free_cids = [int(c["cid"]) for c in chapters if c.get("free") == 1]
    paid = [c for c in chapters if c.get("free") != 1]
    purchased = [c for c in chapters if c.get("purchased") == 1]
    purchased_cids = [int(c["cid"]) for c in purchased]
    purchased_free = [int(c["cid"]) for c in purchased if c.get("free") == 1]
    return {
        "总章数": total,
        "免费章": len(free_cids),
        "付费章": len(paid),
        "已购章": len(purchased_cids),
        "已购章cid": purchased_cids,
        "已购章前10": purchased[:10],
        "已购但free==1(异常)": purchased_free,
        "缺purchased字段章数": sum(1 for c in chapters if "purchased" not in c),
        "缺free字段章数": sum(1 for c in chapters if "free" not in c),
    }


def pick_focus_books(stats: list[dict], limit: int = 3) -> list[dict]:
    """从带 目录统计 的书里挑「已购章 > 0」的重点书（已购章数降序，其次已读进度降序）。"""
    cand = [s for s in stats if (s.get("目录统计") or {}).get("已购章", 0) > 0]
    cand.sort(key=lambda s: (-(s["目录统计"]["已购章"]), -(int(s.get("lastReadChapterId") or 0))))
    return cand[:limit]


def focus_scope(chapters: list[dict], purchased_cids: list[int],
                default_limit: int = 60, full_below: int = 300) -> list[dict]:
    """预检 / 下载的有限范围：全书 < full_below 章则全书；否则至少前 default_limit 章，
    并且一定延伸到最后一个已购章的位置（保证已购章被覆盖）。"""
    n = len(chapters)
    if n <= full_below:
        return list(chapters)
    need = default_limit
    if purchased_cids:
        cid_to_idx = {int(c["cid"]): i for i, c in enumerate(chapters)}
        last = max((cid_to_idx.get(int(cid), -1) for cid in purchased_cids), default=-1)
        need = max(need, last + 1)
    return list(chapters[:need])


def split_output_chapters(out_text: str, chapter_names: list[str]) -> dict[str, str]:
    """把 download_book 的输出 txt 按章节标题切成 {章节名: 正文}（保持文本原样）。"""
    names = set(chapter_names)
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in out_text.split("\n"):
        if line in names:
            current = line
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    return {k: "\n".join(v).strip("\n") for k, v in sections.items()}


def char_count(text: str) -> int:
    """去空白后的字符数（与 main.download_book 日志里的 n 同口径）。"""
    return len("".join(text.split()))


# ---------------------------------------------------------------- mock 书 / 客户端 / 解密流水线

def _trial_text() -> str:
    """模拟服务端对无权限章下发的 203 字试读（带唯一标记「试读片段」）。"""
    base = "试读片段：这是无权限章节的试读内容，正式订阅或购买后可阅读全文。"
    pad = "山高水长，风起云涌，少年负剑远行，江湖路远。"
    s = base
    while len(s) < 203:
        s += pad
    return s[:203]


TRIAL_MARK = "试读片段"


def make_chapter(kind: str, cid: int, purchased: int | None = None) -> tuple[dict, dict]:
    """按类型构造（目录条目, /api/book/read 响应 data）。

    kind：
      free                    免费章：free=1，vipFlag=0, auth=1, 明文
      vip                     已购 VIP 章：free=0, purchased=1，vipFlag=1, auth=1, encrypt=True（Fock 密文）
      denied                  未购 VIP 章：free=0, purchased=0，vipFlag=1, auth=0, 203 字试读
      vip_plain_purchased     已购但服务端未加密：vipFlag=1, auth=1, encrypt=False（逻辑洞 D1 场景）
      lowflag_zero_auth       无权限但 vipFlag=0：vipFlag=0, auth=0, encrypt=False, 试读（逻辑洞 D2 场景）
      error                   请求抛异常（不产生 data）
    """
    name = f"第{cid}章 模拟章节{cid}"
    if purchased is None:
        purchased = 1 if kind in ("vip", "vip_plain_purchased") else 0
    cat = {"cid": cid, "chapterName": name, "free": 1 if kind == "free" else 0,
           "purchased": purchased, "publishTime": "2026-01-01 00:00:00"}
    if kind == "free":
        data = {"chapterVipFlag": 0, "authStatus": 1, "encrypt": False, "fontEncrypt": False,
                "content": f"<p>第{cid}章免费正文，明文下发。</p><p>这是公开的免费章节内容。</p>",
                "totalWords": 26, "chapterTitle": name}
    elif kind == "vip":
        data = {"chapterVipFlag": 1, "authStatus": 1, "encrypt": True, "fontEncrypt": False,
                "content": f"FOCK-CIPHERTEXT[{cid}]", "totalWords": 1300, "chapterTitle": name,
                "buyType": 1, "chapterPrice": 18}
    elif kind == "denied":
        data = {"chapterVipFlag": 1, "authStatus": 0, "encrypt": False, "fontEncrypt": False,
                "content": _trial_text(), "totalWords": 2600, "chapterTitle": name,
                "buyType": 1, "chapterPrice": 18}
    elif kind == "vip_plain_purchased":
        data = {"chapterVipFlag": 1, "authStatus": 1, "encrypt": False, "fontEncrypt": False,
                "content": "<p>" + f"第{cid}章已购正文（服务端未加密的明文）。" * 20 + "</p>",
                "totalWords": 300, "chapterTitle": name, "buyType": 1, "chapterPrice": 18}
    elif kind == "lowflag_zero_auth":
        data = {"chapterVipFlag": 0, "authStatus": 0, "encrypt": False, "fontEncrypt": False,
                "content": _trial_text(), "totalWords": 2600, "chapterTitle": name}
    elif kind == "error":
        data = None
    else:
        raise ValueError(f"unknown kind: {kind}")
    return cat, data


MOCK_COOKIES = {"uid": "mock-not-a-real-credential", "fuid": "mock", "usid": "mock"}


class MockClient:
    """假客户端：实现 download_book / precheck 用到的 detail/chapters/homepage/read。

    cookies 非空（假值）→ 触发 download_book 的「已登录」分支（VipPipeline 会被 FakePipeline 替换）。
    """

    def __init__(self, title: str, bid: str, chapters: list[dict], read_map: dict,
                 fail_cids=(), homepage: dict | None = None, cookies: dict | None = None):
        self.title = title
        self.bid = str(bid)
        self._chapters = [copy.deepcopy(c) for c in chapters]
        self._read = copy.deepcopy(read_map)
        self.fail_cids = set(fail_cids)
        self.cookies = dict(MOCK_COOKIES if cookies is None else cookies)
        self._homepage = dict({"nickname": "模拟读者", "memberType": 1, "tickets": 0,
                               "content": "2027-01-01", "code": 0},
                              **(homepage or {}))
        self.calls: list[tuple] = []

    def detail(self, bid):
        self.calls.append(("detail", bid))
        return {"bid": self.bid, "title": self.title, "totalChapters": len(self._chapters),
                "author": "模拟作者"}

    def chapters(self, bid):
        self.calls.append(("chapters", bid))
        return copy.deepcopy(self._chapters)

    def homepage(self):
        self.calls.append(("homepage",))
        return dict(self._homepage)

    def read(self, bid, cid):
        self.calls.append(("read", cid))
        if cid in self.fail_cids:
            raise RuntimeError(f"mock 网络异常（cid={cid}）")
        data = self._read.get(cid)
        if data is None:
            raise RuntimeError(f"mock 无此章 cid={cid}")
        return copy.deepcopy(data)


def build_mock_book(scenario: str) -> dict:
    """按场景字母构造一本书：返回 {bid, title, client, kinds, chapters}。"""
    scenarios = {
        "A": ["free", "free", "free", "vip", "vip", "vip", "denied", "denied", "vip", "vip"],
        "B": ["free", "free", "free", "denied", "denied", "vip", "vip", "vip"],
        "C": ["vip"] * 6,
        "D": ["free", "vip_plain_purchased", "denied"],
        "E": ["free", "lowflag_zero_auth", "denied"],
        "F": ["free", "error", "denied", "vip"],
    }
    titles = {
        "A": ("模拟书A-混合权限", "900001"),
        "B": ("模拟书B-已购在后", "900002"),
        "C": ("模拟书C-全VIP", "900003"),
        "D": ("模拟书D-已购未加密", "900004"),
        "E": ("模拟书E-零标记零鉴权", "900005"),
        "F": ("模拟书F-含请求失败", "900006"),
    }
    kinds = scenarios[scenario]
    title, bid = titles[scenario]
    chapters, read_map, fail_cids = [], {}, []
    for i, kind in enumerate(kinds, start=1):
        cat, data = make_chapter(kind, i)
        chapters.append(cat)
        if kind == "error":
            fail_cids.append(i)
        else:
            read_map[i] = data
    client = MockClient(title, bid, chapters, read_map, fail_cids=fail_cids)
    return {"bid": bid, "title": title, "client": client, "kinds": kinds, "chapters": chapters}


class FakePipeline:
    """替身解密流水线：替换 main.VipPipeline，验证 vip 章进入批量解密并按章序写入。

    * decode_many(items)  items = [(pos, cid, data), ...] → {pos: 正文}
    * decode(data, cid)    单章回退
    * fail_cids：模拟这些章解密失败（decode_many 不返回、decode 抛异常）
    """

    instances: list["FakePipeline"] = []

    def __init__(self, client, bid: str, corpus) -> None:
        self.client = client
        self.bid = str(bid)
        self.corpus = corpus
        self.fail_cids: set[int] = getattr(client, "mock_decode_fail_cids", set())
        self.decode_many_calls: list[list[tuple]] = []
        self.decode_calls: list[int] = []
        FakePipeline.instances.append(self)

    @staticmethod
    def _text(cid: int) -> str:
        return f"【模拟VIP解密正文】cid={cid} " + "已购章节解密还原后的正文内容。" * 60

    def decode_many(self, items, batch_size: int = 50):
        items = list(items)
        self.decode_many_calls.append([(pos, cid) for pos, cid, _data in items])
        return {pos: self._text(cid) for pos, cid, _data in items if cid not in self.fail_cids}

    def decode(self, data, cid: int):
        self.decode_calls.append(cid)
        if cid in self.fail_cids:
            raise RuntimeError(f"mock 解密失败（cid={cid}）")
        return self._text(cid)


@contextlib.contextmanager
def mock_download_env(tmp: str, pipeline_cls=FakePipeline):
    """mock 下载环境：临时 OUT_DIR / 关限速 / 替换解密流水线与语料准备。"""
    import main
    import qqread_precheck

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(main, "OUT_DIR", tmp))
        stack.enter_context(mock.patch.object(main, "SEARCH_JSON", os.path.join(tmp, "搜索结果.json")))
        stack.enter_context(mock.patch.object(main, "CORPUS_LIVE", os.path.join(tmp, "_corpus_live.txt")))
        stack.enter_context(mock.patch.object(main, "SLEEP", 0.0))
        stack.enter_context(mock.patch.object(main, "THREADS", 4))
        stack.enter_context(mock.patch.object(main, "VipPipeline", pipeline_cls))
        stack.enter_context(mock.patch.object(main, "prepare_corpus", lambda *a, **k: []))
        stack.enter_context(mock.patch.object(qqread_precheck, "OUT_DIR", tmp))
        stack.enter_context(mock.patch.object(qqread_precheck, "PRECHECK_SLEEP", 0.0))
        FakePipeline.instances.clear()
        yield tmp


# ---------------------------------------------------------------- 书架页面文本解析（B12 兜底）

def rendered_contains_titles(body_text: str, titles: list[str]) -> dict:
    """返回 {title: bool}：渲染色页面正文里是否出现该书名。"""
    return {t: (bool(t) and t in body_text) for t in titles}
