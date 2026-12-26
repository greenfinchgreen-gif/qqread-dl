# -*- coding: utf-8 -*-
"""A1–A5：匿名（无凭据）状态下书架页 / 书架接口 / 账号接口 / 目录 / 正文的基线测试。"""
from __future__ import annotations

import json
import unittest

import helpers as H

import qqread_vip as vip

BID = H.BOOK_BID_JIANLAI  # 剑来


class TestAnonymousWeb(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        H.clear_proxy_env()
        cls.client = vip.Client()  # 显式匿名：不带任何 Cookie

    # ------------------------------------------------------------ A1
    def test_a01_bookshelf_page_anonymous(self):
        """A1 匿名打开 https://book.qq.com/book-shelf：HTTP 200、正文含「空空如也」、导航含「登录」、isLogin==false。"""
        raw = self.client.get_text("https://book.qq.com/book-shelf")
        raw_ok = {
            "len": len(raw),
            "has_login_word": "登录" in raw,
            "has_register_word": "注册" in raw,
            "has_nuxt": "__NUXT__" in raw,
            "has_empty_state_in_raw_html": "空空如也" in raw,
        }
        H.save_text("a01_raw_bookshelf.html", raw)

        try:
            r = H.render_page("https://book.qq.com/book-shelf", wait_ms=4000)
        except H.PlaywrightUnavailable as e:
            H.save_json("a01_summary.json", {"raw": raw_ok, "playwright": f"SKIP: {e}"})
            raise unittest.SkipTest(f"阻塞：Playwright 不可用（{e}）")

        body = r["body_text"]
        nav_probe = body[:200]
        checks = {
            "http_status": r["status"],
            "body_has_empty": "空空如也" in body,
            "body_has_slogan": "赶快用好书塞满书架" in body,
            "body_has_go_find_book": "去找书" in body,
            "nav_has_login": "登录" in nav_probe,
            "nav_has_register": "注册" in nav_probe,
            "body_has_login_register_bar": ("登录" in body and "注册" in body),
            "is_login": r["is_login"],
        }
        H.save_json("a01_summary.json", {"raw": raw_ok, "rendered": {k: v for k, v in r.items() if k != "body_text"},
                                         "checks": checks, "body_head": body[:600]})
        H.save_text("a01_rendered_body.txt", body)

        self.assertEqual(raw_ok["len"] > 5000, True, f"HTTP GET 书架页过短: {raw_ok}")
        self.assertTrue(raw_ok["has_nuxt"] and raw_ok["has_login_word"] and raw_ok["has_register_word"],
                        f"原始 HTML 缺少预期标记: {raw_ok}")
        self.assertEqual(r["status"], 200, f"书架页 HTTP 状态异常: {r['status']}")
        self.assertTrue(checks["body_has_empty"], f"渲染正文未出现「空空如也」: {body[:300]!r}")
        self.assertTrue(checks["body_has_slogan"], "渲染正文未出现「赶快用好书塞满书架」")
        self.assertTrue(checks["body_has_login_register_bar"], "导航未见「登录 | 注册」")
        self.assertTrue(checks["nav_has_login"] and checks["nav_has_register"],
                        f"页面首部导航未见「登录」「注册」: {nav_probe!r}")
        self.assertIs(r["is_login"], False, f"window.__NUXT__.state.isLogin 应为 false，实际 {r['is_login']!r}")

    # ------------------------------------------------------------ A2
    def test_a02_bookshelf_query_anonymous(self):
        """A2 匿名 GET /api/bookshelf/query?pageNo=1&pageSize=100 → code==-4、msg 含「登陆鉴权失败」、data 为 null。"""
        j = self.client.get_json("bookshelf/query", {"pageNo": 1, "pageSize": 100})
        H.save_json("a02_bookshelf_query_anon.json", j)
        self.assertEqual(j.get("code"), -4, f"匿名书架查询应返回 code=-4，实际: {j}")
        self.assertIsNone(j.get("data"), f"匿名书架查询 data 应为 null，实际: {j.get('data')!r}")
        self.assertIn("登陆鉴权失败", j.get("msg") or "", f"msg 不符: {j.get('msg')!r}")
        self.assertEqual(set(j.keys()), {"code", "data", "msg"}, f"响应顶层键异常: {list(j.keys())}")
        # 附：第 2 页同样 -4（未登录不因页码不同而放行）
        j2 = self.client.get_json("bookshelf/query", {"pageNo": 2, "pageSize": 100})
        self.assertEqual(j2.get("code"), -4, f"匿名第 2 页也应 -4: {j2}")

    # ------------------------------------------------------------ A3
    def test_a03_homepage_and_note_anonymous(self):
        """A3 匿名 GET /api/user/homepage（及书架页一并请求的 /api/user/note）→ code==-4。"""
        home = self.client.get_json("user/homepage")
        note = self.client.get_json("user/note")
        H.save_json("a03_homepage_note_anon.json", {"user/homepage": home, "user/note": note})
        for name, j in (("user/homepage", home), ("user/note", note)):
            self.assertEqual(j.get("code"), -4, f"匿名 {name} 应返回 code=-4，实际: {j}")
            self.assertIn("登陆鉴权失败", j.get("msg") or "", f"{name} msg 不符: {j.get('msg')!r}")
        # Client.homepage() 对匿名响应返回空 dict（不抛异常），download_book 依赖该行为
        self.assertEqual(self.client.homepage(), {}, "匿名 Client.homepage() 应返回空 dict")

    # ------------------------------------------------------------ A4
    def test_a04_chapters_catalog_anonymous(self):
        """A4 匿名 GET /api/book/detail/chapters?bid=22261199 → 1396 章；含 purchased 字段且全 0；free==1 共 30 章。"""
        jp = self.client.get_json("book/detail/chapters", {"bid": BID})
        self.assertEqual(jp.get("code"), 0, f"目录接口应 code=0: {jp.get('code')} {jp.get('msg')}")
        chapters = jp.get("data") or []
        self.assertIsInstance(chapters, list, "目录 data 应为数组")

        req_fields = ("cid", "chapterName", "free", "purchased", "publishTime")
        missing = [c.get("cid") for c in chapters if not set(req_fields).issubset(c.keys())]
        free_cids = [int(c["cid"]) for c in chapters if c.get("free") == 1]
        vip_cids = [int(c["cid"]) for c in chapters if c.get("free") != 1]
        purchased_vals = sorted({c.get("purchased") for c in chapters}, key=str)
        purchased_ones = [int(c["cid"]) for c in chapters if c.get("purchased") == 1]
        cid_sorted = [int(c["cid"]) for c in chapters] == sorted(int(c["cid"]) for c in chapters)

        summary = {
            "bid": BID, "code": jp.get("code"), "总章数": len(chapters),
            "缺字段章数": len(missing), "free==1章数": len(free_cids), "VIP/付费章数": len(vip_cids),
            "free==1且cid连续从1开始": free_cids == list(range(1, len(free_cids) + 1)),
            "free cid 范围": [min(free_cids) if free_cids else None, max(free_cids) if free_cids else None],
            "purchased 取值集合": purchased_vals, "purchased==1章数": len(purchased_ones),
            "cid 升序": cid_sorted,
            "抽样": [chapters[0], chapters[29], chapters[30], chapters[-1]],
        }
        H.save_json("a04_catalog_summary.json", summary)

        self.assertEqual(len(chapters), 1396, f"《剑来》目录章数应为 1396，实际 {len(chapters)}")
        self.assertEqual(missing, [], f"以下章节缺字段 {req_fields}: {missing[:10]}")
        self.assertEqual(purchased_vals, [0], f"匿名目录 purchased 应全为 0，实际取值集合 {purchased_vals}")
        self.assertEqual(len(free_cids), 30, f"free==1 章数应为 30，实际 {len(free_cids)}")
        self.assertEqual(free_cids, list(range(1, 31)), f"免费章应为 cid 1..30，实际 {free_cids[:5]}…{free_cids[-5:]}")
        self.assertTrue(cid_sorted, "目录 cid 未按升序返回")
        self.assertEqual(int(chapters[30]["cid"]), 31)
        self.assertEqual(chapters[30].get("free"), 0, "cid=31 应为付费章")
        self.assertEqual(chapters[30].get("purchased"), 0, "匿名 cid=31 purchased 应为 0")

    # ------------------------------------------------------------ A5
    def test_a05_read_free_and_denied_anonymous(self):
        """A5 匿名 book/read：cid=1 → 免费明文；cid=31 → 无权限 203 字试读。"""
        d1 = self.client.read(BID, 1)
        d31 = self.client.read(BID, 31)
        c1 = d1.get("content") or ""
        c31 = d31.get("content") or ""
        st1, why1 = vip.chapter_rights(d1)
        st31, why31 = vip.chapter_rights(d31)

        def brief(d, content_len, state, why):
            keys = ("chapterVipFlag", "authStatus", "encrypt", "fontEncrypt", "chapterPrice",
                    "buyType", "loginStatus", "memberType", "userCoins", "userTickets",
                    "onlyMonthRead", "totalWords", "chapterTitle", "cid", "ccid", "cbid")
            return {"fields": {k: d.get(k) for k in keys}, "content_len": content_len,
                    "content_head": "", "state": state, "why": why}

        summary = {
            "bid": BID,
            "cid1": brief(d1, len(c1), st1, why1),
            "cid31": brief(d31, len(c31), st31, why31),
            "cid31_contains_trial_word": "试读" in c31,
            "cid31_data_keys": list(d31.keys()),
            "cid1_data_keys": list(d1.keys()),
        }
        summary["cid1"]["content_head"] = c1[:120]
        summary["cid31"]["content_head"] = c31[:120]
        H.save_json("a05_read_summary.json", summary)

        # cid=1 免费章
        self.assertEqual(d1.get("chapterVipFlag"), 0, f"cid=1 chapterVipFlag 应为 0: {d1.get('chapterVipFlag')!r}")
        self.assertEqual(d1.get("authStatus"), 1, f"cid=1 authStatus 应为 1: {d1.get('authStatus')!r}")
        self.assertIs(d1.get("encrypt"), False, f"cid=1 encrypt 应为 false: {d1.get('encrypt')!r}")
        self.assertEqual(len(c1), 3169, f"cid=1 正文字符数应为 3169，实际 {len(c1)}")
        self.assertNotEqual(len(c1), 203, "cid=1 不应是 203 字试读")
        self.assertEqual(st1, "free", f"chapter_rights(cid=1) 应为 free，实际 {st1}（{why1}）")

        # cid=31 未购 VIP 章
        self.assertEqual(d31.get("chapterVipFlag"), 1, f"cid=31 chapterVipFlag 应为 1: {d31.get('chapterVipFlag')!r}")
        self.assertEqual(d31.get("authStatus"), 0, f"cid=31 authStatus 应为 0: {d31.get('authStatus')!r}")
        self.assertIs(d31.get("encrypt"), False, f"cid=31 encrypt 应为 false: {d31.get('encrypt')!r}")
        self.assertEqual(len(c31), 203, f"cid=31 应为 203 字试读，实际 {len(c31)}")
        self.assertEqual(d31.get("chapterPrice"), 18, f"cid=31 chapterPrice 应为 18: {d31.get('chapterPrice')!r}")
        self.assertEqual(d31.get("buyType"), 1, f"cid=31 buyType 应为 1: {d31.get('buyType')!r}")
        self.assertEqual(st31, "denied", f"chapter_rights(cid=31) 应为 denied，实际 {st31}（{why31}）")
        self.assertIn("203", why31, f"denied 说明应提示试读长度: {why31}")
        self.assertNotEqual(c1, c31)


if __name__ == "__main__":
    unittest.main(verbosity=2)
