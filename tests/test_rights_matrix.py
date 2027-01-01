# -*- coding: utf-8 -*-
"""A8：权限判定矩阵（mock 数据驱动 qqread_vip.chapter_rights）。

对照本文件的 DOC_ROWS 判定表逐行核对，并对全部 36 种字段组合
（chapterVipFlag × authStatus × encrypt × fontEncrypt）做穷举，标出：
  * 与文档一致组合；
  * 文档未列出的组合（文档缺口）；
  * D1 保持拒绝，D2 回归验证无权限或缺字段的试读不会被判免费。
"""
from __future__ import annotations

import itertools
import unittest

import helpers as H

import qqread_vip as vip

TRIAL = ("试读片段：这是无权限章节的试读内容，正式订阅或购买后可阅读全文。" * 10)[:203]


def _data(ctype, auth, enc, font, content=TRIAL):
    return {"chapterVipFlag": ctype, "authStatus": auth, "encrypt": enc,
            "fontEncrypt": font, "content": content}


# 文档 §4.2 判定表的逐项展开（chapterVipFlag, authStatus, encrypt, fontEncrypt, 预期状态, 说明）
DOC_ROWS = [
    (0, 1, False, False, "free", "§4.2 行1：免费章明文"),
    (0, 1, False, True, "free", "§4.2 行1：免费章明文（fontEncrypt=any）"),
    (1, 1, True, True, "vip", "§4.2 行2：有权限 Fock 解密 + 字体还原"),
    (1, 1, True, False, "vip", "§4.2 行3：有权限 仅 Fock 解密"),
    (1, 1, False, False, "denied", "§4.2 行4：已知逻辑洞 D1（authStatus=1 但 encrypt=false → 判无权限）"),
    (1, 0, False, False, "denied", "§4.2 行5：无权限，203 字试读"),
    (1, 0, False, True, "denied", "§4.2 行5：无权限（fontEncrypt any）"),
    (1, 0, True, False, "denied", "§4.2 行5：无权限（encrypt=false 或 true 均 denied）"),
    (1, 0, True, True, "denied", "§4.2 行5：无权限（encrypt=true 亦 denied）"),
    (0, 0, False, False, "denied", "§4.2 行6：D2 回归，免费标志不能覆盖明确拒绝"),
    (0, 0, True, False, "denied", "§4.2 行7：vipFlag=0 但加密 → denied"),
    (0, 0, True, True, "denied", "§4.2 行7：vipFlag=0 但加密 → denied（fontEncrypt any）"),
    (None, 0, False, False, "denied", "§4.2 行8：D2 回归，缺 vipFlag 且 authStatus=0"),
    (None, 1, True, False, "vip", "§4.2 行9：缺 vipFlag + auth=1 + encrypt=true → vip"),
    (None, 1, True, True, "vip", "§4.2 行9：缺 vipFlag + auth=1 + encrypt=true → vip（font any）"),
    (1, None, True, False, "denied", "§4.2 行10：authStatus 缺失 → denied"),
    (1, None, True, True, "denied", "§4.2 行10：authStatus 缺失 → denied"),
    (None, None, False, False, "denied", "§4.2 行11：响应缺字段 → denied"),
    (None, None, True, False, "denied", "§4.2 行11：响应缺字段 → denied"),
    (None, None, False, True, "denied", "§4.2 行11：响应缺字段 → denied"),
    (None, None, True, True, "denied", "§4.2 行11：响应缺字段 → denied"),
]

