"""离线 Tk 回归。只在隐藏窗口中手动派发合成消息。"""
import gc
import os
import sys
import threading
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import qq_gui as gui


class TestGuiEvents(unittest.TestCase):
    def setUp(self):
        root = tk.Tk()
        root.withdraw()
        # Mock 持有回调，回调引用 App。让 Tk 对象在创建它们的线程中释放。
        self.addCleanup(gc.collect)
        self.addCleanup(delattr, self, "app")
        self.addCleanup(root.destroy)
        root.after = Mock()
        redirects = patch.multiple(gui, _QUEUE=None, _install_log_redirect=Mock())
        redirects.start()
        self.addCleanup(redirects.stop)
        self.app = gui.App(root, auto=False)
        self.app.clear_log()
        root.after.reset_mock()

    def poll(self, *events):
        for event in events:
            self.app.q.put(event)
        self.app._poll()

    @patch.object(gui, "LOG_MAX_LINES", 4)
    def test_batch_preserves_order_and_trims_physical_lines(self):
        log = self.app.log_text
        with patch.object(log, "insert", wraps=log.insert) as insert:
            self.poll(("log", "旧"), ("log", "首行\n甲\n乙"), ("log", "丙"), ("log", "丁"))
        insert.assert_called_once()
        lines = log.get("1.0", "end-1c").splitlines()
        self.assertEqual([s.split("] ")[-1] for s in lines], ["甲", "乙", "丙", "丁"])
        self.assertEqual(log["state"], "disabled")

    @patch.object(gui, "UI_BATCH", 2)
    def test_batch_yields_to_tk(self):
        app = self.app
        self.poll(*[("progress", (i, 3, "")) for i in range(1, 4)])
        self.assertEqual(app.progress_lbl["text"], "2/3")
        app.root.after.assert_called_once_with(1, app._poll)
        self.poll()
        self.assertEqual(app.progress_lbl["text"], "3/3")
        app.root.after.assert_called_with(gui.UI_POLL_MS, app._poll)

    @patch("tkinter.messagebox.showerror")
    def test_progress_stops_at_task_boundaries(self, error):
        label = self.app.progress_lbl
        with patch.object(label, "configure", wraps=label.configure) as update:
            self.poll(("progress", (1, 2, "")), ("progress", (2, 2, "")),
                      ("precheck_done", {"path": "first.json"}),
                      ("progress", (1, 4, "")), ("progress", (3, 4, "")),
                      ("task_error", {"message": "模拟失败"}))
        self.assertEqual(update.call_args_list, [call(text=s) for s in ("2/2", "预检完成", "3/4", "失败")])
        error.assert_called_once()

    def test_report_and_log_are_not_progress(self):
        self.app.task = {"kind": "download"}
        self.app.last_report = "old.json"
        self.poll(("progress", (3, 5, "")), ("report", "new.json"))
        gui._gui_log("[1/2] 章节名")
        self.poll()
        self.assertIn("[1/2] 章节名", self.app.log_text.get("1.0", "end"))
        self.assertEqual(self.app.last_report, "new.json")
        self.assertFalse(self.app.btn_open_report.instate(["disabled"]))
        self.assertEqual(self.app.progress_lbl["text"], "3/5")

    @patch("tkinter.messagebox.askokcancel", return_value=False)
    def test_cancel_close_keeps_task(self, ask):
        self.app._begin_task("download", "样书", "8")
        self.app._on_close()
        ask.assert_called_once()
        self.assertFalse(self.app._closing)
        with patch.object(self.app, "_show_done_dialog") as dialog:
            self.poll(("partial", 2), ("download_done", {"path": "out.txt", "title": "样书"}))
        dialog.assert_called_once_with("样书", "out.txt", "部分完成，2 章异常")
        self.assertIsNone(self.app.task)

    def test_search_and_shelf_selections_are_independent(self):
        app = self.app
        self.poll(("search_done", {"rows": [dict(bid="8", title="甲", author="A")]}),
                  ("bookshelf", {"ok": True, "books": [dict(bid="9", title="乙")]}))
        app.search_tree.selection_set("r0")
        app.shelf_tree.selection_set("s0")
        app._on_search_select()
        self.assertEqual(app._selected_search_book()["bid"], "8")
        self.assertEqual(app._selected_shelf_book()["bid"], "9")
        self.assertIn("甲", app.log_text.get("1.0", "end"))
        self.assertFalse(app.btn_dl_search.instate(["disabled"]))
        self.assertFalse(app.btn_shelf_pre.instate(["disabled"]))

    def select_shelf_book(self):
        self.poll(("bookshelf", {"ok": True, "books": [dict(bid="9", title="乙")]}))
        self.app.shelf_tree.selection_set("s0")
        self.app._update_action_buttons()

    def assert_start_retry(self, action, flag, button, label):
        app = self.app
        if flag == "task":
            app._end_task(True, "上次任务完成")
            self.assertEqual(float(app.pbar["value"]), 100)
        with (
            patch("threading.Thread.start", side_effect=[RuntimeError("simulated"), None]) as start,
            patch.multiple("tkinter.messagebox", showerror=Mock(), showwarning=Mock(), showinfo=Mock()),
        ):
            action()
            # 不等下一次轮询就能重试，旧的失败事件也不能终止新任务。
            self.assertFalse(getattr(app, flag))
            self.assertFalse(button.instate(["disabled"]))
            self.assertRegex(label["text"], "失败|无法|未能")
            if flag == "task":
                self.assertEqual(str(app.pbar["mode"]), "determinate")
                self.assertEqual(float(app.pbar["value"]), 0)
            action()
            self.assertEqual(start.call_count, 2)
            self.poll()
            self.assertTrue(getattr(app, flag))
            self.assertTrue(button.instate(["disabled"]))

    def test_account_start_retry(self):
        app = self.app
        self.assert_start_retry(app.refresh_account, "account_busy", app.btn_acc_refresh, app.acc_label)

    def test_shelf_start_retry_keeps_selection(self):
        self.select_shelf_book()
        app = self.app
        self.assert_start_retry(app.refresh_bookshelf, "shelf_busy", app.btn_shelf_refresh, app.shelf_lbl)
        self.assertEqual(app._selected_shelf_book()["bid"], "9")

    def test_search_start_retry(self):
        app = self.app
        app.kw_var.set("甲")
        self.assert_start_retry(app.do_search, "search_busy", app.btn_search, app.status_lbl)

    def test_precheck_start_retry(self):
        self.select_shelf_book()
        app = self.app
        self.assert_start_retry(app.precheck_from_shelf, "task", app.btn_shelf_pre, app.status_lbl)

    def test_download_start_retry(self):
        self.select_shelf_book()
        app = self.app
        self.assert_start_retry(app.download_from_shelf, "task", app.btn_shelf_dl, app.status_lbl)

    def test_start_failure_preserves_active_task(self):
        app = self.app
        app.kw_var.set("甲")
        self.select_shelf_book()
        app._begin_task("precheck", "乙", "9")
        self.poll(("progress", (1, 3, "")))
        task, status = app.task, app.status_lbl["text"]
        with (
            patch("threading.Thread.start", side_effect=RuntimeError("simulated")) as start,
            patch.multiple("tkinter.messagebox", showerror=Mock(), showwarning=Mock(), showinfo=Mock()),
        ):
            for action in (app.refresh_account, app.refresh_bookshelf, app.do_search):
                with self.subTest(action=action.__name__):
                    action()
                    self.assertIs(app.task, task)
                    self.assertEqual(app.status_lbl["text"], status)
                    self.assertEqual(app.progress_lbl["text"], "1/3")
                    self.assertTrue(app.btn_shelf_pre.instate(["disabled"]))
            self.assertEqual(start.call_count, 3)

    def select_both_books(self):
        self.select_shelf_book()
        self.poll(("search_done", {"rows": [dict(bid="8", title="Search", author="A")]}))
        self.app.search_tree.selection_set("r0")
        self.app._on_search_select()

    def test_search_finishes_during_task(self):
        app = self.app
        app.kw_var.set("新书")
        actions = (app.btn_shelf_pre, app.btn_shelf_dl, app.btn_pre_search, app.btn_dl_search)
        tasks = ((app.btn_shelf_pre, "precheck_done", "预检完成"),
                 (app.btn_shelf_dl, "download_done", "下载完成"))
        row = dict(bid="10", title="新书", author="B")
        events = (("search_done", {"keyword": "新书", "rows": [row]}),
                  ("search_error", {"keyword": "新书", "message": "模拟搜索错误"}))
        with patch("threading.Thread.start"), patch.object(app, "_show_done_dialog"):
            for button, finish, label in tasks:
                for event, payload in events:
                    self.select_both_books()
                    app.clear_log()
                    app.btn_search.invoke()
                    self.assertTrue(app.search_busy)
                    self.assertTrue(app.btn_search.instate(["disabled"]))
                    self.assertIn("搜索中", app.status_lbl["text"])
                    button.invoke()
                    task, status = app.task, app.status_lbl["text"]
                    self.assertIsNotNone(task)
                    self.assertIn("乙", status)
                    self.poll(("progress", (1, 3, "")), (event, payload))
                    with self.subTest(task=finish, search=event):
                        self.assertIs(app.task, task)
                        self.assertTrue(all(b.instate(["disabled"]) for b in actions))
                        self.assertFalse(app.search_busy)
                        self.assertFalse(app.btn_search.instate(["disabled"]))
                        self.assertEqual(app.progress_lbl["text"], "1/3")
                        self.assertEqual(float(app.pbar["value"]), 1)
                        if event == "search_done":
                            self.assertEqual(app.search_results, [row])
                            self.assertEqual(app.search_tree.set("r0", "title"), "新书")
                            self.assertFalse(app.search_tree.selection())
                        else:
                            self.assertIn("模拟搜索错误", app.log_text.get("1.0", "end"))
                            self.assertEqual(app._selected_search_book()["bid"], "8")
                        self.assertEqual(app.status_lbl["text"], status)
                    self.poll(("progress", (2, 3, "")))
                    self.assertEqual(app.progress_lbl["text"], "2/3")
                    self.poll((finish, {"path": "out", "line": "ok"}))
                    self.assertIsNone(app.task)
                    self.assertIn(label, app.status_lbl["text"])
                    self.assertEqual(float(app.pbar["value"]), 100)
                    self.assertFalse(button.instate(["disabled"]))
                    self.assertEqual(app.btn_dl_search.instate(["disabled"]), event == "search_done")

    def test_search_starts_during_task_and_finishes_after_it(self):
        app = self.app
        self.select_shelf_book()
        app.kw_var.set("甲")
        cases = ((app.btn_shelf_pre, "precheck_done", ("search_done", {"keyword": "甲", "rows": []}),
                  "搜索完成：「甲」0 条"),
                 (app.btn_shelf_dl, "download_done", ("search_error", {"message": "模拟错误"}),
                  "搜索失败：模拟错误"))
        with patch("threading.Thread.start"), patch.object(app, "_show_done_dialog"):
            for button, finish, event, expected in cases:
                button.invoke()
                status = app.status_lbl["text"]
                app.btn_search.invoke()
                with self.subTest(task=finish):
                    self.assertEqual(app.status_lbl["text"], status)
                self.poll((finish, {"path": "out", "line": "ok"}))
                self.assertIsNone(app.task)
                self.assertTrue(app.search_busy)
                self.poll(event)
                self.assertEqual(app.status_lbl["text"], expected)
                self.assertEqual(float(app.pbar["value"]), 100)
                self.assertFalse(app.search_busy)
                self.assertFalse(app.btn_search.instate(["disabled"]))

    def test_idle_search_status(self):
        app = self.app
        app.kw_var.set("甲")
        with patch("threading.Thread.start"):
            app.btn_search.invoke()
            self.poll(("search_done", {"keyword": "甲", "rows": [dict(bid="8", title="甲", author="A")]}))
            self.assertEqual(app.status_lbl["text"], "搜索完成：「甲」1 条")
            app.btn_search.invoke()
            self.assertIn("搜索中", app.status_lbl["text"])
            self.poll(("search_error", {"message": "模拟错误"}))
            self.assertEqual(app.status_lbl["text"], "搜索失败：模拟错误")

    def test_chapter_limit_shared_across_tabs(self):
        app = self.app
        app.nb.select(app.tab_search)
        app.max_var.set("bad")
        app.nb.select(app.tab_shelf)
        self.assertFalse(str(app.max_entry).startswith(str(app.nb) + "."))
        self.assertEqual(app.max_entry.get(), "bad")
        app.max_entry.delete(0, "end")
        app.max_entry.insert(0, "3")
        app.nb.select(app.tab_search)
        self.assertEqual(app.max_entry.get(), "3")

    def test_invalid_chapter_limit_retry(self):
        app = self.app
        self.select_both_books()
        entry = app.max_entry
        actions = ((app.tab_shelf, app.btn_shelf_pre, "precheck", "9"),
                   (app.tab_shelf, app.btn_shelf_dl, "download", "9"),
                   (app.tab_search, app.btn_pre_search, "precheck", "8"),
                   (app.tab_search, app.btn_dl_search, "download", "8"))
        for tab, button, kind, bid in actions:
            for bad in ("bad", "-1"):
                with (self.subTest(bid=bid, kind=kind, bad=bad),
                      patch("threading.Thread.start") as start,
                      patch("tkinter.messagebox.showwarning") as warning,
                      patch.object(entry, "focus_set", wraps=entry.focus_set) as focus):
                    app.nb.select(app.tab_search)
                    app.max_var.set(bad)
                    app.nb.select(tab)
                    entry.selection_clear()
                    button.invoke()
                    start.assert_not_called()
                    warning.assert_called_once()
                    self.assertIsNone(app.task)
                    self.assertEqual(app.nb.select(), str(tab))
                    self.assertFalse(button.instate(["disabled"]))
                    focus.assert_called()
                    self.assertEqual((entry.index("sel.first"), entry.index("sel.last")), (0, len(bad)))
                    entry.delete("sel.first", "sel.last")
                    entry.insert(0, "2")
                    button.invoke()
                    start.assert_called_once()
                    warning.assert_called_once()
                    self.assertEqual((app.task["kind"], app.task["bid"]), (kind, bid))
                    self.assertTrue(all(b.instate(["disabled"]) for _, b, _, _ in actions))
                    app._end_task(True, "done")
                    self.assertTrue(all(not b.instate(["disabled"]) for _, b, _, _ in actions))
                    self.assertEqual(app.shelf_tree.selection(), ("s0",))
                    self.assertEqual(app.search_tree.selection(), ("r0",))

    def test_valid_chapter_limits_reach_workers(self):
        app = self.app
        self.select_both_books()
        chapters = [1, 2, 3]
        for value, limit, expected in (("", 0, chapters), ("0", 0, chapters), (" 2 ", 2, [1, 2])):
            report = {"total": len(expected), "counts": {}}
            with (self.subTest(value=value), patch.object(threading.Thread, "start", threading.Thread.run),
                  patch("tkinter.messagebox.showwarning") as warning, patch("tkinter.messagebox.showerror") as error,
                  patch.object(gui.vip, "load_cookies"), patch.object(gui.vip, "Client") as client,
                  patch.object(gui.pre, "precheck_book", return_value=report) as precheck,
                  patch.object(gui.pre, "save_report", return_value="report.json"),
                  patch.object(gui.pre, "summary_line", return_value="done"),
                  patch.object(gui.core, "download_book", return_value="book.txt") as download,
                  patch.object(app, "_show_done_dialog")):
                client.return_value.chapters.return_value = chapters
                app.max_var.set(value)
                app.nb.select(app.tab_shelf)
                app.btn_shelf_pre.invoke()
                self.poll()
                precheck.assert_called_once()
                self.assertEqual(precheck.call_args.args[1:3], ("9", expected))
                self.assertIsNone(app.task)
                app.nb.select(app.tab_search)
                app.btn_dl_search.invoke()
                self.poll()
                download.assert_called_once()
                self.assertEqual(download.call_args.args[1:4], ("8", "Search", limit))
                self.assertIsNone(app.task)
                warning.assert_not_called()
                error.assert_not_called()

    def test_search_ignores_invalid_chapter_limit(self):
        app = self.app
        app.nb.select(app.tab_search)
        app.max_var.set("bad")
        app.kw_var.set("test")
        with patch("threading.Thread.start") as start, patch("tkinter.messagebox.showwarning") as warning:
            app.btn_search.invoke()
            start.assert_called_once()
            warning.assert_not_called()
        self.assertTrue(app.search_busy)
        self.assertTrue(app.btn_search.instate(["disabled"]))
        self.poll(("search_done", {"rows": []}))
        self.assertFalse(app.search_busy)
        self.assertFalse(app.btn_search.instate(["disabled"]))
        self.assertEqual(app.max_entry.get(), "bad")

    def test_search_rows_match_cli_json(self):
        client = Mock()
        with self.assertRaises(ValueError):
            gui.core.search(client, " ")
        client.get_json.assert_not_called()
        client.get_json.return_value = {"code": 0, "data": {"bookList": [
            {"title": "甲", "bid": 1, "author": "作者"}, None, {"title": "乙"}]}}
        columns, bids = gui.core.search(client, "书名")
        with patch.object(gui.vip, "Client", return_value=client), patch.object(gui.vip, "load_cookies"):
            rows = gui.search_books("书名")
        self.assertEqual([r["title"] for r in rows], columns["小说名称"])
        self.assertEqual(columns["小说作者名称"], ["作者", ""])
        self.assertEqual(bids, ["1", ""])
        self.assertEqual(columns["小说链接"][1], "")

    def test_done_dialog_keeps_original_output(self):
        app = self.app
        dialog = tk.Toplevel(app.root)
        dialog.withdraw()
        path = os.path.join("first", "book.txt")
        with patch.object(tk, "Toplevel", return_value=dialog), patch("tkinter.ttk.Button") as buttons:
            self.poll(("download_done", {"title": "甲", "path": path}))
        actions = {c.kwargs["text"]: c.kwargs["command"] for c in buttons.call_args_list}
        app.last_output = os.path.join("next", "book.txt")
        with patch.object(app, "_open_target") as opened:
            actions["打开文件"]()
            actions["打开目录"]()
        self.assertEqual(opened.call_args_list, [call(path, "输出文件"), call("first", "输出目录")])


if __name__ == "__main__":
    unittest.main()
