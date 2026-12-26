# -*- coding: utf-8 -*-
"""qq_gui.py —— QQ阅读（book.qq.com）下载器 tkinter 桌面界面。

用法：
    python qq_gui.py            # 启动图形界面（推荐双击 GUI运行.bat）
    python qq_gui.py --smoke    # 自测：创建完整窗口 0.8s 后自动关闭并打印 SMOKE OK

设计约束（见 docs/交接对齐.md §6）：
  * 只使用标准库 tkinter + 已安装的 Pillow（Pillow 可缺省：缺省时仅二维码不能内嵌显示）；
  * 不修改任何现有模块（main.py / qqread_*.py / qq_login_win.py）；
  * 所有网络 / IO 都在 daemon 后台线程里跑，界面更新只经由 queue.Queue + root.after 轮询；
  * 日志重定向：把 main / qqread_vip / qqread_precheck / qqread_config 的 _log 改为写入队列，
    并对 Cookie 形状的键值做脱敏，绝不显示 Cookie 值；
  * import 本模块不会创建任何 Tk 窗口（入口在 if __name__ == "__main__"）。

界面区块：
  1) 顶部账号栏：凭据/登录状态（homepage 的昵称、memberType、书券、到期）+「微信扫码登录」；
     扫码登录拉起 qq_login_win.py 子进程，轮询 cache/login_status.json，
     把 cache/login_qr.png 用 PIL.ImageTk 显示在登录对话框里（162px → 220px 放大）。
  2) 「我的书架」页签：GET /api/bookshelf/query 分页拉全（topBookList + bookList 合并），
     表格列 bid / 书名 / 作者 / 已读章(lastReadChapterId) / 总章(lastChapterId)；
     未登录（code=-4）时只提示「未登录，请先扫码登录」，不崩溃。
  3) 「搜索 & 下载」页签：关键词搜索（booksearch/query，前 10 条）→ 选中后「逐章预检」
     （qqread_precheck.precheck_book + save_report）或「下载」（main.download_book），
     max_chapters 输入框（默认 0=全部）。
  4) 底部：进度条 + 状态文本 + 只读滚动日志区；下载完成后弹窗给出输出文件，
     可「打开文件」「打开目录」（os.startfile）、「打开预检报告」。
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:  # Pillow 仅用于把二维码显示进窗口；缺失时其它功能照常可用
    from PIL import Image, ImageTk
    _HAS_PIL = True
except Exception:  # noqa: BLE001
    Image = None
    ImageTk = None
    _HAS_PIL = False

import qqread_config as cfg      # noqa: E402  凭据/缓存隔离层
import qqread_precheck as pre    # noqa: E402  逐章预检
import qqread_vip as vip         # noqa: E402  协议客户端
import main as core              # noqa: E402  搜索 / 下载流水线（只调用，不修改）

# ---------------------------------------------------------------- 常量

BOOKSHELF_PAGE_SIZE = 100
BOOKSHELF_MAX_PAGES = 100      # 安全上限（最多 10000 本）
SEARCH_PAGE_SIZE = 10

LOGIN_TIMEOUT = 600            # 扫码登录最长等待秒数
LOGIN_POLL_MS = 1000           # 登录状态文件轮询间隔
UI_POLL_MS = 100               # 队列轮询间隔
LOG_MAX_LINES = 4000           # 日志区最多保留行数

PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                  "ALL_PROXY", "all_proxy")

CACHE_DIR = cfg.cache_dir()
QR_PATH = os.path.join(CACHE_DIR, "login_qr.png")
LOGIN_STATUS_PATH = os.path.join(CACHE_DIR, "login_status.json")
LOGIN_SCRIPT = os.path.join(HERE, "qq_login_win.py")

QR_DISPLAY_SIZE = 220          # 窗口内二维码显示边长（原截图 162×162，放大到 220）

# ---------------------------------------------------------------- 日志重定向

# 日志里若出现 Cookie 形状的键值对，一律把值替换成 ***（纵深防御；现有模块本身不打印 Cookie）
_KV_RE = re.compile(
    r"(?i)\b(uid|fuid|usid|ywguid|ywkey|ywopenid|openid|ywtab|accesstoken|"
    r"midas_openid|midas_openkey|p_uin|p_skey|skey|uin|pt4_token)=([^;\s&\"'<>]+)")


def _redact(text: object) -> str:
    """对日志/错误文本做 Cookie 形状脱敏，只保留键名。"""
    return _KV_RE.sub(lambda m: m.group(1) + "=***", str(text))


_QUEUE: "queue.Queue | None" = None


def _gui_log(msg) -> None:
    """替代各模块的 _log：脱敏后放进 UI 队列（无队列时退回 stderr）。"""
    text = _redact(msg)
    q = _QUEUE
    if q is None:
        try:
            print(text, file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        q.put_nowait(("log", text))
    except Exception:  # noqa: BLE001
        pass


def _install_log_redirect() -> None:
    """把各模块的 _log 重定向到 GUI 日志队列。"""
    core._log = _gui_log      # type: ignore[attr-defined]
    vip._log = _gui_log       # type: ignore[attr-defined]
    pre._log = _gui_log       # type: ignore[attr-defined]
    cfg._log = _gui_log       # type: ignore[attr-defined]


def _clear_proxy_env() -> None:
    """清掉失效的环境变量代理（协议层 _proxy_info 会读这些变量）。"""
    for k in PROXY_ENV_KEYS:
        os.environ.pop(k, None)


# ---------------------------------------------------------------- 纯逻辑（后台线程调用）

def probe_account() -> dict:
    """读取凭据并用 homepage 探测账号信息（只读；任何返回值都不含 Cookie）。"""
    cookies = vip.load_cookies()
    if not cookies:
        return {"state": "anon"}
    res = {"state": "ok", "fields": len(cookies), "nickname": "", "memberType": None,
           "tickets": None, "content": ""}
    try:
        client = vip.Client(cookies)
        home = client.homepage()
    except Exception as e:  # noqa: BLE001
        res["state"] = "error"
        res["message"] = _redact(f"{type(e).__name__}: {e}")
        return res
    if not isinstance(home, dict) or not home:
        # 凭据存在但 homepage 返回空（code=-4 时 homepage() 返回 {}）：
        # 按文档口径 homepage 与正文接口鉴权口径可能不同，不直接判定失效。
        res["state"] = "unknown"
        return res
    res["nickname"] = home.get("nickname") or ""
    res["memberType"] = home.get("memberType")
    res["tickets"] = home.get("tickets")
    res["content"] = home.get("content") or ""
    if res["nickname"] == "" and res["memberType"] is None and res["tickets"] is None:
        res["state"] = "unknown"
    return res


def _fmt_account(res: dict) -> str:
    state = res.get("state")
    if state == "anon":
        return "账号：未登录（无凭据，匿名模式：可搜索 / 预检 / 下载免费章）"
    if state == "ok":
        parts = ["账号：已登录", f"昵称：{res.get('nickname') or '(未返回)'}",
                 f"memberType={res.get('memberType')}"]
        if res.get("tickets") is not None:
            parts.append(f"书券={res.get('tickets')}")
        if res.get("content"):
            parts.append(f"到期：{res.get('content')}")
        return "  ·  ".join(parts)
    if state == "unknown":
        return (f"账号：已配置凭据（{res.get('fields', '?')} 个字段），但 homepage 未返回用户信息"
                "（可能 homepage 鉴权失败；仍可尝试书架 / 预检 / 下载）")
    if state == "error":
        return f"账号：已配置凭据，但 homepage 请求失败：{res.get('message') or ''}"
    return "账号：状态未知"


def fetch_bookshelf(client=None) -> tuple[list[dict] | None, dict]:
    """分页拉全「我的书架」。

    返回 (books, meta)：
      * books is None → 未登录（接口 code=-4），meta 含 code / msg；
      * books 为 list → 按页合并 data.topBookList + data.bookList（按 bid 去重、保序），
        直到 hasNext 为假。
    """
    client = client or vip.Client(vip.load_cookies())
    books: list[dict] = []
    seen: set = set()
    page = 1
    while page <= BOOKSHELF_MAX_PAGES:
        j = client.get_json("bookshelf/query",
                            {"pageNo": page, "pageSize": BOOKSHELF_PAGE_SIZE})
        code = j.get("code")
        if code == -4:
            return None, {"code": code, "msg": j.get("msg") or "登陆鉴权失败", "pages": page}
        if code != 0:
            raise RuntimeError(
                f"bookshelf/query 返回 code={code} msg={j.get('msg') or ''}")
        data = j.get("data") or {}
        items = list(data.get("topBookList") or []) + list(data.get("bookList") or [])
        added = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            bid = it.get("bid")
            key = str(bid) if bid not in (None, "") else ("obj", id(it))
            if key in seen:
                continue
            seen.add(key)
            books.append(it)
            added += 1
        _gui_log(f"  [书架] 第 {page} 页返回 {len(items)} 条（新增 {added}，累计 {len(books)} 本）")
        if not items or not data.get("hasNext"):
            break
        page += 1
    return books, {"code": 0, "pages": page}


def shelf_row(item: dict) -> dict:
    """把书架条目规整成表格用的 5 个字段（字段缺失给空串，不抛异常）。"""
    def pick(*keys) -> str:
        for k in keys:
            v = item.get(k)
            if v is not None and v != "":
                return str(v)
        return ""

    return {
        "bid": pick("bid", "bookId"),
        "title": pick("title", "bookName"),
        "author": pick("author", "authorName"),
        "last_read": pick("lastReadChapterId", "lastReadChapter", "readChapterId"),
        "last_chapter": pick("lastChapterId", "chapterId", "totalChapterId"),
    }


def search_books(keyword: str) -> list[dict]:
    """关键词搜索前 10 条（booksearch/query），返回 [{bid, title, author}]。"""
    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("搜索关键词不能为空")
    client = vip.Client(vip.load_cookies())
    j = client.get_json("booksearch/query",
                        {"keyWord": keyword, "pageNo": 1, "pageSize": SEARCH_PAGE_SIZE})
    code = j.get("code")
    if code != 0:
        raise RuntimeError(f"booksearch/query 返回 code={code} msg={j.get('msg') or ''}")
    book_list = (j.get("data") or {}).get("bookList") or []
    rows: list[dict] = []
    for b in book_list[:SEARCH_PAGE_SIZE]:
        if not isinstance(b, dict):
            continue
        rows.append({
            "bid": str(b.get("bid") if b.get("bid") is not None else ""),
            "title": b.get("title") or "",
            "author": b.get("author") or "",
        })
    return rows


def read_login_status() -> dict:
    """读取 cache/login_status.json（读不到/损坏时返回空 dict）。"""
    try:
        with open(LOGIN_STATUS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _login_interpreter() -> str:
    """选登录器子进程使用的解释器。

    用 pythonw.exe 启动 GUI 时优先用同目录的 python.exe（控制台子系统，子进程行为更稳）；
    找不到就仍用当前解释器。
    """
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(cand):
            return cand
    return exe


def _login_env() -> dict:
    env = dict(os.environ)
    for k in PROXY_ENV_KEYS:
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# ---------------------------------------------------------------- GUI

class App:
    """主窗口。所有后台工作线程都是 daemon，UI 更新只经 self.q + _poll。"""

    def __init__(self, root: "tk.Tk", auto: bool = True) -> None:
        self.root = root
        self.auto = auto
        self.q: queue.Queue = queue.Queue()
        global _QUEUE
        _QUEUE = self.q
        _install_log_redirect()

        self._closing = False
        self.account_busy = False
        self.shelf_busy = False
        self.search_busy = False
        self.task: dict | None = None       # 正在跑的重任务（预检 / 下载）
        self.shelf_items: list[dict] = []
        self.search_results: list[dict] = []
        self.last_output = ""
        self.last_report = ""
        self.login = {                       # 登录器/登录对话框状态
            "active": False, "proc": None, "win": None, "photo": None,
            "stage_lbl": None, "msg_lbl": None, "qr_lbl": None,
            "cancel_btn": None, "close_btn": None,
            "qr_mtime": None, "last_sig": None, "exit_polls": 0,
            "started_at": 0.0, "last_stage": "", "last_msg": "",
        }

        root.title("qqread-dl · QQ阅读下载器（book.qq.com）")
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._center_window(1180, 800)
        root.minsize(960, 680)
        self._init_style()
        self._build_ui()

        self._append_log(f"[GUI] qqread-dl 图形界面已启动 · 解释器 {sys.executable}")
        if not _HAS_PIL:
            self._append_log("[GUI] 提示：当前解释器缺少 Pillow，窗口内二维码显示不可用；"
                             "请改用 GUI运行.bat（会优先选用带 Pillow/numpy 的解释器）")
        try:
            deps_ok = core._deps_ok()
        except Exception:  # noqa: BLE001
            deps_ok = False
        if not deps_ok:
            self._append_log("[GUI] 提示：当前解释器缺少 numpy/Pillow，VIP 章解密流水线不可用"
                             "（免费章仍可下载）；建议用 GUI运行.bat 启动")
        self._append_log("[GUI] 所有网络请求均在后台线程执行；未登录时书架/预检/下载只走匿名口径。")

        self.root.after(UI_POLL_MS, self._poll)
        self.root.after(400, self._poll_login)
        if auto:
            self.root.after(150, self._startup_refresh)

    # ------------------------------------------------------------ 窗口基础

    def _center_window(self, w: int, h: int) -> None:
        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 2 - 20)
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:  # noqa: BLE001
            self.root.geometry(f"{w}x{h}")

    def _init_style(self) -> None:
        import tkinter.ttk as ttk
        style = ttk.Style(self.root)
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
        except Exception:  # noqa: BLE001
            pass
        try:
            style.configure("Treeview", font=("Microsoft YaHei UI", 9), rowheight=24)
            style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9))
        except Exception:  # noqa: BLE001
            pass

    def _startup_refresh(self) -> None:
        self.refresh_account()
        self.refresh_bookshelf()

    def _on_close(self) -> None:
        self._closing = True
        d = self.login
        proc = d.get("proc")
        if d.get("active") and proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ UI 构建

    def _build_ui(self) -> None:
        import tkinter as tk
        import tkinter.ttk as ttk
        from tkinter.scrolledtext import ScrolledText

        root = self.root

        # ---- 顶部：账号状态 / 登录 ----
        top = ttk.Frame(root, padding=(10, 8, 10, 4))
        top.pack(side="top", fill="x")
        self.acc_label = ttk.Label(top, text="账号：检测中…", anchor="w")
        self.acc_label.pack(side="left", fill="x", expand=True)
        self.btn_login = ttk.Button(top, text="微信扫码登录", command=self.start_login)
        self.btn_login.pack(side="right")
        self.btn_acc_refresh = ttk.Button(top, text="刷新账号状态", command=self.refresh_account)
        self.btn_acc_refresh.pack(side="right", padx=(0, 6))

        # ---- 底部（先于中间区域 pack，保证不被挤掉）：进度 + 状态 ----
        prog = ttk.Frame(root, padding=(10, 2, 10, 4))
        prog.pack(side="bottom", fill="x")
        self.pbar = ttk.Progressbar(prog, mode="determinate", maximum=100, length=240)
        self.pbar.pack(side="left")
        self.progress_lbl = ttk.Label(prog, text="就绪", width=16, anchor="w")
        self.progress_lbl.pack(side="left", padx=(8, 0))
        self.status_lbl = ttk.Label(prog, text="", anchor="w")
        self.status_lbl.pack(side="left", fill="x", expand=True, padx=(8, 0))

        # ---- 底部：运行日志 ----
        logf = ttk.LabelFrame(root, text="运行日志", padding=(8, 4, 8, 6))
        logf.pack(side="bottom", fill="x", padx=10, pady=(2, 6))
        log_body = ttk.Frame(logf)
        log_body.pack(fill="both", expand=True)
        log_bar = ttk.Frame(log_body)
        log_bar.pack(side="right", fill="y", padx=(8, 0))
        self.btn_open_file = ttk.Button(log_bar, text="打开文件", width=13,
                                        command=self.open_last_output, state="disabled")
        self.btn_open_file.pack(fill="x", pady=(0, 4))
        self.btn_open_dir = ttk.Button(log_bar, text="打开目录", width=13,
                                       command=self.open_last_output_dir, state="disabled")
        self.btn_open_dir.pack(fill="x", pady=(0, 4))
        self.btn_open_report = ttk.Button(log_bar, text="打开预检报告", width=13,
                                          command=self.open_last_report, state="disabled")
        self.btn_open_report.pack(fill="x", pady=(0, 4))
        self.btn_clear_log = ttk.Button(log_bar, text="清空日志", width=13, command=self.clear_log)
        self.btn_clear_log.pack(fill="x")
        self.log_text = ScrolledText(log_body, height=9, state="disabled",
                                     wrap="word", font=("Consolas", 10))
        self.log_text.pack(side="left", fill="both", expand=True)

        # ---- 中间：两页签 ----
        self.nb = ttk.Notebook(root)
        self.nb.pack(side="top", fill="both", expand=True, padx=10, pady=(4, 4))
        self.tab_shelf = ttk.Frame(self.nb, padding=(8, 8))
        self.tab_search = ttk.Frame(self.nb, padding=(8, 8))
        self.nb.add(self.tab_shelf, text="  我的书架  ")
        self.nb.add(self.tab_search, text="  搜索 & 下载  ")

        self._build_shelf_tab()
        self._build_search_tab()

    def _build_shelf_tab(self) -> None:
        import tkinter.ttk as ttk
        t = self.tab_shelf

        ttk.Label(t, text="未登录时请点右上角「微信扫码登录」；预检 / 下载的范围取「搜索 & 下载」页的 max_chapters 设置。",
                  foreground="#666666").pack(side="bottom", anchor="w", pady=(4, 0))

        bar = ttk.Frame(t)
        bar.pack(side="top", fill="x")
        self.btn_shelf_refresh = ttk.Button(bar, text="刷新书架", command=self.refresh_bookshelf)
        self.btn_shelf_refresh.pack(side="left")
        self.shelf_lbl = ttk.Label(bar, text="尚未加载", anchor="w")
        self.shelf_lbl.pack(side="left", padx=(10, 0))
        self.btn_shelf_dl = ttk.Button(bar, text="下载所选", command=self.download_from_shelf,
                                       state="disabled")
        self.btn_shelf_dl.pack(side="right", padx=(6, 0))
        self.btn_shelf_pre = ttk.Button(bar, text="逐章预检所选", command=self.precheck_from_shelf,
                                        state="disabled")
        self.btn_shelf_pre.pack(side="right")

        treef = ttk.Frame(t)
        treef.pack(side="top", fill="both", expand=True, pady=(6, 0))
        cols = ("bid", "title", "author", "last_read", "last_chapter")
        self.shelf_tree = ttk.Treeview(treef, columns=cols, show="headings", selectmode="browse")
        specs = (("bid", "bid", 110, "w", False), ("title", "书名", 340, "w", True),
                 ("author", "作者", 150, "w", False), ("last_read", "已读章", 80, "center", False),
                 ("last_chapter", "总章", 80, "center", False))
        for cid, text, w, anchor, stretch in specs:
            self.shelf_tree.heading(cid, text=text, anchor=anchor)
            self.shelf_tree.column(cid, width=w, minwidth=50, anchor=anchor, stretch=stretch)
        ys = ttk.Scrollbar(treef, orient="vertical", command=self.shelf_tree.yview)
        xs = ttk.Scrollbar(treef, orient="horizontal", command=self.shelf_tree.xview)
        self.shelf_tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.shelf_tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        treef.rowconfigure(0, weight=1)
        treef.columnconfigure(0, weight=1)
        self.shelf_tree.bind("<<TreeviewSelect>>", lambda e: self._update_action_buttons())

    def _build_search_tab(self) -> None:
        import tkinter as tk
        import tkinter.ttk as ttk
        t = self.tab_search

        ttk.Label(t, text="操作对象：搜索结果里选中的那本书。预检只读（逐章调 /api/book/read 判定），"
                          "下载会先逐章预检、只写 free / 有权限 vip 章，无权限章跳过不写正文。",
                  foreground="#666666").pack(side="bottom", anchor="w", pady=(4, 0))

        qf = ttk.Frame(t)
        qf.pack(side="top", fill="x")
        ttk.Label(qf, text="关键词：").pack(side="left")
        self.kw_var = tk.StringVar()
        self.kw_entry = ttk.Entry(qf, textvariable=self.kw_var, width=28)
        self.kw_entry.pack(side="left", padx=(0, 6))
        self.kw_entry.bind("<Return>", lambda e: self.do_search())
        self.btn_search = ttk.Button(qf, text="搜索", command=self.do_search)
        self.btn_search.pack(side="left")
        ttk.Label(qf, text="  单次最多章数 max_chapters：").pack(side="left", padx=(12, 0))
        self.max_var = tk.StringVar(value="0")
        self.max_entry = ttk.Entry(qf, textvariable=self.max_var, width=6)
        self.max_entry.pack(side="left")
        ttk.Label(qf, text="0=全部；大书较慢", foreground="#666666").pack(side="left", padx=(6, 0))

        treef = ttk.Frame(t)
        treef.pack(side="top", fill="both", expand=True, pady=(6, 0))
        cols = ("title", "author", "bid")
        self.search_tree = ttk.Treeview(treef, columns=cols, show="headings", selectmode="browse")
        specs = (("title", "书名", 360, "w", True), ("author", "作者", 170, "w", False),
                 ("bid", "bid", 120, "w", False))
        for cid, text, w, anchor, stretch in specs:
            self.search_tree.heading(cid, text=text, anchor=anchor)
            self.search_tree.column(cid, width=w, minwidth=50, anchor=anchor, stretch=stretch)
        ys = ttk.Scrollbar(treef, orient="vertical", command=self.search_tree.yview)
        xs = ttk.Scrollbar(treef, orient="horizontal", command=self.search_tree.xview)
        self.search_tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.search_tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        treef.rowconfigure(0, weight=1)
        treef.columnconfigure(0, weight=1)
        self.search_tree.bind("<<TreeviewSelect>>", self._on_search_select)

        af = ttk.Frame(t)
        af.pack(side="top", fill="x", pady=(6, 0))
        self.target_lbl = ttk.Label(af, text="当前目标：（未选择，请点选搜索结果）", anchor="w")
        self.target_lbl.pack(side="left", fill="x", expand=True)
        self.btn_pre_search = ttk.Button(af, text="逐章预检", command=self.precheck_from_search,
                                         state="disabled")
        self.btn_pre_search.pack(side="left", padx=(6, 0))
        self.btn_dl_search = ttk.Button(af, text="下载", command=self.download_from_search,
                                        state="disabled")
        self.btn_dl_search.pack(side="left", padx=(6, 0))

    # ------------------------------------------------------------ 日志 / 状态

    def _append_log(self, text) -> None:
        if self._closing:
            return
        try:
            ts = time.strftime("%H:%M:%S")
            self.log_text.configure(state="normal")
            self.log_text.insert("end", f"[{ts}] {text}\n")
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
            self._trim_log()
        except Exception:  # noqa: BLE001
            pass

    def _trim_log(self) -> None:
        try:
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > LOG_MAX_LINES:
                self.log_text.configure(state="normal")
                self.log_text.delete("1.0", f"{lines - LOG_MAX_LINES}.0")
                self.log_text.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def clear_log(self) -> None:
        try:
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def _set_status(self, text: str) -> None:
        try:
            self.status_lbl.configure(text=text)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 队列轮询

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            while True:
                try:
                    kind, payload = self.q.get_nowait()
                except queue.Empty:
                    break
                self._handle(kind, payload)
        except Exception as e:  # noqa: BLE001  （含窗口已销毁的 TclError）
            try:
                if not self._closing and self.root.winfo_exists():
                    self._append_log(f"[GUI] 处理界面消息异常：{type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                return
        if not self._closing:
            try:
                self.root.after(UI_POLL_MS, self._poll)
            except Exception:  # noqa: BLE001
                pass

    def _handle(self, kind: str, payload) -> None:
        import tkinter as tk
        from tkinter import messagebox

        if kind == "log":
            text = str(payload)
            self._append_log(text)
            # 下载阶段的进度：解析 main.download_book 的固定日志格式
            if isinstance(self.task, dict) and self.task.get("kind") == "download":
                m = re.search(r"\[预检\]\s+(\d+)/(\d+)", text)
                if m:
                    self._progress_set(int(m.group(1)), int(m.group(2)), "预检 ")
                else:
                    m = re.search(r"\[(\d+)/(\d+)\]\s", text)
                    if m and int(m.group(2)) > 0:
                        self._progress_set(int(m.group(1)), int(m.group(2)), "下载 ")
            return

        if kind == "account":
            self.account_busy = False
            try:
                self.btn_acc_refresh.configure(state="normal")
            except tk.TclError:
                pass
            try:
                self.acc_label.configure(text=_fmt_account(payload))
            except tk.TclError:
                pass
            self._append_log("[账号] " + _fmt_account(payload))
            return

        if kind == "bookshelf":
            self.shelf_busy = False
            try:
                self.btn_shelf_refresh.configure(state="normal")
            except tk.TclError:
                pass
            self.shelf_tree.delete(*self.shelf_tree.get_children())
            self.shelf_items = []
            if not payload.get("ok"):
                if payload.get("need_login"):
                    msg = (f"未登录，请先扫码登录（书架接口 code={payload.get('code')}："
                           f"{payload.get('msg')}）")
                else:
                    msg = f"加载失败：{payload.get('error')}"
                self.shelf_lbl.configure(text=msg)
                self._append_log("[书架] " + msg)
            else:
                books = payload.get("books") or []
                for i, item in enumerate(books):
                    row = shelf_row(item)
                    self.shelf_items.append(row)
                    self.shelf_tree.insert("", "end", iid=f"s{i}",
                                           values=(row["bid"], row["title"], row["author"],
                                                   row["last_read"], row["last_chapter"]))
                n = len(self.shelf_items)
                if n == 0:
                    self.shelf_lbl.configure(text="书架为空（0 本）")
                    self._append_log("[书架] 书架为空（0 本）")
                else:
                    self.shelf_lbl.configure(text=f"共 {n} 本 · 更新于 {time.strftime('%H:%M:%S')}")
                    self._append_log(f"[书架] 共 {n} 本")
            self._update_action_buttons()
            return

        if kind == "search_done":
            self.search_busy = False
            try:
                self.btn_search.configure(state="normal")
            except tk.TclError:
                pass
            self.search_tree.delete(*self.search_tree.get_children())
            self.search_results = payload.get("rows") or []
            for i, row in enumerate(self.search_results):
                self.search_tree.insert("", "end", iid=f"r{i}",
                                        values=(row["title"], row["author"], row["bid"]))
            self.target_lbl.configure(text="当前目标：（未选择，请点选搜索结果）")
            kw = payload.get("keyword") or ""
            n = len(self.search_results)
            self._append_log(f"[搜索] 「{kw}」返回 {n} 条")
            for i, row in enumerate(self.search_results, 1):
                self._append_log(f"    [{i}] {row['title']} —— {row['author']} (bid={row['bid']})")
            self._set_status(f"搜索完成：「{kw}」{n} 条")
            self._update_action_buttons()
            return

        if kind == "search_error":
            self.search_busy = False
            try:
                self.btn_search.configure(state="normal")
            except tk.TclError:
                pass
            msg = payload.get("message") or "未知错误"
            self._append_log(f"[搜索] 失败：「{payload.get('keyword') or ''}」{msg}")
            self._set_status(f"搜索失败：{msg}")
            self._update_action_buttons()
            return

        if kind == "progress":
            done, total, prefix = payload
            self._progress_set(done, total, prefix)
            return

        if kind == "precheck_done":
            self.last_report = payload.get("path") or ""
            self._append_log(f"[预检完成] 《{payload.get('title')}》(bid={payload.get('bid')}) "
                             f"{payload.get('line')}")
            self._append_log(f"[预检报告] {self.last_report}")
            self._update_output_buttons()
            self._end_task(True, "预检完成")
            self._set_status(f"预检完成：{payload.get('line')}")
            return

        if kind == "download_done":
            self.last_output = payload.get("path") or ""
            self._append_log(f"[下载完成] 输出文件：{self.last_output}")
            self._update_output_buttons()
            self._end_task(True, "下载完成")
            self._set_status(f"下载完成 → {self.last_output}")
            self._show_done_dialog(payload.get("title") or "", self.last_output)
            return

        if kind == "task_error":
            k = payload.get("kind") or ""
            label = "逐章预检" if k == "precheck" else "下载"
            msg = payload.get("message") or "未知错误"
            self._append_log(f"[失败] {label}《{payload.get('title') or ''}》出错：{msg}")
            self._end_task(False, "失败")
            self._set_status(f"{label}失败：{msg}")
            try:
                messagebox.showerror("执行失败", f"{label}失败：\n{msg}", parent=self.root)
            except tk.TclError:
                pass
            return

    # ------------------------------------------------------------ 账号状态

    def refresh_account(self) -> None:
        if self.account_busy:
            return
        self.account_busy = True
        try:
            self.btn_acc_refresh.configure(state="disabled")
            self.acc_label.configure(text="账号：检测中…")
        except Exception:  # noqa: BLE001
            pass
        q = self.q

        def run() -> None:
            try:
                res = probe_account()
            except Exception as e:  # noqa: BLE001
                res = {"state": "error", "message": _redact(f"{type(e).__name__}: {e}")}
            q.put(("account", res))

        threading.Thread(target=run, name="g-account", daemon=True).start()

    # ------------------------------------------------------------ 书架

    def refresh_bookshelf(self) -> None:
        if self.shelf_busy:
            return
        self.shelf_busy = True
        try:
            self.btn_shelf_refresh.configure(state="disabled")
            self.shelf_lbl.configure(text="加载中…（bookshelf/query 分页拉取）")
        except Exception:  # noqa: BLE001
            pass
        self._append_log("[书架] 正在加载我的书架 …")
        q = self.q

        def run() -> None:
            try:
                client = vip.Client(vip.load_cookies())
                books, meta = fetch_bookshelf(client)
                if books is None:
                    q.put(("bookshelf", {"ok": False, "need_login": True,
                                         "code": meta.get("code"), "msg": meta.get("msg") or ""}))
                else:
                    q.put(("bookshelf", {"ok": True, "books": books}))
            except Exception as e:  # noqa: BLE001
                q.put(("bookshelf", {"ok": False,
                                     "error": _redact(f"{type(e).__name__}: {e}")}))

        threading.Thread(target=run, name="g-shelf", daemon=True).start()

    # ------------------------------------------------------------ 搜索

    def do_search(self) -> None:
        if self.search_busy:
            return
        kw = (self.kw_var.get() or "").strip()
        if not kw:
            import tkinter as tk
            from tkinter import messagebox
            try:
                messagebox.showinfo("提示", "请输入搜索关键词", parent=self.root)
            except tk.TclError:
                pass
            return
        self.search_busy = True
        try:
            self.btn_search.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass
        self._set_status(f"搜索中：「{kw}」…")
        self._append_log(f"[搜索] 关键词「{kw}」…")
        q = self.q

        def run() -> None:
            try:
                rows = search_books(kw)
                q.put(("search_done", {"keyword": kw, "rows": rows}))
            except Exception as e:  # noqa: BLE001
                q.put(("search_error", {"keyword": kw,
                                        "message": _redact(f"{type(e).__name__}: {e}")}))

        threading.Thread(target=run, name="g-search", daemon=True).start()

    # ------------------------------------------------------------ 选中项 / 按钮状态

    def _selected_search_book(self) -> dict | None:
        try:
            sel = self.search_tree.selection()
        except Exception:  # noqa: BLE001
            return None
        if not sel:
            return None
        iid = str(sel[0])
        if not iid.startswith("r"):
            return None
        try:
            idx = int(iid[1:])
        except ValueError:
            return None
        if 0 <= idx < len(self.search_results):
            return self.search_results[idx]
        return None

    def _selected_shelf_book(self) -> dict | None:
        try:
            sel = self.shelf_tree.selection()
        except Exception:  # noqa: BLE001
            return None
        if not sel:
            return None
        iid = str(sel[0])
        if not iid.startswith("s"):
            return None
        try:
            idx = int(iid[1:])
        except ValueError:
            return None
        if 0 <= idx < len(self.shelf_items):
            return self.shelf_items[idx]
        return None

    def _on_search_select(self, _event=None) -> None:
        b = self._selected_search_book()
        try:
            if b:
                self.target_lbl.configure(
                    text=f"当前目标：《{b['title']}》 作者：{b['author']}  bid={b['bid']}")
            else:
                self.target_lbl.configure(text="当前目标：（未选择，请点选搜索结果）")
        except Exception:  # noqa: BLE001
            pass
        self._update_action_buttons()

    def _update_action_buttons(self) -> None:
        busy = self.task is not None
        ok_shelf = (not busy) and self._selected_shelf_book() is not None
        ok_search = (not busy) and self._selected_search_book() is not None
        for btn, ok in ((self.btn_shelf_pre, ok_shelf), (self.btn_shelf_dl, ok_shelf),
                        (self.btn_pre_search, ok_search), (self.btn_dl_search, ok_search)):
            try:
                btn.configure(state="normal" if ok else "disabled")
            except Exception:  # noqa: BLE001
                pass

    def _update_output_buttons(self) -> None:
        for btn, path in ((self.btn_open_file, self.last_output),
                          (self.btn_open_dir, self.last_output),
                          (self.btn_open_report, self.last_report)):
            try:
                btn.configure(state="normal" if path else "disabled")
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 进度条

    def _progress_start(self) -> None:
        try:
            self.pbar.stop()
            self.pbar.configure(mode="indeterminate")
            self.pbar.start(12)
            self.progress_lbl.configure(text="进行中…")
        except Exception:  # noqa: BLE001
            pass

    def _progress_set(self, done: int, total: int, prefix: str = "") -> None:
        try:
            self.pbar.stop()
            self.pbar.configure(mode="determinate", maximum=max(1, int(total)), value=int(done))
            self.progress_lbl.configure(text=f"{prefix}{done}/{total}")
        except Exception:  # noqa: BLE001
            pass

    def _progress_finish(self, ok: bool, text: str) -> None:
        try:
            self.pbar.stop()
            self.pbar.configure(mode="determinate", maximum=100, value=(100 if ok else 0))
            self.progress_lbl.configure(text=text)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 任务：预检 / 下载

    def _parse_max_chapters(self) -> int:
        s = (self.max_var.get() or "").strip()
        if not s:
            return 0
        try:
            n = int(s)
        except ValueError:
            raise ValueError("max_chapters 必须是整数（0 表示全部章节）")
        if n < 0:
            raise ValueError("max_chapters 不能为负数（0 表示全部章节）")
        return n

    def _begin_task(self, kind: str, title: str, bid: str) -> None:
        self.task = {"kind": kind, "title": title, "bid": str(bid), "started": time.time()}
        self._update_action_buttons()
        self._progress_start()
        self._set_status(f"{'逐章预检' if kind == 'precheck' else '下载'}中：《{title}》 bid={bid} …")

    def _end_task(self, ok: bool, text: str) -> None:
        self.task = None
        self._progress_finish(ok, text)
        self._update_action_buttons()

    def _warn_busy(self) -> bool:
        """已有任务在跑时提示并返回 True。"""
        if self.task is None:
            return False
        import tkinter as tk
        from tkinter import messagebox
        try:
            messagebox.showinfo("提示", f"已有任务在运行：{self.task.get('kind')}《{self.task.get('title')}》\n请等待完成后再试。",
                                parent=self.root)
        except tk.TclError:
            pass
        return True

    # ---- 入口按钮 ----

    def precheck_from_search(self) -> None:
        b = self._selected_search_book()
        self._prompt_select(b, "请先在搜索结果中选择一本书（点击表格行）")
        if b:
            self._start_precheck(b["bid"], b["title"])

    def download_from_search(self) -> None:
        b = self._selected_search_book()
        self._prompt_select(b, "请先在搜索结果中选择一本书（点击表格行）")
        if b:
            self._start_download(b["bid"], b["title"])

    def precheck_from_shelf(self) -> None:
        b = self._selected_shelf_book()
        self._prompt_select(b, "请先在书架列表中选择一本书（点击表格行）")
        if b:
            self._start_precheck(b["bid"], b["title"])

    def download_from_shelf(self) -> None:
        b = self._selected_shelf_book()
        self._prompt_select(b, "请先在书架列表中选择一本书（点击表格行）")
        if b:
            self._start_download(b["bid"], b["title"])

    def _prompt_select(self, book, msg: str) -> None:
        if book:
            return
        from tkinter import messagebox
        try:
            messagebox.showinfo("提示", msg, parent=self.root)
        except Exception:  # noqa: BLE001
            pass

    def _start_precheck(self, bid: str, title: str) -> None:
        from tkinter import messagebox
        if self._warn_busy():
            return
        try:
            max_ch = self._parse_max_chapters()
        except ValueError as e:
            messagebox.showwarning("参数错误", str(e), parent=self.root)
            return
        bid = str(bid or "").strip()
        if not bid:
            messagebox.showwarning("提示", "缺少 book id (bid)", parent=self.root)
            return
        disp = title or bid
        self._begin_task("precheck", disp, bid)
        scope_txt = f"前 {max_ch} 章" if max_ch > 0 else "全部章节"
        self._append_log(f"[预检] 开始：《{disp}》 bid={bid}，范围：{scope_txt}（只读，不写正文）")
        q = self.q

        def run() -> None:
            try:
                client = vip.Client(vip.load_cookies())
                chapters = client.chapters(bid)
                if not chapters:
                    raise RuntimeError("目录为空")
                ttl = title
                if not ttl:
                    try:
                        ttl = client.detail(bid).get("title") or str(bid)
                    except Exception:  # noqa: BLE001
                        ttl = str(bid)
                scope = chapters[:max_ch] if max_ch > 0 else chapters
                step = max(1, len(scope) // 100)

                def prog(done: int, total: int) -> None:
                    if done == total or done % step == 0:
                        q.put(("progress", (done, total, "预检 ")))

                report = pre.precheck_book(client, bid, scope, title=ttl, progress=prog)
                path = pre.save_report(report)
                q.put(("precheck_done", {"bid": bid, "title": ttl, "path": path,
                                         "line": pre.summary_line(report),
                                         "total": len(scope), "counts": report["counts"]}))
            except Exception as e:  # noqa: BLE001
                q.put(("task_error", {"kind": "precheck", "title": disp,
                                      "message": _redact(f"{type(e).__name__}: {e}")}))

        threading.Thread(target=run, name="g-precheck", daemon=True).start()

    def _start_download(self, bid: str, title: str) -> None:
        from tkinter import messagebox
        if self._warn_busy():
            return
        try:
            max_ch = self._parse_max_chapters()
        except ValueError as e:
            messagebox.showwarning("参数错误", str(e), parent=self.root)
            return
        bid = str(bid or "").strip()
        if not bid:
            messagebox.showwarning("提示", "缺少 book id (bid)", parent=self.root)
            return
        disp = title or bid
        self._begin_task("download", disp, bid)
        self._append_log(f"[下载] 开始：《{disp}》 bid={bid}，max_chapters={max_ch}"
                         f"（{'0=全部章节' if max_ch == 0 else f'前 {max_ch} 章'}）")
        q = self.q

        def run() -> None:
            try:
                client = vip.Client(vip.load_cookies())
                out = core.download_book(client, bid, title, max_ch)
                q.put(("download_done", {"bid": bid, "title": disp, "path": out}))
            except Exception as e:  # noqa: BLE001
                q.put(("task_error", {"kind": "download", "title": disp,
                                      "message": _redact(f"{type(e).__name__}: {e}")}))

        threading.Thread(target=run, name="g-download", daemon=True).start()

    # ------------------------------------------------------------ 产物打开

    def _open_target(self, target: str, what: str) -> None:
        from tkinter import messagebox
        if not target or not os.path.exists(target):
            messagebox.showwarning("提示", f"{what}不存在：\n{target}", parent=self.root)
            return
        try:
            if hasattr(os, "startfile"):
                os.startfile(target)   # type: ignore[attr-defined]
            else:
                messagebox.showinfo("提示", f"请手动打开：{target}", parent=self.root)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("打开失败", f"{target}\n{e}", parent=self.root)

    def open_last_output(self) -> None:
        if not self.last_output:
            from tkinter import messagebox
            messagebox.showinfo("提示", "还没有下载产物", parent=self.root)
            return
        self._open_target(self.last_output, "输出文件")

    def open_last_output_dir(self) -> None:
        if not self.last_output:
            from tkinter import messagebox
            messagebox.showinfo("提示", "还没有下载产物", parent=self.root)
            return
        self._open_target(os.path.dirname(self.last_output), "输出目录")

    def open_last_report(self) -> None:
        if not self.last_report:
            from tkinter import messagebox
            messagebox.showinfo("提示", "还没有预检报告", parent=self.root)
            return
        self._open_target(self.last_report, "预检报告")

    def _show_done_dialog(self, title: str, path: str) -> None:
        import tkinter as tk
        import tkinter.ttk as ttk

        try:
            win = tk.Toplevel(self.root)
        except tk.TclError:
            return
        win.title("下载完成")
        win.transient(self.root)
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=f"《{title}》下载完成",
                  font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
        ttk.Label(frm, text="输出文件：").pack(anchor="w", pady=(10, 0))
        ttk.Label(frm, text=path, wraplength=560, justify="left").pack(anchor="w")
        btns = ttk.Frame(frm)
        btns.pack(anchor="e", pady=(14, 0))
        ttk.Button(btns, text="打开文件", command=self.open_last_output).pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="打开目录", command=self.open_last_output_dir).pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="关闭", command=win.destroy).pack(side="left")
        try:
            win.update_idletasks()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            win.geometry(f"+{max(0, rx + (rw - w) // 2)}+{max(0, ry + (rh - h) // 3)}")
            win.lift()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 登录（扫码）

    def start_login(self) -> None:
        d = self.login
        frozen = bool(getattr(sys, "frozen", False))
        if not frozen and not os.path.exists(LOGIN_SCRIPT):
            from tkinter import messagebox
            messagebox.showerror("错误", f"找不到登录器脚本：\n{LOGIN_SCRIPT}", parent=self.root)
            return
        if d["active"]:
            if d.get("win") is None or not _win_alive(d.get("win")):
                self._open_login_dialog()
                self._login_set_ui(d.get("last_stage") or "starting", d.get("last_msg") or "")
                self._append_log("[登录] 登录器仍在等待扫码，重新显示登录窗口")
            else:
                try:
                    d["win"].lift()
                    d["win"].focus_force()
                except Exception:  # noqa: BLE001
                    pass
            return

        self._open_login_dialog()
        d.update(active=True, proc=None, last_sig=None, exit_polls=0,
                 started_at=time.time(), last_stage="starting", last_msg="正在启动登录器 …",
                 qr_mtime=None, photo=None)
        self._login_set_ui("starting", "正在启动 Edge 浏览器并打开登录页，请稍候 …")

        kwargs: dict = {
            "cwd": HERE, "env": _login_env(),
            "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        if frozen:
            # 冻结 exe：没有独立的 qq_login_win.py，用自身入口 --login-win 拉起登录子进程
            cmd = [sys.executable, "--login-win", "--timeout", str(LOGIN_TIMEOUT)]
        else:
            cmd = [_login_interpreter(), LOGIN_SCRIPT, "--timeout", str(LOGIN_TIMEOUT)]
        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except Exception as e:  # noqa: BLE001
            d["active"] = False
            self._login_set_ui("error", f"启动登录器失败：{e}")
            self._append_log(f"[登录] 启动登录器失败：{type(e).__name__}: {e}")
            from tkinter import messagebox
            messagebox.showerror("启动失败", f"无法启动登录器：\n{e}", parent=self.root)
            return
        d["proc"] = proc
        self._append_log(f"[登录] 已启动登录器（pid={proc.pid}，超时 {LOGIN_TIMEOUT}s，"
                         f"状态文件 cache/login_status.json）；请用微信扫码 …")

    def _open_login_dialog(self) -> None:
        import tkinter as tk
        import tkinter.ttk as ttk

        d = self.login
        self._close_login_dialog()          # 确保不会有第二个登录窗口
        win = tk.Toplevel(self.root)
        win.title("微信扫码登录")
        win.transient(self.root)
        win.resizable(False, False)
        d["win"] = win

        frm = ttk.Frame(win, padding=14)
        frm.pack(fill="both", expand=True)
        d["stage_lbl"] = ttk.Label(frm, text="正在启动 …", font=("Microsoft YaHei UI", 11, "bold"))
        d["stage_lbl"].pack(anchor="center", pady=(0, 6))
        d["msg_lbl"] = ttk.Label(frm, text="", wraplength=460, justify="center")
        d["msg_lbl"].pack(anchor="center", pady=(0, 8))

        qr_box = tk.Frame(frm, width=QR_DISPLAY_SIZE + 16, height=QR_DISPLAY_SIZE + 16,
                          bg="white", highlightthickness=1, highlightbackground="#cccccc")
        qr_box.pack(anchor="center", pady=(0, 8))
        qr_box.pack_propagate(False)
        qr_lbl = tk.Label(qr_box, text="二维码准备中 …", bg="white", fg="#666666",
                          wraplength=QR_DISPLAY_SIZE - 8, justify="center")
        qr_lbl.pack(fill="both", expand=True)
        d["qr_lbl"] = qr_lbl

        hint = ttk.Label(
            frm,
            text=("1) 用微信“扫一扫”扫描上方二维码（也可直接在自动打开的 Edge 窗口中扫码）\n"
                  "2) 二维码过期会自动刷新，无需重开\n"
                  "3) 登录成功后凭据自动保存，本窗口自动关闭并刷新账号 / 书架"),
            justify="left", foreground="#555555", wraplength=400)
        hint.pack(anchor="center", pady=(0, 8))

        btns = ttk.Frame(frm)
        btns.pack(anchor="center")
        d["cancel_btn"] = ttk.Button(btns, text="取消登录", command=self.cancel_login)
        d["cancel_btn"].pack(side="left", padx=6)
        d["close_btn"] = ttk.Button(btns, text="关闭窗口", command=self._hide_login_dialog)
        d["close_btn"].pack(side="left", padx=6)

        win.protocol("WM_DELETE_WINDOW", self._hide_login_dialog)
        d["qr_mtime"] = None
        d["photo"] = None
        try:
            win.update_idletasks()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            win.geometry(f"+{max(0, rx + (rw - w) // 2)}+{max(0, ry + (rh - h) // 3)}")
        except Exception:  # noqa: BLE001
            pass

    def _close_login_dialog(self) -> None:
        d = self.login
        win = d.get("win")
        d["win"] = None
        for k in ("stage_lbl", "msg_lbl", "qr_lbl", "cancel_btn", "close_btn"):
            d[k] = None
        d["photo"] = None
        d["qr_mtime"] = None
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _hide_login_dialog(self) -> None:
        """仅隐藏登录窗口（登录器继续运行；成功/失败时仍会弹提示）。"""
        if self.login["active"]:
            self._append_log("[登录] 已关闭登录窗口（登录器仍在后台等待扫码；可再次点「微信扫码登录」重新显示）")
        self._close_login_dialog()

    def cancel_login(self) -> None:
        import tkinter as tk
        d = self.login
        proc = d.get("proc")
        if d["active"] and proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._append_log("[登录] 已取消登录（已终止登录器进程；若 Edge 窗口仍打开请手动关闭）")
        elif d["active"]:
            self._append_log("[登录] 已取消登录监听")
        d["active"] = False
        d["proc"] = None
        d["exit_polls"] = 0
        self._close_login_dialog()

    def _login_set_ui(self, stage: str, message: str) -> None:
        import tkinter as tk
        d = self.login
        d["last_stage"] = stage
        d["last_msg"] = message
        titles = {"starting": "正在启动浏览器 …", "waiting_scan": "请用微信扫描二维码",
                  "scanned": "已扫码，正在验证账号 …", "done": "登录成功",
                  "error": "登录失败", "timeout": "登录超时"}
        if d.get("win") is not None and d.get("stage_lbl") is not None:
            try:
                d["stage_lbl"].configure(text=titles.get(stage, stage or "状态"))
                d["msg_lbl"].configure(text=message or "")
            except tk.TclError:
                pass

    def _show_qr(self, path: str) -> None:
        import tkinter as tk
        d = self.login
        lbl = d.get("qr_lbl")
        if lbl is None:
            return
        if not _HAS_PIL:
            try:
                lbl.configure(image="", text="当前解释器缺少 Pillow，\n无法在窗口内显示二维码。\n"
                                             "请用 Edge 窗口扫码，或查看：\n" + path)
            except tk.TclError:
                pass
            return
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return
        if d.get("qr_mtime") == mtime and d.get("photo") is not None:
            return
        try:
            im = Image.open(path)
            im.load()
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
            im = im.convert("RGB").resize((QR_DISPLAY_SIZE, QR_DISPLAY_SIZE), resample)
            photo = ImageTk.PhotoImage(im)
        except Exception as e:  # noqa: BLE001
            try:
                lbl.configure(image="", text=f"二维码加载失败：{e}")
            except tk.TclError:
                pass
            return
        d["photo"] = photo
        d["qr_mtime"] = mtime
        try:
            lbl.configure(image=photo, text="")
        except tk.TclError:
            pass

    def _poll_login(self) -> None:
        if self._closing:
            return
        try:
            if self.login["active"]:
                self._poll_login_tick()
        except Exception as e:  # noqa: BLE001
            try:
                if not self._closing:
                    self._append_log(f"[登录] 轮询状态异常：{type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                pass
        if not self._closing:
            try:
                self.root.after(LOGIN_POLL_MS, self._poll_login)
            except Exception:  # noqa: BLE001
                pass

    def _poll_login_tick(self) -> None:
        d = self.login
        st = read_login_status()
        stage = str(st.get("stage") or "")
        msg = str(st.get("message") or "")
        updated = str(st.get("updated_at") or "")
        qrcode = str(st.get("qrcode") or "")

        # 忽略启动前遗留的旧状态文件（按 updated_at 与启动时间比较；解析失败视为新）
        fresh = True
        if stage:
            try:
                ts = time.mktime(time.strptime(updated, "%Y-%m-%d %H:%M:%S"))
                if ts < float(d.get("started_at") or 0) - 3:
                    fresh = False
            except Exception:  # noqa: BLE001
                fresh = True

        sig = (stage, updated, msg, qrcode)
        if stage and fresh and sig != d.get("last_sig"):
            d["last_sig"] = sig
            self._login_set_ui(stage, msg)
            self._append_log(f"[登录] 状态：{stage} {msg}".rstrip())
            if stage == "waiting_scan":
                qr_path = qrcode if (qrcode and os.path.exists(qrcode)) else ""
                if not qr_path and os.path.exists(QR_PATH):
                    qr_path = QR_PATH
                if qr_path:
                    self._show_qr(qr_path)
                else:
                    lbl = d.get("qr_lbl")
                    if lbl is not None:
                        try:
                            lbl.configure(image="", text="未截到二维码图片，\n请在浏览器窗口中直接扫码")
                        except Exception:  # noqa: BLE001
                            pass
            if stage == "done":
                self._login_finished(True, st)
                return
            if stage in ("error", "timeout"):
                self._login_finished(False, st)
                return

        # 进程退出检测（给状态文件落盘留 ~2 拍余量）
        proc = d.get("proc")
        if proc is not None and proc.poll() is not None:
            d["exit_polls"] = int(d.get("exit_polls") or 0) + 1
            if d["exit_polls"] >= 2:
                st2 = read_login_status()
                if str(st2.get("stage") or "") == "done":
                    self._login_finished(True, st2)
                elif str(st2.get("stage") or "") in ("error", "timeout"):
                    self._login_finished(False, st2)
                else:
                    self._login_finished(False, {
                        "stage": "error",
                        "message": f"登录器进程已退出（退出码 {proc.returncode}），未收到 done 状态；"
                                   "请查看 Edge 窗口或重试（最多尝试 3 次，仍失败请向用户求助）",
                    })

    def _login_finished(self, ok: bool, st: dict) -> None:
        d = self.login
        d["active"] = False
        d["proc"] = None
        d["exit_polls"] = 0
        from tkinter import messagebox

        if ok:
            nick = st.get("nickname") or ""
            mt = st.get("memberType")
            if mt is None:
                mt = ""
            note = st.get("note") or ""
            self._close_login_dialog()
            self._append_log(f"[登录] 登录成功：昵称={nick or '(未返回)'} memberType={mt} {note}".rstrip())
            self.refresh_account()          # 凭据已更新 → 刷新账号栏
            self.refresh_bookshelf()        # 有登录态 → 自动刷新书架
            self._set_status("登录成功，凭据已保存")
            try:
                messagebox.showinfo("登录成功",
                                    f"登录成功，凭据已保存。\n昵称：{nick or '(未返回)'}\nmemberType={mt}",
                                    parent=self.root)
            except tk.TclError:
                pass
            return

        stage = st.get("stage") or "error"
        msg = st.get("message") or "未知错误"
        self._append_log(f"[登录] 登录未完成（{stage}）：{msg}")
        self._set_status(f"登录未完成：{msg}")
        if d.get("win") is not None and _win_alive(d.get("win")):
            self._login_set_ui(stage, f"{msg}\n可点「关闭窗口」，或重新点右上角「微信扫码登录」重试。")
        else:
            try:
                messagebox.showwarning("登录未完成", msg, parent=self.root)
            except tk.TclError:
                pass


def _win_alive(win) -> bool:
    try:
        return bool(win is not None and win.winfo_exists())
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 入口


def _ensure_stdio() -> None:
    """窗口化 exe（PyInstaller --windowed）没有控制台：sys.stdout/stderr 为 None，print 会抛异常。
    把二者重定向到 cache/logs/app.log，既避免崩溃也便于排查问题；源码模式有终端，不做改动。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    f = None
    try:
        log_dir = os.path.join(CACHE_DIR, "logs")
        os.makedirs(log_dir, exist_ok=True)
        f = open(os.path.join(log_dir, "app.log"), "a", encoding="utf-8", buffering=1)
    except Exception:  # noqa: BLE001
        try:
            f = open(os.devnull, "w")
        except Exception:  # noqa: BLE001
            return
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f


