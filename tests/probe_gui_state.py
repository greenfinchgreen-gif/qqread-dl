"""只读观察 GUI 故障场景。通过 python tests/bench_local.py --probe 在临时目录执行。"""
from contextlib import contextmanager
from tkinter import messagebox
from unittest.mock import patch


@contextmanager
def fixture(gui, tk):
    root = tk.Tk()
    root.withdraw()
    try:
        app = gui.App(root, auto=False)
        app.kw_var.set("test")
        app.max_var.set("0")
        app.shelf_items = [{"bid": 42, "title": "test", "author": "A"}]
        app.shelf_tree.insert("", "end", iid="s0", values=(42, "test", "A", 0, 3))
        app.shelf_tree.selection_set("s0")
        app._update_action_buttons()
        with (patch("threading.Thread.start") as start,
              patch.object(messagebox, "showwarning") as warning,
              patch.object(messagebox, "showerror"),
              patch.object(messagebox, "showinfo")):
            yield app, start, warning
    finally:
        root.destroy()


def observe(gui, tk):
    results = {}
    for action, flag, button in (
        ("do_search", "search_busy", "btn_search"),
        ("refresh_bookshelf", "shelf_busy", "btn_shelf_refresh"),
        ("refresh_account", "account_busy", "btn_acc_refresh"),
        ("precheck_from_shelf", "task", "btn_shelf_pre"),
        ("download_from_shelf", "task", "btn_shelf_dl"),
    ):
        with fixture(gui, tk) as (app, start, _):
            start.side_effect = [RuntimeError("simulated"), None]
            callback = getattr(app, action)
            escaped = False
            try:
                callback()
            except RuntimeError as error:
                if str(error) != "simulated":
                    raise
                escaped = True
            app._poll()
            busy = bool(getattr(app, flag))
            disabled = bool(getattr(app, button).instate(["disabled"]))
            callback()
            results[action] = dict(escaped=escaped, busy=busy, disabled=disabled, starts=start.call_count)

    with fixture(gui, tk) as (app, start, warning):
        app.max_var.set("invalid")
        app.precheck_from_shelf()
        results["limit"] = dict(warnings=warning.call_count, starts=start.call_count,
                                in_search=str(app.max_entry).startswith(str(app.tab_search) + "."))

    for event in ("search_done", "search_error"):
        with fixture(gui, tk) as (app, _, _):
            app.do_search()
            app.precheck_from_shelf()
            before = app.status_lbl.cget("text")
            app._handle(event, {"keyword": "test", "rows": [], "message": "error"})
            app.q.put(("progress", (1, 3, "")))
            app._poll()
            results[event] = dict(status_changed=before != app.status_lbl.cget("text"),
                                  task_active=bool(app.task),
                                  progress_ok=app.progress_lbl.cget("text").endswith("1/3"))
    return results
