# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 6 (R6-4): bytes-like input contract of the two public entry points and the README's parameter names."""
import inspect
import io
from pathlib import Path

import pikepdf
import pytest

from belegtool_compress import compress as C


def _pdf() -> bytes:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


@pytest.mark.parametrize("bad", [None, 5, [1, 2], "x", io.BytesIO(b"%PDF")])
def test_non_bytes_input_is_a_type_error(bad):
    with pytest.raises(TypeError):
        C.compress_pdf_bytes(bad)
    with pytest.raises(TypeError):
        C.compress_all_methods(bad)


def test_bytearray_and_memoryview_are_accepted():
    data = _pdf()
    assert C.compress_pdf_bytes(bytearray(data)) is not None
    assert isinstance(C.compress_all_methods(memoryview(data)), C.CandidateSet)


def test_readme_names_the_real_first_parameter():
    readme = Path(__file__).parent.parent / "README.md"
    if not readme.exists():
        pytest.skip("README not shipped")
    text = readme.read_text(encoding="utf-8")
    assert "(pdf_bytes" not in text
    for fn in (C.compress_all_methods, C.compress_pdf_bytes):
        assert next(iter(inspect.signature(fn).parameters)) == "input_bytes"
        assert f"{fn.__name__}(input_bytes" in text
