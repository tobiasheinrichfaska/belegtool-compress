# Handover to the Windows PC

State: `main` @ `0283a4e` (audit rounds 1-15 done, 513 tests green on Linux, Python 3.13). All work is pushed.

## Set up
```
git clone https://github.com/tobiasheinrichfaska/belegtool-compress.git
cd belegtool-compress
py -3.13 -m venv .venv && .venv\Scripts\activate
pip install -e .[dev]
pytest -q
```
Also run once with `py -3.12` (lowest supported Python; CI covers it).

## To verify on Windows (could NOT be run on Linux)
1. `cpu.py` ctypes paths: `set_current_thread_below_normal`, `SystemCpuSampler` (GetSystemTimes), `total_physical_ram`, RDP detection. Smoke check:
   ```
   python -c "from belegtool_compress import cpu; print(cpu.worker_count(), cpu.is_remote_session(), cpu.total_physical_ram()); s=cpu.SystemCpuSampler(); import time; s.load(); time.sleep(1); print(s.load())"
   ```
   Task Manager: worker threads of a large compression run at below-normal priority.
2. A real 50+ page PDF (pool path) while foreground raster work is active: no hang, background work resumes.
3. Memory: a 120-page A4 300 dpi scan peaked at ~300 MB RSS on Linux; compare.

## Open decisions (owner)
- `LICENSE` and README point to `LICENSE_COMMERCIAL.md`, which lives in the main DigitalerUnterlagenOrdner repo, not here (the reference ships in the sdist and wheel).
- Release: the README install line names tag `v0.2.0`, which does not exist yet (only `v0.1.0`). Tag after the Windows checks pass.
- `pyproject.toml` has no `authors`/`maintainers`.

## Decisions taken (keep unless you disagree)
- `max_pages` default 500 (`DEFAULT_MAX_PAGES`), overridable via `CompressionConfig`/argument; `None` = unlimited.
- `compress_all_methods(config=None)` means `DEFAULT_CONFIG`.
- An absurd `/UserUnit` (beyond the box bound) is ignored; the per-page unit list is dropped when pikepdf and pdfium disagree on the page count.
- Background compression is deliberately starved while a foreground raster session is open in another thread.
- Without PyMuPDF the tests that need `fitz` are skipped; `pip install -e .[dev]` runs everything.

## Known, accepted
- No total-work/time cap (README "Limits"); callers use `cancel` or their own timeout.
- `UserUnit` cache keeps the last 4 inputs alive by design.
- Non-multiple-of-90 `/Rotate` values are outside the PDF spec.

## How the audit rounds were run
Small read-only audit agents per module (or per angle: README vs behavior, packaging, API fuzzing), then an independent refutation pass, then fixes with a test that fails without the fix. Only confirmed findings were fixed.
