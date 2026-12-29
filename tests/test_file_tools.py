"""Unit tests for file tools (FileRead/FileWrite/FileList/FileSearch)."""

from __future__ import annotations

import base64
import os
import re

import pytest
from fastmcp.exceptions import ToolError

_TASK_PREFIX = re.compile(r"^\[task:[^\]]+\]\s*")


def _call_tool(tool_name, **kwargs):
    from winremote.__main__ import _get_registered_tools

    out = _get_registered_tools()[tool_name].fn(**kwargs)
    if isinstance(out, str):
        out = _TASK_PREFIX.sub("", out, count=1)
    return out


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class TestFileRead:
    def test_default_reads_whole_text(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("one\ntwo\nthree\n", encoding="utf-8")
        assert _call_tool("FileRead", path=str(p)) == "one\ntwo\nthree\n"

    def test_offset_and_limit_lines(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("l1\nl2\nl3\nl4\nl5\n", encoding="utf-8")
        out = _call_tool("FileRead", path=str(p), offset=2, limit=2)
        assert out.startswith("[lines 3-4 of 5]\n")
        assert "l3\nl4\n" in out
        assert "l1" not in out and "l5" not in out
        assert "[... 1 more lines; next offset=4]" in out

    def test_offset_only_reads_to_end(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("l1\nl2\nl3\nl4\nl5\n", encoding="utf-8")
        out = _call_tool("FileRead", path=str(p), offset=2)
        assert out.startswith("[lines 3-5 of 5]\n")
        assert "l3\nl4\nl5\n" in out
        assert "more lines" not in out

    def test_limit_only_reads_from_start(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("l1\nl2\nl3\n", encoding="utf-8")
        out = _call_tool("FileRead", path=str(p), limit=2)
        assert out.startswith("[lines 1-2 of 3]\n")
        assert "l1\nl2\n" in out
        assert "l3" not in out
        assert "[... 1 more lines; next offset=2]" in out

    def test_offset_past_eof(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("l1\nl2\n", encoding="utf-8")
        assert _call_tool("FileRead", path=str(p), offset=99) == "[offset 99 is past end of file (2 lines)]"

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.txt"
        p.write_text("", encoding="utf-8")
        assert _call_tool("FileRead", path=str(p)) == ""
        assert _call_tool("FileRead", path=str(p), offset=0, limit=10) == "[empty file]"

    def test_last_line_without_trailing_newline(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("a\nb", encoding="utf-8")
        out = _call_tool("FileRead", path=str(p), offset=1)
        assert out == "[lines 2-2 of 2]\nb"

    def test_explicit_encoding(self, tmp_path):
        p = tmp_path / "cp1251.txt"
        p.write_bytes("Привет".encode("cp1251"))
        assert _call_tool("FileRead", path=str(p), encoding="cp1251") == "Привет"

    def test_binary_whole_and_slice(self, tmp_path):
        p = tmp_path / "b.bin"
        data = bytes(range(10))
        p.write_bytes(data)
        assert _call_tool("FileRead", path=str(p), encoding="binary") == _b64(data)
        assert _call_tool("FileRead", path=str(p), encoding="binary", offset=2, limit=3) == _b64(data[2:5])
        assert _call_tool("FileRead", path=str(p), encoding="binary", offset=7) == _b64(data[7:])

    def test_missing_file(self, tmp_path):
        with pytest.raises(ToolError) as exc:
            _call_tool("FileRead", path=str(tmp_path / "nope.txt"))
        msg = str(exc.value)
        assert "File not found" in msg
        assert "resolved to" in msg and "absolute" in msg


class TestFileWrite:
    def test_default_writes_verbatim(self, tmp_path):
        p = tmp_path / "a.txt"
        out = _call_tool("FileWrite", path=str(p), content="a\nb\n")
        assert "Written 4 chars" in out
        assert p.read_bytes() == b"a\nb\n"

    def test_newline_crlf(self, tmp_path):
        p = tmp_path / "a.txt"
        _call_tool("FileWrite", path=str(p), content="a\r\nb\rc\n", newline="crlf")
        assert p.read_bytes() == b"a\r\nb\r\nc\r\n"

    def test_newline_lf(self, tmp_path):
        p = tmp_path / "a.txt"
        _call_tool("FileWrite", path=str(p), content="a\r\nb\rc\n", newline="lf")
        assert p.read_bytes() == b"a\nb\nc\n"

    def test_newline_aliases(self, tmp_path):
        p1 = tmp_path / "w.txt"
        _call_tool("FileWrite", path=str(p1), content="a\nb", newline="windows")
        assert p1.read_bytes() == b"a\r\nb"
        p2 = tmp_path / "n.txt"
        _call_tool("FileWrite", path=str(p2), content="a\nb", newline="native")
        assert p2.read_bytes() == ("a" + os.linesep + "b").encode()

    def test_invalid_newline(self, tmp_path):
        with pytest.raises(ToolError, match="invalid newline mode"):
            _call_tool("FileWrite", path=str(tmp_path / "a.txt"), content="x", newline="mac")

    def test_append_and_encoding(self, tmp_path):
        p = tmp_path / "cp1251.txt"
        _call_tool("FileWrite", path=str(p), content="Привет", encoding="cp1251")
        _call_tool("FileWrite", path=str(p), content=", мир", encoding="cp1251", append=True, newline="lf")
        assert p.read_bytes() == "Привет, мир".encode("cp1251")

    def test_creates_parent_dirs(self, tmp_path):
        p = tmp_path / "new" / "dir" / "a.txt"
        _call_tool("FileWrite", path=str(p), content="ok")
        assert p.read_text(encoding="utf-8") == "ok"


class TestFileList:
    @pytest.fixture()
    def tree(self, tmp_path):
        (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
        (tmp_path / "b.log").write_text("x", encoding="utf-8")
        (tmp_path / ".hidden").write_text("h", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "nested.txt").write_text("nn", encoding="utf-8")
        hidden_dir = tmp_path / ".hdir"
        hidden_dir.mkdir()
        (hidden_dir / "inside.txt").write_text("i", encoding="utf-8")
        return tmp_path

    def test_default_full_paths_not_recursive(self, tree):
        out = _call_tool("FileList", path=str(tree))
        assert "Path" in out
        assert str(tree / "a.txt") in out
        assert str(tree / "sub") in out
        assert "nested.txt" not in out
        assert ".hidden" not in out

    def test_names_only(self, tree):
        out = _call_tool("FileList", path=str(tree), full_paths=False)
        assert "Name" in out
        assert "a.txt" in out
        assert "sub" in out
        assert str(tree / "a.txt") not in out

    def test_recursive(self, tree):
        out = _call_tool("FileList", path=str(tree), recursive=True)
        assert str(tree / "a.txt") in out
        assert str(tree / "sub" / "nested.txt") in out
        assert ".hidden" not in out
        assert "inside.txt" not in out

    def test_recursive_show_hidden(self, tree):
        out = _call_tool("FileList", path=str(tree), recursive=True, show_hidden=True)
        assert str(tree / ".hidden") in out
        assert str(tree / ".hdir" / "inside.txt") in out

    def test_recursive_relative_paths(self, tree):
        out = _call_tool("FileList", path=str(tree), recursive=True, full_paths=False)
        assert "sub" + os.sep + "nested.txt" in out
        # root dir appears only in the metadata line, not in entry rows
        assert str(tree) not in "\n".join(out.splitlines()[1:])

    def test_empty_and_not_dir(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        assert _call_tool("FileList", path=str(empty)) == "Directory is empty."
        with pytest.raises(ToolError) as exc:
            _call_tool("FileList", path=str(tmp_path / "missing"))
        msg = str(exc.value)
        assert "Not a directory" in msg and "path does not exist" in msg
        assert "resolved to" in msg and "absolute" in msg
        f = tmp_path / "not_a_dir.txt"
        f.write_text("x", encoding="utf-8")
        with pytest.raises(ToolError, match="it is a file, not a directory"):
            _call_tool("FileList", path=str(f))


class TestFileSearch:
    @pytest.fixture()
    def tree(self, tmp_path):
        (tmp_path / "a.txt").write_text("a", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "b.txt").write_text("b", encoding="utf-8")
        deep = sub / "deep"
        deep.mkdir()
        (deep / "c.txt").write_text("c", encoding="utf-8")
        return tmp_path

    def test_default_is_not_recursive(self, tree):
        out = _call_tool("FileSearch", pattern="*.txt", path=str(tree))
        assert "Found 1 files (non-recursive)" in out
        assert str(tree / "a.txt") in out
        assert "b.txt" not in out
        assert "c.txt" not in out

    def test_recursive_opt_in(self, tree):
        out = _call_tool("FileSearch", pattern="*.txt", path=str(tree), recursive=True)
        assert "Found 3 files (recursive)" in out
        assert str(tree / "sub" / "b.txt") in out
        assert str(tree / "sub" / "deep" / "c.txt") in out

    def test_no_matches_reports_scope(self, tree):
        out = _call_tool("FileSearch", pattern="*.md", path=str(tree))
        assert "(non-recursive; pass recursive=true to search subdirectories)" in out
        out_rec = _call_tool("FileSearch", pattern="*.md", path=str(tree), recursive=True)
        assert out_rec.endswith("(recursive)")
        assert "pass recursive=true" not in out_rec

    def test_limit(self, tmp_path):
        for i in range(5):
            (tmp_path / f"f{i}.txt").write_text("x", encoding="utf-8")
        out = _call_tool("FileSearch", pattern="*.txt", path=str(tmp_path), limit=2)
        assert "Found 5 files (non-recursive; showing first 2):" in out
        assert out.count(" bytes)") == 2


class TestFileListOptions:
    @staticmethod
    def _files(root, n=5):
        for i in range(n):
            (root / f"f{i:02d}.txt").write_text("x", encoding="utf-8")

    @staticmethod
    def _pos(out: str, needle: str) -> int:
        for i, line in enumerate(out.splitlines()):
            if needle in line:
                return i
        return -1

    def test_limit_offset_and_footer(self, tmp_path):
        self._files(tmp_path, 5)
        out = _call_tool("FileList", path=str(tmp_path), limit=2, offset=1)
        assert "showing 2-3 of 5" in out
        assert "next offset=3" in out
        assert "f01.txt" in out and "f02.txt" in out
        assert "f00.txt" not in out and "f03.txt" not in out
        out2 = _call_tool("FileList", path=str(tmp_path), limit=2, offset=3)
        assert "showing 4-5 of 5" in out2
        assert "next offset" not in out2
        out3 = _call_tool("FileList", path=str(tmp_path), limit=2, offset=5)
        assert "past end" in out3 and "offset 0..4" in out3

    def test_default_limit_100(self, tmp_path):
        self._files(tmp_path, 101)
        out = _call_tool("FileList", path=str(tmp_path))
        assert "showing 1-100 of 101" in out
        assert "next offset=100" in out
        assert sum(1 for line in out.splitlines() if "FILE" in line) == 100
        out_all = _call_tool("FileList", path=str(tmp_path), limit=0)
        assert "showing 1-101 of 101" in out_all
        assert "next offset" not in out_all
        assert sum(1 for line in out_all.splitlines() if "FILE" in line) == 101

    def test_sort_by_name_default(self, tmp_path):
        for name in ("c.txt", "a.txt", "b.txt"):
            (tmp_path / name).write_text("x", encoding="utf-8")
        out = _call_tool("FileList", path=str(tmp_path))
        assert "sort=name asc" in out
        assert self._pos(out, "a.txt") < self._pos(out, "b.txt") < self._pos(out, "c.txt")

    def test_sort_by_mtime_and_newest_first(self, tmp_path):
        for name, ts in (("old.txt", 1000), ("mid.txt", 2000), ("new.txt", 3000)):
            f = tmp_path / name
            f.write_text("x", encoding="utf-8")
            os.utime(f, (ts, ts))
        out = _call_tool("FileList", path=str(tmp_path), sort_by="mtime")
        assert "sort=mtime asc" in out
        assert self._pos(out, "old.txt") < self._pos(out, "mid.txt") < self._pos(out, "new.txt")
        out_new = _call_tool("FileList", path=str(tmp_path), sort_by="mtime", newest_first=True)
        assert "sort=mtime desc" in out_new
        assert self._pos(out_new, "new.txt") < self._pos(out_new, "mid.txt") < self._pos(out_new, "old.txt")

    def test_sort_by_size_and_newest_first(self, tmp_path):
        for name, size in (("small.bin", 1), ("big.bin", 100), ("med.bin", 10)):
            (tmp_path / name).write_bytes(b"x" * size)
        out = _call_tool("FileList", path=str(tmp_path), sort_by="size")
        assert "sort=size asc" in out
        assert self._pos(out, "small.bin") < self._pos(out, "med.bin") < self._pos(out, "big.bin")
        out_big = _call_tool("FileList", path=str(tmp_path), sort_by="size", newest_first=True)
        assert "sort=size desc" in out_big
        assert self._pos(out_big, "big.bin") < self._pos(out_big, "med.bin") < self._pos(out_big, "small.bin")

    def test_invalid_sort_by(self, tmp_path):
        with pytest.raises(ToolError, match="invalid sort_by"):
            _call_tool("FileList", path=str(tmp_path), sort_by="owner")

    def test_pattern_glob_substring_and_recursive(self, tmp_path):
        (tmp_path / "report.txt").write_text("r", encoding="utf-8")
        (tmp_path / "notes.md").write_text("n", encoding="utf-8")
        (tmp_path / "report2026.log").write_text("l", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "report_sub.txt").write_text("s", encoding="utf-8")
        (sub / "other.md").write_text("o", encoding="utf-8")

        out = _call_tool("FileList", path=str(tmp_path), pattern="report*")
        assert "pattern='report*'" in out and "scope=top-level" in out
        assert "report.txt" in out and "report2026.log" in out
        assert "notes.md" not in out and "report_sub.txt" not in out
        out_substr = _call_tool("FileList", path=str(tmp_path), pattern="report")
        assert "report.txt" in out_substr and "report2026.log" in out_substr and "notes.md" not in out_substr

        out_rec = _call_tool("FileList", path=str(tmp_path), recursive=True, pattern="*.txt")
        assert "scope=recursive" in out_rec
        assert "report.txt" in out_rec and "report_sub.txt" in out_rec
        assert "notes.md" not in out_rec and "other.md" not in out_rec
        out_rel = _call_tool("FileList", path=str(tmp_path), recursive=True, pattern="sub/report*")
        assert "report_sub.txt" in out_rel and "report.txt" not in out_rel
        out_none = _call_tool("FileList", path=str(tmp_path), pattern="*.zzz")
        assert "No entries matching pattern '*.zzz'" in out_none and "top-level" in out_none


class TestFilePathResolutionAndHints:
    def test_relative_paths_resolve_against_temp(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEMP", str(tmp_path))
        monkeypatch.setenv("TMP", str(tmp_path))
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "a.txt").write_text("hello", encoding="utf-8")

        out = _call_tool("FileList", path="sub")
        assert str(sub) in out and "a.txt" in out
        assert _call_tool("FileRead", path="sub/a.txt") == "hello"
        written = _call_tool("FileWrite", path="out.txt", content="x")
        assert "out.txt" in written and (tmp_path / "out.txt").read_text(encoding="utf-8") == "x"
        found = _call_tool("FileSearch", pattern="*.txt", path=".")
        assert str(tmp_path / "out.txt") in found

    def test_relative_missing_hint(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEMP", str(tmp_path))
        monkeypatch.setenv("TMP", str(tmp_path))
        with pytest.raises(ToolError) as exc:
            _call_tool("FileList", path="Downloads")
        msg = str(exc.value)
        assert "Not a directory: Downloads" in msg
        assert str(tmp_path / "Downloads") in msg
        assert "relative paths resolve against %TEMP%" in msg
        assert "absolute Windows path" in msg
        (tmp_path / "Downloads").mkdir()
        assert _call_tool("FileList", path="Downloads") == "Directory is empty."

    def test_file_search_missing_path_hint(self, tmp_path):
        with pytest.raises(ToolError) as exc:
            _call_tool("FileSearch", pattern="*", path=str(tmp_path / "nope"))
        msg = str(exc.value)
        assert "Not a directory" in msg and "resolved to" in msg and "absolute" in msg

    def test_file_read_directory_hint(self, tmp_path):
        with pytest.raises(ToolError, match="is a directory") as exc:
            _call_tool("FileRead", path=str(tmp_path))
        assert "FileList" in str(exc.value) and "resolved to" in str(exc.value)

    def test_file_write_directory_hint(self, tmp_path):
        with pytest.raises(ToolError, match="is a directory") as exc:
            _call_tool("FileWrite", path=str(tmp_path), content="x")
        assert "resolved to" in str(exc.value) and "absolute" in str(exc.value)

    def test_legacy_file_download_missing_hint(self, tmp_path):
        with pytest.raises(ToolError) as exc:
            _call_tool("FileDownload", path=str(tmp_path / "nope.bin"))
        msg = str(exc.value)
        assert "File not found" in msg and "resolved to" in msg and "absolute" in msg
