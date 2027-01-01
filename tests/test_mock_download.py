# -*- coding: utf-8 -*-
"""A9：mock 混合权限书跑 main.download_book（免费 / 已购 VIP / 未购 VIP 混合）。

用 MockClient + FakePipeline 替换网络与 Node 解密，不访问真实接口；输出全部写到临时目录。
场景：
  A  1-3 free，4-6 vip，7-8 denied，9-10 vip        → 写入 8 章（含已购 4,5,6,9,10）
  B  1-3 free，4-5 denied，6-8 vip                  → 写入 6 章（含已购 6,7,8）
  C  全 vip                                         → 全部写入
  D  1 free，2 vipFlag=1/auth=1/encrypt=False，3 denied → 第 2 章被判不可抓取（缺陷 D1 复现，记录为未覆盖场景）
  E  1 free，2 vipFlag=0/auth=0/encrypt=False(试读)，3 denied → 只写第 1 章，拒绝试读（D2 回归）
  F  1 free，2 请求失败(error)，3 denied，4 vip      → error 章不写入、计入「请求失败」
  G  全 vip 但第 2 章解密失败                        → 该章写入占位提示、不计入 VIP 计数（解密失败单独暴露）
"""
from __future__ import annotations

import json
import os
import unittest
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from unittest.mock import patch

import helpers as H
import qqread_output as output
import qqread_precheck as pre

main = H.main_module()

EXPECTED_STATE = {
    "free": "free", "vip": "vip", "denied": "denied",
    "vip_plain_purchased": "denied",   # 缺陷 D1
    "lowflag_zero_auth": "denied",     # D2 回归
    "error": "error",
}


