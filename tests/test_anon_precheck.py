# -*- coding: utf-8 -*-
"""A6–A7：匿名逐章预检 CLI 与 download_book 的真实网络测试（输出全部重定向到临时目录）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import time
import unittest
from unittest import mock

import helpers as H

import qqread_precheck
import qqread_vip as vip

BID = H.BOOK_BID_JIANLAI  # 剑来
PROJECT_OUTPUT = os.path.join(H.ROOT, "output")


class TestAnonymousPrecheckAndDownload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        H.clear_proxy_env()
        cls._real_precheck_json = os.path.join(PROJECT_OUTPUT, "剑来_预检.json")
        cls._real_download_txt = os.path.join(PROJECT_OUTPUT, "剑来.txt")

    def test_a06_precheck_cli_limit40_anonymous(self):
        """A6 匿名运行 `qqread_precheck.py 22261199 --limit 40`：汇总 30/10、报告字段完整、cid 31..40 denied。"""
        before = H.snapshot_file(self._real_precheck_json)
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with H.patched_out_dirs(prefix="qqread_a06_", patch_main=False) as tmp:
            t0 = time.time()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("QQREAD_COOKIE", None)
                # 固定为匿名场景：即使凭据文件已就绪也强制走空 Cookie
                with mock.patch.object(vip, "load_cookies", lambda *a, **k: {}):
                    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                        rc = qqread_precheck.main([BID, "--limit", "40", "--json"])
            elapsed = time.time() - t0
            report_path = os.path.join(tmp, "剑来_预检.json")
            report_exists = os.path.exists(report_path)
            report = None
            if report_exists:
                with open(report_path, encoding="utf-8") as f:
                    report = json.load(f)
                with open(report_path, encoding="utf-8") as f:
                    H.save_text("a06_precheck_report.json", f.read())
        after = H.snapshot_file(self._real_precheck_json)

        stdout, stderr = stdout_buf.getvalue(), stderr_buf.getvalue()
        H.save_text("a06_stdout.txt", stdout)
        H.save_text("a06_stderr.txt", stderr)

        self.assertEqual(rc, 0, f"CLI 返回码应为 0，实际 {rc}；stderr: {stderr[-500:]}")
        self.assertTrue(report_exists, f"未在临时输出目录生成预检报告；tmp={tmp}")
        self.assertEqual(report_path, stdout.strip().splitlines()[-1], "--json 应把报告路径打印在最后一行")

        # 控制台汇总
        self.assertIn("预检完成", stdout)
        self.assertIn("可抓取 30 章（免费 30 / 有权限VIP 0）", stdout)
        self.assertIn("不可抓取 10 章（无权限 10 / 请求失败 0）", stdout)
        self.assertIn("匿名模式", stderr, f"未走匿名分支？stderr: {stderr[:300]}")

        # 报告 JSON 字段
        self.assertEqual(set(report.keys()), {"书名", "bid", "预检时间", "总章数", "汇总", "章节"},
                         f"报告顶层字段异常: {list(report.keys())}")
        self.assertEqual(report["书名"], "剑来")
        self.assertEqual(report["bid"], BID)
        self.assertEqual(report["总章数"], 40)
        self.assertEqual(report["汇总"], {
            "可抓取": {"总数": 30, "免费章": 30, "有权限VIP章": 0},
            "不可抓取": {"总数": 10, "无权限": 10, "请求失败": 0},
        }, f"汇总不符: {report['汇总']}")
        rows = report["章节"]
        self.assertEqual(len(rows), 40, f"章节行数应为 40，实际 {len(rows)}")
        row_keys = {"序号", "cid", "章节名", "目录标记", "已购买标记", "判定", "状态", "状态说明", "原因",
                    "正文字符数", "chapterVipFlag", "authStatus", "encrypt", "fontEncrypt"}
        for r in rows:
            self.assertEqual(set(r.keys()), row_keys, f"cid={r.get('cid')} 行字段异常: {sorted(r.keys())}")

        free_rows, denied_rows = rows[:30], rows[30:]
        self.assertEqual([r["cid"] for r in free_rows], list(range(1, 31)))
        self.assertEqual([r["cid"] for r in denied_rows], list(range(31, 41)))
        for r in free_rows:
            self.assertEqual(r["状态"], "free", f"cid={r['cid']} 应为 free: {r}")
            self.assertEqual(r["判定"], "可抓取")
            self.assertEqual(r["目录标记"], "免费")
            self.assertEqual(r["authStatus"], 1)
        for r in denied_rows:
            self.assertEqual(r["状态"], "denied", f"cid={r['cid']} 应为 denied: {r}")
            self.assertEqual(r["判定"], "不可抓取")
            self.assertEqual(r["状态说明"], "无权限")
            self.assertEqual(r["目录标记"], "VIP/付费")
            self.assertEqual(r["authStatus"], 0)
            self.assertEqual(r["chapterVipFlag"], 1)
            self.assertIs(r["encrypt"], False)
            self.assertEqual(r["正文字符数"], 203, f"cid={r['cid']} 试读应 203 字: {r['正文字符数']}")
            self.assertIn("203", r["原因"])
        self.assertTrue(all(r["已购买标记"] == 0 for r in rows), "匿名预检 已购买标记 应全为 0")

        H.save_json("a06_summary.json", {
            "elapsed_s": round(elapsed, 2), "rc": rc, "report_path": report_path,
            "stdout_tail": stdout[-400:], "汇总": report["汇总"],
            "real_output_untouched": before == after,
            "real_output_before": before, "real_output_after": after,
        })
        self.assertEqual(before, after, "测试不应改动项目 output/剑来_预检.json")

    def test_a07_download_book_anonymous_max40(self):
        """A7 匿名 download_book(..., max_chapters=40)：只写 30 个免费章、无「试读」、文件头含预检汇总、不覆盖真实 output/剑来.txt。"""
        before_txt = H.snapshot_file(self._real_download_txt)
        before_json = H.snapshot_file(self._real_precheck_json)
        client = vip.Client()  # 匿名
        stderr_buf = io.StringIO()
        with H.patched_out_dirs(prefix="qqread_a07_") as tmp:
            t0 = time.time()
            with contextlib.redirect_stderr(stderr_buf):
                out_path = H.main_module().download_book(client, BID, "剑来", max_chapters=40)
            elapsed = time.time() - t0
            log = stderr_buf.getvalue()
            H.save_text("a07_download.log", log)
            report_path = os.path.join(tmp, "剑来_预检.json")
            self.assertTrue(os.path.exists(report_path), "download_book 应把预检报告写入 OUT_DIR（临时目录）")
            with open(report_path, encoding="utf-8") as f:
                report = json.load(f)
            H.save_text("a07_precheck_report.json", json.dumps(report, ensure_ascii=False, indent=2))
            self.assertEqual(os.path.dirname(os.path.abspath(out_path)), os.path.abspath(tmp),
                             f"输出文件应位于临时 OUT_DIR: {out_path}")
            self.assertTrue(os.path.exists(out_path), f"输出文件不存在: {out_path}")
            with open(out_path, encoding="utf-8") as f:
                out_text = f.read()
        after_txt = H.snapshot_file(self._real_download_txt)
        after_json = H.snapshot_file(self._real_precheck_json)

        # 1) 真实 output/剑来.txt、output/剑来_预检.json 未被改动
        self.assertEqual(before_txt, after_txt, "测试覆盖了真实 output/剑来.txt —— 不允许")
        self.assertEqual(before_json, after_json, "测试覆盖了真实 output/剑来_预检.json —— 不允许")

        # 2) 文件头含预检汇总
        header = out_text[:600]
        self.assertTrue(out_text.startswith("《剑来》（bid=22261199）"), f"文件头异常: {header[:80]!r}")
        self.assertIn("预检：可抓取 30 章（免费 30 / 有权限VIP 0），不可抓取 10 章（无权限 10 / 请求失败 0）", header,
                      f"文件头缺少预检汇总: {header!r}")
        self.assertIn("本次下载 30 章", header)
        self.assertIn("会话：匿名", header)

        # 3) 只含 30 个免费章标题，按章序；无试读
        all_names = [r["章节名"] for r in report["章节"]]
        free_names = [r["章节名"] for r in report["章节"] if r["状态"] == "free"]
        denied_names = [r["章节名"] for r in report["章节"] if r["状态"] != "free"]
        self.assertEqual(len(free_names), 30)
        self.assertEqual(len(denied_names), 10)
        sections = H.split_output_chapters(out_text, all_names)
        self.assertEqual(list(sections.keys()), free_names,
                         f"输出章节集合/顺序不符：实际 {list(sections.keys())[:5]}… 共 {len(sections)}")
        for nm in denied_names:
            self.assertNotIn(nm, out_text, f"无权限章标题不应出现在正文: {nm}")
        self.assertNotIn("试读", out_text, "输出正文不应出现「试读」字样")
        heading_lines = [ln for ln in out_text.split("\n") if re.match(r"^第\d+章\s", ln)]
        self.assertEqual(len(heading_lines), 30, f"章节标题行数应为 30，实际 {len(heading_lines)}")
        lens = {nm: H.char_count(sec) for nm, sec in sections.items()}
        self.assertTrue(all(n > 200 for n in lens.values()), f"免费章正文字数过短: {[(k, v) for k, v in lens.items() if v <= 200]}")

        # 4) 预检报告（download_book 内产出）
        self.assertEqual(report["总章数"], 40)
        self.assertEqual(report["汇总"]["可抓取"], {"总数": 30, "免费章": 30, "有权限VIP章": 0})
        self.assertEqual(report["汇总"]["不可抓取"], {"总数": 10, "无权限": 10, "请求失败": 0})

        # 5) 日志关键字
        self.assertIn("可抓取 30 章（免费 30 / 有权限VIP 0）", log, "download_book 日志应打印预检汇总")
        self.assertIn("不可抓取 10 章（无权限 10 / 请求失败 0）", log)
        self.assertIn("写入 30 章（免费 30 / VIP 0）", log)
        self.assertNotIn("【第", out_text, "不应出现任何「获取失败 / 解密失败」占位提示")

        H.save_json("a07_summary.json", {
            "elapsed_s": round(elapsed, 2), "out_path_basename": os.path.basename(out_path),
            "written_chapters": len(sections), "vip_written": 0, "denied_skipped": len(denied_names),
            "min_chars": min(lens.values()), "max_chars": max(lens.values()),
            "has_trial_word": "试读" in out_text,
            "real_output_txt_untouched": before_txt == after_txt,
            "real_output_txt_before": before_txt, "real_output_txt_after": after_txt,
        })


if __name__ == "__main__":
    unittest.main(verbosity=2)
