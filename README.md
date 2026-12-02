# belegtool-compress

Python library for **PDF compression**: render-based variants (`jpg` grayscale, `jpg_color`, `png`) and a
structural variant (`pikepdf`), returned smallest-first, with cooperative cancellation, a per-page pixel
budget against oversized-MediaBox bombs and CPU-fairness primitives for background pools. The import name is
`belegtool_compress`.

Used by the DigitalerUnterlagenOrdner (BelegTool) project for its compression engine. It does not import
the host application. Origin: split out with its full history from DigitalerUnterlagenOrdner (`packages/belegtool-compress`) on 2026-11-27.

## What it does

- `compress_all_methods(input_bytes, dpi, config, cancel)` -> `{method: bytes}`, only candidates smaller than the
  input and with an **unchanged page count** (a variant that lost a page is never offered), smallest first.
- `compress_all_methods(..., strict=True)` (default `False`, behaviour unchanged) returns any non-empty candidate set (`pikepdf` included) and raises `CompressionFailed`
  (`.errors = {method: reason}`) when the source is unreadable, or there is **no candidate** and a render-based method errored /
  lost pages, so a **failed** run can be told apart from a run that simply found **nothing smaller** (still `{}`). The
  structural `pikepdf` method never counts as failed. Hosts should not persist a "no gain" verdict on `CompressionFailed`.
- The result is a `CandidateSet` (a `dict` subclass: `==`, `json`, `pickle` behave like a plain dict) whose `.errors = {method: reason}`
  lists every render-based method that failed or lost pages - also when other methods produced candidates (reason = the page-level
  cause, e.g. `1 statt 2 Seiten (Seite 2 bei 1 DPI zu groß ...)`). `.errors` is `{}` when all methods worked **and** for an unreadable
  source (no method ran; `strict=True` raises `CompressionFailed` there). Do not persist a "nothing smaller" verdict from a set with
  non-empty `.errors`. Copy with `.copy()` / `copy.copy()` (keeps `.errors`); `dict(r)`, `{**r}` and `r | {}` return a plain dict
  **without** `.errors` - read `.errors` first. Page numbers in reasons are 1-based.
- Input validation: an unknown method in `config.methods` (or `compress_pdf_bytes(method=...)`) and a `dpi` that is not a finite number
  > 0 raise `ValueError` before anything is rendered; so does an invalid `CompressionConfig` (non-positive or non-finite `max_long_edge_pt` /
  `max_width_pt`, JPEG quality outside 1-100, PNG level outside -1..9, a colour space other than `gray`/`rgb`, `methods` that is not a
  tuple/list of known names) - at construction. `compress_pdf_bytes` returns input that cannot be rasterized (empty, garbage, password protected,
  zero pages) unchanged, as its docstring promises; a non-bytes-like argument (not `bytes`/`bytearray`/`memoryview`) is a `TypeError`.
- Worker count: `BELEG_WORKERS` is clamped to 64; for large documents the pool is further limited to half of the currently available RAM
  (`cpu.available_ram`, `cpu.workers_for_ram`; ~7 bytes per pixel of the largest page per worker; unknown RAM = no cap).
- `CompressionConfig` centralises DPI (the default of `compress_all_methods(dpi=None)`; an explicit `dpi=` wins), JPEG quality, PNG level, colour space and page scaling; `CompressionCancelled`
  is raised through the page loop when `cancel()` returns true. `cancel` is called from the pool's worker threads for large documents, so it must be thread-safe.
- **Page size is preserved.** The rendered variants keep each page's displayed physical size (A4/A3, landscape and `/Rotate 90`
  pages included) and are rendered at the DPI you ask for. Only a truly oversized sheet - displayed long edge above
  `CompressionConfig.max_long_edge_pt` (default 1240 pt, a little above A3; `None` = never) - is scaled down, aspect kept. The old
  `max_width_pt` (default 595) shrank every landscape or rotated page to 595 x 420 pt (about 106 effective DPI at "150"); the field
  is kept for compatibility but defaults to `None`. **Consequence for file size:** landscape/rotated pages now render at the full
  DPI, so their variants are about 2x larger than before for A4 landscape and up to 4x for A3-sized sheets and more of them may no longer be smaller than the source (lower
  the DPI in that case).
