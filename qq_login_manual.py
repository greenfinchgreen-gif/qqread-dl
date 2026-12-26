# -*- coding: utf-8 -*-
"""qq_login_manual.py —— 你手动登录，我监听抓 Cookie（CDP 调试端口）。

思路（不弹二维码页、不模拟点击）：
  1. 用独立临时 profile 启动一个普通 Edge 窗口，带 --remote-debugging-port，
     直接打开 QQ阅读书架页 https://book.qq.com/book-shelf（未登录会弹出登录框：
     账号登录 / QQ登录 / 微信登录，随便你选哪种自己登）
  2. 用户自己在窗口里完成登录
  3. 本脚本通过调试端口连上这个 Edge，每 2.5s 读一次浏览器 Cookie（= 登录 token
     uid/fuid/usid…），出现 uid 立刻抓取 → 写 %USERPROFILE%\\.qqread\\credentials.json
     → 调 homepage 验证
  4. 每 15s 把当前页面截图存 cache/login_live.png，便于排查白屏/登录页状态

状态文件：cache/login_status.json（同 qq_login_win.py 的协议）
命令行：
    python qq_login_manual.py [--timeout 1200] [--no-close]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import qqread_config as cfg  # noqa: E402
import qqread_vip as vip      # noqa: E402
from qq_login_win import (  # noqa: E402
    LIVE_PATH, _clear_proxy_env, _collect_cookie_string, _save_credentials,
    log, verify, write_status,
)

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
START_URL = "https://book.qq.com/book-shelf"


def find_edge() -> str:
    for p in EDGE_CANDIDATES:
        if os.path.exists(p):
            return p
    raise RuntimeError("未找到 msedge.exe")


def pick_port(preferred: int = 9333) -> int:
    for port in (preferred, 9334, 9335, 9336):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError:
            s.close()
    raise RuntimeError("没有空闲的调试端口")


def wait_cdp(port: int, timeout: float = 45.0) -> bool:
    """等 Edge 的调试端口就绪（http://127.0.0.1:port/json/version）。"""
    end = time.time() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(1.0)
    return False


