"""临时目录中的输出契约测试。输入只含本地生成的免费章节。"""
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import main
    import qqread_precheck as pre
    from qqread_output import StreamWriter, book_stem, save_json


class TestLocalOutput(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.book = self.folder / "样书.txt"
        self.events, self.logs = [], []

    def test_reverse_order_and_duplicate_positions(self):
        with StreamWriter(self.book, expected=3) as out:
            out.put(-1, "H")
            out.put(2, "C")
            out.put(1, "B")
            self.assertEqual(out.written, 0)
            for idx in (-1, 1, 2, 3):
                with self.assertRaises(ValueError):
                    out.put(idx, "X")
            out.put(0, "A")
            self.assertEqual(out.written, 3)
            with self.assertRaises(ValueError):
                out.put(0, "X")
            self.assertFalse(self.book.exists())
        self.assertEqual(self.book.read_bytes(), b"HABC")
        with self.assertRaises(ValueError):
            out.put(0, "X")

    def test_missing_header_gap_or_tail_keeps_only_contiguous_prefix(self):
        for n, (indexes, prefix) in enumerate([([0], ""), ([-1, 0, 2], "HA"), ([-1, 0, 1], "HAB")]):
            target = self.folder / f"{n}.txt"
            with self.subTest(indexes=indexes), self.assertRaises(RuntimeError):
                with StreamWriter(target, expected=3) as out:
                    for i in indexes:
                        out.put(i, "HABC"[i + 1])
            self.assertFalse(target.exists())
            part, = self.folder.glob(f"{n}.txt.*.part")
            self.assertEqual(part.read_text(encoding="utf-8"), prefix)

    def test_concurrent_same_title_never_overwrites(self):
        self.book.write_bytes(b"old")
        ready = Barrier(4, timeout=10)

        def export(i):
            with StreamWriter(self.book, expected=1) as out:
                out.put(-1, "H")
                out.put(0, str(i))
                ready.wait()
            return Path(out.path)

        with ThreadPoolExecutor(4) as pool:
            paths = list(pool.map(export, range(4)))
        self.assertEqual(len(set(paths)), 4)
        self.assertEqual([p.read_bytes() for p in paths], [b"H0", b"H1", b"H2", b"H3"])
        self.assertEqual(self.book.read_bytes(), b"old")
        self.assertFalse(list(self.folder.glob("*.part")))

    def test_json_failure_preserves_old_file_and_cleans_staging(self):
        target = self.folder / "data.json"
        target.write_bytes(b"[]")
        for replace in (True, False):
            with self.assertRaises(TypeError):
                save_json(target, [1, object()], replace=replace)
            self.assertEqual(list(self.folder.iterdir()), [target])
            self.assertEqual(target.read_bytes(), b"[]")
        with patch("os.replace", side_effect=OSError("文件占用")), self.assertRaises(OSError):
            save_json(target, [1], replace=True)
        self.assertEqual(list(self.folder.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b"[]")

    def test_windows_reserved_names_and_fallback(self):
        for name in ("con", "LPT1.txt", "com²", "NUL", "AUX", "CONOUT$"):
            self.assertEqual(book_stem(name, "9"), "_" + name)
        self.assertEqual(book_stem(" /:.. ", "9"), "9")
        self.assertEqual(book_stem(" CONtext. ", "9"), "CONtext")

    def download(self, ids=(1, 2)):
        client = Mock(cookies={})
        client.detail.return_value = {"title": "样书"}
        client.chapters.return_value = [{"cid": i, "free": 1, "chapterName": f"第{i}章"} for i in ids]
        client.read.side_effect = lambda bid, cid: {
            "chapterVipFlag": 0, "authStatus": 1, "encrypt": False, "content": f"合成内容{cid}"}
        with patch.multiple(main, OUT_DIR=str(self.folder), SLEEP=0, _log=self.logs.append), \
             patch.multiple(pre, OUT_DIR=str(self.folder), precheck_book=partial(pre.precheck_book, sleep=0)):
            return Path(main.download_book(client, "9", "样书", notify=self.events.append))

    def test_new_output_and_report_paths_and_progress(self):
        report = self.folder / "样书_预检.json"
        self.book.write_bytes(b"old")
        report.write_bytes(b"{}")
        result = self.download()
        self.assertEqual(self.book.read_bytes(), b"old")
        self.assertEqual(report.read_bytes(), b"{}")
        text = result.read_text(encoding="utf-8")
        self.assertLess(text.index("合成内容1"), text.index("合成内容2"))
        self.assertEqual(self.events[:2], [("progress", (i, 2, "预检 ")) for i in (1, 2)])
        kind, path = self.events[2]
        self.assertEqual(kind, "report")
        rows = json.loads(Path(path).read_text(encoding="utf-8"))["章节"]
        self.assertEqual([r["cid"] for r in rows], [1, 2])
        self.assertEqual(self.events[-1], ("progress", (2, 2, "下载 ")))
        self.assertFalse(list(self.folder.glob("*.part")))

    def test_worker_write_error_propagates_without_success(self):
        self.book.write_bytes(b"old")
        put = StreamWriter.put

        def fail_body(out, idx, text):
            if idx == 0:
                raise OSError("模拟磁盘已满")
            put(out, idx, text)

        with patch.object(StreamWriter, "put", fail_body), self.assertRaisesRegex(OSError, "磁盘已满"):
            self.download()
        self.assertFalse(any(line.startswith("完成：") for line in self.logs))
        self.assertEqual(self.book.read_bytes(), b"old")
        self.assertEqual(list(self.folder.glob("*.txt")), [self.book])
        part, = self.folder.glob("*.part")
        self.assertIn("样书", part.read_text(encoding="utf-8"))

    def test_duplicate_catalog_rejected_before_output(self):
        with self.assertRaisesRegex(ValueError, "重复"):
            self.download((1, 1))
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_bad_workers_and_empty_or_malformed_input(self):
        client = Mock()
        with self.assertRaises(ValueError):
            pre.precheck_book(client, "1", workers=0)
        client.chapters.assert_not_called()
        row = dict(chapterVipFlag=0, authStatus=1, encrypt=False)
        client.read.side_effect = [[1], dict(row, content=3), dict(row, content=" ")]
        report = pre.precheck_book(client, "1", [{"cid": i} for i in range(3)], workers=1, sleep=0)
        self.assertEqual(report["fetchable"], [])
        self.assertEqual(report["counts"]["error"], 2)
        self.assertEqual(report["counts"]["denied"], 1)


if __name__ == "__main__":
    unittest.main()