- **Hostile page boxes (accepted risk).** The per-page pixel budget has a floor of 1 DPI, so a deliberately hostile MediaBox far beyond the PDF
  limit of 14400 pt can still be rendered far beyond the budget: for a square page the 64 MP budget is first exceeded at ~5.8e5 pt per side
  (a 1 DPI render of L x L pt is (L/72)^2 pixels), ~193 MP at 1e6 pt, and the backend's 256 MP hard cap (~1.15e6 pt; a `/UserUnit` multiplies the side) fails the page cleanly
  (`CompressionFailed` with `strict=True`). The default config does not help: `max_long_edge_pt` only fixes the OUTPUT page size, while the render DPI is
  `max(1, int(dpi * scale))`, so for such a page it stays at the floor of 1 and the bitmap is rendered unscaled first. Do not feed untrusted PDFs to an unsandboxed process with little RAM.
- Large documents (>= 50 pages) rasterise on a capped, below-normal-priority thread pool (`cpu.py`:
  `worker_count`, `set_current_thread_below_normal`, `SystemCpuSampler`, RDP-aware caps, `BELEG_WORKERS` override).
  pdfium is not thread safe, so every rasterizer call runs under one process-wide lock; foreground calls are
  counted per call and background calls wait for them (polling, at most 0.5 s per call); the pool gives fairness
  (an interactive page overtakes background work), not raw throughput.
- **No session contract any more:** foreground priority is held per rasterizer CALL (open, `page_size`, `render`), not per open
  session, so an open foreground session never blocks background work (also not on the same thread).
- **`fork()` is safe:** after `os.fork()` / `multiprocessing` start method `fork` the child gets a fresh compress pool and a fresh, free rasterizer lock
  (`os.register_at_fork`, child side only; the parent is untouched). pdfium itself is not fork-aware, so open documents of the parent should not be reused in the child.
- `raster.py` is the rasterizer port: `raster.open_pdf(bytes)` -> `page_count` / `page_size(i)` / `render(i, dpi, gray)`.
  The production backend is **pypdfium2** (BSD-3-Clause / Apache-2.0, bundled pdfium); `BELEG_RASTER` selects a
  backend (`pdfium` is the default, other backends can be registered with `raster.register_backend`).
  `/UserUnit` is honoured, grey = RGB render + Pillow luminance, pages are drawn with annotations and form fields on white.
- `pixels.capped_dpi` / `capped_dpi_for_size` clamp the render DPI so a page stays within `MAX_RENDER_PIXELS` (64 MP) **and** within `MAX_SIDE_PIXELS` (65 000 px per side: JPEG cannot encode more, PNG could; the cap is for the compression path
  and silently lowers the DPI of a very long page).

## Public API

`from belegtool_compress import ...` (everything below is in `__all__`; the library requires Python >= 3.12):

