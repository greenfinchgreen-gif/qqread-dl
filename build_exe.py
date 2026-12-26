# -*- coding: utf-8 -*-
"""build_exe.py —— 打包 Windows 单文件便携 exe（dist/qqread-dl.exe）。

产物特性：
  * 单文件、窗口化（GUI）：内置 Python 3.12 / tkinter / numpy / Pillow，目标机器无需安装 Python；
  * 内置 Node 与 Playwright 驱动（复用 playwright/driver/node.exe 跑 Fock worker），无需安装 Node；
  * 扫码登录用 Playwright + 系统 Edge（Windows 10/11 自带），无需下载浏览器内核；
  * 绿色便携：首次运行在 exe 同目录建 cache/（自动构建字形索引）与 output/（下载结果）。

用法（在装好 numpy/Pillow/playwright/pyinstaller 的 venv 中）：
    C:\\dev\\venvs\\playwright\\Scripts\\python.exe build_exe.py
构建结束后自动跑 dist\\qqread-dl.exe --smoke 与 --selftest 冒烟。
"""
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
NAME = "qqread-dl"


def main() -> int:
    os.chdir(ROOT)
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", NAME,
        # 运行时数据：Fock 常驻 worker / Fock 胶水 / 旧单章解密脚本
        "--add-data", "lib/fock_worker.js;lib",
        "--add-data", "lib/fock_glue.js;lib",
        "--add-data", "fock_unlock.js;.",
        # qq_login_win 只在 --login-win 分支里动态 import，PyInstaller 静态分析看不到，需显式声明
        "--hidden-import", "qq_login_win",
        # playwright 含驱动 node + cli.js 等数据文件；collect-all 会一并带上
        "--collect-all", "playwright",
        "qq_gui.py",
    ]
    print("[build] PyInstaller ...", flush=True)
    t0 = time.time()
    r = subprocess.run(cmd)
    if r.returncode != 0:
        print(f"[build] FAILED rc={r.returncode}")
        return r.returncode

    exe = os.path.join(ROOT, "dist", NAME + ".exe")
    print(f"[build] exe: {exe} ({os.path.getsize(exe) / 1e6:.1f} MB, {time.time() - t0:.0f}s)")

    # 冒烟：窗口中能建起来；自检：内置 node / playwright+Edge / 真实 Fock 解锁（本机有 fixture 时）
    rc1 = subprocess.run([exe, "--smoke"]).returncode
    print(f"[smoke] rc={rc1}")
    out = os.path.join(ROOT, "dist", "selftest.json")
    rc2 = subprocess.run([exe, "--selftest", out]).returncode
    print(f"[selftest] rc={rc2}")
    if os.path.exists(out):
        print(open(out, encoding="utf-8").read())
    return 0 if (rc1 == 0 and rc2 == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
