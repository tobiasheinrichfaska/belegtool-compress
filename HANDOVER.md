# Handover to the Windows PC

State: `main` @ `a7abf95` (all work pushed; 222 tests green on Linux, Python 3.13). Audit rounds 1-8 are done.

## Set up
```
git clone https://github.com/tobiasheinrichfaska/belegtool-compress.git
cd belegtool-compress
py -3.13 -m venv .venv && .venv\Scripts\activate
pip install -e .[dev]
pytest -q
```
Also run once with Python 3.10 (`py -3.10`), the lowest supported version (CI covers both).

## What could NOT be verified on Linux (please check on Windows)
1. `cpu.py` ctypes paths: `set_current_thread_below_normal` (GetCurrentThread pseudo-handle / SetThreadPriority now
   have `argtypes`/`restype`), `SystemCpuSampler` (GetSystemTimes), `total_physical_ram`, RDP detection
   (`SESSIONNAME`, GetSystemMetrics). Only simulated by tests here. Smoke check:
   ```
   python -c "from belegtool_compress import cpu; print(cpu.worker_count(), cpu.is_remote_session(), cpu.total_physical_ram()); s=cpu.SystemCpuSampler(); import time; s.load(); time.sleep(1); print(s.load())"
   ```
   In Task Manager the worker threads of a large compression should run at below-normal priority.
2. A real 50+ page PDF (pool path) while the UI-like foreground work is active: no hang, background
   work resumes when the foreground session closes.
3. Memory: a 120-page A4 300 dpi scan peaked at ~300 MB RSS on Linux.

## Decisions taken (keep unless you disagree)
- `max_pages` default 500 (`DEFAULT_MAX_PAGES`), override via `CompressionConfig(max_pages=...)` or the
  `max_pages` argument; `None` = unlimited; exceeding raises `PageLimitExceeded` before rendering.
- No global caches pin input PDFs: `/UserUnit` is parsed once per compress call and passed to workers.
- Background compression is deliberately starved while a foreground raster session is open in another thread.
- Without PyMuPDF the tests that need `fitz` are skipped; the rest run (`pip install -e .[dev]` for everything).

## Known, accepted
- No page-time/total-work cap (documented in README "Limits"; callers use `cancel` / their own timeout).
- `pixels.capped_dpi(page)` is a leftover fitz-shaped API without callers in this repo.
- Non-multiple-of-90 `/Rotate` values are outside the PDF spec; `pdfinfo.page_dims` may round differently from pdfium.
- `docs/pdfium-spike.md` lives in the main DigitalerUnterlagenOrdner repository, not here.
