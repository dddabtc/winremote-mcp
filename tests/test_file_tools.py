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
        with pytest.raises(ToolError, match="File not found"):
            _call_tool("FileRead", path=str(tmp_path / "nope.txt"))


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
        assert str(tree) not in out

    def test_empty_and_not_dir(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        assert _call_tool("FileList", path=str(empty)) == "Directory is empty."
        assert _call_tool("FileList", path=str(tmp_path / "missing")) == f"Not a directory: {tmp_path / 'missing'}"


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