def run(timeout: int = 1200, close_browser: bool = True) -> int:
    os.makedirs(cfg.cache_dir(), exist_ok=True)
    _clear_proxy_env()
    try:
        edge = find_edge()
        port = pick_port()
    except Exception as e:  # noqa: BLE001
        write_status("error", message=f"启动失败：{e}")
        log(f"启动失败：{e}")
        return 2

    profile = tempfile.mkdtemp(prefix="qqread_login_profile_")
    args = [
        edge,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--ignore-certificate-errors",
        "--start-maximized",
        START_URL,
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    write_status("starting", message="正在启动 Edge 窗口并打开书架页 …")
    log(f"已启动 Edge（独立临时配置，调试端口 {port}），正在打开书架页 …")

    if not wait_cdp(port, 45):
        write_status("error", message="Edge 调试端口未就绪（浏览器可能启动失败）")
        log("错误：Edge 调试端口未就绪")
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:  # noqa: BLE001
        write_status("error", message=f"playwright 不可用：{e}")
        log(f"错误：playwright 不可用（{e}）")
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        return 2

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            ctx = browser.contexts[0]
            write_status(
                "waiting_scan",
                message="请在打开的 Edge 窗口里手动登录（书架页弹出的登录框：账号登录 / QQ登录 / 微信登录 均可）",
            )
            log("已连接调试端口，开始监听 Cookie —— 请在 Edge 窗口里手动登录（任意方式）")

            def book_api_ok(cookies_now) -> tuple[bool, str]:
                """用当前 cookie 调一次书架接口，判断登录态是否真的生效（code==0）。"""
                s, _miss = _collect_cookie_string(cookies_now)
                jar = cfg.parse_credentials({"cookie": s})
                if not jar:
                    return False, "cookie 解析为空"
                try:
                    j = vip.Client(jar).get_json("bookshelf/query", {"pageNo": 1, "pageSize": 1})
                    return j.get("code") == 0, f"code={j.get('code')} msg={j.get('msg')} 字段={list(jar)}"
                except Exception as e:  # noqa: BLE001
                    return False, f"请求异常 {e}"

            deadline = time.time() + timeout
            last_names: tuple = ()
            last_live = 0.0
            uid_at = None
            api_ok = False
            last_api_try = 0.0
            reloaded = False
            while time.time() < deadline:
                try:
                    cookies = ctx.cookies()
                except Exception:  # noqa: BLE001
                    write_status("error", message="浏览器窗口被关闭，登录取消")
                    log("浏览器窗口被关闭，登录取消")
                    return 3
                names = {c["name"] for c in cookies}
                cur_names = tuple(sorted(names))
                if cur_names != last_names:
                    last_names = cur_names
                    log(f"监听到 Cookie 字段（仅名称）：{list(cur_names)}")
                if uid_at is None and "uid" in names:
                    uid_at = time.time()
                    log("检测到 uid —— 先不保存：等页面跳转把 book.qq.com 的会话字段（fuid 等）种全 …")
                if uid_at is not None:
                    # 出现 uid 后刷新一次书架页，触发站点把会话字段种全
                    if not reloaded:
                        reloaded = True
                        time.sleep(2.0)
                        try:
                            pages = ctx.pages
                            pg = next((x for x in pages if "book.qq.com" in (x.url or "")), None) or (pages[-1] if pages else None)
                            if pg is not None:
                                pg.goto(START_URL, wait_until="domcontentloaded", timeout=30000)
                        except Exception:  # noqa: BLE001
                            pass
                    # 每 3 秒用当前 cookie 试一次书架接口，code==0 才算真正登录成功
                    if time.time() - last_api_try >= 3:
                        last_api_try = time.time()
                        api_ok, api_note = book_api_ok(cookies)
                        log(f"书架接口探测：{api_note} {'（通过）' if api_ok else ''}")
                        if api_ok:
                            break
                    if time.time() - uid_at > 75:
                        log("等 75 秒后书架接口仍不可用，按已抓到的最多字段保存（可能登录未完成）")
                        break
                if time.time() - last_live >= 15:
                    last_live = time.time()
                    try:
                        pages = ctx.pages
                        pg = next((x for x in pages if "book.qq.com" in (x.url or "")), None) or (pages[-1] if pages else None)
                        if pg is not None:
                            pg.screenshot(path=LIVE_PATH)
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(2.5)

            if uid_at is None:
                write_status("timeout", message=f"{timeout // 60} 分钟内未检测到登录（未出现 uid）")
                log("超时：未监听到 uid（登录未完成）")
                return 4

            time.sleep(1.5)
            cookies = ctx.cookies()
            cookie_str, missing = _collect_cookie_string(cookies)
            if not cookie_str:
                write_status("error", message="登录后没有收集到任何 Cookie")
                log("错误：未收集到 Cookie")
                return 5
            cred_path = _save_credentials(cookie_str)
            log(f"凭据已写入 {cred_path}（Cookie 字段 {len(cookie_str.split('; '))} 个，缺失字段：{missing or '无'}）")
            write_status("scanned", message="已检测到登录，正在验证账号信息 …", nickname="", memberType="")
            nickname, member_type, note = verify(cookie_str)
            log(f"homepage 验证：nickname={nickname} memberType={member_type}（{note}）")
            if api_ok:
                write_status("done", message="登录成功，凭据已保存",
                             nickname=nickname or "", memberType=member_type if member_type is not None else "",
                             note=note)
            else:
                write_status("error",
                             message=f"检测到 uid 但登录态未完全生效（书架接口仍不可用）：{note}；"
                                     "凭据已按现有字段保存，可在浏览器里确认登录是否完成或重试")
            if close_browser:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.5)
            return 0 if api_ok else 6
    except Exception as e:  # noqa: BLE001
        write_status("error", message=f"监听流程异常：{type(e).__name__}: {e}")
        log(f"监听流程异常：{type(e).__name__}: {e}")
        return 2
    finally:
        if close_browser:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="手动登录 + CDP 监听抓 Cookie")
    ap.add_argument("--timeout", type=int, default=1200, help="等待登录的最长秒数（默认 20 分钟）")
    ap.add_argument("--no-close", action="store_true", help="登录成功后不关闭浏览器窗口")
    args = ap.parse_args(argv)
    return run(args.timeout, close_browser=not args.no_close)


if __name__ == "__main__":
    sys.exit(main())
