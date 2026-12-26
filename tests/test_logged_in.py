# -*- coding: utf-8 -*-
"""B10–B15：需要登录态（%USERPROFILE%\\.qqread\\credentials.json 的 cookie 非空）的真实书架 / 已购章测试。

* 凭据未就绪（cookie 长度 == 0）时整个类在 setUpClass 抛 SkipTest（阻塞），不留任何半成品产物；
* 凭据就绪后自动执行：homepage → 书架全量翻页 → 网页渲染对照 → 目录 purchased 统计 →
  已购章预检+有限范围下载 → 已购章网页阅读 → 匿名对照；
* 书架书单写入 deliverables/书架书单.json（只含书目 / 统计 / 验证结论，不含 Cookie）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import time
import unittest

import helpers as H

import qqread_vip as vip

DELIVERABLE = os.path.join(H.ROOT, "deliverables", "书架书单.json")
FOCUS_MAX_BOOKS = 30      # 最多逐本统计目录的书架书数（每本 1 次 chapters 请求）
FOCUS_LIMIT = 3           # 已购章专项重点验证最多几本
PAYWALL_MARKERS = ("试读", "购买本章", "订阅本章", "立即购买", "付费章节", "开通会员", "登录后阅读", "购买后阅读")
SAFE_NAME_TRANS = str.maketrans({c: "_" for c in '\\/:*?"<>|'})


def _safe_title(title: str, bid: str) -> str:
    return "".join(ch for ch in (title or "") if ch not in '\\/:*?"<>|').strip() or str(bid)


def _read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class TestLoggedInBookshelf(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        H.clear_proxy_env()
        cls.cookies = None
        cls.client = None
        cls.ctx = {}
        cls._skip_reason = None
        cls._cred_info = {}
        st = H.credentials_state()
        if not st["ready"]:
            cls._skip_reason = (
                f"{H.LOGIN_BLOCK_REASON}（credentials.json 的 cookie 字段长度=0；"
                f"login_status.stage={st['login_stage']}，updated_at={st['login_updated_at']}）")
            return
        cookies = vip.load_cookies()
        if not cookies:
            cls._skip_reason = "阻塞：credentials.json 无法解析出会话 Cookie（uid/fuid/usid），请重新扫码登录"
            return
        cls.cookies = cookies          # 仅保存在内存，绝不打印 / 落盘
        cls.client = vip.Client(cookies)
        cls._cred_info = {"cookie字段数": len(cookies), "字段名": sorted(cookies.keys())}

    def setUp(self):
        # 每个 B 类用例单独判定登录态：未就绪时逐个 SKIP（报告里逐条可见），不产出任何半成品文件
        if self._skip_reason:
            raise unittest.SkipTest(self._skip_reason)

    # ------------------------------------------------------------ 内部工具
    def _ensure_books(self) -> list[dict]:
        if "books" in self.ctx:
            return self.ctx["books"]
        res = H.fetch_all_bookshelf(self.client)
        self.ctx["shelf"] = res
        self.ctx["books"] = [H.sanitize_book(b) for b in res["books"]]
        return self.ctx["books"]

    def _compute_stats(self) -> list[dict]:
        if "stats" in self.ctx:
            return self.ctx["stats"]
        books = self._ensure_books()
        stats = []
        for b in books[:FOCUS_MAX_BOOKS]:
            bid = str(b["bid"])
            chapters = self.client.chapters(bid)
            s = dict(b)
            s["目录统计"] = H.summarize_catalog(chapters)
            stats.append(s)
        self.ctx["stats"] = stats
        self.ctx["focus"] = H.pick_focus_books(stats, limit=FOCUS_LIMIT)
        return stats

    def _ensure_focus(self) -> list[dict]:
        if "focus" in self.ctx:
            return self.ctx["focus"]
        self._compute_stats()
        return self.ctx["focus"]

    def _update_deliverable(self, mutator) -> dict:
        os.makedirs(os.path.dirname(DELIVERABLE), exist_ok=True)
        doc = None
        if os.path.exists(DELIVERABLE):
            try:
                doc = _read_json(DELIVERABLE)
            except Exception:  # noqa: BLE001
                doc = None
        if not isinstance(doc, dict):
            doc = {}
        mutator(doc)
        doc["生成时间"] = time.strftime("%Y-%m-%d %H:%M:%S")
        doc["说明"] = ("本文件由 tests/test_logged_in.py 在登录态就绪后自动生成；只含书目、目录统计与验证结论，"
                       "不含任何会话凭据或密钥。")
        with open(DELIVERABLE, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        return doc

    # ------------------------------------------------------------ B10
    def test_b10_homepage_logged_in(self):
        """B10 登录态 GET /api/user/homepage → code==0，记录 nickname / memberType / tickets（不记 Cookie）。"""
        j = self.client.get_json("user/homepage")
        H.save_json("b10_homepage.json", j)
        self.assertEqual(j.get("code"), 0, f"登录态 homepage 应 code=0，实际 code={j.get('code')} msg={j.get('msg')!r}")
        d = j.get("data") or {}
        self.assertIsInstance(d, dict, "homepage data 应为对象")
        record = {k: d.get(k) for k in ("nickname", "memberType", "tickets", "content", "coins", "score",
                                        "isVip", "vipType", "userType") if k in d}
        record["data_keys"] = sorted(d.keys())[:40]
        self.ctx["home"] = record
        H.save_json("b10_homepage_summary.json", record)
        self.assertIn("nickname", d, f"homepage data 缺 nickname，data keys={sorted(d.keys())[:30]}")
        self.assertIn("memberType", d, f"homepage data 缺 memberType，data keys={sorted(d.keys())[:30]}")
        self.assertIn("tickets", d, f"homepage data 缺 tickets，data keys={sorted(d.keys())[:30]}")

    # ------------------------------------------------------------ B11
    def test_b11_bookshelf_full_and_deliverable(self):
        """B11 登录态 GET /api/bookshelf/query 翻页到 hasNext=false → 合并 topBookList+bookList，写 deliverables/书架书单.json。"""
        self._ensure_books()
        res = self.ctx["shelf"]
        books = self.ctx["books"]
        H.save_json("b11_bookshelf_pages.json", {
            "pages": res["pages"], "data_keys": res["data_keys"],
            "stopped_reason": res["stopped_reason"], "books_count": len(books),
        })
        self.assertTrue(res["pages"], "至少应有 1 页响应")
        self.assertEqual(res["stopped_reason"], "hasNext=false", f"书架未正常翻页到完: {res['stopped_reason']}")
        self.assertTrue(all(p["code"] == 0 for p in res["pages"]), f"存在非 0 的页: {res['pages']}")
        for b in books:
            self.assertTrue(b.get("bid"), f"书架条目缺 bid: {b}")
        # hasNext 翻页真实性：若多页，后续页确实有新条目
        if len(res["pages"]) > 1:
            for p in res["pages"]:
                self.assertGreater(p["new_books"], 0, f"第 {p['pageNo']} 页没有新条目: {p}")
        # 至少要有 bid 字段；title/author/lastReadChapterId/lastChapterId 存在则记录，缺失也如实落盘
        fields = {}
        for b in books:
            for k in ("bid", "title", "author", "lastReadChapterId", "lastChapterId"):
                fields[k] = fields.get(k, 0) + (1 if k in b else 0)
        home = self.ctx.get("home") or {}

        def mut(doc):
            doc["来源"] = {
                "接口": "GET https://book.qq.com/api/bookshelf/query?pageNo=N&pageSize=100（pageNo 递增至 hasNext=false）",
                "账号": home,
                "分页": res["pages"],
                "data顶层键": res["data_keys"],
                "翻页结束原因": res["stopped_reason"],
                "条目关键字段出现次数": fields,
            }
            doc["统计"] = {"书架书本数": len(books), "已统计目录的书": 0, "含已购章的书": 0}
            doc["书籍"] = [dict(b) for b in books]
            doc.pop("重点验证书", None)

        self._update_deliverable(mut)
        self.assertTrue(os.path.exists(DELIVERABLE), f"未生成 {DELIVERABLE}")
        written = _read_json(DELIVERABLE)
        self.assertEqual(len(written.get("书籍") or []), len(books), "书架书单.json 的书籍数与接口条数不一致")
        text = json.dumps(written, ensure_ascii=False)
        self.assertNotIn("cookie", text.lower(), "书架书单.json 不应出现 cookie 字样")

    # ------------------------------------------------------------ B12
    def test_b12_rendered_shelf_matches_api(self):
        """B12 Playwright 注入登录 Cookie 打开书架页 → 页面渲染的书名与接口一致（至少前 3 本）。"""
        books = self._ensure_books()
        titles = [str(b.get("title")) for b in books if b.get("title")]
        if not titles:
            raise unittest.SkipTest("书架为空（接口返回 0 本），无可与页面渲染对照的书名")
        try:
            r = H.render_page("https://book.qq.com/book-shelf", cookies=self.cookies, wait_text=titles[0])
        except H.PlaywrightUnavailable as e:
            raise unittest.SkipTest(f"阻塞：Playwright 不可用（{e}）")
        body = r["body_text"]
        top = titles[:3]
        found = H.rendered_contains_titles(body, top)
        more = H.rendered_contains_titles(body, titles[:10])
        H.save_json("b12_rendered_shelf.json", {
            "status": r["status"], "final_url": r["final_url"], "title": r["title"], "is_login": r["is_login"],
            "wait_text_found": r["wait_text_found"], "body_len": len(body),
            "api_book_count": len(titles), "top3": found, "top10_hits": sum(1 for v in more.values() if v),
            "body_head": body[:600],
        })
        H.save_text("b12_rendered_body.txt", body)
        self.assertEqual(r["status"], 200, f"书架页 HTTP 状态异常: {r['status']}")
        self.assertNotIn("空空如也", body, "已登录且接口有书，页面却显示「空空如也」")
        missing = [t for t, ok in found.items() if not ok]
        self.assertEqual(missing, [], f"页面渲染正文未找到接口返回的前 3 本书名: {missing}；页面首部: {body[:300]!r}")
        if r["is_login"] is not None:
            self.assertIs(r["is_login"], True, "页面 __NUXT__.state.isLogin 应为 true")

    # ------------------------------------------------------------ B13
    def test_b13_catalog_purchased_stats_and_focus(self):
        """B13 逐本拉目录统计 purchased==1 / free==1 数量，挑出 purchased>0 的重点书（无则如实记录 0 本）。"""
        books = self._ensure_books()
        stats = self._compute_stats()
        focus = self.ctx["focus"]
        focus_brief = [{
            "bid": str(s["bid"]), "title": s.get("title"), "author": s.get("author"),
            "lastReadChapterId": s.get("lastReadChapterId"), "lastChapterId": s.get("lastChapterId"),
            "目录统计": {k: v for k, v in s["目录统计"].items() if k != "已购章前10"},
            "已购章前10": s["目录统计"]["已购章前10"],
        } for s in focus]
        H.save_json("b13_catalog_stats.json", {
            "书架书数": len(books), "已统计目录书数": len(stats), "未统计(超过上限)": max(0, len(books) - len(stats)),
            "含已购章书数": sum(1 for s in stats if s["目录统计"]["已购章"] > 0),
            "重点书": focus_brief,
            "全部统计": [{
                "bid": str(s["bid"]), "title": s.get("title"),
                "总章数": s["目录统计"]["总章数"], "免费章": s["目录统计"]["免费章"],
                "已购章": s["目录统计"]["已购章"], "已购但free==1(异常)": s["目录统计"]["已购但free==1(异常)"],
            } for s in stats],
        })
        self.ctx["focus_brief"] = focus_brief

        by_bid = {str(s["bid"]): s["目录统计"] for s in stats}

        def mut(doc):
            for b in doc.get("书籍") or []:
                st = by_bid.get(str(b.get("bid")))
                if st is not None:
                    b["目录统计"] = {k: v for k, v in st.items() if k != "已购章前10"}
                    b["已购章前10"] = st["已购章前10"]
            doc["统计"] = {
                "书架书本数": len(books),
                "已统计目录的书": len(stats),
                "含已购章的书": sum(1 for s in stats if s["目录统计"]["已购章"] > 0),
                "重点验证书": [s["bid"] for s in focus],
            }

        self._update_deliverable(mut)

        # 基本一致性：每本书目录非空；purchased==1 只可能出现在 free!=1 的章节
        for s in stats:
            cov = s["目录统计"]
            self.assertGreater(cov["总章数"], 0, f"《{s.get('title')}》目录为空")
            self.assertEqual(cov["已购但free==1(异常)"], [], f"《{s.get('title')}》存在 free==1 且 purchased==1 的章: {cov['已购但free==1(异常)'][:10]}")
            self.assertEqual(cov["免费章"] + cov["付费章"], cov["总章数"])
            self.assertLessEqual(cov["已购章"], cov["付费章"])
        self.assertLessEqual(len(focus), FOCUS_LIMIT)

    # ------------------------------------------------------------ B14a
    def test_b14a_purchased_chapters_precheck_and_download(self):
        """B14a 重点书已购章：目录 purchased==1 → 预检状态 ∈ {vip,free} 且 authStatus==1 → 有限范围下载后正文 >500 字、非试读、字数偏差 <50%。"""
        focus = self._ensure_focus()
        if not focus:
            raise unittest.SkipTest("该账号书架中无 purchased>0 的书（或未统计到目录），已购章专项无法执行")
        failures: list[str] = []
        verifications: dict[str, dict] = {}
        for book in focus:
            bid = str(book["bid"])
            title = str(book.get("title") or bid)
            purchased_cids = [int(c) for c in book["目录统计"]["已购章cid"]]
            chapters = self.client.chapters(bid)
            scope = H.focus_scope(chapters, purchased_cids)
            names_all = [str(c.get("chapterName") or f"第{i + 1}章") for i, c in enumerate(chapters)]
            name_by_cid = {int(c["cid"]): str(c.get("chapterName") or f"第{i + 1}章") for i, c in enumerate(chapters)}
            if set(purchased_cids) - {int(c["cid"]) for c in scope}:
                failures.append(f"《{title}》已购章未被预检范围覆盖: {sorted(set(purchased_cids) - {int(c['cid']) for c in scope})}")

            log, err, out_text, report = "", None, "", None
            with H.patched_out_dirs(prefix="qqread_b14a_") as tmp:
                stderr_buf = io.StringIO()
                try:
                    with contextlib.redirect_stderr(stderr_buf):
                        out_path = H.main_module().download_book(self.client, bid, title, max_chapters=len(scope))
                except Exception as e:  # noqa: BLE001
                    out_path, err = None, f"{type(e).__name__}: {e}"
                log = stderr_buf.getvalue()
                rp = os.path.join(tmp, f"{_safe_title(title, bid)}_预检.json")
                if os.path.exists(rp):
                    report = _read_json(rp)
                    H.save_text(f"b14a_{bid}_precheck.json", json.dumps(report, ensure_ascii=False, indent=2))
                if out_path and os.path.exists(out_path):
                    with open(out_path, encoding="utf-8") as f:
                        out_text = f.read()
            H.save_text(f"b14a_{bid}_download.log", log)

            ver = {
                "bid": bid, "title": title, "全书章数": len(chapters), "预检范围章数": len(scope),
                "已购章总数": len(purchased_cids), "已购章cid前10": purchased_cids[:10],
                "下载范围": f"前 {len(scope)} 章（覆盖全部已购章位置）",
                "error": err, "已购章核验": [], "结论": "",
            }
            verifications[bid] = ver

            if err is not None or report is None:
                msg = f"《{title}》(bid={bid}) download_book 失败: {err or '未生成预检报告'}；日志尾部: {log[-400:]}"
                failures.append(msg)
                ver["结论"] = "FAIL：" + msg
                continue

            rows_by_cid = {int(r["cid"]): r for r in report["章节"]}
            sections = H.split_output_chapters(out_text, names_all)
            book_fail = []
            for cid in purchased_cids:
                row = rows_by_cid.get(cid)
                if row is None:
                    m = f"《{title}》已购章 cid={cid} 不在预检报告范围内"
                    book_fail.append(m)
                    ver["已购章核验"].append({"cid": cid, "结论": "FAIL", "原因": m})
                    continue
                chk = {
                    "cid": cid, "章节名": row["章节名"], "目录purchased": row.get("已购买标记"),
                    "预检状态": row["状态"], "状态说明": row["状态说明"], "原因": row["原因"],
                    "authStatus": row.get("authStatus"), "chapterVipFlag": row.get("chapterVipFlag"),
                    "encrypt": row.get("encrypt"), "fontEncrypt": row.get("fontEncrypt"),
                    "响应正文字符数": row.get("正文字符数"),
                }
                # 预检报告 JSON 不保存 totalWords：这里用一次只读 read 复核字段并取 totalWords（用于字数偏差断言）
                try:
                    d_live = self.client.read(bid, cid)
                    chk["登录态read复核"] = {
                        "authStatus": d_live.get("authStatus"), "chapterVipFlag": d_live.get("chapterVipFlag"),
                        "encrypt": d_live.get("encrypt"), "fontEncrypt": d_live.get("fontEncrypt"),
                        "totalWords": d_live.get("totalWords"), "content_len": len(d_live.get("content") or ""),
                    }
                    tw = int(d_live.get("totalWords") or 0)
                except Exception as e:  # noqa: BLE001
                    tw = 0
                    book_fail.append(f"《{title}》已购章 cid={cid} 复核 read 失败: {type(e).__name__}: {e}")
                chk["totalWords"] = tw
                ctx_msg = (f"《{title}》已购章 cid={cid}（{row['章节名']}）: 预检={row['状态']}（{row['原因']}）, "
                           f"authStatus={row.get('authStatus')}, chapterVipFlag={row.get('chapterVipFlag')}, "
                           f"encrypt={row.get('encrypt')}, fontEncrypt={row.get('fontEncrypt')}")
                if row.get("authStatus") != 1:
                    book_fail.append("已购章鉴权未通过（authStatus!=1）: " + ctx_msg)
                if row["状态"] not in ("vip", "free"):
                    hint = ""
                    if row.get("authStatus") == 1 and row.get("encrypt") is False:
                        hint = "；疑似命中逻辑洞 D1（authStatus=1 但 encrypt=false → chapter_rights 判 denied）"
                    elif row["状态"] == "vip":
                        hint = "；vip 章解密失败"
                    book_fail.append("已购章被预检判为不可抓取: " + ctx_msg + hint)
                sec_name = name_by_cid.get(cid, row["章节名"])
                sec = sections.get(sec_name)
                if sec is None:
                    book_fail.append("已购章未写入下载文件（或写入失败占位）: " + ctx_msg)
                    chk["写入"] = False
                else:
                    chars = H.char_count(sec)
                    chk["输出字数"] = chars
                    chk["写入"] = True
                    if f"【第 " in sec and "】" in sec and chars < 500:
                        book_fail.append(f"已购章输出为失败占位提示（解密失败？）: {ctx_msg}；片段={sec[:120]!r}")
                    if "试读" in sec:
                        book_fail.append("已购章输出含「试读」字样: " + ctx_msg)
                    if chars <= 500:
                        book_fail.append(f"已购章正文字数 {chars} 未超过 500: " + ctx_msg)
                    if tw:
                        ratio = chars / float(tw)
                        chk["字数比(输出/totalWords)"] = round(ratio, 3)
                        if ratio < 0.5:
                            book_fail.append(f"已购章正文字数 {chars} 不足 totalWords={tw} 的 50%（偏差 {1 - ratio:.0%}）: {ctx_msg}")
                    else:
                        chk["字数比(输出/totalWords)"] = "未校验（read 未返回 totalWords）"
                ver["已购章核验"].append(chk)

            fail_cids = set()
            for m in book_fail:
                for cid in purchased_cids:
                    if f"cid={cid}（" in m or f"cid={cid} " in m:
                        fail_cids.add(cid)
                failures.append(m)
            for chk in ver["已购章核验"]:
                chk["结论"] = "FAIL" if chk["cid"] in fail_cids or chk.get("写入") is False else "PASS"
            ver["下载输出章数(按标题切分)"] = len(sections)
            ver["已购章全部写入"] = all(c.get("写入") for c in ver["已购章核验"])
            ver["结论"] = "PASS" if not book_fail else f"FAIL（{len(book_fail)} 项）"
            ver["日志尾部"] = log[-300:]

        self.ctx["b14a"] = verifications
        H.save_json("b14a_summary.json", verifications)

        def mut(doc):
            for b in doc.get("书籍") or []:
                v = verifications.get(str(b.get("bid")))
                if v is not None:
                    b["已购章验证"] = v

        self._update_deliverable(mut)
        if failures:
            self.fail("已购章专项存在失败项（共 %d 条）：\n%s" % (len(failures), "\n".join(failures[:20])))

    # ------------------------------------------------------------ B14b
    def test_b14b_web_reading_purchased_chapter(self):
        """B14b Playwright 注入登录 Cookie 打开 https://book.qq.com/book-read/{bid}/{cid}（已购章）→ 出现该章标题、无「试读/购买」遮罩。"""
        focus = self._ensure_focus()
        if not focus:
            raise unittest.SkipTest("该账号书架中无 purchased>0 的书，已购章网页阅读无法执行")
        failures: list[str] = []
        checks: list[dict] = []
        for book in focus:
            bid = str(book["bid"])
            title = str(book.get("title") or bid)
            purchased = [int(c) for c in book["目录统计"]["已购章cid"]]
            chapters = self.client.chapters(bid)
            name_by_cid = {int(c["cid"]): str(c.get("chapterName") or f"第{i + 1}章") for i, c in enumerate(chapters)}
            samples = list(dict.fromkeys([purchased[0], purchased[-1]]))
            for cid in samples:
                url = f"https://book.qq.com/book-read/{bid}/{cid}"
                name = name_by_cid.get(cid, "")
                try:
                    r = H.render_page(url, cookies=self.cookies, wait_ms=6000)
                except H.PlaywrightUnavailable as e:
                    raise unittest.SkipTest(f"阻塞：Playwright 不可用（{e}）")
                body = r["body_text"]
                first_tok = name.split()[0] if name else ""
                title_found = bool((name and name in body) or (first_tok and first_tok in body))
                markers = [m for m in PAYWALL_MARKERS if m in body]
                info = {
                    "bid": bid, "title": title, "cid": cid, "章节名": name, "url": url,
                    "status": r["status"], "final_url": r["final_url"], "body_len": len(body),
                    "章节标题出现": title_found, "遮罩标记": markers, "含购买二字": "购买" in body,
                    "body_head": body[:400],
                }
                checks.append(info)
                H.save_text(f"b14b_{bid}_{cid}_body.txt", body)
                if r["status"] != 200:
                    failures.append(f"{url}: HTTP {r['status']}")
                if not title_found:
                    failures.append(f"{url}: 页面正文未出现该章标题《{name}》；正文首部: {body[:200]!r}")
                if markers:
                    failures.append(f"{url}: 页面出现付费遮罩标记 {markers}（正文首部: {body[:200]!r}）")
        H.save_json("b14b_web_read.json", checks)
        if failures:
            self.fail("已购章网页阅读存在失败项（共 %d 条）：\n%s" % (len(failures), "\n".join(failures[:10])))

    # ------------------------------------------------------------ B15
    def test_b15_anonymous_contrast_for_purchased_chapter(self):
        """B15 登录态失效对照：不带 Cookie 访问同一已购章 → authStatus==0（anonymous 判定 denied、只有试读）；带 Cookie → authStatus==1。"""
        focus = self._ensure_focus()
        if not focus:
            raise unittest.SkipTest("该账号书架中无 purchased>0 的书，匿名对照无法执行")
        results: list[dict] = []
        fields = ("chapterVipFlag", "authStatus", "encrypt", "fontEncrypt", "chapterPrice", "buyType", "memberType")
        for book in focus[:FOCUS_LIMIT]:
            bid = str(book["bid"])
            cid = int(book["目录统计"]["已购章cid"][0])
            anon_client = vip.Client()  # 显式匿名
            d_anon = anon_client.read(bid, cid)
            d_auth = self.client.read(bid, cid)
            s_anon, w_anon = vip.chapter_rights(d_anon)
            s_auth, w_auth = vip.chapter_rights(d_auth)
            rec = {
                "bid": bid, "title": book.get("title"), "cid": cid,
                "匿名": {**{k: d_anon.get(k) for k in fields}, "content_len": len(d_anon.get("content") or ""),
                       "判定": s_anon, "判定说明": w_anon},
                "登录": {**{k: d_auth.get(k) for k in fields}, "content_len": len(d_auth.get("content") or ""),
                       "判定": s_auth, "判定说明": w_auth},
            }
            results.append(rec)
            self.assertEqual(d_anon.get("authStatus"), 0,
                             f"匿名访问已购章 bid={bid} cid={cid} 应 authStatus=0，实际 {d_anon.get('authStatus')}（{w_anon}）")
            self.assertEqual(s_anon, "denied", f"匿名访问已购章 bid={bid} cid={cid} 应判 denied，实际 {s_anon}（{w_anon}）")
            self.assertLessEqual(len(d_anon.get("content") or ""), 600,
                                 f"匿名访问已购章 bid={bid} cid={cid} 返回正文过长（{len(d_anon.get('content') or '')}），疑似未鉴权就下发全文")
            self.assertEqual(d_auth.get("authStatus"), 1,
                             f"登录态访问已购章 bid={bid} cid={cid} 应 authStatus=1，实际 {d_auth.get('authStatus')}（{w_auth}）")
            self.assertIn(s_auth, ("vip", "free"),
                          f"登录态访问已购章 bid={bid} cid={cid} 应可抓取（vip/free），实际 {s_auth}（{w_auth}）")
        H.save_json("b15_anon_contrast.json", results)


if __name__ == "__main__":
    unittest.main(verbosity=2)
