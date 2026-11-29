# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 7 (R7-5): a /UserUnit (or /ObjStm) written with an escaped name (``/User#55nit``) is honoured by the
rasterizer exactly like by pdfinfo: the literal-bytes pre-filter in ``raster._user_units`` must not skip it."""
import random
import time

import pypdfium2
import pytest

from belegtool_compress import pdfinfo, raster
from belegtool_compress.raster import _ESCAPED_NAME
from synth import make_pdf


def _escape(name: str, rng: random.Random) -> bytes:
    """``name`` with a random non-empty subset of its characters written as #XX (random hex case)."""
    while True:
        picks = [rng.random() < 0.4 for _ in name]
        if any(picks):
            break
    out = []
    for ch, esc in zip(name, picks):
        out.append("#%02X" % ord(ch) if esc and rng.random() < 0.5 else
                   "#%02x" % ord(ch) if esc else ch)
    return ("/" + "".join(out)).encode()


def test_userunit_with_an_escaped_name_is_honoured_by_the_rasterizer_like_by_pdfinfo():
    data = make_pdf([{"userunit": 2.0}])
    for esc in (b"/User#55nit", b"/#55serUnit", b"/Us#65r#55nit"):
        d = data.replace(b"/UserUnit", esc)
        assert b"UserUnit" not in d
        with raster.open_pdf(d) as s:
            assert s.page_size(0) == pdfinfo.page_dims(d)[0] == (1190.0, 1684.0)


@pytest.mark.parametrize("seed", range(4))
def test_fuzz_escaped_userunit_pdfinfo_raster_and_pdfium_agree(seed):
    """4 x 60 synthetic documents: random box, /Rotate, unit and escape pattern. pdfium ignores /UserUnit itself,
    so its own size times the unit is the reference for both of our implementations."""
    rng = random.Random(seed)
    for _ in range(60):
        w, h = rng.randint(100, 900), rng.randint(100, 900)
        rot = rng.choice((0, 90, 180, 270))
        unit = rng.choice((0.5, 1.5, 2.0, 3.0, 0.25))
        data = make_pdf([{"mediabox": [0, 0, w, h], "rotate": rot, "userunit": unit}])
        data = data.replace(b"/UserUnit", _escape("UserUnit", rng))
        assert b"/UserUnit" not in data
        pdf = pypdfium2.PdfDocument(data)
        try:
            pw, ph = pdf[0].get_size()
        finally:
            pdf.close()
        expected = (pw * unit, ph * unit)
        with raster.open_pdf(data) as s:
            got_raster = s.page_size(0)
        got_info = pdfinfo.page_dims(data)[0]
        assert got_raster == pytest.approx(expected, abs=1e-3), (w, h, rot, unit)
        assert got_info == pytest.approx(expected, abs=1e-3), (w, h, rot, unit)


def test_escaped_object_stream_name_is_still_scanned():
    """``/Obj#53tm`` is ``/ObjStm``: a page dict hidden in such a stream (with a UserUnit written plainly inside
    the compressed stream, invisible to a literal scan) must still be found."""
    data = make_pdf([{"userunit": 2.0}], objstm=True)
    assert b"UserUnit" not in data                       # compressed away: only the ObjStm marker gives it away
    d = data.replace(b"/Type /ObjStm /Length", b"/Type/Obj#53tm/Length")   # same length: the xref stays valid
    assert b"ObjStm" not in d and len(d) == len(data)
    with raster.open_pdf(d) as s:
        assert s.page_size(0) == pdfinfo.page_dims(d)[0] == (1190.0, 1684.0)


def test_prefilter_matches_escapes_inside_the_first_eight_characters_only():
    assert _ESCAPED_NAME.search(b"/User#55nit")
    assert _ESCAPED_NAME.search(b"/#55serUnit")
    assert _ESCAPED_NAME.search(b"/Obj#53tm")
    assert _ESCAPED_NAME.search(b"x /Abcdefg#41 y")        # 7 letters, then the escape (8th character)
    assert not _ESCAPED_NAME.search(b"/Abcdefgh#41")       # first escape beyond 8 characters: cannot spell either name
    assert not _ESCAPED_NAME.search(b"/UserUnit 2 #55 abc")
    assert not _ESCAPED_NAME.search(b"/Type /Page")


def test_prefilter_scan_cost_stays_small():
    """~12 ms for 20 MB of compressed-looking data measured; the bound is deliberately loose (shared CI runners)."""
    blob = random.Random(1).randbytes(20_000_000).replace(b"#", b"$")
    t = time.perf_counter()
    assert _ESCAPED_NAME.search(blob) is None
    assert time.perf_counter() - t < 1.0
