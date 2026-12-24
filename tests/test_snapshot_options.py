"""Unit tests for Snapshot window/region/grid/save options."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastmcp.exceptions import ToolError
from PIL import Image

import winremote.desktop as desktop


def _call_tool(tool_name, **kwargs):
    from winremote.__main__ import _get_registered_tools

    return _get_registered_tools()[tool_name].fn(**kwargs)


class _FakeGrab:
    """Stand-in for PIL.ImageGrab that returns solid images of the requested size."""

    def __init__(self, screen_size):
        self.screen_size = screen_size
        self.calls = []

    def grab(self, bbox=None, all_screens=False, **kwargs):
        self.calls.append((bbox, all_screens))
        if bbox is not None:
            return Image.new("RGB", (bbox[2] - bbox[0], bbox[3] - bbox[1]), (240, 240, 240))
        return Image.new("RGB", self.screen_size, (240, 240, 240))


class TestParseRegion:
    def test_none_and_empty(self):
        from winremote.__main__ import _parse_region

        assert _parse_region(None) is None
        assert _parse_region("") is None
        assert _parse_region([]) is None

    def test_list(self):
        from winremote.__main__ import _parse_region

        assert _parse_region([10, 20, 300, 400]) == (10, 20, 300, 400)

    def test_json_string(self):
        from winremote.__main__ import _parse_region

        assert _parse_region("[10, 20, 300, 400]") == (10, 20, 300, 400)

    def test_csv_string(self):
        from winremote.__main__ import _parse_region

        assert _parse_region("10, 20, 300, 400") == (10, 20, 300, 400)

    def test_invalid(self):
        from winremote.__main__ import _parse_region

        with pytest.raises(ValueError, match="four"):
            _parse_region([1, 2, 3])
        with pytest.raises(ValueError, match="integers"):
            _parse_region(["a", "b", "c", "d"])


class TestResolveCaptureRect:
    def test_full_desktop(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        bbox, target = desktop._resolve_capture_rect(0, None, 0)
        assert bbox == (0, 0, 1280, 800)
        assert target == "full desktop"

    def test_region(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        bbox, target = desktop._resolve_capture_rect(0, (100, 50, 500, 300), 0)
        assert bbox == (100, 50, 600, 350)
        assert target == "region x=100 y=50 w=500 h=300"

    def test_region_is_clipped_to_screen(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        bbox, target = desktop._resolve_capture_rect(0, (1200, 700, 200, 200), 0)
        assert bbox == (1200, 700, 1280, 800)
        assert target == "region x=1200 y=700 w=80 h=100"

    def test_region_outside_screen(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        with pytest.raises(ValueError, match="outside the screen"):
            desktop._resolve_capture_rect(0, (1300, 0, 100, 100), 0)

    def test_window(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        monkeypatch.setattr(desktop, "HAS_WIN32", True)
        fake_gui = SimpleNamespace(
            IsWindow=lambda hwnd: hwnd == 555,
            GetWindowText=lambda hwnd: "Notepad",
            GetWindowRect=lambda hwnd: (100, 120, 500, 420),
        )
        monkeypatch.setattr(desktop, "win32gui", fake_gui)
        bbox, target = desktop._resolve_capture_rect(555, None, 0)
        assert bbox == (100, 120, 500, 420)
        assert target == "window [555] 'Notepad'"

    def test_window_clipped_to_screen(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        monkeypatch.setattr(desktop, "HAS_WIN32", True)
        fake_gui = SimpleNamespace(
            IsWindow=lambda hwnd: True,
            GetWindowText=lambda hwnd: "Wide",
            GetWindowRect=lambda hwnd: (1000, 700, 1500, 900),
        )
        monkeypatch.setattr(desktop, "win32gui", fake_gui)
        bbox, _ = desktop._resolve_capture_rect(555, None, 0)
        assert bbox == (1000, 700, 1280, 800)

    def test_window_not_found(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        monkeypatch.setattr(desktop, "HAS_WIN32", True)
        monkeypatch.setattr(desktop, "win32gui", SimpleNamespace(IsWindow=lambda hwnd: False))
        with pytest.raises(ValueError, match="not found"):
            desktop._resolve_capture_rect(404, None, 0)

    def test_minimized_window(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        monkeypatch.setattr(desktop, "HAS_WIN32", True)
        fake_gui = SimpleNamespace(
            IsWindow=lambda hwnd: True,
            GetWindowText=lambda hwnd: "Notepad",
            GetWindowRect=lambda hwnd: (-32000, -32000, -31840, -31960),
        )
        monkeypatch.setattr(desktop, "win32gui", fake_gui)
        with pytest.raises(ValueError, match="minimized"):
            desktop._resolve_capture_rect(555, None, 0)

    def test_window_and_region_conflict(self, monkeypatch):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: (0, 0, 1280, 800))
        with pytest.raises(ValueError, match="either 'window' or 'region'"):
            desktop._resolve_capture_rect(555, (0, 0, 10, 10), 0)


class TestCaptureSnapshot:
    def _patch(self, monkeypatch, screen=(0, 0, 1280, 800)):
        monkeypatch.setattr(desktop, "_virtual_screen_rect", lambda: screen)
        fake = _FakeGrab((screen[2], screen[3]))
        monkeypatch.setattr(desktop, "ImageGrab", fake)
        return fake

    def test_region_capture_meta_and_jpeg(self, monkeypatch):
        fake = self._patch(monkeypatch)
        b64, meta = desktop.capture_snapshot(quality=70, region=(100, 50, 300, 200))
        assert fake.calls == [((100, 50, 400, 250), True)]
        assert meta["target"] == "region x=100 y=50 w=300 h=200"
        assert meta["region"] == {"x": 100, "y": 50, "width": 300, "height": 200}
        assert meta["native"] == {"width": 300, "height": 200}
        assert meta["image"] == {"width": 300, "height": 200}
        assert meta["scale"] == 1.0
        img = Image.open(io.BytesIO(base64.b64decode(b64)))
        assert img.format == "JPEG"
        assert img.size == (300, 200)

    def test_max_width_scaling_reported(self, monkeypatch):
        self._patch(monkeypatch)
        _, meta = desktop.capture_snapshot(region=(0, 0, 400, 200), max_width=100)
        assert meta["native"] == {"width": 400, "height": 200}
        assert meta["image"] == {"width": 100, "height": 50}
        assert meta["scale"] == 0.25

    def test_grid_overlay(self, monkeypatch):
        self._patch(monkeypatch)
        b64_plain, _ = desktop.capture_snapshot(region=(100, 50, 300, 200))
        b64_grid, meta = desktop.capture_snapshot(region=(100, 50, 300, 200), grid=True, grid_step=100)
        assert meta["grid"] is True
        assert meta["grid_step"] == 100
        plain = Image.open(io.BytesIO(base64.b64decode(b64_plain))).convert("RGB")
        gridded = Image.open(io.BytesIO(base64.b64decode(b64_grid))).convert("RGB")
        # Vertical grid line at screen x=200 -> image x=100 (region starts at x=100).
        assert gridded.getpixel((100, 120))[0] < plain.getpixel((100, 120))[0] - 30
        # A cell interior away from grid lines and labels stays untouched.
        assert gridded.getpixel((50, 30)) == plain.getpixel((50, 30))

    def test_grid_draw_function_places_lines_and_labels(self):
        img = Image.new("RGB", (300, 200), (255, 255, 255))
        desktop._draw_grid(img, origin_x=100, origin_y=50, scale=1.0, step=100)
        # Vertical lines at screen x=100,200,300 -> image x=0,100,200.
        assert img.getpixel((100, 120)) != (255, 255, 255)
        # Horizontal lines at screen y=100,200 -> image y=50,150.
        assert img.getpixel((250, 50)) != (255, 255, 255)
        # Cell interior remains white.
        assert img.getpixel((50, 120)) == (255, 255, 255)

    def test_save_jpg_creates_file_and_reports_meta(self, monkeypatch, tmp_path):
        self._patch(monkeypatch)
        target = tmp_path / "sub" / "shot.jpg"
        _, meta = desktop.capture_snapshot(region=(0, 0, 200, 100), save_path=str(target))
        assert target.exists()
        saved = meta["saved"]
        assert saved["path"] == str(target)
        assert saved["format"] == "JPEG"
        assert saved["bytes"] == target.stat().st_size
        assert Image.open(target).size == (200, 100)

    def test_save_png_creates_png(self, monkeypatch, tmp_path):
        self._patch(monkeypatch)
        target = tmp_path / "shot.png"
        _, meta = desktop.capture_snapshot(region=(0, 0, 120, 80), save_path=str(target))
        assert meta["saved"]["format"] == "PNG"
        img = Image.open(target)
        assert img.format == "PNG"
        assert img.size == (120, 80)

    def test_save_without_extension_appends_jpg(self, monkeypatch, tmp_path):
        self._patch(monkeypatch)
        _, meta = desktop.capture_snapshot(region=(0, 0, 100, 50), save_path=str(tmp_path / "shot"))
        assert meta["saved"]["path"].endswith("shot.jpg")
        assert meta["saved"]["format"] == "JPEG"
        assert (tmp_path / "shot.jpg").exists()

    def test_save_to_directory_creates_timestamped_file(self, monkeypatch, tmp_path):
        self._patch(monkeypatch)
        _, meta = desktop.capture_snapshot(region=(0, 0, 100, 50), save_path=str(tmp_path) + "/")
        saved_path = Path(meta["saved"]["path"])
        assert saved_path.parent == tmp_path
        assert saved_path.name.startswith("snapshot-")
        assert saved_path.suffix == ".jpg"
        assert saved_path.exists()


class TestSnapshotTool:
    def _meta(self, **overrides):
        meta = {
            "target": "window [555] 'Notepad'",
            "region": {"x": 10, "y": 20, "width": 200, "height": 100},
            "native": {"width": 200, "height": 100},
            "image": {"width": 100, "height": 50},
            "scale": 0.5,
            "grid": True,
            "grid_step": 100,
            "saved": {"path": r"C:\temp\shot.jpg", "bytes": 1234, "format": "JPEG"},
        }
        meta.update(overrides)
        return meta

    def test_reports_scale_mapping_grid_and_saved(self):
        with patch("winremote.__main__.desktop") as mock_desktop:
            mock_desktop.capture_snapshot.return_value = ("base64data", self._meta())
            mock_desktop.enumerate_windows.return_value = []
            mock_desktop.get_interactive_elements.return_value = []
            mock_desktop._get_system_language.return_value = "en-US"

            result = _call_tool(
                "Snapshot",
                window=555,
                max_width=100,
                grid=True,
                grid_step=100,
                save_path=r"C:\temp\shot.jpg",
            )

        mock_desktop.capture_snapshot.assert_called_once_with(
            quality=75,
            max_width=100,
            monitor=0,
            window=555,
            region=None,
            grid=True,
            grid_step=100,
            save_path=r"C:\temp\shot.jpg",
        )
        texts = [item.text for item in result if hasattr(item, "text")]
        images = [item for item in result if hasattr(item, "data")]
        assert len(images) == 1
        text = texts[0]
        assert "**Screenshot:** window [555] 'Notepad'" in text
        assert "native 200x100; image 100x50; scale 0.500" in text
        assert "**Coordinate mapping:** screen_x = 10 + image_x / 0.500" in text
        assert "**Grid:** step 100 px in screen coordinates" in text
        assert "**Saved:** C:\\temp\\shot.jpg (1234 bytes, JPEG)" in text

    def test_save_only_has_no_image_content(self):
        with patch("winremote.__main__.desktop") as mock_desktop:
            mock_desktop.capture_snapshot.return_value = ("", self._meta())
            mock_desktop.enumerate_windows.return_value = []
            mock_desktop.get_interactive_elements.return_value = []
            mock_desktop._get_system_language.return_value = "en-US"

            result = _call_tool("Snapshot", use_vision=False, save_path=r"C:\temp\shot.jpg")

        assert [item for item in result if hasattr(item, "data")] == []
        text = next(item.text for item in result if hasattr(item, "text"))
        assert "**Saved:** C:\\temp\\shot.jpg (1234 bytes, JPEG)" in text
        assert mock_desktop.capture_snapshot.call_args.kwargs["save_path"] == r"C:\temp\shot.jpg"

    def test_window_and_region_conflict_raises(self):
        with pytest.raises(ToolError, match="either 'window' or 'region'"):
            _call_tool("Snapshot", window=555, region=[0, 0, 10, 10])

    def test_invalid_region_raises(self):
        with pytest.raises(ToolError, match="region must be"):
            _call_tool("Snapshot", region=[0, 0, 10])