# 文档未列出、但穷举会出现的组合（当前实现的实际判定；仅作特征化记录，代码改动时需同步更新文档）
UNDOCUMENTED = {
    (0, 0, False, True): "denied",
    (None, 0, False, True): "denied",
    (None, 1, False, False): "denied",
    (None, 1, False, True): "denied",
    (0, None, False, False): "denied",
    (0, None, False, True): "denied",
    (0, 1, True, False): "vip",         # vipFlag=0 但 auth=1 且加密 → 走 vip 分支
    (0, 1, True, True): "vip",          # 同上（字体还原）
    (0, None, True, False): "denied",   # 状态不明
    (0, None, True, True): "denied",    # 状态不明
    (1, 1, False, True): "denied",      # D1 同分支（vipFlag=1, auth=1, 未加密, fontEncrypt=true）
    (1, None, False, False): "denied",  # vipFlag=1 + authStatus 缺失 + 未加密 → 无权限（authStatus=None）
    (1, None, False, True): "denied",   # 同上
    (None, 0, True, False): "denied",   # 缺 vipFlag + authStatus=0 + 加密 → 无权限（按 authStatus=0 判）
    (None, 0, True, True): "denied",    # 同上
}

DOCUMENTED = {(r[0], r[1], r[2], r[3]): r[4] for r in DOC_ROWS}


def _sweep():
    rows = []
    for ctype, auth, enc, font in itertools.product([None, 0, 1], [None, 0, 1], [False, True], [False, True]):
        key = (ctype, auth, enc, font)
        state, why = vip.chapter_rights(_data(ctype, auth, enc, font))
        if key in DOCUMENTED:
            kind, expected = "documented", DOCUMENTED[key]
        elif key in UNDOCUMENTED:
            kind, expected = "undocumented", UNDOCUMENTED[key]
        else:
            kind, expected = "missing", None
        rows.append({
            "chapterVipFlag": ctype, "authStatus": auth, "encrypt": enc, "fontEncrypt": font,
            "state": state, "why": why, "文档": kind, "expected": expected, "match": state == expected,
        })
    return rows