def _run_selftest(out_path: str) -> int:
    """冻结构建自检（`qqread-dl.exe --selftest [输出 json 路径]`）：逐项检查运行环境并写 JSON。"""
    import platform
    res: dict = {"ok": False, "checks": {}}
    def chk(name, fn):
        try:
            res["checks"][name] = {"ok": True, "detail": fn()}
        except Exception as e:  # noqa: BLE001
            res["checks"][name] = {"ok": False, "detail": f"{type(e).__name__}: {e}"}

    chk("python", lambda: sys.version.split()[0])
    chk("frozen", lambda: bool(getattr(sys, "frozen", False)))
    chk("executable", lambda: sys.executable)
    chk("meipass", lambda: getattr(sys, "_MEIPASS", ""))
    chk("here", lambda: HERE)
    chk("cache_dir", lambda: CACHE_DIR)
    chk("output_dir", lambda: core.OUT_DIR)
    chk("ref_font", lambda: __import__("qqread_font").REF_FONT)
    chk("tkinter", lambda: __import__("tkinter").TkVersion)

    def _node():
        node = vip.find_node()
        import subprocess as sp
        r = sp.run([node, "-v"], capture_output=True, text=True, timeout=15)
        return f"{node} -> {r.stdout.strip()}"
    chk("node", _node)

    def _fock_syntax():
        import subprocess as sp
        node = vip.find_node()
        path = os.path.join(HERE, "lib", "fock_worker.js")
        r = sp.run([node, "--check", path], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"rc={r.returncode} exists={os.path.exists(path)} path={path} "
                               f"out={r.stdout[:120]!r} err={r.stderr[:120]!r}")
        return "fock_worker.js syntax OK"
    chk("fock_worker_js", _fock_syntax)

    def _playwright():
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(channel="msedge", headless=True)
            pg = b.new_page()
            pg.goto("data:text/html,<title>pw-ok</title>", wait_until="domcontentloaded", timeout=30000)
            title = pg.title()
            b.close()
        if title != "pw-ok":
            raise RuntimeError(f"unexpected title: {title!r}")
        return "playwright + Edge headless OK"
    chk("playwright_edge", _playwright)

    def _fock_real():
        # 仅当本机有基准 fixture（%TEMP%\\qqread_prof\\chapters.pkl）时做一次真实解锁：
        # 验证「内置 node + fock_worker.js + fock_glue.js」整条 VIP 解密链路在冻结环境可用
        import pickle
        import tempfile
        fx = os.path.join(tempfile.gettempdir(), "qqread_prof", "chapters.pkl")
        if not os.path.exists(fx):
            return "fixture absent, skipped"
        with open(fx, "rb") as f:
            D = pickle.load(f)
        it = D["items"][0]
        un = vip.FockUnlocker(D["fkp"])
        try:
            html = un.unlock(it["content"], it["cid"])
        finally:
            un.close()
        if len(html) < 1000:
            raise RuntimeError(f"unlock 返回过短: {len(html)}")
        return f"real Fock unlock OK (html_len={len(html)})"
    chk("fock_unlock_real", _fock_real)

    res["ok"] = all(v["ok"] for v in res["checks"].values())
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
    except Exception as e:  # noqa: BLE001
        print(f"selftest 写结果失败: {e}")
    try:
        print("SELFTEST", "OK" if res["ok"] else "FAILED", json.dumps({k: v["ok"] for k, v in res["checks"].items()}))
    except Exception:  # noqa: BLE001
        pass
    return 0 if res["ok"] else 1


def main(argv=None) -> int:
    import tkinter as tk

    args = list(sys.argv[1:] if argv is None else argv)
    _ensure_stdio()
    if "--login-win" in args:
        # 冻结 exe 的登录子进程入口：qqread-dl.exe --login-win --timeout N → 运行扫码登录器
        import qq_login_win
        return qq_login_win.main([a for a in args if a != "--login-win"])
    if "--selftest" in args:
        i = args.index("--selftest")
        out_p = args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith("--") \
            else os.path.join(CACHE_DIR, "selftest.json")
        return _run_selftest(out_p)
    smoke = "--smoke" in args
    _clear_proxy_env()
    try:
        root = tk.Tk()
    except Exception as e:  # noqa: BLE001
        print(f"无法创建 Tk 窗口：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    try:
        App(root, auto=not smoke)
    except Exception as e:  # noqa: BLE001
        import traceback
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
        print(f"界面初始化失败：{type(e).__name__}: {e}", file=sys.stderr)
        traceback.print_exc()
        return 1
    if smoke:
        root.after(800, root.destroy)
        root.mainloop()
        print("SMOKE OK", flush=True)
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
