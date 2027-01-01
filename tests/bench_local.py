"""对比固定提交与工作区的离线 Tk、进程内存和文件输出基线。"""
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


BASE = "17cba04"
ROOT = Path(__file__).resolve().parents[1]
MODULES = ("main", "qq_gui", "qqread_config", "qqread_font", "qqread_precheck", "qqread_vip")


def peak_mib():
    if sys.platform == "win32":
        import ctypes as c

        class Counters(c.Structure):
            _fields_ = [("cb", c.c_uint32), ("faults", c.c_uint32),
                        ("peak", c.c_size_t), ("other", c.c_size_t * 7)]

        data = Counters()
        data.cb = c.sizeof(data)
        if not c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(-1), c.byref(data), data.cb):
            raise c.WinError()
        return data.peak / 2**20
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 1024)


def sample(probe=False):
    def offline(event, args):
        if event.startswith("socket.") or event in ("subprocess.Popen", "os.startfile", "os.system"):
            raise RuntimeError("离线基准禁止网络和外部进程")

    sys.addaudithook(offline)
    start = time.perf_counter()
    from bench_gui import gui, measure, tk
    if probe:
        from probe_gui_state import observe
        return observe(gui, tk)
    import main

    root = tk.Tk()
    root.withdraw()
    try:
        app = gui.App(root, auto=False)
        root.update_idletasks()
        data = {"init_ms": (time.perf_counter() - start) * 1000, "init_peak_MiB": peak_mib()}
        for n in (100, 4000, 10000):
            logs = [("log", f"event {i}") for i in range(n)]
            progress = [("progress", (i + 1, n, "")) for i in range(n)]
            data[f"log_{n}_ms"] = measure(app, logs, runs=1)
            data[f"progress_{n}_ms"] = measure(app, progress, runs=1)
        data["gui_peak_MiB"] = peak_mib()
    finally:
        root.destroy()

    # 不计入合成数据生成和内容校验。覆盖等待顺序、写入、关闭和正式文件发布。
    blocks = [f"{i:04d}" + "x" * 4092 for i in range(1024)]
    for order, indices in (("forward", range(1024)), ("reverse", reversed(range(1024)))):
        path = ROOT / (order + ".txt")
        options = {"expected": len(blocks)} if (ROOT / "qqread_output.py").exists() else {}
        start = time.perf_counter()
        writer = main.StreamWriter(str(path), **options)
        writer.put(-1, "header")
        for i in indices:
            writer.put(i, blocks[i])
        writer.close()
        data[f"write_{order}_ms"] = (time.perf_counter() - start) * 1000
        if path.read_bytes() != ("header" + "".join(blocks)).encode():
            raise AssertionError("文件内容或顺序错误")
    return data


def isolated_run(version, probe=False):
    with tempfile.TemporaryDirectory(prefix="qq-bench-") as temp:
        dest = Path(temp)
        (dest / "tests").mkdir()
        for script in ("bench_local.py", "bench_gui.py"):
            shutil.copyfile(ROOT / "tests" / script, dest / "tests" / script)
        if probe:
            shutil.copyfile(ROOT / "tests/probe_gui_state.py", dest / "tests/probe_gui_state.py")
        for name in MODULES:
            file = name + ".py"
            if version == BASE:
                content = subprocess.check_output(["git", "show", f"{BASE}:{file}"], cwd=ROOT)
                (dest / file).write_bytes(content)
            else:
                shutil.copyfile(ROOT / file, dest / file)
        if version != BASE:
            shutil.copyfile(ROOT / "qqread_output.py", dest / "qqread_output.py")
        env = dict(os.environ)
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
            env[key] = temp
        env.pop("PYTHONOPTIMIZE", None)
        env.pop("PYTHONPATH", None)
        mode = "--probe-worker" if probe else "--worker"
        result = subprocess.check_output(
            [sys.executable, "-B", "-X", "utf8", "tests/bench_local.py", mode],
            cwd=dest, env=env, timeout=180, encoding="utf-8",
        )
        return json.loads(result.splitlines()[-1])


def compare():
    rows = {BASE: [], "work": []}
    for i in range(3):
        for version in (list(rows) if i % 2 == 0 else reversed(rows)):
            row = isolated_run(version)
            rows[version].append(row)
            print(version, i + 1, json.dumps({k: round(v, 4) for k, v in row.items()}), flush=True)
    print("metric", BASE, "work", "base/work")
    for key in rows[BASE][0]:
        old, new = (statistics.median(r[key] for r in runs) for runs in rows.values())
        print(f"{key} {old:.4f} {new:.4f} {old/new:.3f}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        compare()
    elif args == ["--probe"]:
        print(json.dumps(isolated_run("work", probe=True), indent=2))
    elif args in (["--worker"], ["--probe-worker"]) and ROOT.name.startswith("qq-bench-") and ROOT == Path.cwd():
        print(json.dumps(sample(probe=args == ["--probe-worker"])))
    else:
        raise SystemExit("usage: python tests/bench_local.py [--probe]")
