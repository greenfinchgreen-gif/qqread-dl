"""Offline Tk benchmark. Use the same script and Python for both revisions."""
from __future__ import annotations

import statistics
import sys
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import qq_gui as gui


def measure(app, events, runs=7):
    times = []
    for _ in range(runs + 1):  # first iteration warms up Tcl
        app.clear_log()
        for event in events:
            app.q.put(event)
        start = time.perf_counter()
        while not app.q.empty():
            app._poll()
        app.root.update_idletasks()
        times.append((time.perf_counter() - start) * 1000)
    if events[0][0] == "log":
        lines = app.log_text.get("1.0", "end-1c").splitlines()
        expected = events[-gui.LOG_MAX_LINES:]
        assert [s[11:] for s in lines] == [e[1] for e in expected]
    else:
        assert app.progress_lbl.cget("text") == f"{len(events)}/{len(events)}"
    return statistics.median(times[1:])


if __name__ == "__main__":
    root = tk.Tk()
    root.withdraw()
    try:
        app = gui.App(root, auto=False)
        print("Python", sys.version.split()[0], "Tk", root.tk.call("info", "patchlevel"))
        for n in (100, 4000, 10000):
            print(f"{n:5} logs     {measure(app, [('log', f'event {i}') for i in range(n)]):8.3f} ms")
            print(f"{n:5} progress {measure(app, [('progress', (i+1, n, '')) for i in range(n)]):8.3f} ms")
    finally:
        root.destroy()
