# -*- coding: utf-8 -*-
"""qq_login_win.py —— Windows 浏览器辅助微信扫码登录（Playwright + 系统 Edge）。

流程（全程不打印任何 Cookie 值）：
  1. Playwright 启动 Edge 可见窗口（独立临时 profile，不动用户日常浏览器）
  2. 打开阅文通行证登录页，找到微信 qrconnect iframe 的地址
  3. 同一窗口直接跳到该地址（单页，不新开标签页）→ 把二维码放大 → 截图 cache/login_qr.png
  4. 轮询浏览器上下文 Cookie：出现 uid 即视为登录成功（fuid/usid 稍后到）
     （二维码过期自动刷新；默认最长等 10 分钟）
  5. 写入 %USERPROFILE%\\.qqread\\credentials.json（项目外，不进仓库）
  6. 调 /api/user/homepage 验证，打印昵称 / memberType（不打印 Cookie）

状态文件（GUI / 其他程序轮询用）：cache/login_status.json
  {"stage": "starting|waiting_scan|scanned|done|error|timeout",
   "message": "...", "qrcode": "cache/login_qr.png", "nickname": ..., "memberType": ...,
   "updated_at": "YYYY-MM-DD HH:MM:SS"}

实时截图（自查页面是否白屏用）：cache/login_live.png（每 15 秒刷新一次）

命令行：
    python qq_login_win.py [--timeout 600]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import qqread_config as cfg  # noqa: E402
import qqread_vip as vip     # noqa: E402

PASSPORT_URL = (
    "https://passport.yuewen.com/?unionshow=00001&maskOpacity=50"
    "&target=top&appId=1450000219&areaId=10"
)
# 写进凭据文件的字段顺序（能取到多少写多少；加载层 qqread_config 会再过滤）
COOKIE_FIELDS = [
    "uid", "fuid", "usid", "ywguid", "ywkey", "ywopenid", "openid",
    "accesstoken", "loginType", "originloginType",
    "midas_openid", "midas_openkey", "ywtab",
]
CACHE_DIR = cfg.cache_dir()
QR_PATH = os.path.join(CACHE_DIR, "login_qr.png")
LIVE_PATH = os.path.join(CACHE_DIR, "login_live.png")
STATUS_PATH = os.path.join(CACHE_DIR, "login_status.json")
WAIT_TIMEOUT = 600
QR_DISPLAY_SIZE = 300   # 把 162px 的二维码在窗口里放大到 300px，便于扫描


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def write_status(stage: str, **extra) -> None:
    data = {"stage": stage, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    data.update(extra)
    tmp = STATUS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATUS_PATH)


def _clear_proxy_env() -> None:
    """清掉失效的环境变量代理，避免 Edge 把请求送进死代理。"""
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
              "ALL_PROXY", "all_proxy"):
        os.environ.pop(k, None)


def _collect_cookie_string(cookies: list[dict]) -> tuple[str, list[str]]:
    """按 domain 相关性优先取值，拼成 Cookie 串；返回 (cookie 串, 缺失字段)。"""
    def score(c: dict) -> tuple:
        d = (c.get("domain") or "").lstrip(".").lower()
        if d.endswith("book.qq.com") or d == "book.qq.com":
            return (0, len(d))
        if d.endswith("qq.com"):
            return (1, len(d))
        if d.endswith("yuewen.com"):
            return (2, len(d))
        return (3, len(d))

    by_name: dict[str, str] = {}
    for c in sorted(cookies, key=score):
        name = c.get("name") or ""
        val = c.get("value") or ""
        if name and val and name not in by_name:
            by_name[name] = val
    parts, missing = [], []
    for name in COOKIE_FIELDS:
        if by_name.get(name):
            parts.append(f"{name}={by_name[name]}")
        else:
            missing.append(name)
    return "; ".join(parts), missing


def _save_credentials(cookie_str: str) -> str:
    """写入凭据目录（项目外，优先 %USERPROFILE%\\.qqread）。返回路径。"""
    d = cfg.ensure_config_dir() or cfg.config_dir()
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, cfg.CRED_FILENAME)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"cookie": cookie_str}, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p


def verify(cookie_str: str) -> tuple[object, object, str]:
    """用刚拿到的 Cookie 调 homepage 验证；返回 (nickname, memberType, 说明)。"""
    jar = cfg.parse_credentials({"cookie": cookie_str})
    if not jar:
        return None, None, "Cookie 无法解析出 uid/fuid/usid"
    cli = vip.Client(jar)
    try:
        j = cli.get_json("user/homepage")
        code = j.get("code")
        data = j.get("data") or {}
        if code == 0:
            return data.get("nickname"), data.get("memberType"), "homepage OK"
        note = f"homepage 返回 code={code} msg={j.get('msg')}"
        # homepage 与正文接口鉴权口径不同：仅带 uid/fuid/usid 时 homepage 可能 -4 但 detail 可用
        try:
            cli.detail("22261199")
            return None, None, note + "；detail 探测通过（登录态可用）"
        except Exception as e2:  # noqa: BLE001
            return None, None, note + f"；detail 也失败：{e2}"
    except Exception as e:  # noqa: BLE001
        return None, None, f"homepage 请求失败：{e}"


def _enlarge_qr(page) -> None:
    """把页面里的二维码图片放大一些，方便屏幕扫码；失败不影响主流程。"""
    try:
        page.add_style_tag(content=(
            "img[src*='qrcode']{width:%dpx !important;height:%dpx !important;"
            "max-width:none !important;image-rendering:pixelated;}"
            % (QR_DISPLAY_SIZE, QR_DISPLAY_SIZE)
        ))
    except Exception:  # noqa: BLE001
        pass


def run(timeout: int = WAIT_TIMEOUT) -> int:
    os.makedirs(CACHE_DIR, exist_ok=True)
    for p in (QR_PATH, LIVE_PATH):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass
    _clear_proxy_env()
    write_status("starting", message="正在启动 Edge 并打开阅文通行证登录页")
    log("正在启动 Edge 并打开登录页 …")

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:  # noqa: BLE001
        write_status("error", message=f"未安装 playwright 或不可用：{e}")
        log(f"错误：playwright 不可用（{e}）；请使用 venv 解释器 C:\\dev\\venvs\\playwright\\Scripts\\python.exe")
        return 2

    from playwright.sync_api import Error as PWError

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="msedge", headless=False,
                args=["--ignore-certificate-errors", "--start-maximized"],
            )
            ctx = browser.new_context(locale="zh-CN", viewport={"width": 1000, "height": 860})
            page = ctx.new_page()
            page.goto(PASSPORT_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            # 1) 取微信 qrconnect iframe 地址（找不到就点一下「微信登录」再找）
            def find_qr_url() -> str | None:
                for f in page.frames:
                    if "qrconnect" in f.url:
                        return f.url
                return None

            qr_url = find_qr_url()
            if not qr_url:
                try:
                    page.get_by_text("微信登录", exact=True).first.click(timeout=6000)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    page.wait_for_timeout(3000)
                    qr_url = find_qr_url()
                except Exception:  # noqa: BLE001
                    qr_url = None
            if not qr_url:
                write_status("error", message="登录页里没有找到微信扫码 iframe")
                log("错误：登录页没有微信扫码入口")
                browser.close()
                return 2

            # 2) 同一窗口直接跳到 qrconnect 地址（单页显示二维码，避免看错标签页）
            page.goto(qr_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)
            _enlarge_qr(page)
            page.wait_for_timeout(500)

            def shoot_qr() -> bool:
                try:
                    imgs = page.locator("img[src*='qrcode']")
                    for i in range(imgs.count()):
                        im = imgs.nth(i)
                        if im.is_visible():
                            im.screenshot(path=QR_PATH)
                            return True
                except Exception:  # noqa: BLE001
                    return False
                return False

            if not shoot_qr():
                page.wait_for_timeout(2500)
                _enlarge_qr(page)
                page.wait_for_timeout(500)
                shoot_qr()
            try:
                page.screenshot(path=LIVE_PATH)
            except Exception:  # noqa: BLE001
                pass
            if os.path.exists(QR_PATH):
                write_status("waiting_scan", message="请用微信扫描窗口里的二维码登录", qrcode=QR_PATH)
                log("二维码已就绪：窗口里已放大显示，截图在 cache/login_qr.png —— 请用微信扫一扫并确认登录")
            else:
                write_status("waiting_scan", message="请在打开的浏览器窗口内扫码登录（二维码截图失败，但窗口里可直接扫）",
                             qrcode="")
                log("未截到二维码图片；请在浏览器窗口中直接扫码")

            # 3) 轮询 Cookie
            deadline = time.time() + timeout
            last_names: tuple = ()
            last_live = 0.0
            while time.time() < deadline:
                try:
                    cookies = ctx.cookies()
                    cur_url = page.url
                except Exception:  # noqa: BLE001
                    write_status("error", message="浏览器窗口被关闭，登录取消")
                    log("浏览器窗口被关闭，登录取消")
                    browser.close()
                    return 3
                names = {c["name"] for c in cookies}
                cur_names = tuple(sorted(names))
                if cur_names != last_names:
                    last_names = cur_names
                    log(f"浏览器 Cookie 字段（仅名称）：{list(cur_names)}")
                # 以出现 uid 即判定登录成功（扫码后 uid 先落盘，fuid/usid 稍后才到）
                if "uid" in names:
                    time.sleep(2.0)      # 等其余会话字段落定
                    break
                # 二维码过期 → 刷新
                try:
                    txt = page.evaluate("() => document.body.innerText") or ""
                    if "过期" in txt or "失效" in txt:
                        log("二维码已过期，刷新中 …")
                        page.reload(wait_until="domcontentloaded")
                        page.wait_for_timeout(3000)
                        _enlarge_qr(page)
                        page.wait_for_timeout(500)
                        shoot_qr()
                        try:
                            page.screenshot(path=LIVE_PATH)
                        except Exception:  # noqa: BLE001
                            pass
                        write_status("waiting_scan", message="二维码已过期，已刷新，请重新扫码",
                                     qrcode=QR_PATH if os.path.exists(QR_PATH) else "")
                except PWError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
                # 每 15 秒留一张实时截图，供排查是否白屏
                if time.time() - last_live >= 15:
                    last_live = time.time()
                    try:
                        page.screenshot(path=LIVE_PATH)
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(2.5)
            else:
                try:
                    page.screenshot(path=LIVE_PATH)
                except Exception:  # noqa: BLE001
                    pass
                write_status("timeout", message=f"{timeout // 60} 分钟内未完成扫码，登录超时")
                log("超时：未完成扫码登录")
                browser.close()
                return 4

            # 4) 收 Cookie → 写凭据 → 验证
            cookies = ctx.cookies()
            cookie_str, missing = _collect_cookie_string(cookies)
            if not cookie_str:
                write_status("error", message="登录后没有收集到任何 Cookie")
                log("错误：未收集到 Cookie")
                browser.close()
                return 5
            cred_path = _save_credentials(cookie_str)
            log(f"登录成功，凭据已写入 {cred_path}（Cookie 字段 {len(cookie_str.split('; '))} 个，"
                f"缺失字段：{missing or '无'}）")
            write_status("scanned", message="已检测到登录成功，正在验证账号信息 …",
                         nickname="", memberType="", qrcode=QR_PATH if os.path.exists(QR_PATH) else "")
            nickname, member_type, note = verify(cookie_str)
            log(f"homepage 验证：nickname={nickname} memberType={member_type}（{note}）")
            write_status("done", message="登录成功，凭据已保存",
                         nickname=nickname or "", memberType=member_type if member_type is not None else "",
                         qrcode=QR_PATH if os.path.exists(QR_PATH) else "", note=note)
            time.sleep(0.5)
            browser.close()
            return 0
    except Exception as e:  # noqa: BLE001
        write_status("error", message=f"登录流程异常：{type(e).__name__}: {e}")
        log(f"登录流程异常：{type(e).__name__}: {e}")
        return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="QQ阅读 Windows 微信扫码登录（Playwright + Edge）")
    ap.add_argument("--timeout", type=int, default=WAIT_TIMEOUT, help="等待扫码的最长秒数")
    args = ap.parse_args(argv)
    return run(args.timeout)


if __name__ == "__main__":
    sys.exit(main())
