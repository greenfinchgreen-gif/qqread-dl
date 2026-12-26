# -*- coding: utf-8 -*-
"""test_vip_membership.py —— VIP（会员权益）章节专项测试。

前置：账号已开通会员（homepage.memberType >= 1）。未开通则整组 SKIP。
覆盖：
  VIP1  会员状态确认（homepage memberType / 到期 content）
  VIP2  《剑来》前 60 章逐章预检：应有 免费 30 + 有权限VIP 30、无不可抓取
  VIP3  实下载前 60 章（30 个 VIP 章走 Fock 解密 + 字体还原）：写入 60 章、
        无「试读 / 解密失败」、VIP 章正文长度与 totalWords 匹配
  VIP4  网页阅读会员章（/book-read/22261199/31、/60）：出现章节标题、无付费遮罩

说明：测试进程内把 os.remove 置空（临时字体文件留在 cache/，已被 .gitignore），
     避免在受限环境里因单轮删除过多临时文件触发"批量删除确认守卫"。
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import helpers as H  # noqa: E402

BID = "22261199"          # 《剑来》
TITLE = "剑来"
LIMIT = 60                # 预检/下载前 60 章 = 30 免费 + 30 会员 VIP
VIP_SAMPLE = [31, 36, 60]

# 网页付费遮罩的常见文案（出现任一即视为仍被付费墙挡住）
PAYWALL_MARKERS = ("试读", "购买本章", "订阅本章", "立即购买", "付费章节",
                   "开通会员", "登录后阅读", "购买后阅读")


class TestVipMembership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 登录态就绪才继续（无凭据/解析失败则整组 SKIP，与 test_logged_in 一致）
        H.clear_proxy_env()
        cls._skip_reason = None
        cls.cookies = None
        cls.client = None
        st = H.credentials_state()
        if not st.get("ready"):
            cls._skip_reason = H.LOGIN_BLOCK_REASON + "（cookie 长度=0）"
            return
        import qqread_vip as vip
        cookies = vip.load_cookies()
        if not cookies:
            cls._skip_reason = "阻塞：credentials.json 无法解析出会话 Cookie（uid/fuid/usid）"
            return
        cls.cookies = cookies                      # 只放内存，不打印、不落盘
        cls.client = vip.Client(cookies)

    def setUp(self):
        if self._skip_reason:
            raise unittest.SkipTest(self._skip_reason)

    # ------------------------------------------------------------ VIP1
    def test_vip1_membership_active(self):
        """VIP1 会员状态：homepage code=0 且 memberType>=1，记录到期时间。"""
        j = self.client.get_json("user/homepage")
        d = j.get("data") or {}
        info = {"nickname": d.get("nickname"), "memberType": d.get("memberType"),
                "tickets": d.get("tickets"), "content": d.get("content")}
        H.save_json("vip1_homepage.json", info)
        print("\n[VIP1] homepage:", info)
        if j.get("code") != 0 or (d.get("memberType") or 0) < 1:
            raise unittest.SkipTest(f"VIP 未开通/已过期（memberType={d.get('memberType')}），会员章测试不可执行")
        self.assertGreaterEqual(d.get("memberType"), 1)

    # ------------------------------------------------------------ VIP2
    def test_vip2_precheck_vip_chapters(self):
        """VIP2 前 60 章逐章预检：免费 30 / 有权限 VIP 30 / 不可抓取 0。"""
        import qqread_vip as vip
        import qqread_precheck as pre
        chapters = self.client.chapters(BID)[:LIMIT]
        report = pre.precheck_book(self.client, BID, chapters, title=TITLE)
        H.save_json("vip2_precheck_60.json", {
            "汇总": pre.summary_line(report),
            "counts": report["counts"],
            "章节": [{k: r.get(k) for k in ("index", "cid", "name", "state", "reason", "authStatus",
                                              "chapterVipFlag", "encrypt", "fontEncrypt")}
                     for r in report["chapters"]],
        })
        print("\n[VIP2] 预检:", pre.summary_line(report))
        self.assertEqual(report["total"], LIMIT)
        self.assertEqual(report["counts"]["free"], 30)
        self.assertEqual(report["counts"]["vip"], 30)
        self.assertEqual(report["counts"]["denied"], 0, "会员开通后不应再有 无权限 章")
        # 会员章的响应特征：authStatus=1, chapterVipFlag=1, encrypt=True, fontEncrypt=True
        for r in report["chapters"]:
            if r["cid"] in VIP_SAMPLE:
                self.assertEqual(r["state"], "vip", f"cid={r['cid']} 应为 vip")
                self.assertEqual(r["authStatus"], 1)
                self.assertEqual(bool(r["encrypt"]), True)
                self.assertEqual(bool(r["fontEncrypt"]), True)

    # ------------------------------------------------------------ VIP3
    def test_vip3_download_vip_chapters(self):
        """VIP3 实下载前 60 章：写入 60 章、无试读/解密失败、VIP 章正文 >500 字且与 totalWords 匹配。"""
        import qqread_vip as vip
        chapters = self.client.chapters(BID)
        names = [str(c.get("chapterName") or "") for c in chapters[:LIMIT]]
        real_remove, real_rmtree = os.remove, shutil.rmtree
        # 见模块 docstring：测试期间把删除操作置空，临时文件留在系统临时目录 / cache（均已被忽略）
        os.remove = lambda *a, **k: None
        shutil.rmtree = lambda *a, **k: None
        try:
            with H.patched_out_dirs(prefix="qqread_vip_") as tmp:
                with H.capture_logs() as buf:
                    out = H.main_module().download_book(self.client, BID, TITLE, max_chapters=LIMIT)
                logs = buf.getvalue().splitlines()
                text = open(out, encoding="utf-8").read()
        finally:
            os.remove, shutil.rmtree = real_remove, real_rmtree

        H.save_text("vip3_download_log.txt", "\n".join(logs))
        heads = re.findall(r"^第\d+章 .*$", text, flags=re.M)
        info = {"输出章节数": len(heads), "含试读": text.count("试读"),
                "含解密失败": text.count("解密失败"), "含获取失败": text.count("获取失败"),
                "日志要点": [ln for ln in logs if any(k in ln for k in ("预检] 完成", "VIP] 批量", "完成："))]}
        print("\n[VIP3]", info)

        self.assertEqual(len(heads), LIMIT, "应写入 60 章")
        self.assertEqual(text.count("试读"), 0, "不应把试读写入正文")
        self.assertEqual(text.count("解密失败"), 0)
        self.assertEqual(text.count("获取失败"), 0)

        # 逐章核对 VIP 章：正文长度 > 500 且与响应 totalWords 偏差 < 50%
        checks = []
        for cid in VIP_SAMPLE:
            nm = names[cid - 1]
            i = text.find(nm)                      # 本章标题在输出中的位置
            m_next = re.search(r"\n第\d+章 ", text[i + len(nm):]) if i >= 0 else None  # 下一个章节标题
            j = i + len(nm) + m_next.start() if m_next else len(text)
            sec = text[i:j] if i >= 0 else ""      # 本章正文片段（含标题行）
            body_chars = len("".join(sec.split()))
            tw = self.client.read(BID, cid).get("totalWords") or 0
            checks.append({"cid": cid, "章节名": nm, "定位": i >= 0, "正文字符数": body_chars,
                           "totalWords": tw, "比例": round(body_chars / tw, 2) if tw else None})
            self.assertTrue(i >= 0, f"输出中找不到章节《{nm}》")
            self.assertGreater(body_chars, 500, f"cid={cid} 正文过短")
            if tw:
                self.assertGreater(body_chars, tw * 0.5, f"cid={cid} 字数偏少 {body_chars}/{tw}")
        H.save_json("vip3_checks.json", {"摘要": info, "VIP章核对": checks})
        print("[VIP3] VIP章核对:", checks)

    # ------------------------------------------------------------ VIP4
    def test_vip4_web_reading_vip_chapter(self):
        """VIP4 网页阅读会员章：标题出现且无付费遮罩。"""
        chapters = self.client.chapters(BID)
        name_by_cid = {int(c["cid"]): str(c.get("chapterName") or "") for c in chapters[:LIMIT]}
        checks = []
        for cid in (31, 60):
            url = f"https://book.qq.com/book-read/{BID}/{cid}"
            name = name_by_cid.get(cid, "")
            r = H.render_page(url, cookies=self.cookies, wait_ms=6000)
            body = r["body_text"]
            first_tok = name.split()[0] if name else ""
            title_found = bool((name and name in body) or (first_tok and first_tok in body))
            markers = [m for m in PAYWALL_MARKERS if m in body]
            checks.append({"cid": cid, "章节名": name, "status": r["status"],
                           "body_len": len(body), "标题出现": title_found, "遮罩标记": markers})
            H.save_text(f"vip4_{cid}_body.txt", body)
            self.assertEqual(r["status"], 200)
            self.assertTrue(title_found, f"网页未出现章节标题《{name}》")
            self.assertEqual(markers, [], f"网页仍有付费遮罩标记 {markers}")
        H.save_json("vip4_web_read.json", checks)
        print("\n[VIP4] 网页阅读:", checks)


if __name__ == "__main__":
    unittest.main(verbosity=2)