class TestRightsMatrix(unittest.TestCase):
    maxDiff = None

    def test_a08_documented_matrix_rows(self):
        """A8 逐行核对 §4.2 的 21 个组合，D2 使用修正后的预期。"""
        for ctype, auth, enc, font, expected, note in DOC_ROWS:
            with self.subTest(ctype=ctype, auth=auth, enc=enc, font=font):
                d = _data(ctype, auth, enc, font)
                res = vip.chapter_rights(d)
                self.assertIsInstance(res, tuple, f"返回值应为 (状态, 说明): {res!r}")
                self.assertEqual(len(res), 2, f"返回值应为二元组: {res!r}")
                state, why = res
                self.assertIn(state, ("free", "vip", "denied"), f"状态取值非法: {state!r}")
                self.assertTrue(isinstance(why, str) and why.strip(), f"说明不应为空: {why!r}")
                self.assertEqual(state, expected, f"[{note}] 输入 {(ctype, auth, enc, font)} → 期望 {expected}，实际 {state}（{why}）")

    def test_a08_known_hole_d1_auth1_without_encrypt_judged_denied(self):
        """D1：缺乏证据的响应继续拒绝，说明中不声称它是试读。"""
        for font in (False, True):
            state, why = vip.chapter_rights(_data(1, 1, False, font, content="<p>已购正文明文</p>"))
            self.assertEqual(state, "denied", f"当前实现应把该组合判 denied（缺陷 D1）: {state} {why}")
            self.assertIn("状态不明", why)
            self.assertNotIn("试读", why)

    def test_a08_d2_trial_denied(self):
        """D2 回归：明确拒绝时，免费标志和未加密均不应让试读进入正文。"""
        for ctype, font in itertools.product((0, None), (False, True)):
            with self.subTest(ctype=ctype, font=font):
                state, why = vip.chapter_rights(_data(ctype, 0, False, font))
                self.assertEqual(state, "denied", why)

    def test_a08_free_requires_explicit_flags(self):
        """免费章必须明确给出三个字段，避免 Python 将缺值、空容器或布尔值当作数字。"""
        for enc in (False, 0):
            self.assertEqual(vip.chapter_rights(_data(0, 1, enc, False))[0], "free")
        for key, invalid in {
            "chapterVipFlag": (None, 2, "0", False, 0.0),
            "authStatus": (None, 2, "1", True, 1.0),
            "encrypt": (None, "", [], {}, 0.0),
        }.items():
            data = _data(0, 1, False, False)
            del data[key]
            with self.subTest(missing=key):
                self.assertEqual(vip.chapter_rights(data)[0], "denied")
            for value in invalid:
                with self.subTest(key=key, value=value):
                    self.assertEqual(vip.chapter_rights({**data, key: value})[0], "denied")

    def test_a08_full_sweep_matches_classification(self):
        """A8 穷举全部 36 种组合，校验修正后的 21 个文档组合及另 15 种组合。"""
        rows = _sweep()
        H.save_json("a08_matrix_full.json", rows)
        mismatched = [r for r in rows if not r["match"]]
        missing = [r for r in rows if r["文档"] == "missing"]
        n_doc = sum(1 for r in rows if r["文档"] == "documented")
        n_undoc = sum(1 for r in rows if r["文档"] == "undocumented")
        H.save_json("a08_summary.json", {
            "total_combinations": len(rows), "documented": n_doc, "undocumented": n_undoc,
            "missing": len(missing), "mismatched": len(mismatched),
            "doc_rows_count": len(DOC_ROWS),
            "holes": {
                "D1": "(chapterVipFlag=1, authStatus=1, encrypt=False) → denied",
                "D2": "已修复：免费标志不覆盖 authStatus=0，试读拒绝写入",
                "D2_family": "已修复：免费判定需要三个明确字段",
            },
            "documented_rows": [r for r in rows if r["文档"] == "documented"],
            "undocumented_rows": [r for r in rows if r["文档"] == "undocumented"],
        })
        self.assertEqual(missing, [], f"穷举出现未分类组合: {missing}")
        self.assertEqual(mismatched, [], f"以下组合与预期不符: {mismatched}")
        self.assertEqual((n_doc, n_undoc), (21, 15), f"分类计数异常: documented={n_doc}, undocumented={n_undoc}")

    def test_a08_edge_inputs_never_crash(self):
        """A8 边界输入：空/None/非 dict/缺字段结构 → 一律不得判 free，更不得抛异常。"""
        cases = [
            ({}, "denied"), (None, "denied"), ([], "denied"), ("", "denied"), (0, "denied"),
            ({"encrypt": True}, "denied"),
            ({"content": "abc"}, "denied"),
            ({"chapterVipFlag": 1}, "denied"),
            ({"chapterVipFlag": 1, "authStatus": 1, "encrypt": True, "content": "x"}, "vip"),
            ({"chapterVipFlag": 1, "authStatus": 0, "content": None}, "denied"),
            ({"chapterVipFlag": 1, "authStatus": 1, "encrypt": False, "content": ""}, "denied"),
        ]
        out = []
        for data, expected in cases:
            state, why = vip.chapter_rights(data)
            out.append({"input": repr(data)[:80], "state": state, "why": why})
            self.assertEqual(state, expected, f"输入 {data!r} → 期望 {expected}，实际 {state}（{why}）")
            self.assertTrue(why.strip())
        # 说明文字里带上试读长度（content 缺失时 0 字）
        state, why = vip.chapter_rights({"chapterVipFlag": 1, "authStatus": 0})
        self.assertIn("试读 0 字", why, f"缺 content 时说明应显示 0 字: {why}")
        H.save_json("a08_edge_inputs.json", out)

    def test_a08_vip_description_names_required_layers(self):
        """A8 vip 说明区分「仅 Fock」与「Fock+字体反爬」。"""
        s1, w1 = vip.chapter_rights(_data(1, 1, True, False, content="x"))
        s2, w2 = vip.chapter_rights(_data(1, 1, True, True, content="x"))
        self.assertEqual((s1, s2), ("vip", "vip"))
        self.assertIn("Fock", w1)
        self.assertNotIn("字体反爬", w1, f"fontEncrypt=false 不应提示字体反爬: {w1}")
        self.assertIn("Fock+字体反爬", w2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
