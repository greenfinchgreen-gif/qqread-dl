# -*- coding: utf-8 -*-
"""B 流程冒烟（mock 登录）：不联网、不需要真实凭据，用假的「已登录客户端 + 渲染器」直接驱动
tests/test_logged_in.py 里 B10–B15 的真实测试方法，验证扫码后 B 类可以「一键跑通」、
deliverables/书架书单.json 的结构正确、且不含凭据字段。

注意：本模块只能证明 B 类测试逻辑本身可用（在 mock 数据上 PASS），不能替代真实登录后的 B10–B15 结果；
真实结果以 tests/test_logged_in.py 在凭据 READY 时的运行为准。
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

import helpers as H
import test_logged_in as T

import qqread_precheck
import qqread_vip as vip

main = H.main_module()

HOME = {"nickname": "模拟读者", "memberType": 1, "tickets": 3, "content": "2027-01-01", "coins": 120}

# 冒烟期间把 B 类落盘的证据文件统一改名加 bsmoke_ 前缀，避免与真实登录后的 b10_*.json 等混淆
_ORIG_SAVE_JSON, _ORIG_SAVE_TEXT = H.save_json, H.save_text


class FakeLoggedInClient:
    """假已登录客户端：user/homepage + bookshelf/query（2 页）+ 两本 mock 书的 detail/chapters/read。"""

    def __init__(self, books: dict, shelf_pages: list[dict]):
        self.books = books
        self.shelf_pages = shelf_pages
        self.cookies = {"uid": "mock", "fuid": "mock", "usid": "mock"}  # 假值，仅触发“已登录”分支
        self.calls: list[tuple] = []

    def get_json(self, path, params=None):
        params = dict(params or {})
        self.calls.append((path, params))
        if path == "user/homepage":
            return {"code": 0, "data": dict(HOME), "msg": ""}
        if path == "bookshelf/query":
            return copy.deepcopy(self.shelf_pages[int(params.get("pageNo", 1)) - 1])
        raise AssertionError(f"unexpected get_json path: {path}")

    def homepage(self):
        self.calls.append(("homepage",))
        return dict(HOME)

    def detail(self, bid):
        return self.books[str(bid)]["client"].detail(bid)

    def chapters(self, bid):
        return self.books[str(bid)]["client"].chapters(bid)

    def read(self, bid, cid):
        return self.books[str(bid)]["client"].read(bid, cid)


class FakeAnonClient:
    """匿名客户端：访问已购章只拿到 203 字试读（authStatus=0）。"""

    def __init__(self):
        self.cookies = {}

    def read(self, bid, cid):
        return {"chapterVipFlag": 1, "authStatus": 0, "encrypt": False, "fontEncrypt": False,
                "content": ("试读片段：未登录只能看到试读。" * 20)[:203], "totalWords": 2600,
                "chapterPrice": 18, "buyType": 1}


class _ClientFactory:
    """替换 qqread_vip.Client：带 Cookie → 返回假已登录客户端；不带 → 返回假匿名客户端。"""

    def __init__(self, logged_in: FakeLoggedInClient):
        self.logged_in = logged_in
        self.calls: list[int] = []

    def __call__(self, cookies=None):
        self.calls.append(len(cookies or {}))
        return self.logged_in if cookies else FakeAnonClient()


class FakeRenderer:
    """替换 helpers.render_page：书架页返回含两本书名的正文；阅读页返回含章节名的正文（无付费遮罩）。"""

    def __init__(self, names: dict):
        self.names = names
        self.calls: list[dict] = []

    def __call__(self, url, cookies=None, wait_ms=4000, wait_text=None, timeout=45000, headless=True):
        self.calls.append({"url": url, "cookies_injected": len(cookies or {})})
        base = {"url": url, "final_url": url, "title": "模拟", "html_len": 1000, "is_login": True,
                "nuxt_error": None, "cookies_injected": len(cookies or {})}
        if url.rstrip("/").endswith("/book-shelf"):
            body = ("QQ阅读小说网 首页 分类 排行榜 书架 百科 模拟读者 模拟书A-混合权限 模拟书B-已购在后 "
                    "最近阅读 加入书架")
            base.update({"status": 200, "body_text": body, "wait_text_found": (wait_text is None or wait_text in body)})
            return base
        m = re.search(r"/book-read/(\d+)/(\d+)", url)
        if m:
            bid, cid = m.group(1), int(m.group(2))
            name = self.names.get((bid, cid), f"第{cid}章")
            body = f"{name}\n{name}\n　　已购章节正文第一段，内容可正常阅读。\n　　第二段，继续阅读。"
            base.update({"status": 200, "body_text": body, "wait_text_found": (wait_text is None or wait_text in body)})
            return base
        raise AssertionError(f"unexpected render url: {url}")


@contextlib.contextmanager
def _tmpdir(prefix: str):
    tmp = tempfile.mkdtemp(prefix=prefix)
    try:
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class TestBFlowOnMockLogin(unittest.TestCase):
    """用 mock 登录数据驱动 B10–B15 的真实测试方法（离线）。"""

    @classmethod
    def setUpClass(cls):
        H.clear_proxy_env()
        cls.saved = {k: getattr(T.TestLoggedInBookshelf, k, None) for k in ("cookies", "client", "ctx", "_skip_reason")}
        cls.deliv_dir = tempfile.mkdtemp(prefix="qqread_bsmoke_deliv_")
        cls.deliverable = os.path.join(cls.deliv_dir, "书架书单.json")

        bk_a = H.build_mock_book("A")   # 10 章：3 free / 5 vip(已购) / 2 denied
        bk_b = H.build_mock_book("B")   # 8 章：3 free / 3 vip(已购) / 2 denied
        cls.books = {bk_a["bid"]: bk_a, bk_b["bid"]: bk_b}
        names = {}
        for bid, bk in cls.books.items():
            for c in bk["chapters"]:
                names[(bid, int(c["cid"]))] = c["chapterName"]
        pages = [
            {"code": 0, "msg": "", "data": {
                "topBookList": [{"bid": bk_a["bid"], "title": bk_a["title"], "author": "模拟作者",
                                 "lastReadChapterId": 5, "lastChapterId": 10, "centerAuthorId": 11, "topFlag": 1}],
                "bookList": [], "hasNext": True}},
            {"code": 0, "msg": "", "data": {
                "topBookList": [],
                "bookList": [{"bid": bk_b["bid"], "title": bk_b["title"], "author": "模拟作者",
                              "lastReadChapterId": 7, "lastChapterId": 8, "centerAuthorId": 12, "topFlag": 0}],
                "hasNext": False}},
        ]
        cls.client = FakeLoggedInClient(cls.books, pages)
        cls.renderer = FakeRenderer(names)
        cls.factory = _ClientFactory(cls.client)

        T.TestLoggedInBookshelf.cookies = {"uid": "mock", "fuid": "mock", "usid": "mock"}
        T.TestLoggedInBookshelf.client = cls.client
        T.TestLoggedInBookshelf.ctx = {}
        T.TestLoggedInBookshelf._skip_reason = None

        # 冒烟产出的证据文件统一加 bsmoke_ 前缀（见模块级 _ORIG_SAVE_* 包装），避免与真实 B 类结果混淆

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.saved.items():
            setattr(T.TestLoggedInBookshelf, k, v)
        shutil.rmtree(cls.deliv_dir, ignore_errors=True)

    def _invoke(self, method_name: str):
        cls = T.TestLoggedInBookshelf
        inst = cls(method_name)
        inst.setUp()  # 走真实 setUp（此时 _skip_reason 为 None）
        with _tmpdir("qqread_bsmoke_") as tmp:
            with mock.patch.object(main, "VipPipeline", H.FakePipeline), \
                 mock.patch.object(main, "prepare_corpus", lambda *a, **k: []), \
                 mock.patch.object(main, "SLEEP", 0.0), \
                 mock.patch.object(main, "THREADS", 4), \
                 mock.patch.object(main, "CORPUS_LIVE", os.path.join(tmp, "_corpus_live.txt")), \
                 mock.patch.object(main, "SEARCH_JSON", os.path.join(tmp, "搜索结果.json")), \
                 mock.patch.object(qqread_precheck, "PRECHECK_SLEEP", 0.0), \
                 mock.patch.object(T, "DELIVERABLE", self.deliverable), \
                 mock.patch.object(H, "render_page", self.renderer), \
                 mock.patch.object(vip, "Client", self.factory), \
                 mock.patch.object(H, "save_json", lambda name, obj: _ORIG_SAVE_JSON("bsmoke_" + name, obj)), \
                 mock.patch.object(H, "save_text", lambda name, text: _ORIG_SAVE_TEXT("bsmoke_" + name, text)):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    getattr(inst, method_name)()
        return buf.getvalue()

    # ---- 与 B10–B15 一一对应 ----
    def test_smoke_b10_homepage(self):
        self._invoke("test_b10_homepage_logged_in")
        self.assertEqual(T.TestLoggedInBookshelf.ctx["home"]["nickname"], "模拟读者")
        self.assertEqual(T.TestLoggedInBookshelf.ctx["home"]["memberType"], 1)

    def test_smoke_b11_bookshelf_full_pagination(self):
        self._invoke("test_b11_bookshelf_full_and_deliverable")
        self.assertEqual([b["bid"] for b in T.TestLoggedInBookshelf.ctx["books"]], ["900001", "900002"])
        pages = T.TestLoggedInBookshelf.ctx["shelf"]["pages"]
        self.assertEqual([p["pageNo"] for p in pages], [1, 2], "fake 书架 2 页都应被翻到")
        self.assertTrue(os.path.exists(self.deliverable), "冒烟应写出（假的）书架书单.json")

    def test_smoke_b12_rendered_shelf(self):
        log = self._invoke("test_b12_rendered_shelf_matches_api")
        self.assertTrue(any(c["url"].endswith("/book-shelf") for c in self.renderer.calls), "应调用渲染器打开书架页")
        self.assertEqual(self.renderer.calls[-1]["cookies_injected"], 3, "应把 3 个会话字段注入浏览器上下文")
        _ = log

    def test_smoke_b13_catalog_focus(self):
        self._invoke("test_b13_catalog_purchased_stats_and_focus")
        focus = T.TestLoggedInBookshelf.ctx["focus"]
        self.assertEqual([(str(s["bid"]), s["目录统计"]["已购章"]) for s in focus], [("900001", 5), ("900002", 3)])

    def test_smoke_b14a_purchased_precheck_download(self):
        self._invoke("test_b14a_purchased_chapters_precheck_and_download")
        ver = T.TestLoggedInBookshelf.ctx["b14a"]
        self.assertEqual(set(ver.keys()), {"900001", "900002"})
        for bid, v in ver.items():
            self.assertEqual(v["结论"], "PASS", f"bid={bid} 冒烟结论: {v}")
            self.assertTrue(v["已购章全部写入"])
            self.assertTrue(all(c["结论"] == "PASS" for c in v["已购章核验"]))
        self.assertEqual([c["cid"] for c in ver["900001"]["已购章核验"]], [4, 5, 6, 9, 10])
        self.assertEqual([c["cid"] for c in ver["900002"]["已购章核验"]], [6, 7, 8])
        for c in ver["900001"]["已购章核验"] + ver["900002"]["已购章核验"]:
            self.assertEqual(c["预检状态"], "vip", f"mock 已购章应判 vip: {c}")
            self.assertIn("有权限", c["原因"])
            self.assertIn("字数比(输出/totalWords)", c)

    def test_smoke_b14b_web_read(self):
        self._invoke("test_b14b_web_reading_purchased_chapter")
        urls = [c["url"] for c in self.renderer.calls if "/book-read/" in c["url"]]
        self.assertIn("https://book.qq.com/book-read/900001/4", urls)
        self.assertIn("https://book.qq.com/book-read/900001/10", urls)
        self.assertIn("https://book.qq.com/book-read/900002/6", urls)
        self.assertIn("https://book.qq.com/book-read/900002/8", urls)

    def test_smoke_b15_anonymous_contrast(self):
        self._invoke("test_b15_anonymous_contrast_for_purchased_chapter")
        self.assertTrue(any(n == 0 for n in self.factory.calls), "b15 应构造匿名 Client（无 Cookie）")

    def test_smoke_z_deliverable_structure(self):
        """冒烟产出的（假）书架书单.json 结构完整、可被 JSON 解析、不含凭据字段。"""
        self.assertTrue(os.path.exists(self.deliverable), "前置冒烟用例未生成书架书单")
        with open(self.deliverable, encoding="utf-8") as f:
            raw = f.read()
        doc = json.loads(raw)
        H.save_text("bsmoke_书架书单示例.json", raw)
        self.assertNotIn("cookie", raw.lower(), "书架书单不应出现 cookie 字样")
        self.assertNotIn("usid", raw.lower())
        self.assertNotIn("fuid", raw.lower())
        self.assertEqual(len(doc.get("书籍") or []), 2)
        self.assertEqual(doc["统计"]["含已购章的书"], 2)
        self.assertEqual(doc["统计"]["重点验证书"], ["900001", "900002"])
        self.assertEqual(len(doc["来源"]["分页"]), 2)
        for b in doc["书籍"]:
            self.assertIn("目录统计", b, f"{b.get('bid')} 缺目录统计")
            self.assertIn("已购章验证", b, f"{b.get('bid')} 缺已购章验证")
            self.assertEqual(b["已购章验证"]["结论"], "PASS")
            for k in ("bid", "title", "author", "lastReadChapterId", "lastChapterId"):
                self.assertIn(k, b, f"书条目缺字段 {k}")


class TestDownloadCLI(unittest.TestCase):
    def test_cli_forwards_selection_and_only_logs_returned_path_on_success(self):
        client = mock.Mock()
        rows = [{"bid": i, "title": f"模拟书{i}", "author": "作者"} for i in (1, 2)]
        client.get_json.return_value = {"code": 0, "data": {"bookList": rows}}
        path = "模拟书2 (2).txt"
        with mock.patch.object(vip, "load_cookies", return_value={}), \
             mock.patch.object(vip, "Client", return_value=client), \
             mock.patch.object(main, "_bootstrap"), mock.patch.object(main, "save_search_json"), \
             mock.patch.object(main, "_ask_required", return_value="模拟"), \
             mock.patch.object(main, "_ask", return_value="2"):
            for error in (None, OSError("模拟输出失败")):
                with self.subTest(error=error), H.capture_logs() as log, \
                     mock.patch.object(main, "download_book", return_value=path, side_effect=error) as download:
                    if error:
                        with self.assertRaisesRegex(OSError, "模拟输出失败"):
                            main.main()
                    else:
                        main.main()
                    download.assert_called_once_with(client, "2", "模拟书2")
                    output = [line for line in log.getvalue().splitlines() if line.startswith("输出文件:")]
                    self.assertEqual(output, [] if error else [f"输出文件: {path}"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