class TestMockMixedDownload(unittest.TestCase):
    maxDiff = None

    # ------------------------------------------------------------ 驱动
    def _run(self, scenario: str, fail_decode_cids=(), tag: str | None = None):
        bk = H.build_mock_book(scenario)
        client = bk["client"]
        if fail_decode_cids:
            client.mock_decode_fail_cids = set(fail_decode_cids)
        tag = tag or f"a09_{scenario}"
        with H.patched_out_dirs(prefix=f"qqread_{tag}_", patch_main=False) as tmp:
            with H.mock_download_env(tmp):
                with H.capture_logs() as buf:
                    out_path = main.download_book(client, bk["bid"], bk["title"], max_chapters=0)
                log = buf.getvalue()
                with open(out_path, encoding="utf-8") as f:
                    out_text = f.read()
                report_path = os.path.join(tmp, f"{bk['title']}_预检.json")
                self.assertTrue(os.path.exists(report_path), f"预检报告未生成: {report_path}")
                with open(report_path, encoding="utf-8") as f:
                    report = json.load(f)
                pipelines = list(H.FakePipeline.instances)
                pipe_info = {
                    "instances": len(pipelines),
                    "decode_many_calls": [c for p in pipelines for c in p.decode_many_calls],
                    "decode_calls": [c for p in pipelines for c in p.decode_calls],
                }
                read_calls = sum(1 for c in client.calls if c[0] == "read")
        H.save_text(f"{tag}_download.log", log)
        H.save_text(f"{tag}_precheck.json", json.dumps(report, ensure_ascii=False, indent=2))
        H.save_text(f"{tag}_output.txt", out_text)
        H.save_json(f"{tag}_summary.json", {
            "scenario": scenario, "kinds": bk["kinds"], "out_basename": os.path.basename(out_path),
            "汇总": report["汇总"], "rows": [
                {k: r.get(k) for k in ("cid", "章节名", "目录标记", "已购买标记", "判定", "状态", "原因",
                                       "正文字符数", "chapterVipFlag", "authStatus", "encrypt")}
                for r in report["章节"]],
            "pipelines": pipe_info, "read_calls": read_calls,
            "log_tail": log[-500:],
        })
        return {"book": bk, "client": client, "out_text": out_text, "report": report,
                "log": log, "out_path": out_path, "pipelines": pipe_info, "read_calls": read_calls}

    def _assert_common(self, res):
        """校验报告、输出分章和无试读，返回按标题切分的 sections 及名称列表。"""
        bk, report, out_text, log = res["book"], res["report"], res["out_text"], res["log"]
        kinds = bk["kinds"]
        chapters = bk["chapters"]
        names = [c["chapterName"] for c in chapters]
        exp_states = [EXPECTED_STATE[k] for k in kinds]

        # 报告行数与逐章状态
        rows = report["章节"]
        self.assertEqual(len(rows), len(chapters), f"报告行数应为 {len(chapters)}，实际 {len(rows)}")
        self.assertEqual([r["cid"] for r in rows], [c["cid"] for c in chapters], "报告应按章序排列")
        self.assertEqual([r["状态"] for r in rows], exp_states, f"逐章状态不符: {[(r['cid'], r['状态'], r['原因']) for r in rows]}")
        for r, c in zip(rows, chapters):
            self.assertEqual(r["章节名"], c["chapterName"])
            self.assertEqual(r["已购买标记"], c["purchased"], f"cid={c['cid']} 已购买标记应透传目录字段")
            self.assertEqual(r["判定"], "可抓取" if r["状态"] in ("free", "vip") else "不可抓取")
            self.assertIn(r["目录标记"], ("免费", "VIP/付费"))

        # 汇总
        exp_counts = {s: exp_states.count(s) for s in ("free", "vip", "denied", "error")}
        exp_fetch = exp_counts["free"] + exp_counts["vip"]
        exp_block = exp_counts["denied"] + exp_counts["error"]
        self.assertEqual(report["汇总"], {
            "可抓取": {"总数": exp_fetch, "免费章": exp_counts["free"], "有权限VIP章": exp_counts["vip"]},
            "不可抓取": {"总数": exp_block, "无权限": exp_counts["denied"], "请求失败": exp_counts["error"]},
        }, f"预检汇总不符: {report['汇总']}")

        # 文件头
        header = out_text[:700]
        self.assertIn(f"预检：可抓取 {exp_fetch} 章（免费 {exp_counts['free']} / 有权限VIP {exp_counts['vip']}），"
                      f"不可抓取 {exp_block} 章（无权限 {exp_counts['denied']} / 请求失败 {exp_counts['error']}）",
                      header, f"文件头预检汇总不符: {header!r}")
        self.assertIn(f"本次下载 {exp_fetch} 章", header)

        # 输出章节 = 预检判 free/vip 的章节，按章序
        sections = H.split_output_chapters(out_text, names)
        exp_written = [nm for nm, st in zip(names, exp_states) if st in ("free", "vip")]
        blocked_names = [nm for nm, st in zip(names, exp_states) if st not in ("free", "vip")]
        self.assertEqual(list(sections.keys()), exp_written,
                         f"输出章节集合/顺序不符: 实际 {list(sections.keys())}，期望 {exp_written}")
        for nm in blocked_names:
            self.assertNotIn(nm, out_text, f"不可抓取章标题不应写入输出: {nm}")
        self.assertNotIn(H.TRIAL_MARK, out_text, "无权限试读文本不得写入输出")
        return sections, names

    # ------------------------------------------------------------ 场景 A
    def test_a09_scenario_a_mixed_free_vip_denied_vip(self):
        """A9-A 1-3 free、4-6 vip、7-8 denied、9-10 vip → 输出 8 章，已购 4,5,6,9,10 全部进入并批量解密，7,8 不写入。"""
        res = self._run("A")
        sections, names = self._assert_common(res)
        out_text, log, report = res["out_text"], res["log"], res["report"]
        self.assertEqual(res["book"]["kinds"], ["free", "free", "free", "vip", "vip", "vip", "denied", "denied", "vip", "vip"])

        # 已购 VIP 章正文来自解密流水线；免费章正文来自明文
        for cid in (4, 5, 6, 9, 10):
            self.assertIn(f"【模拟VIP解密正文】cid={cid} ", sections[names[cid - 1]], f"已购章 cid={cid} 未写入解密正文")
        for cid in (1, 2, 3):
            self.assertIn(f"第{cid}章免费正文", sections[names[cid - 1]])
        # 未购章不在输出
        for cid in (7, 8):
            self.assertNotIn(names[cid - 1], sections)
        # 批量解密：一次 decode_many 收齐 5 个已购章，按 plan 位置 3..7；未触发单章回退
        self.assertEqual(res["pipelines"]["instances"], 1, "应构造 1 个解密流水线")
        self.assertEqual(res["pipelines"]["decode_many_calls"], [[(3, 4), (4, 5), (5, 6), (6, 9), (7, 10)]],
                         f"批量解密入参不符: {res['pipelines']['decode_many_calls']}")
        self.assertEqual(res["pipelines"]["decode_calls"], [], "批量成功时不应触发单章回退 decode()")
        # 预检响应被复用：10 章各读 1 次，无重复请求
        self.assertEqual(res["read_calls"], 10, f"应恰好请求 read 10 次（预检复用），实际 {res['read_calls']}")
        # 日志计数
        self.assertRegex(log, r"完成：写入 8 章（免费 3 / VIP 5）")
        # 预检报告：VIP 行不出现 203 字试读
        for r in report["章节"]:
            if r["状态"] == "vip":
                # mock 里 VIP 章的 content 是 Fock 密文占位串（不是 203 字试读）
                self.assertNotEqual(r["正文字符数"], 203)
                self.assertEqual(r["正文字符数"], len(f"FOCK-CIPHERTEXT[{r['cid']}]"))
                self.assertIs(r["encrypt"], True)
                self.assertEqual(r["authStatus"], 1)
            if r["状态"] == "denied":
                self.assertEqual(r["正文字符数"], 203, "denied 章原始响应应为 203 字试读")
                self.assertEqual(r["authStatus"], 0)

    # ------------------------------------------------------------ 场景 B
    def test_a09_scenario_b_purchased_after_denied(self):
        """A9-B 1-3 free、4-5 denied、6-8 vip → 输出 6 章，已购 6,7,8 进入输出，4,5 不写入。"""
        res = self._run("B")
        sections, names = self._assert_common(res)
        out_text, log = res["out_text"], res["log"]
        self.assertEqual(res["book"]["kinds"], ["free", "free", "free", "denied", "denied", "vip", "vip", "vip"])
        for cid in (6, 7, 8):
            self.assertIn(f"【模拟VIP解密正文】cid={cid} ", sections[names[cid - 1]])
        for cid in (4, 5):
            self.assertNotIn(names[cid - 1], sections)
        self.assertEqual(res["pipelines"]["decode_many_calls"], [[(3, 6), (4, 7), (5, 8)]])
        self.assertEqual(res["read_calls"], 8)
        self.assertRegex(log, r"完成：写入 6 章（免费 3 / VIP 3）")

    # ------------------------------------------------------------ 场景 C
    def test_a09_scenario_c_all_vip(self):
        """A9-C 全部为已购 VIP 章 → 6 章全部解密写入，免费 0 / VIP 6。"""
        res = self._run("C")
        sections, names = self._assert_common(res)
        log = res["log"]
        self.assertEqual(res["book"]["kinds"], ["vip"] * 6)
        for cid in range(1, 7):
            self.assertIn(f"【模拟VIP解密正文】cid={cid} ", sections[names[cid - 1]])
        self.assertEqual(len(res["pipelines"]["decode_many_calls"]), 1)
        self.assertEqual([cid for _, cid in res["pipelines"]["decode_many_calls"][0]], [1, 2, 3, 4, 5, 6])
        self.assertRegex(log, r"完成：写入 6 章（免费 0 / VIP 6）")
        self.assertEqual(res["report"]["汇总"]["不可抓取"]["总数"], 0)

    # ------------------------------------------------------------ 场景 D（缺陷 D1）
    def test_a09_scenario_d_purchased_but_unencrypted_judged_denied(self):
        """A9-D：对未确认的响应继续跳过，报告给出状态不明的原因。"""
        res = self._run("D")
        sections, names = self._assert_common(res)
        out_text, report, log = res["out_text"], res["report"], res["log"]
        self.assertEqual(res["book"]["kinds"], ["free", "vip_plain_purchased", "denied"])
        rows = report["章节"]
        r2 = rows[1]
        self.assertEqual(r2["已购买标记"], 1, "cid=2 目录 purchased 应为 1")
        self.assertEqual(r2["authStatus"], 1, "cid=2 authStatus 应为 1")
        self.assertIs(r2["encrypt"], False)
        self.assertEqual(r2["状态"], "denied", "已知缺陷 D1：当前实现应把 cid=2 判 denied")
        self.assertEqual(r2["判定"], "不可抓取")
        self.assertIn("状态不明", r2["原因"])
        self.assertNotIn(names[1], out_text, "缺陷 D1：已购但未加密的第 2 章被丢弃，未写入输出")
        self.assertNotIn("已购正文（服务端未加密的明文）", out_text)
        self.assertEqual(list(sections.keys()), [names[0]])
        self.assertRegex(log, r"完成：写入 1 章（免费 1 / VIP 0）")
        # 流水线被构造了（书里有付费章且已登录），但没有任何 vip 章进入解密
        self.assertEqual(res["pipelines"]["instances"], 1)
        self.assertEqual(res["pipelines"]["decode_many_calls"], [])
        self.assertEqual(res["pipelines"]["decode_calls"], [])

    # ------------------------------------------------------------ 场景 E（D2 回归）
    def test_a09_scenario_e_zero_flag_zero_auth_trial_excluded(self):
        """A9-E：第 2 章标为免费但无权限，仅报告试读长度，正文只写第 1 章。"""
        res = self._run("E")
        sections, names = self._assert_common(res)
        report = res["report"]
        self.assertEqual(res["book"]["kinds"], ["free", "lowflag_zero_auth", "denied"])
        r2 = report["章节"][1]
        self.assertEqual(r2["状态"], "denied")
        self.assertEqual(r2["判定"], "不可抓取")
        self.assertEqual(r2["authStatus"], 0)
        self.assertEqual(r2["chapterVipFlag"], 0)
        self.assertEqual(r2["正文字符数"], 203)
        self.assertEqual(list(sections), [names[0]])
        self.assertNotIn(H.TRIAL_MARK, json.dumps(report, ensure_ascii=False))
        self.assertRegex(res["log"], r"完成：写入 1 章（免费 1 / VIP 0）")
        self.assertEqual(res["pipelines"]["instances"], 1, "书中有付费章 + 已登录 → 仍会构造流水线")
        self.assertEqual(res["pipelines"]["decode_many_calls"], [])

    # ------------------------------------------------------------ 场景 F（请求失败）
    def test_a09_scenario_f_read_error_excluded(self):
        """A9-F 1 free、2 read 抛异常(error)、3 denied、4 vip → error 章不写入、计入「请求失败 1」，其余正常。"""
        res = self._run("F")
        sections, names = self._assert_common(res)
        out_text, report, log = res["out_text"], res["report"], res["log"]
        self.assertEqual(res["book"]["kinds"], ["free", "error", "denied", "vip"])
        r2 = report["章节"][1]
        self.assertEqual(r2["状态"], "error", f"cid=2 应为 error: {r2}")
        self.assertEqual(r2["判定"], "不可抓取")
        self.assertEqual(r2["状态说明"], "请求失败")
        self.assertIn("请求失败", r2["原因"])
        self.assertIn("mock 网络异常", r2["原因"])
        self.assertNotIn(names[1], out_text)
        self.assertNotIn("请求失败", sections[names[0]])
        self.assertIn(f"【模拟VIP解密正文】cid=4 ", sections[names[3]])
        self.assertEqual(report["汇总"]["不可抓取"], {"总数": 2, "无权限": 1, "请求失败": 1})
        self.assertRegex(log, r"完成：写入 2 章（免费 1 / VIP 1）")

    # ------------------------------------------------------------ 场景 G（解密失败）
    def test_a09_scenario_g_vip_decode_failure_marked(self):
        """A9-G 全 vip 但第 2 章解密失败（decode_many 不返回、decode 回退抛异常）→ 输出该章占位提示、不计入 VIP 计数。"""
        res = self._run("C", fail_decode_cids={2}, tag="a09_G")
        out_text, log, report = res["out_text"], res["log"], res["report"]
        names = [c["chapterName"] for c in res["book"]["chapters"]]
        self.assertEqual(report["汇总"]["可抓取"], {"总数": 6, "免费章": 0, "有权限VIP章": 6})
        self.assertEqual(res["pipelines"]["decode_many_calls"], [[(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6)]])
        self.assertEqual(res["pipelines"]["decode_calls"], [2], "批量失败的章应回退单章 decode() 一次")
        self.assertIn("【第 2 章解密失败：mock 解密失败（cid=2）】", out_text, "解密失败章应写入明显占位提示")
        self.assertNotIn("【模拟VIP解密正文】cid=2 ", out_text)
        for cid in (1, 3, 4, 5, 6):
            self.assertIn(f"【模拟VIP解密正文】cid={cid} ", out_text)
        self.assertNotIn(names[1] + "\n\n【模拟VIP解密正文】", out_text)
        self.assertRegex(log, r"完成：写入 6 章（免费 0 / VIP 5）")
        self.assertIn("批量解密完成 5/6 章", log)


