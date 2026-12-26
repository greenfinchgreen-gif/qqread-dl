# -*- coding: utf-8 -*-
"""test_font_opt.py —— 性能优化后的字体层回归测试（离线、无需网络）

覆盖 2026-12-26 优化的正确性护栏：
  1. render_mask 快路径（font.getmask2 紧致位图）与旧实现（480×480 整幅画布）逐位一致；
  2. dist_transform float32 实现与 float64 参考实现逐位一致，且对水平镜像可交换
     （镜像变体复用原距离变换的前提）；
  3. 跨章字形缓存：同一章第二次识别全部命中缓存（0 次重新渲染），结果完全相同；
     落盘→重新加载后仍命中；
  4. 真实 VIP 章 fixture（%TEMP%\\qqread_prof\\chapters.pkl，仅本机有）下：整章解码
     与优化前基线文本逐字一致；无 fixture 时自动 SKIP。

运行：C:\\dev\\venvs\\playwright\\Scripts\\python.exe -X utf8 -m unittest -v test_font_opt
       （在 tests 目录下执行；或 tests\\run_all.py）
"""
import hashlib
import os
import pickle
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402
from PIL import ImageFont  # noqa: E402

import qqread_font as F  # noqa: E402

FIXTURE = os.path.join(tempfile.gettempdir(), "qqread_prof", "chapters.pkl")
BASELINE = os.path.join(tempfile.gettempdir(), "qqread_prof", "baseline_texts.pkl")
SAMPLE_CHARS = ("永字八法天地玄黄宇宙洪荒日月盈昃辰宿列张寒来暑往秋收冬藏"
                "剑来陈平安宁姚齐静春阿良左右一三四五六七八九十")


def _ref_dt64(mask: np.ndarray) -> np.ndarray:
    """优化前的 float64 参考实现（仅测试用，逻辑与旧 dist_transform 相同）。"""
    def dt1d(a, w, axis):
        n = a.shape[axis]
        idx = np.arange(n, dtype=np.float64)
        if axis == 1:
            f = np.minimum.accumulate(a - w * idx[None, :], axis=1) + w * idx[None, :]
            b = np.minimum.accumulate((a + w * idx[None, :])[:, ::-1], axis=1)[:, ::-1] - w * idx[None, :]
        else:
            f = np.minimum.accumulate(a - w * idx[:, None], axis=0) + w * idx[:, None]
            b = np.minimum.accumulate((a + w * idx[:, None])[::-1, :], axis=0)[::-1, :] - w * idx[:, None]
        return np.minimum(f, b)
    a = np.where(mask, 0.0, 1e9)
    return dt1d(dt1d(a, 3.0, 1), 4.0, 0)


class TestRenderMask(unittest.TestCase):
    """render_mask 快路径必须与旧画布实现逐位一致。"""

    @classmethod
    def setUpClass(cls):
        cls.font = ImageFont.truetype(F.REF_FONT, F.S, index=0)

    def test_fast_path_bit_identical_to_canvas(self):
        same = 0
        tot = 0
        for ch in SAMPLE_CHARS:
            a = F._render_mask_canvas(self.font, ch)
            b = F.render_mask(self.font, ch)
            tot += 1
            if a is None and b is None:
                same += 1
            elif a is not None and b is not None and np.array_equal(a, b):
                same += 1
            else:
                self.fail(f"掩码不一致: {ch!r}")
        self.assertEqual(same, tot)
        self.assertGreaterEqual(tot, 40)

    def test_mask_shape_and_dtype(self):
        m = F.render_mask(self.font, "永")
        self.assertEqual(m.shape, (F.T, F.T))
        self.assertEqual(m.dtype, np.bool_)


class TestDistTransform(unittest.TestCase):
    """float32 距离变换：与 float64 参考逐位一致；镜像可交换。"""

    def test_equal_to_float64_reference(self):
        rng = np.random.default_rng(20261226)
        for _ in range(8):
            m = rng.random((F.T, F.T)) > rng.uniform(0.7, 0.97)
            self.assertTrue(np.array_equal(F.dist_transform(m), _ref_dt64(m)))

    def test_mirror_commutes(self):
        """dt(m 的水平镜像) == dt(m) 的水平镜像 —— topk_batch 复用一次 DT 的前提。"""
        font = ImageFont.truetype(F.REF_FONT, F.S, index=0)
        for ch in SAMPLE_CHARS[:25]:
            m = F.render_mask(font, ch)
            if m is None:
                continue
            a = F.dist_transform(m[:, ::-1])
            b = F.dist_transform(m)[:, ::-1]
            self.assertTrue(np.array_equal(a, b), ch)

    def test_dtype_float32(self):
        m = np.zeros((F.T, F.T), dtype=bool)
        m[10:20, 30:40] = True
        self.assertEqual(F.dist_transform(m).dtype, np.float32)


