# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round-3 audit: tests that kill the surviving mutants (R3-1) and cover R3-2..R3-4."""
import io
import pickle

import pikepdf
import pytest
from PIL import Image

from belegtool_compress import compress as C
from belegtool_compress import cpu, pixels, raster
from belegtool_compress.compress import CompressionCancelled
from test_compress_strict import _blank_pdf, _noisy_pdf


def _pages_pdf(n=6) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(n):
        pdf.add_blank_page(page_size=(100, 100))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


# ---- R3-1 -------------------------------------------------------------------

@pytest.mark.parametrize("strict", [True, False])
def test_cancel_during_the_last_method_propagates(strict):
    """Cancel flips True only AFTER the loop-top check: the per-page check raises inside the
    method, which must not be swallowed as a method failure (m6)."""
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 1

    with pytest.raises(CompressionCancelled):
        C.compress_all_methods(_noisy_pdf(), dpi=100, strict=strict, cancel=cancel,
                               config=C.CompressionConfig(methods=("jpg",)))


def test_cancel_mid_render_stops_the_page_loop(monkeypatch):
    rendered = []
    real = C._render_one_page

    def spy(*a, **k):
        rendered.append(1)
        return real(*a, **k)

    monkeypatch.setattr(C, "_render_one_page", spy)
    with pytest.raises(CompressionCancelled):
        C._render_pdf_as_images(_pages_pdf(6), dpi=50, method="jpg", cancel=lambda: len(rendered) >= 2)
    assert len(rendered) == 2


def test_compress_pdf_bytes_never_returns_a_truncated_document():
    data = _noisy_pdf(userunit_page2=1e7)      # page 2 cannot be rendered -> 1-page candidate
    assert C.compress_pdf_bytes(data, dpi=100, method="jpg") == data


def test_compress_pdf_bytes_returns_smaller_result_when_complete():
    data = _noisy_pdf()
    out = C.compress_pdf_bytes(data, dpi=60, method="jpg")
    assert len(out) < len(data)
    assert C._strict_page_count(out) == 2


def test_all_methods_are_sorted_smallest_first(monkeypatch):
    """Methods are forced to produce DEcreasing sizes in config order, so only a real sort passes."""
    real = C._render_pdf_as_images
    dpis = {"jpg": 100, "jpg_color": 50, "png": 20}

    def by_method(input_bytes, dpi, method, config, cancel, **kw):
        return real(input_bytes, dpi=dpis[method], method=method, config=config, cancel=cancel, **kw)

    monkeypatch.setattr(C, "_render_pdf_as_images", by_method)
    monkeypatch.setattr(C, "recompress_with_pikepdf", lambda b: b)
    res = C.compress_all_methods(_noisy_pdf(), dpi=100,
                                 config=C.CompressionConfig(methods=("jpg", "jpg_color", "png", "pikepdf")))
    sizes = [len(v) for v in res.values()]
    assert len(sizes) == 3 and sizes == sorted(sizes)
    assert list(res)[0] == "png"


def test_pixel_budget_value():
    dpi = pixels.capped_dpi_for_size(14400, 14400, 600)
    px = (14400 * dpi / 72) ** 2
    assert 0.9 * 64e6 < px <= 64e6
    assert pixels.MAX_RENDER_PIXELS == 64_000_000


def test_render_one_page_applies_the_pixel_budget():
    seen = {}

    class Doc:
        def page_size(self, i):
            return (14400.0, 14400.0)

        def render(self, i, dpi, gray=False):
            seen["dpi"] = dpi
            return Image.new("L", (4, 4))

    C._render_one_page(Doc(), 0, 600, "jpg", C.CompressionConfig(max_long_edge_pt=None), "L")
    assert 0.9 * 64e6 < (14400 * seen["dpi"] / 72) ** 2 <= 64e6


def test_remote_session_from_sessionname(monkeypatch):
    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    monkeypatch.setenv("SESSIONNAME", "RDP-Tcp#1")
    assert cpu.is_remote_session() is True
    monkeypatch.setenv("SESSIONNAME", "Console")
    assert cpu.is_remote_session() is False
    monkeypatch.delenv("SESSIONNAME")
    assert cpu.is_remote_session() is False


# ---- R3-2 -------------------------------------------------------------------

def test_rgb_render_does_not_copy_the_frame(monkeypatch):
    calls = []
    real = Image.Image.convert

    def spy(self, mode=None, *a, **k):
        calls.append((self.mode, mode))
        return real(self, mode, *a, **k)

    data = _noisy_pdf()
    with raster.open_pdf(data) as s:
        monkeypatch.setattr(Image.Image, "convert", spy)
        rgb = s.render(0, 50, gray=False)
        assert calls == []
        grey = s.render(0, 50, gray=True)
        monkeypatch.undo()
        assert rgb.mode == "RGB" and grey.mode == "L"
        assert grey.tobytes() == rgb.convert("L").tobytes()