class TestDownloadFlow(unittest.TestCase):
    """单线程固定通知顺序，保留真实预检、报告和暂存发布。"""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(H.patched_out_dirs(patch_main=False))
        stack.enter_context(H.mock_download_env(tmp))
        check = partial(pre.precheck_book, workers=1, sleep=0)
        stack.enter_context(patch.object(pre, "precheck_book", check))
        self.events, self.logs = [], []
        stack.enter_context(patch.multiple(main, THREADS=1, _log=self.logs.append))
        self.close = stack.enter_context(patch.object(H.FakePipeline, "close", create=True))
        self.folder = Path(tmp)
        self.client = H.build_mock_book("A")["client"]
        self.book = self.folder / f"{self.client.title}.txt"
        self.report = self.folder / f"{self.client.title}_预检.json"

    def download(self, limit=0):
        return main.download_book(self.client, self.client.bid, "候选书名", limit, notify=self.events.append)

    @staticmethod
    def progress(stage, total):
        return [("progress", (i, total, stage)) for i in range(1, total + 1)]

    def assert_aborted(self):
        self.close.assert_called_once_with()
        self.assertFalse(any(line.startswith(("完成：", "部分完成：")) for line in self.logs))
        self.assertFalse(any(kind == "partial" for kind, _ in self.events))

    def test_limit_order_and_published_paths(self):
        self.book.write_bytes(b"old")
        self.report.write_bytes(b"{}")
        path = self.download(5)
        bid = self.client.bid
        self.assertEqual(self.client.calls, [("detail", bid), ("chapters", bid), ("homepage",)]
                         + [("read", i) for i in range(1, 6)])
        report = self.folder / f"{self.report.stem} (2).json"
        self.assertEqual(self.events, self.progress("预检 ", 5) + [("report", str(report))] + self.progress("下载 ", 5))
        self.assertEqual(path, str(self.folder / f"{self.book.stem} (2).txt"))
        self.assertEqual(self.book.read_bytes(), b"old")
        self.assertEqual(self.report.read_bytes(), b"{}")
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["总章数"], 5)
        self.assertIn("本次下载 5 章", Path(path).read_text(encoding="utf-8"))
        self.assertEqual([s for s in self.logs if s.startswith("完成：")],
                         [f"完成：写入 5 章（免费 3 / VIP 2） -> {path}"])
        self.close.assert_called_once_with()

    def test_partial_combines_precheck_and_execution_errors_once(self):
        self.client = H.build_mock_book("F")["client"]
        self.client.mock_decode_fail_cids = {4}
        path = self.download()
        report = self.folder / f"{self.client.title}_预检.json"
        self.assertEqual(self.events, self.progress("预检 ", 4) + [("report", str(report))]
                         + self.progress("下载 ", 2) + [("partial", 2)])
        self.assertIn("部分完成：写入 2 章（免费 1 / VIP 0） -> " + path, self.logs)
        self.assertFalse(any(line.startswith("完成：") for line in self.logs))
        self.assertEqual(H.FakePipeline.instances[0].decode_calls, [4])
        self.close.assert_called_once_with()

    def test_empty_catalog_and_invalid_limit_stop_before_precheck(self):
        with self.assertRaises(TypeError):
            self.download("bad")
        with patch.object(self.client, "chapters", return_value=[]), self.assertRaisesRegex(RuntimeError, "目录为空"):
            self.download()
        self.assertEqual(self.events, [])
        self.assertEqual(H.FakePipeline.instances, [])
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertFalse(any(call[0] == "read" for call in self.client.calls))

    def test_empty_plan_still_reports(self):
        chapter, data = H.make_chapter("denied", 7)
        self.client = H.MockClient(self.client.title, "9", [chapter], {7: data})
        with self.assertRaisesRegex(RuntimeError, "没有可下载的章节"):
            self.download()
        self.assertEqual(self.events, self.progress("预检 ", 1) + [("report", str(self.report))])
        self.assertEqual(list(self.folder.iterdir()), [self.report])
        self.assert_aborted()

    def test_report_failure_stops_before_writing(self):
        with patch.object(pre, "save_report", side_effect=OSError("报告失败")) as save:
            with self.assertRaisesRegex(OSError, "报告失败"):
                self.download(5)
        save.assert_called_once()
        self.assertEqual(self.events, self.progress("预检 ", 5))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assert_aborted()

    def test_batch_exception_preserves_contiguous_prefix(self):
        with patch.object(H.FakePipeline, "decode_many", side_effect=RuntimeError("批处理异常")) as batch:
            with self.assertRaisesRegex(RuntimeError, "批处理异常"):
                self.download(5)
        batch.assert_called_once()
        self.assertEqual(self.events[-1], ("progress", (3, 5, "下载 ")))
        self.assertFalse(self.book.exists())
        part, = self.folder.glob("*.part")
        self.assertIn("第3章免费正文", part.read_text(encoding="utf-8"))
        self.assert_aborted()

    def test_progress_callback_error_reaches_caller(self):
        failure = RuntimeError("通知失败")

        def notify(event):
            self.events.append(event)
            if event == ("progress", (1, 1, "下载 ")):
                raise failure

        with self.assertRaises(RuntimeError) as caught:
            main.download_book(self.client, self.client.bid, "候选书名", 1, notify=notify)
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.events, self.progress("预检 ", 1) + [("report", str(self.report))]
                         + self.progress("下载 ", 1))
        self.assertFalse(self.book.exists())
        self.assert_aborted()

    def test_publish_failure_after_full_progress_is_not_success(self):
        self.book.write_bytes(b"old")
        publish = output._publish

        def fail_txt(source, target):
            if target == self.book:
                raise PermissionError("发布失败")
            return publish(source, target)

        with patch.object(output, "_publish", fail_txt), self.assertRaisesRegex(PermissionError, "发布失败"):
            self.download(5)
        self.assertEqual(self.events, self.progress("预检 ", 5) + [("report", str(self.report))]
                         + self.progress("下载 ", 5))
        self.assertEqual(self.book.read_bytes(), b"old")
        self.assertEqual(list(self.folder.glob("*.txt")), [self.book])
        part, = self.folder.glob("*.part")
        self.assertIn("第5章 模拟章节5", part.read_text(encoding="utf-8"))
        self.assert_aborted()


if __name__ == "__main__":
    unittest.main(verbosity=2)