@unittest.skipUnless(os.path.exists(FIXTURE), "缺少本机 VIP 章 fixture（chapters.pkl）")
@unittest.skipUnless(os.path.exists(FIXTURE), "缺少本机 VIP 章 fixture（chapters.pkl）")
class TestGlyphCache(unittest.TestCase):
    """跨章字形缓存：热路径命中后不再渲染；落盘重载后仍命中。"""

    def test_cache_hit_skips_render_and_roundtrip(self):
        D = pickle.load(open(FIXTURE, "rb"))
        it = D["items"][0]
        tmp_cache = os.path.join(tempfile.mkdtemp(prefix="glyph_cache_test_"), "cache.pkl")
        old_path = F.GLYPH_CACHE
        old_render = F.render_mask
        try:
            F.GLYPH_CACHE = tmp_cache
            dec0 = F.FontDecoder(verbose=False)
            d = dec0.fork(it["rf"], it["fb"], tag="tc")
            css = it["css"]
            html = it["html"]
            # 从 html 里取 15 个真实存在的伪码位，直接走 topk_batch（不依赖整个 decode）
            pseudo = []
            for ch in html:
                if F.CJK.match(ch) and d._font_for(ch) is not None and ch not in pseudo:
                    pseudo.append(ch)
                if len(pseudo) >= 15:
                    break
            self.assertGreaterEqual(len(pseudo), 10)

            calls = {"n": 0}

            def counting_render(font, ch):
                calls["n"] += 1
                return old_render(font, ch)

            F.render_mask = counting_render
            try:
                first = d.topk_batch(pseudo)
                n_first = calls["n"]
                self.assertEqual(n_first, len(pseudo), "首次识别每个伪码位应渲染一次")
                second = d.topk_batch(pseudo)          # 同实例第二次：_topk_cache 命中
                self.assertEqual(calls["n"], n_first)
                self.assertEqual(first, second)

                # 新 decoder（共享同一内存缓存）直接命中
                d2 = dec0.fork(it["rf"], it["fb"], tag="tc2")
                third = d2.topk_batch(pseudo)
                self.assertEqual(calls["n"], n_first, "跨 fork 应命中 _glyph_cache，不再渲染")
                self.assertEqual(third, first)

                # 落盘 → 重新加载（模拟下次运行）
                saved = dec0.save_glyph_cache()
                self.assertEqual(saved, len(pseudo))
                dec_r = F.FontDecoder(verbose=False)
                self.assertEqual(len(dec_r._glyph_cache), len(pseudo))
                d3 = dec_r.fork(it["rf"], it["fb"], tag="tc3")
                fourth = d3.topk_batch(pseudo)
                self.assertEqual(calls["n"], n_first, "磁盘缓存重载后应直接命中")
                self.assertEqual(fourth, first)
            finally:
                F.render_mask = old_render
        finally:
            F.GLYPH_CACHE = old_path


@unittest.skipUnless(os.path.exists(FIXTURE) and os.path.exists(BASELINE),
                     "缺少本机 VIP 章 fixture（chapters.pkl / baseline_texts.pkl）")
class TestDecodeMatchesBaseline(unittest.TestCase):
    """真实 30 章：优化后逐章解码文本必须与优化前基线逐字一致（sha1 相同）。"""

    def test_30_chapters_text_identical(self):
        D = pickle.load(open(FIXTURE, "rb"))
        B = pickle.load(open(BASELINE, "rb"))
        items = D["items"]
        tmp_cache = os.path.join(tempfile.mkdtemp(prefix="glyph_cache_bench_"), "c.pkl")
        old_path = F.GLYPH_CACHE
        try:
            F.GLYPH_CACHE = tmp_cache
            import qqread_vip as vip
            dec0 = F.FontDecoder(verbose=False)
            un = vip.FockUnlocker(D["fkp"])
            try:
                htmls = un.unlock_many([(i, it["cid"], it["content"]) for i, it in enumerate(items)])
            finally:
                un.close()
            self.assertEqual(len(htmls), len(items))
            corpus = [(os.path.join(ROOT, "output", "剑来.txt"), 6.0)]
            texts = []
            for i, it in enumerate(items):
                d = dec0.fork(it["rf"], it["fb"], tag=f"base{i}")
                txt, _st = d.decode(htmls[i], it["css"], corpus_files=corpus)
                texts.append(txt)
            h = hashlib.sha1("\x00".join(texts).encode()).hexdigest()[:16]
            self.assertEqual(h, B["h"], "优化后解码文本与基线不一致")
            self.assertEqual(texts, [B["texts"][i] for i in range(len(items))])
        finally:
            F.GLYPH_CACHE = old_path


if __name__ == "__main__":
    unittest.main(verbosity=2)
