"""Local output names, ordered text and atomic publication. No network dependencies."""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from contextlib import AbstractContextManager
from itertools import count
from pathlib import Path


def book_stem(title, bid) -> str:
    """Keep ordinary titles intact, including when running on Windows."""
    for value in (title, bid, "未命名"):
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", str(value or "")).strip().rstrip(". ")
        name = name.encode("utf-8")[:200].decode("utf-8", "ignore").rstrip(". ")
        if name:
            if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$",
                            name.split(".")[0].rstrip(), re.I):
                name = "_" + name
            return name
    raise ValueError("书名为空")


def _stage(path: Path, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    return tempfile.NamedTemporaryFile(mode="w", encoding=encoding, dir=path.parent,
                                       prefix=path.name + ".", suffix=".part", delete=False)


def _publish(source: str, target: Path) -> str:
    """Create a complete file without replacing a simultaneous or earlier export."""
    for n in count(1):
        dest = target if n == 1 else target.with_name(f"{target.stem} ({n}){target.suffix}")
        try:
            if os.name == "nt":
                os.rename(source, dest)  # Windows refuses an existing destination.
            else:
                os.link(source, dest)
                os.unlink(source)
            return str(dest)
        except FileExistsError:
            continue


def save_json(path, payload, *, replace=False) -> str:
    target = Path(path)
    tmp = _stage(target)
    try:
        with tmp:
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
        if replace:
            os.replace(tmp.name, target)
            return str(target)
        return _publish(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


class StreamWriter(AbstractContextManager):
    """Flush each contiguous prefix. Keep an interrupted export as a distinct .part."""

    def __init__(self, path, encoding="utf-8", *, expected=None, progress=None):
        self.path = str(path)
        self._fh = _stage(Path(path), encoding)
        self._lock = threading.Lock()
        self._pending: dict[int, str] = {}
        self._next = -1  # header
        self.expected = expected
        self.progress = progress

    @property
    def written(self):
        return max(self._next, 0)

    @property
    def next_index(self):
        with self._lock:
            return self._next

    def put(self, idx: int, text: str) -> None:
        with self._lock:
            if self._fh.closed or idx < self._next or idx in self._pending:
                raise ValueError(f"文件已关闭或序号重复：{idx}")
            if self.expected is not None and idx >= self.expected:
                raise ValueError(f"章节序号越界：{idx}")
            self._pending[idx] = text
            if idx != self._next:
                return
            while self._next in self._pending:
                self._fh.write(self._pending[self._next])
                del self._pending[self._next]
                self._next += 1
            self._fh.flush()
            if self.progress and self.written:
                self.progress(self.written, self.expected)

    def close(self):
        with self._lock:
            if self._fh.closed:
                return
            self._fh.close()
            if self._next < 0 or self._pending or self.expected not in (None, self.written):
                raise RuntimeError(f"输出不完整，已连续写入 {self.written} 章：{self._fh.name}")
            self.path = _publish(self._fh.name, Path(self.path))

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close()
        else:
            self._fh.close()
