# -*- coding: utf-8 -*-
"""B 类（登录后）核心逻辑的离线单元测试：用假的书架接口响应验证翻页合并、目录统计、重点书挑选、
预检范围、输出分章等纯函数——不需要登录即可运行，保证扫码后 B 类「一键可跑」且逻辑已先被验证。"""
from __future__ import annotations

import unittest

import helpers as H


class FakeShelfClient:
    """只实现 get_json：按 pageNo 返回预置响应，可模拟鉴权失败。"""

    def __init__(self, pages: list[dict], fail_page: int | None = None):
        self.pages = pages
        self.fail_page = fail_page
        self.calls: list[tuple] = []

    def get_json(self, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        self.calls.append((path, params))
        page = int(params.get("pageNo", 1))
        if self.fail_page == page:
            return {"code": -4, "data": None, "msg": "登陆鉴权失败"}
        return self.pages[page - 1]


def _page(top: list[dict], book: list[dict], has_next: bool, code: int = 0) -> dict:
    return {"code": code, "msg": "", "data": {"topBookList": top, "bookList": book, "hasNext": has_next}}


def _b(bid, title, author="作者", last_read=0, last_ch=100):
    return {"bid": bid, "title": title, "author": author, "lastReadChapterId": last_read,
            "lastChapterId": last_ch, "centerAuthorId": 7, "topFlag": 0}


class TestFetchAllBookshelf(unittest.TestCase):
    maxDiff = None

    def test_single_page_merges_top_and_book_list(self):
        c = FakeShelfClient([_page([_b("1", "置顶书")], [_b("2", "书二"), _b("3", "书三")], False)])
        res = H.fetch_all_bookshelf(c)
        self.assertEqual([b["bid"] for b in res["books"]], ["1", "2", "3"], "应按 topBookList + bookList 顺序合并")
        self.assertEqual(len(res["pages"]), 1)
        self.assertEqual(res["pages"][0]["topBookList"], 1)
        self.assertEqual(res["pages"][0]["bookList"], 2)
        self.assertEqual(res["stopped_reason"], "hasNext=false")
        self.assertTrue(res["has_next_stop"])
        self.assertEqual(res["data_keys"], ["topBookList", "bookList", "hasNext"])
        self.assertEqual(c.calls, [("bookshelf/query", {"pageNo": 1, "pageSize": 100})])

    def test_multi_page_continues_until_has_next_false(self):
        pages = [
            _page([_b("1", "甲")], [_b("2", "乙"), _b("3", "丙")], True),
            _page([], [_b("4", "丁"), _b("5", "戊")], True),
            _page([], [_b("6", "己")], False),
        ]
        c = FakeShelfClient(pages)
        res = H.fetch_all_bookshelf(c)
        self.assertEqual([b["bid"] for b in res["books"]], ["1", "2", "3", "4", "5", "6"])
        self.assertEqual([p["pageNo"] for p in res["pages"]], [1, 2, 3])
        self.assertEqual([p["new_books"] for p in res["pages"]], [3, 2, 1])
        self.assertEqual([p["hasNext"] for p in res["pages"]], [True, True, False])
        self.assertEqual(res["stopped_reason"], "hasNext=false")
        self.assertEqual([p["pageNo"] for _, p in c.calls], [1, 2, 3], "第 3 页 hasNext=false 后不应再请求第 4 页")

    def test_dedupes_same_bid_across_top_book_and_pages(self):
        pages = [
            _page([_b("1", "置顶")], [_b("1", "置顶"), _b("2", "乙")], True),
            _page([_b("2", "乙")], [_b("2", "乙"), _b("3", "丙")], False),
        ]
        res = H.fetch_all_bookshelf(FakeShelfClient(pages))
        self.assertEqual([b["bid"] for b in res["books"]], ["1", "2", "3"], "重复 bid 只保留首次出现")
        self.assertEqual([p["new_books"] for p in res["pages"]], [2, 1])

    def test_numeric_and_string_bid_dedupe_together(self):
        pages = [_page([_b(123, "数字bid")], [{"bid": "123", "title": "字符串bid"}, _b(456, "另一本")], False)]
        res = H.fetch_all_bookshelf(FakeShelfClient(pages))
        self.assertEqual(len(res["books"]), 2, "bid 123 与 '123' 应视为同一本")
        self.assertEqual(res["books"][0]["title"], "数字bid")

    def test_auth_failure_raises_with_code_and_msg(self):
        pages = [_page([_b("1", "甲")], [], True), _page([], [], False)]
        c = FakeShelfClient(pages, fail_page=2)
        with self.assertRaises(RuntimeError) as cm:
            H.fetch_all_bookshelf(c)
        msg = str(cm.exception)
        self.assertIn("code=-4", msg)
        self.assertIn("登陆鉴权失败", msg)
        self.assertIn("pageNo=2", msg)

    def test_first_page_auth_failure_raises(self):
        c = FakeShelfClient([], fail_page=1)
        with self.assertRaises(RuntimeError) as cm:
            H.fetch_all_bookshelf(c)
        self.assertIn("code=-4", str(cm.exception))

    def test_has_next_true_but_no_new_books_stops_to_avoid_loop(self):
        pages = [_page([_b("1", "甲")], [_b("2", "乙")], True), _page([_b("1", "甲")], [_b("2", "乙")], True)]
        res = H.fetch_all_bookshelf(FakeShelfClient(pages))
        self.assertEqual(len(res["pages"]), 2, "应在发现重复页后停止")
        self.assertFalse(res["has_next_stop"])
        self.assertIn("防死循环", res["stopped_reason"])
        self.assertEqual(len(res["books"]), 2)

    def test_max_pages_guard(self):
        pages = [_page([], [_b(str(i), f"书{i}")], True) for i in range(1, 10)]
        res = H.fetch_all_bookshelf(FakeShelfClient(pages), max_pages=3)
        self.assertEqual(len(res["pages"]), 3)
        self.assertEqual(len(res["books"]), 3)
        self.assertIn("max_pages=3", res["stopped_reason"])

    def test_empty_shelf(self):
        res = H.fetch_all_bookshelf(FakeShelfClient([_page([], [], False)]))
        self.assertEqual(res["books"], [])
        self.assertEqual(res["stopped_reason"], "hasNext=false")
        self.assertEqual(res["pages"], [{"pageNo": 1, "code": 0, "msg": "", "topBookList": 0, "bookList": 0,
                                         "hasNext": False, "new_books": 0}])

    def test_missing_top_or_book_list_keys_tolerated(self):
        res = H.fetch_all_bookshelf(FakeShelfClient([{"code": 0, "msg": "", "data": {"bookList": [_b("9", "九")], "hasNext": False}}]))
        self.assertEqual([b["bid"] for b in res["books"]], ["9"])
        self.assertEqual(res["pages"][0]["topBookList"], 0)

    def test_page_size_passed_through(self):
        c = FakeShelfClient([_page([], [], False)])
        H.fetch_all_bookshelf(c, page_size=50)
        self.assertEqual(c.calls[0][1], {"pageNo": 1, "pageSize": 50})


class TestCatalogStats(unittest.TestCase):
    def _chapters(self):
        rows = []
        for cid in range(1, 11):
            free = 1 if cid <= 4 else 0
            purchased = 1 if cid in (5, 6, 9) else 0
            rows.append({"cid": cid, "chapterName": f"第{cid}章", "free": free, "purchased": purchased,
                         "publishTime": "2026-01-01 00:00:00"})
        return rows

    def test_counts_free_vip_purchased(self):
        s = H.summarize_catalog(self._chapters())
        self.assertEqual(s["总章数"], 10)
        self.assertEqual(s["免费章"], 4)
        self.assertEqual(s["付费章"], 6)
        self.assertEqual(s["已购章"], 3)
        self.assertEqual(s["已购章cid"], [5, 6, 9])
        self.assertEqual([x["cid"] for x in s["已购章前10"]], [5, 6, 9])
        self.assertEqual(s["已购但free==1(异常)"], [])
        self.assertEqual(s["缺purchased字段章数"], 0)
        self.assertEqual(s["缺free字段章数"], 0)

    def test_purchased_on_free_chapter_flagged_anomalous(self):
        rows = self._chapters()
        rows[0]["purchased"] = 1  # 第 1 章 free==1 又 purchased==1
        s = H.summarize_catalog(rows)
        self.assertEqual(s["已购章"], 4)
        self.assertEqual(s["已购章cid"], [1, 5, 6, 9])
        self.assertEqual(s["已购但free==1(异常)"], [1])

    def test_missing_fields_counted(self):
        rows = [{"cid": 1, "free": 1}, {"cid": 2}]
        s = H.summarize_catalog(rows)
        self.assertEqual(s["缺purchased字段章数"], 2)
        self.assertEqual(s["缺free字段章数"], 1)
        self.assertEqual((s["总章数"], s["免费章"], s["付费章"], s["已购章"]), (2, 1, 1, 0))

    def test_empty_catalog(self):
        s = H.summarize_catalog([])
        self.assertEqual((s["总章数"], s["免费章"], s["付费章"], s["已购章"], s["已购章cid"]), (0, 0, 0, 0, []))


def _stat(bid, purchased, last_read, total=100):
    return {"bid": bid, "title": f"书{bid}", "lastReadChapterId": last_read,
            "目录统计": {"总章数": total, "已购章": purchased}}


class TestPickFocusBooks(unittest.TestCase):
    def test_only_books_with_purchased(self):
        stats = [_stat("1", 0, 50), _stat("2", 0, 0), _stat("3", 2, 1)]
        self.assertEqual([s["bid"] for s in H.pick_focus_books(stats)], ["3"])

    def test_sorted_by_purchased_desc_then_read_progress(self):
        stats = [_stat("a", 1, 90), _stat("b", 5, 10), _stat("c", 5, 80), _stat("d", 3, 99), _stat("e", 0, 200)]
        self.assertEqual([s["bid"] for s in H.pick_focus_books(stats, limit=10)], ["c", "b", "d", "a"])
        self.assertEqual([s["bid"] for s in H.pick_focus_books(stats)], ["c", "b", "d"], "默认最多 3 本")

    def test_limit_applied(self):
        stats = [_stat(str(i), i + 1, i) for i in range(6)]
        self.assertEqual([s["bid"] for s in H.pick_focus_books(stats, limit=3)], ["5", "4", "3"])

    def test_no_purchased_returns_empty(self):
        self.assertEqual(H.pick_focus_books([_stat("1", 0, 10)]), [])
        self.assertEqual(H.pick_focus_books([]), [])

    def test_tolerates_missing_last_read(self):
        stats = [{"bid": "x", "目录统计": {"已购章": 2}}, {"bid": "y", "目录统计": {"已购章": 2}, "lastReadChapterId": None}]
        self.assertEqual(sorted(s["bid"] for s in H.pick_focus_books(stats)), ["x", "y"])


class TestFocusScope(unittest.TestCase):
    @staticmethod
    def _chapters(n):
        return [{"cid": i, "chapterName": f"第{i}章", "free": 1 if i <= 6 else 0, "purchased": 0} for i in range(1, n + 1)]

    def test_short_book_whole_book(self):
        ch = self._chapters(120)
        self.assertEqual(len(H.focus_scope(ch, [31, 100])), 120, "全书 <300 章 → 预检全书")

    def test_boundary_300_is_whole_book(self):
        self.assertEqual(len(H.focus_scope(self._chapters(300), [200])), 300)

    def test_long_book_default_first_60(self):
        self.assertEqual(len(H.focus_scope(self._chapters(301), [31])), 60)

    def test_long_book_extends_to_last_purchased(self):
        scope = H.focus_scope(self._chapters(500), [31, 140])
        self.assertEqual(len(scope), 140, "范围应延伸到最后一个已购章的位置")
        self.assertEqual(scope[-1]["cid"], 140)
        self.assertTrue({31, 140}.issubset({c["cid"] for c in scope}))

    def test_purchased_before_60_keeps_60(self):
        self.assertEqual(len(H.focus_scope(self._chapters(800), [3, 59])), 60)

    def test_unknown_purchased_cid_keeps_default(self):
        self.assertEqual(len(H.focus_scope(self._chapters(800), [9999])), 60)

    def test_no_purchased(self):
        self.assertEqual(len(H.focus_scope(self._chapters(800), [])), 60)

    def test_empty_chapters(self):
        self.assertEqual(H.focus_scope([], [1]), [])


class TestOutputParsing(unittest.TestCase):
    def test_split_output_chapters_by_title_lines(self):
        text = ("《书》\n预检：...\n" + "=" * 10 + "\n\n"
                "\n第1章 甲\n\n正文甲第一行\n正文甲第二行\n\n第2章 乙\n\n　　正文乙\n")
        names = ["第1章 甲", "第2章 乙", "第3章 丙"]
        sec = H.split_output_chapters(text, names)
        self.assertEqual(list(sec.keys()), ["第1章 甲", "第2章 乙"], "只切出实际写入的章节，按出现顺序")
        self.assertIn("正文甲第一行", sec["第1章 甲"])
        self.assertNotIn("第2章 乙", sec["第1章 甲"], "下一章标题不应混入上一章正文")
        self.assertIn("　　正文乙", sec["第2章 乙"])
        self.assertEqual(sec["第2章 乙"], "　　正文乙")

    def test_trial_or_failure_markers_detectable_in_section(self):
        text = "\n第1章 甲\n\n试读片段：只有203字\n\n第2章 乙\n\n【第 2 章解密失败：boom】\n"
        sec = H.split_output_chapters(text, ["第1章 甲", "第2章 乙"])
        self.assertIn("试读", sec["第1章 甲"])
        self.assertIn("解密失败", sec["第2章 乙"])

    def test_header_only_no_chapters(self):
        self.assertEqual(H.split_output_chapters("《书》\n预检：无\n", ["第1章 甲"]), {})

    def test_char_count_ignores_whitespace(self):
        self.assertEqual(H.char_count("　　正文 甲\n\n乙\t丙"), 5)
        self.assertEqual(H.char_count(""), 0)


class TestSanitizeBook(unittest.TestCase):
    def test_keeps_scalars_and_stringifies_bid(self):
        raw = {"bid": 22261199, "title": "剑来", "author": "烽火戏诸侯", "lastReadChapterId": 31,
               "lastChapterId": 1396, "topFlag": 1, "lastUploadTime": "2026-01-01", "extra": None}
        out = H.sanitize_book(raw)
        self.assertEqual(out["bid"], "22261199")
        self.assertEqual(out["title"], "剑来")
        self.assertEqual(out["lastReadChapterId"], 31)
        self.assertEqual(out["lastChapterId"], 1396)
        self.assertIsNone(out["extra"])

    def test_drops_nested_and_sensitive_keys(self):
        raw = {"bid": "1", "title": "x", "cookie": "uid=secret", "usid": "secret", "someToken": "t",
               "nested": {"a": 1}, "list": [1, 2], "author": "y"}
        out = H.sanitize_book(raw)
        for k in ("cookie", "someToken", "nested", "list", "uid", "fuid", "usid"):
            self.assertNotIn(k, out, f"字段 {k} 不应进入落盘结果")
        self.assertEqual(out, {"bid": "1", "title": "x", "author": "y"})

    def test_bid_none_left_alone(self):
        out = H.sanitize_book({"bid": None, "title": "无bid"})
        self.assertIsNone(out["bid"])


class TestRenderedTitles(unittest.TestCase):
    def test_contains(self):
        body = "书架 《剑来》 烽火戏诸侯 《诡秘之主》 爱潜水的乌贼"
        res = H.rendered_contains_titles(body, ["剑来", "诡秘之主", "不存在的书", ""])
        self.assertEqual(res, {"剑来": True, "诡秘之主": True, "不存在的书": False, "": False})


if __name__ == "__main__":
    unittest.main(verbosity=2)
