"""离线键值转换，所有内容均为虚构样例，输出只在临时目录。"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import text_to_json as converter


class TestTextToJson(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.target = self.folder / "样例.json"
        self.old = b'{ "previous": "keep" }\r\n'
        self.target.write_bytes(self.old)

    def assert_unchanged(self):
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def run_cli(self, data):
        out, err = io.StringIO(), io.StringIO()
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as stream, \
             patch.object(sys, "stdin", stream), redirect_stdout(out), redirect_stderr(err):
            status = converter.main([str(self.target)])
        return status, out.getvalue(), err.getvalue()

    def test_values_round_trip_as_strings(self):
        text = 'code=0007; active=false; tag-X=a%2Bb+c/==; empty=; label=  蓝色 ; note="a\\b"'
        expected = {"code": "0007", "active": "false", "tag-X": "a%2Bb+c/==",
                    "empty": "", "label": "  蓝色 ", "note": '"a\\b"'}
        count = converter.convert_text_to_json(text, self.target)
        self.assertEqual(count, len(expected))
        self.assertEqual(json.loads(self.target.read_text(encoding="utf-8")), expected)
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_single_field_replaces_without_merging_or_inventing_fields(self):
        converter.convert_text_to_json("  cOoKiE: custom.item=042;  \r\n", self.target)
        self.assertEqual(json.loads(self.target.read_bytes()), {"custom.item": "042"})

    def test_new_file_preserves_case(self):
        path = self.folder / "new" / "export.JSON"
        converter.convert_text_to_json("Item=red; item=blue", path)
        self.assertEqual(json.loads(path.read_bytes()), {"Item": "red", "item": "blue"})

    def test_invalid_or_partial_input_never_overwrites(self):
        for text in (
            "", "   ", "Cookie: ", ";", "no-pair", "=blank", "bad key=red",
            "x=red; broken; y=blue", "x=red; =blue", "x=red; x=red", "x=red;x=blue",
            ";x=red", "x=red;;", "x=red; ;y=blue", "x=red\nx=blue", "x=red\n\n",
            "x=red\rblue", "x=red\x00", "x=red\x7f", "x=red\u2028blue", "x=\ud800",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                converter.convert_text_to_json(text, self.target)
            self.assert_unchanged()

    def test_invalid_input_does_not_create_output_directory(self):
        with self.assertRaises(ValueError):
            converter.convert_text_to_json("x=red; missing", self.folder / "new" / "out.json")
        self.assert_unchanged()

    def test_non_json_target_is_protected(self):
        source = self.folder / "source.txt"
        source.write_bytes(b"original")
        with self.assertRaises(ValueError):
            converter.convert_text_to_json("x=red", source)
        self.assertEqual(source.read_bytes(), b"original")

    def test_partial_write_and_replace_errors_clean_up_without_success(self):
        def fail_write(payload, stream, **kwargs):
            stream.write("{")
            raise OSError("simulated failure")

        for func, failure in (("qqread_output.json.dump", fail_write),
                              ("qqread_output.os.replace", PermissionError("simulated failure"))):
            with self.subTest(func=func), patch(func, side_effect=failure):
                status, out, err = self.run_cli(b"sample=never-print")
                self.assertNotEqual(status, 0)
                self.assertEqual(out, "")
                self.assertIn("失败", err)
                self.assertNotIn("never-print", err)
                self.assertNotIn("simulated failure", err)
                self.assert_unchanged()

    def test_cli_accepts_utf8_bom_and_does_not_echo(self):
        status, out, err = self.run_cli("color=蓝色; code=0012\r\n".encode("utf-8-sig"))
        self.assertEqual((status, err), (0, ""))
        self.assertIn("2 个字段", out)
        self.assertNotIn("蓝色", out)
        self.assertNotIn("0012", out)
        self.assertEqual(json.loads(self.target.read_bytes()), {"color": "蓝色", "code": "0012"})

    def test_cli_rejects_invalid_bytes_duplicate_and_second_line_without_echo(self):
        for data in (b"x=never-print\xff", b"x=never-print; x=y", b"x=never-print\nz=1"):
            with self.subTest(data=data):
                status, out, err = self.run_cli(data)
                self.assertNotEqual(status, 0)
                self.assertEqual(out, "")
                self.assertIn("失败", err)
                self.assertNotIn("never-print", err)
                self.assert_unchanged()

    def test_interactive_input_uses_hidden_prompt(self):
        with patch.object(sys, "stdin") as stream, \
             patch("getpass.getpass", return_value="\ufefflabel=sample-blue") as prompt, \
             redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
            stream.isatty.return_value = True
            self.assertEqual(converter.main([str(self.target)]), 0)
            prompt.assert_called_once()
            self.assertNotIn("sample-blue", out.getvalue() + err.getvalue())
        self.assertEqual(json.loads(self.target.read_bytes()), {"label": "sample-blue"})

    def test_cancelled_interactive_prompt_keeps_original(self):
        with patch.object(sys, "stdin") as stream, \
             patch("getpass.getpass", side_effect=KeyboardInterrupt), \
             redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as out:
            stream.isatty.return_value = True
            self.assertNotEqual(converter.main([str(self.target)]), 0)
            self.assertEqual(out.getvalue(), "")
        self.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
