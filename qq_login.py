#!/usr/bin/env python3
"""QQ阅读浏览器辅助微信扫码登录。

流程：启动本地 CONNECT 中继 -> patchright 打开阅文通行证登录页 -> 取出微信
qrconnect 二维码 -> 保存图片 -> 轮询等用户微信扫码确认 -> 从浏览器读全部
Cookie -> 写 ~/.qqread/credentials.json -> 调 homepage 验证。

注意：不在任何输出/日志里打印 Cookie、密码、验证码。
只汇报昵称、memberType、Cookie 长度。
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import gzip

VENV_PY = "/home/hatch/workspace/scrapling/.venv/bin/python"
RELAY_SCRIPT = "/home/hatch/workspace/qqread-dl/qq_login_relay.py"
QR_PATH = "/home/hatch/workspace/qqread-dl/qrcode.png"
STATUS_PATH = "/home/hatch/workspace/qqread-dl/qq_login_status.json"
CREDS_PATH = os.path.expanduser("~/.qqread/credentials.json")
PASSPORT_URL = (
    "https://passport.yuewen.com/?unionshow=00001&maskOpacity=50"
    "&target=top&appId=1450000219&areaId=10"
)
COOKIE_FIELDS = ["uid", "fuid", "usid", "ywguid", "ywkey", "accesstoken", "openid"]
WAIT_TIMEOUT = 600  # 等扫码最长 10 分钟


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def write_status(stage, **extra):
    data = {"stage": stage, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    data.update(extra)
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def relay_alive():
    try:
        s = socket.create_connection(("127.0.0.1", 18080), timeout=3)
        s.close()
        return True
    except OSError:
        return False


def ensure_relay():
    if relay_alive():
        log("中继已在运行")
        return
    log("启动本地 CONNECT 中继…")
    subprocess.Popen(
        [VENV_PY, RELAY_SCRIPT],
        stdout=open("/tmp/relay.log", "a"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    for _ in range(15):
        if relay_alive():
            log("中继已启动")
            return
        time.sleep(1)
    raise RuntimeError("中继启动失败")


def verify_homepage(cookie_str):
    """调 user/homepage，只返回 (code, nickname, memberType)。"""
    req = urllib.request.Request(
        "https://book.qq.com/api/user/homepage",
        headers={
            "Cookie": cookie_str,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
            "Referer": "https://book.qq.com/",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        j = json.loads(raw.decode("utf-8", "replace"))
        data = j.get("data") or {}
        return j.get("code"), data.get("nickname"), data.get("memberType")
    except Exception as e:
        return None, None, f"请求失败 {type(e).__name__}"


def main():
    from patchright.sync_api import sync_playwright

    ensure_relay()
    write_status("starting")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--ignore-certificate-errors"],
            proxy={"server": "http://127.0.0.1:18080"},
        )
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        try:
            page = ctx.new_page()
            log("打开通行证登录页…")
            page.goto(PASSPORT_URL, timeout=60000, wait_until="domcontentloaded")
            page.wait_for_timeout(5000)
            qr_url = None
            for f in page.frames:
                if "qrconnect" in f.url:
                    qr_url = f.url
                    break
            if not qr_url:
                write_status("error", reason="未找到微信扫码 iframe")
                log("错误：登录页里没有找到微信扫码 iframe")
                return 2
            log("取到 qrconnect 地址，打开二维码页…")
            qr_page = ctx.new_page()
            qr_page.goto(qr_url, timeout=60000, wait_until="domcontentloaded")
            qr_page.wait_for_timeout(4000)
            qr_img = qr_page.locator("img[src*='qrcode']").locator("visible=true").first
            qr_img.wait_for(state="visible", timeout=30000)
            qr_img.screenshot(path=QR_PATH)
            log(f"二维码已保存到 {QR_PATH}，请用微信扫码")
            write_status("waiting_scan", qrcode="qrcode.png")

            deadline = time.time() + WAIT_TIMEOUT
            last_qr_src = qr_img.get_attribute("src")
            while time.time() < deadline:
                # 登录成功的标志：浏览器上下文里出现 uid Cookie
                cookies = ctx.cookies()
                names = {c["name"] for c in cookies}
                if "uid" in names:
                    log("检测到登录成功，读取 Cookie…")
                    break
                # 二维码过期检测：页面出现“过期/刷新”提示，或二维码图片换了
                try:
                    txt = qr_page.evaluate("() => document.body.innerText") or ""
                    if "过期" in txt or "已失效" in txt:
                        log("二维码已过期，重新取码…")
                        qr_page.reload(wait_until="domcontentloaded")
                        qr_page.wait_for_timeout(4000)
                        qr_img = qr_page.locator("img[src*='qrcode']").locator("visible=true").first
                        qr_img.wait_for(state="visible", timeout=30000)
                        qr_img.screenshot(path=QR_PATH)
                        last_qr_src = qr_img.get_attribute("src")
                        write_status("waiting_scan", qrcode="qrcode.png", refreshed=True)
                        log("已刷新二维码")
                except Exception:
                    pass
                time.sleep(3)
            else:
                write_status("timeout", reason="10 分钟内未完成扫码")
                log("超时：10 分钟内未完成扫码登录")
                return 3

            # 收集 Cookie：按原始凭据里的字段顺序拼完整串
            cookies = ctx.cookies()
            by_name = {}
            for c in cookies:
                by_name.setdefault(c["name"], c["value"])
            parts = []
            missing = []
            for name in COOKIE_FIELDS:
                if name in by_name and by_name[name]:
                    parts.append(f"{name}={by_name[name]}")
                else:
                    missing.append(name)
            cookie_str = "; ".join(parts)
            if "uid" not in by_name:
                write_status("error", reason="登录后未取到 uid")
                log("错误：登录后仍未取到 uid")
                return 4
            os.makedirs(os.path.dirname(CREDS_PATH), exist_ok=True)
            with open(CREDS_PATH, "w", encoding="utf-8") as f:
                json.dump({"cookie": cookie_str}, f)
            os.chmod(CREDS_PATH, 0o600)
            log(f"凭据已写入 {CREDS_PATH}（Cookie 长度 {len(cookie_str)}，缺失字段：{missing or '无'}）")

            code, nickname, member = verify_homepage(cookie_str)
            log(f"homepage 验证：code={code} 昵称={nickname} memberType={member}")
            write_status("done", nickname=nickname, memberType=member,
                         cookie_len=len(cookie_str), missing_fields=missing)
            print(f"RESULT nickname={nickname} memberType={member} cookie_len={len(cookie_str)}")
            return 0
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
