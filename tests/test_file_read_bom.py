"""Tests for FileRead BOM auto-detection."""

from __future__ import annotations

import base64

import pytest
from fastmcp.exceptions import ToolError


def _read(path, encoding=None):
    from winremote import __main__

    if encoding is None:
        return __main__.FileRead(str(path))
    return __main__.FileRead(str(path), encoding=encoding)


@pytest.mark.parametrize(
    "data",
    [
        "привет\n".encode("utf-8"),
        b"\xef\xbb\xbf" + "привет\n".encode("utf-8"),
        "привет\n".encode("utf-16"),
        b"\xfe\xff" + "привет\n".encode("utf-16-be"),
        "привет\n".encode("utf-32"),
        b"\x00\x00\xfe\xff" + "привет\n".encode("utf-32-be"),
    ],
    ids=["utf8-nobom", "utf8-bom", "utf16-le-bom", "utf16-be-bom", "utf32-le-bom", "utf32-be-bom"],
)
def test_fileread_strips_bom(tmp_path, data):
    f = tmp_path / "text.txt"
    f.write_bytes(data)
    out = _read(f)
    assert out == "привет\n"
    assert "\ufeff" not in out


def test_fileread_auto_alias(tmp_path):
    f = tmp_path / "auto.txt"
    f.write_bytes(b"\xef\xbb\xbf" + "авто".encode())
    assert _read(f, "auto") == "авто"


def test_fileread_explicit_encoding_not_overridden(tmp_path):
    f = tmp_path / "cp1251.txt"
    f.write_bytes("привет".encode("cp1251"))
    assert _read(f, "cp1251") == "привет"


def test_fileread_binary_keeps_bytes(tmp_path):
    f = tmp_path / "bin.dat"
    data = b"\xef\xbb\xbf\x00\x01hello"
    f.write_bytes(data)
    out = _read(f, "binary")
    assert base64.b64decode(out) == data


def test_fileread_missing_file(tmp_path):
    with pytest.raises(ToolError, match="File not found"):
        _read(tmp_path / "missing.txt")