| Name | What |
|---|---|
| `compress_all_methods(input_bytes, dpi, config, cancel, strict)` | all methods -> `CandidateSet` `{method: bytes}`, smallest first |
| `CandidateSet` | `dict` subclass with `.errors = {method: reason}` |
| `CompressionConfig`, `DEFAULT_CONFIG` | DPI, JPEG quality, PNG level, colour space, `max_long_edge_pt`, methods |
| `CompressionFailed`, `CompressionCancelled` | failed run (`strict=True`, `.errors`) / cooperative cancel |
| `compress_pdf_bytes(input_bytes, dpi, method)` | one render method, never worse than the input (`ValueError` for a bad method / dpi) |
| `reencode_pdf_structure`, `recompress_with_pikepdf` | structural helpers (return their input on error) |
| `raster.open_pdf(bytes)` -> `page_count` / `page_size(i)` / `render(i, dpi, gray)`, `RasterError` | the rasterizer port (pdfium) |
| `pdfinfo.page_count(data)`, `pdfinfo.page_dims(data)` | page count and displayed page sizes via pikepdf, no rendering; `/Rotate` that is no multiple of 90 is truncated like pdfium (45 -> 0, 135 -> 90); an empty/absent CropBox means the MediaBox (like pdfium), a CropBox disjoint from the MediaBox leaves nothing drawable and reports US Letter (MuPDF's fallback) |
| `pixels.capped_dpi_for_size`, `cpu.worker_count`, `cpu.set_current_thread_below_normal`, `cpu.SystemCpuSampler` | pixel budget and CPU-fairness primitives |

An unknown `BELEG_RASTER` backend falls back to pdfium and logs a warning once per name.

## Install

```
pip install .                      # from this directory
# after the 0.2.0 release has been tagged (the tag v0.2.0 does not exist yet - only v0.1.0 does; before the release use @main):
pip install "belegtool-compress @ git+https://github.com/tobiasheinrichfaska/belegtool-compress.git@v0.2.0"
pip install -e .[dev] && pytest    # development (dev pulls PyMuPDF, see below)
```

Dependencies: pypdfium2, Pillow, pikepdf, pypdf.

## Limitations

- **Encryption / owner permissions are not carried over.** A source encrypted with an EMPTY user password (owner restrictions such as
  "no printing / no extraction") opens and compresses, but every derived variant - including the structural `pikepdf` one - is written
  unencrypted and without those restrictions. A source with a real password cannot be rasterized (`RasterError`; `compress_all_methods`
  returns `{}` or raises `CompressionFailed` with `strict=True`). The host warns about lost restrictions at import.

- **Close rasterizer sessions** (`with raster.open_pdf(raw) as doc:` or `doc.close()`). `close()` and the finalizer never block (the
  garbage collector can run them on a thread that already holds the pdfium lock): if the lock is busy the pdfium document is parked
  and the next rasterizer call closes it under the lock, so a parked document stays open (memory only) until then. The bitmap of a
  render is destroyed under the lock as well. Limit: a leaked session inside a reference cycle is collected with pypdfium2's own
  finalizer running first, which closes the document on the collecting thread, outside the lock (a data race inside pdfium if another
  thread is rendering at that moment; a caller contract violation, not defended).
- **Lock limits.** An asynchronous exception (`KeyboardInterrupt`, `MemoryError`) landing between a foreground call's counter increment
  and its `finally` can leave the counter raised; background calls then wait `_BG_WAIT_CAP` (0.5 s) per call instead of being
  served at once - delayed, never starved. On Windows a background holder runs at below-normal priority, so a holder preempted by
  other work can delay a foreground waiter beyond one render (priority inversion).

## Licensing note - rasterizer

Rasterizing uses **pypdfium2** (BSD-3-Clause / Apache-2.0; the wheel bundles the pdfium binary under BSD-3-Clause and
permissive third-party licences, listed in the wheel's `dist-info/licenses/`). PyMuPDF/MuPDF (AGPL-3.0 / Artifex
commercial) is **not a dependency** of the library; it is only the optional parity oracle of the tests
(`pip install .[oracle]` = PyMuPDF + numpy). Without PyMuPDF / numpy the tests that need them are **skipped** (they
report `SKIPPED`, never `ERROR`; the parity modules at collection, the numpy-scalar checks per test); the pdfium, pdfinfo, cpu, strict-mode and standalone tests run regardless. `python -W error -m pytest` is green. Measured parity with PyMuPDF: the pdfium spike notes (not part of this repository).

## License

AGPL-3.0-or-later, see [LICENSE](LICENSE) and [COPYING](COPYING) (full AGPL text) - the same as the main project. As in the main project
([DigitalerUnterlagenOrdner](https://github.com/tobiasheinrichfaska/DigitalerUnterlagenOrdner)), a
**commercial license** is available for closed-source or proprietary use (contact:
tobias.a.w.heinrich@gmail.com; terms in that repository's `LICENSE_COMMERCIAL.md`). Contributions
are subject to the project's **Contributor License Agreement** (see `CONTRIBUTING.md` of the main
repository): you grant the maintainer a perpetual, worldwide, non-exclusive, royalty-free,
irrevocable right to use, modify and redistribute your contribution under any license, including
commercial licenses. The full wording of the CLA is part of this package: [`CONTRIBUTING.md`](CONTRIBUTING.md).
