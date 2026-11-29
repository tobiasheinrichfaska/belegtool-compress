

def test_compress_all_methods_accepts_config_none_round15():
    from belegtool_compress import compress_all_methods
    import pikepdf, io
    pdf = pikepdf.new(); pdf.add_blank_page(page_size=(100, 100)); b = io.BytesIO(); pdf.save(b)
    assert compress_all_methods(b.getvalue(), config=None) is not None


def test_userunit_list_ignored_when_page_lists_disagree_round15(monkeypatch):
    from belegtool_compress import raster
    import pikepdf, io
    pdf = pikepdf.new(); pdf.add_blank_page(page_size=(100, 100)); b = io.BytesIO(); pdf.save(b)
    monkeypatch.setattr(raster, "_user_units", lambda raw: (5.0, 1.0))   # pikepdf "sees" 2 pages, pdfium 1
    with raster.open_pdf(b.getvalue()) as s:
        assert s.page_size(0) == (100, 100)
