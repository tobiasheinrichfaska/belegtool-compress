def test_absurd_userunit_is_ignored_round13():
    import math, re
    from belegtool_compress import pdfinfo
    import pikepdf, io
    for lit in ("1" + "0" * 400 + ".0", "1" + "0" * 30 + ".0"):
        pdf = pikepdf.new()
        pg = pdf.add_blank_page(page_size=(200, 100))
        pg.obj["/UserUnit"] = pikepdf.Object.parse(lit.encode())
        b = io.BytesIO(); pdf.save(b)
        (w, h), = pdfinfo.page_dims(b.getvalue())
        assert math.isfinite(w) and (w, h) == (200, 100)


def test_absurd_userunit_is_ignored_round13():
    import io, math, re
    import pikepdf
    from belegtool_compress import pdfinfo
    for lit in ("1" + "0" * 400 + ".0", "1" + "0" * 30 + ".0"):
        pdf = pikepdf.new()
        pg = pdf.add_blank_page(page_size=(200, 100))
        pg.obj["/UserUnit"] = 7.0
        b = io.BytesIO()
        pdf.save(b, qdf=True, object_stream_mode=pikepdf.ObjectStreamMode.disable)
        raw = b.getvalue()
        raw, n = re.subn(rb"/UserUnit\s+7(\.0*)?", b"/UserUnit " + lit.encode(), raw)
        assert n == 1
        (w, h), = pdfinfo.page_dims(raw)
        assert math.isfinite(w) and (w, h) == (200, 100)