def test_workers_for_ram_pure():
    f = cpu.workers_for_ram
    assert f(4, 100, avail=0) == 4                       # unknown -> no cap
    assert f(4, 100, avail=10_000) == 4                  # plenty
    assert f(4, 100, avail=250) == 1                     # half of 250 = 125 -> 1 worker
    assert f(4, 100, avail=1) == 1                       # never below 1
    assert f(4, 100, avail=500) == 2
    assert f(3, 0, avail=1) == 3                         # no per-worker cost -> unchanged


def test_available_ram_parses_meminfo(tmp_path, monkeypatch):
    p = tmp_path / "meminfo"
    p.write_text("MemTotal:       16000000 kB\nMemFree:  1 kB\nMemAvailable:    2048 kB\n")
    assert cpu._meminfo_available(str(p)) == 2048 * 1024
    assert cpu._meminfo_available(str(tmp_path / "missing")) == 0
    p.write_text("garbage\n")
    assert cpu._meminfo_available(str(p)) == 0


def test_available_ram_never_raises():
    assert cpu.available_ram() >= 0


def test_low_ram_limits_concurrent_chunks_but_keeps_output(monkeypatch):
    data = _pages_pdf(6)
    monkeypatch.setattr(C, "_PARALLEL_MIN_PAGES", 1)
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 3)
    monkeypatch.setattr(C.cpu, "available_ram", lambda: 0)
    base = C._render_pdf_as_images(data, dpi=50, method="jpg")
    chunks = []
    real = C._render_chunk

    def spy(inp, idx, *a, **k):
        chunks.append(list(idx))
        return real(inp, idx, *a, **k)

    monkeypatch.setattr(C, "_render_chunk", spy)
    monkeypatch.setattr(C.cpu, "available_ram", lambda: 1)
    low = C._render_pdf_as_images(data, dpi=50, method="jpg")
    assert len(chunks) == 1
    assert low == base
    chunks.clear()
    monkeypatch.setattr(C.cpu, "available_ram", lambda: 0)
    C._render_pdf_as_images(data, dpi=50, method="jpg")
    assert len(chunks) == 3


# ---- R3-3 -------------------------------------------------------------------

def test_result_is_a_dict_with_errors_and_pickles():
    res = C.compress_all_methods(_noisy_pdf(), dpi=100)
    assert isinstance(res, dict) and res.errors == {}
    assert res == dict(res)
    back = pickle.loads(pickle.dumps(res))
    assert back == res and back.errors == {}


def test_partial_failure_is_reported_with_the_page_reason():
    # page 2 is too large to render at any sane dpi? use the unrenderable UserUnit page via strict set
    res = C.compress_all_methods(_noisy_pdf(userunit_page2=1e7), dpi=100, strict=False)
    assert res == {} and res.errors            # nothing usable, reasons exposed even when not strict
    assert any("zu groß" in r for r in res.errors.values())


def test_errors_survive_next_to_a_candidate(monkeypatch):
    real = C._render_pdf_as_images

    def flaky(input_bytes, dpi, method, config, cancel, **kw):
        if method == "png":
            raise RuntimeError("boom")
        return real(input_bytes, dpi=dpi, method=method, config=config, cancel=cancel, **kw)

    monkeypatch.setattr(C, "_render_pdf_as_images", flaky)
    res = C.compress_all_methods(_noisy_pdf(), dpi=100, strict=True)
    assert "jpg" in res and res.errors == {"png": "boom"}
    assert pickle.loads(pickle.dumps(res)).errors == {"png": "boom"}


def test_unreadable_source_has_no_errors():
    assert C.compress_all_methods(b"junk", dpi=100).errors == {}
    assert C.compress_all_methods(_blank_pdf(), dpi=100,
                                  config=C.CompressionConfig(methods=("jpg",))).errors == {}


# ---- R3-4 -------------------------------------------------------------------

def test_worker_override_is_clamped(caplog):
    cpu._WARNED_OVERRIDES.clear()
    caplog.set_level("WARNING", logger="belegtool_compress")
    assert cpu.worker_count(env={"BELEG_WORKERS": "100000"}, cpu_count=8, remote=False) == cpu.MAX_WORKERS_OVERRIDE == 64
    assert cpu.worker_count(env={"BELEG_WORKERS": "64"}, cpu_count=8, remote=False) == 64
    assert sum("begrenzt" in r.message for r in caplog.records) == 1   # warned once, for the clamped value


def test_worker_override_huge_digits_does_not_raise():
    assert cpu.worker_count(env={"BELEG_WORKERS": "9" * 5000}, cpu_count=8, remote=False) in (4, 64)


def test_warned_overrides_is_bounded():
    cpu._WARNED_OVERRIDES.clear()
    for i in range(40):
        cpu.worker_count(env={"BELEG_WORKERS": f"x{i}"}, cpu_count=8, remote=False)
    assert len(cpu._WARNED_OVERRIDES) <= 16
