# -*- coding: utf-8 -*-
"""tests/run_all.py —— 一键运行全部测试，并输出机器可读的 tests/_out/test_results.json。

用法（必须用带依赖的 venv 解释器）：
    C:\\dev\\venvs\\playwright\\Scripts\\python.exe tests\\run_all.py

执行顺序：A 类（匿名/离线）→ B 类逻辑离线用例 → B 类（需登录，凭据为空时整类 SKIP）。
凭据状态在 B 类开始前实时读取 %USERPROFILE%\\.qqread\\credentials.json 的 cookie 字段长度（只记长度，不记值）。
"""
from __future__ import annotations

import glob
import json
import os
import sys
import time
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
for _p in (TESTS_DIR, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import helpers as H  # noqa: E402

MODULES = [
    "test_anon_web",          # A1–A5
    "test_anon_precheck",     # A6–A7
    "test_rights_matrix",     # A8
    "test_mock_download",     # A9
    "test_logged_in_logic",   # B 类核心逻辑的离线用例（无需登录）
    "test_b_flow_smoke",      # B10–B15 在 mock 登录数据上的端到端冒烟（离线）
    "test_logged_in",         # B10–B15 真实测试（需登录；未就绪逐条 SKIP）
]


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records: list[dict] = []
        self._t0: dict[str, float] = {}

    def startTest(self, test):
        self._t0[test.id()] = time.time()
        super().startTest(test)

    def _rec(self, test, outcome: str, message: str = ""):
        dur = round(time.time() - self._t0.get(test.id(), time.time()), 3) if test.id() in self._t0 else 0.0
        self.records.append({"id": test.id(), "short": test.shortDescription() or "",
                             "outcome": outcome, "duration_s": dur, "message": (message or "").strip()})

    def addSuccess(self, test):
        super().addSuccess(test)
        self._rec(test, "PASS")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._rec(test, "FAIL", self._exc_info_to_string(err, test))

    def addError(self, test, err):
        super().addError(test, err)
        self._rec(test, "ERROR", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._rec(test, "SKIP", str(reason))

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._rec(test, "XFAIL", self._exc_info_to_string(err, test))

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._rec(test, "XPASS")


def main() -> int:
    H.clear_proxy_env()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()

    # 覆盖检查：tests/ 下每个 test_*.py 都必须被 MODULES 收录
    found = sorted(os.path.splitext(os.path.basename(p))[0] for p in glob.glob(os.path.join(TESTS_DIR, "test_*.py")))
    missing = [m for m in found if m not in MODULES]
    if missing:
        print(f"[run_all] ⚠ tests/ 下存在未纳入执行的模块: {missing}")

    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for name in MODULES:
        suite.addTests(loader.loadTestsFromName(name))

    cred_before = H.credentials_state()
    print("=" * 78)
    print(f"[run_all] 解释器: {sys.executable}  Python {sys.version.split()[0]}")
    print(f"[run_all] 开始时间: {started}")
    print(f"[run_all] 凭据状态(B 类开始前): {'READY' if cred_before['ready'] else 'NOT_READY'} "
          f"cookie字段长度={cred_before['cookie_len']} login_stage={cred_before['login_stage']}")
    print(f"[run_all] 代理环境变量: {[k for k in H.PROXY_KEYS if os.environ.get(k)] or '已全部清空'}")
    print("=" * 78)

    runner = unittest.TextTestRunner(verbosity=2, resultclass=RecordingResult, stream=sys.stdout)
    result = runner.run(suite)
    cred_after = H.credentials_state()

    counts = {"PASS": 0, "FAIL": 0, "ERROR": 0, "SKIP": 0, "XFAIL": 0, "XPASS": 0}
    for r in result.records:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1

    summary = {
        "started_at": started,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_s": round(time.time() - t0, 2),
        "interpreter": sys.executable,
        "python": sys.version.split()[0],
        "credentials_before": cred_before,
        "credentials_after": cred_after,
        "counts": counts,
        "unittest_summary": {"testsRun": result.testsRun, "failures": len(result.failures),
                             "errors": len(result.errors), "skipped": len(result.skipped),
                             "wasSuccessful": result.wasSuccessful()},
        "records": result.records,
    }
    H.save_json("test_results.json", summary)

    print()
    print("=" * 78)
    print(f"[run_all] 汇总: PASS={counts['PASS']}  FAIL={counts['FAIL']}  ERROR={counts['ERROR']}  "
          f"SKIP={counts['SKIP']}  合计={sum(counts.values())}  用时={summary['elapsed_s']}s")
    for r in result.records:
        first = (r["message"].splitlines() or [""])[0][:110] if r["outcome"] in ("SKIP", "FAIL", "ERROR") else ""
        print(f"  {r['outcome']:<5} {r['duration_s']:>7.2f}s  {r['id']}" + (f"  ← {first}" if first else ""))
    print(f"[run_all] 结果已写入 {H.artifact_path('test_results.json')}")
    print("=" * 78)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
