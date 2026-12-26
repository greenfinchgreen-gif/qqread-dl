# -*- coding: utf-8 -*-
"""A8：权限判定矩阵（mock 数据驱动 qqread_vip.chapter_rights）。

对照 docs/接口文档-书架与已购章.md §4.2 的判定表逐行核对，并对全部 36 种字段组合
（chapterVipFlag × authStatus × encrypt × fontEncrypt）做穷举，标出：
  * 与文档一致组合；
  * 文档未列出的组合（文档缺口）；
  * 两个已知逻辑洞（D1：auth=1 但 encrypt=False 被判 denied；D2：vipFlag=0/auth=0 未加密被判 free）。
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
    (0, 0, False, False, "free", "§4.2 行6：已知逻辑洞 D2（authStatus=0 但 vipFlag=0 未加密 → 判 free）"),
    (0, 0, True, False, "denied", "§4.2 行7：vipFlag=0 但加密 → denied"),
    (0, 0, True, True, "denied", "§4.2 行7：vipFlag=0 但加密 → denied（fontEncrypt any）"),
    (None, 0, False, False, "free", "§4.2 行8：已知逻辑洞（缺 vipFlag + authStatus=0 未加密 → free）"),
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
    (0, 0, False, True): "free",        # D2 同分支（vipFlag=0, auth=0, 未加密, 只有 fontEncrypt=true）
    (None, 0, False, True): "free",     # D2 同分支（缺 vipFlag）
    (None, 1, False, False): "free",    # ⚠ 缺 vipFlag + authStatus=1 + 未加密 → 被判免费（第三处洞）
    (None, 1, False, True): "free",     # 同上（fontEncrypt 不影响）
    (0, None, False, False): "free",    # ⚠ vipFlag=0 + authStatus 缺失 + 未加密 → 被判免费（第四处洞）
    (0, None, False, True): "free",     # 同上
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
        """A8 文档 §4.2 表格逐行核对（21 个具体组合）：返回 (状态, 说明)，状态与文档一致。"""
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
        """缺陷 D1（特征化）：chapterVipFlag=1, authStatus=1, encrypt=False → 被判 denied，说明仍写「无权限」。"""
        for font in (False, True):
            state, why = vip.chapter_rights(_data(1, 1, False, font, content="<p>已购正文明文</p>"))
            self.assertEqual(state, "denied", f"当前实现应把该组合判 denied（缺陷 D1）: {state} {why}")
            self.assertIn("无权限（authStatus=1", why, f"判定说明自相矛盾（authStatus=1 却称无权限）: {why}")
            self.assertIn("试读", why)

    def test_a08_known_hole_d2_zero_flag_zero_auth_trial_judged_free(self):
        """缺陷 D2（特征化）：chapterVipFlag=0, authStatus=0, encrypt=False（203 字试读）→ 被判 free，试读会被当正文。"""
        for ctype in (0, None):
            state, why = vip.chapter_rights(_data(ctype, 0, False, False, content=TRIAL))
            self.assertEqual(state, "free", f"当前实现应把 {(ctype, 0, False)} 判 free（缺陷 D2）: {state} {why}")
            self.assertEqual(why, "免费章")
            # 这两处输入同样落入 D2 分支
            self.assertEqual(vip.chapter_rights(_data(ctype, 0, False, True, content=TRIAL))[0], "free")

    def test_a08_extra_hole_missing_flag_with_auth1_or_missing_auth_judged_free(self):
        """缺陷 D2 家族（特征化）：缺 chapterVipFlag/authStatus 但未加密时同样被判 free（文档 §4.2 未列）。"""
        for ctype, auth in ((None, 1), (0, None)):
            state, why = vip.chapter_rights(_data(ctype, auth, False, False, content=TRIAL))
            self.assertEqual(state, "free", f"({ctype}, {auth}, False) 当前应判 free（D2 家族缺陷）: {state} {why}")

    def test_a08_full_sweep_matches_classification(self):
        """A8 穷举全部 36 种组合：已文档化组合与 §4.2 一致；未文档化组合恰为 15 种且状态与清单一致。"""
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
                "D2": "(chapterVipFlag=0/None, authStatus=0, encrypt=False) → free",
                "D2_family": "(chapterVipFlag=None, authStatus=1, encrypt=False) / (0, None, False) → free",
            },
            "documented_rows": [r for r in rows if r["文档"] == "documented"],
            "undocumented_rows": [r for r in rows if r["文档"] == "undocumented"],
        })
        self.assertEqual(missing, [], f"穷举出现未分类组合: {missing}")
        self.assertEqual(mismatched, [], f"以下组合与预期不符: {mismatched}")
        self.assertEqual((n_doc, n_undoc), (21, 15), f"分类计数异常: documented={n_doc}, undocumented={n_undoc}")

    def test_a08_edge_inputs_never_crash(self):
        """A8 边界输入：空/None/非 dict/缺字段结构 → 一律不得判 free（除文档已列的 D2 家族），更不得抛异常。"""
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
