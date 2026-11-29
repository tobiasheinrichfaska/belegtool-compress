# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 7 (R7-1, R7-2): bytes-like inputs become ``bytes`` once, integer-likes in the config become ``int``.
``__index__`` stands in for numpy ints (``test_numpy_integers_...`` uses real numpy when installed)."""
import array

import pytest

from belegtool_compress import compress as C
from synth import make_pdf


class _Idx:
    """An integer-like that is NOT an int (numpy's int64/uint8 behave like this for operator.index)."""
    def __init__(self, v):
        self.v = v

    def __index__(self):
        return self.v



# ------------------------------------------------------------------ R7-1: bytes-like in -> bytes out
@pytest.mark.parametrize("conv", [bytes, bytearray, memoryview])
def test_results_are_exact_bytes_never_the_callers_object(conv):
    data = make_pdf(pages=2)                      # tiny: nothing smaller exists -> the input comes back
    arg = conv(data)
    for out in (C.compress_pdf_bytes(arg, dpi=150, method="jpg"), C.recompress_with_pikepdf(arg),
                C.reencode_pdf_structure(arg)):
        assert type(out) is bytes


def test_multibyte_memoryview_is_measured_in_bytes():
    """memoryview(array('H')) has len() == bytes / 2: the size comparison must use the byte length."""
    data = make_pdf(pages=3, rects=[(10, 10, 500, 700, (0.9, 0.2, 0.1))])
    data += b"\0" * (len(data) % 2)
    mv = memoryview(array.array("H", data))
    assert len(mv) * 2 == len(data)
    assert {k: len(v) for k, v in C.compress_all_methods(mv).items()} == \
        {k: len(v) for k, v in C.compress_all_methods(data).items()}
    assert C.compress_pdf_bytes(mv, dpi=72, method="jpg") == C.compress_pdf_bytes(data, dpi=72, method="jpg")


# ------------------------------------------------------------------ R7-2: integer-likes are normalised
def test_integer_likes_in_the_config_become_ints_and_really_compress():
    cfg = C.CompressionConfig(jpeg_quality=_Idx(50), jpeg_quality_color=_Idx(70), png_compress_level=_Idx(6))
    assert (type(cfg.jpeg_quality), type(cfg.jpeg_quality_color), type(cfg.png_compress_level)) == (int, int, int)
    assert (cfg.jpeg_quality, cfg.jpeg_quality_color, cfg.png_compress_level) == (50, 70, 6)
    data = make_pdf(pages=2, rects=[(0, 0, 595, 842, (0.9, 0.5, 0.2))] * 30)
    cs = C.compress_all_methods(data, dpi=150, config=cfg, strict=True)   # strict: a broken jpg would raise
    assert not cs.errors


def test_numpy_integers_in_the_config_really_compress():
    np = pytest.importorskip("numpy")
    cfg = C.CompressionConfig(jpeg_quality=np.int64(50), jpeg_quality_color=np.uint8(70), png_compress_level=np.int32(6))
    assert type(cfg.jpeg_quality) is int and type(cfg.jpeg_quality_color) is int
    data = make_pdf(pages=2, rects=[(0, 0, 595, 842, (0.9, 0.5, 0.2))] * 30)
    assert not C.compress_all_methods(data, dpi=150, config=cfg, strict=True).errors
