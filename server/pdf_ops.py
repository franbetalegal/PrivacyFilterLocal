"""PDF text extraction with a per-character coordinate map, and offset-based
redaction.

The pipeline in :mod:`server.pipeline` returns character-offset spans against
the flat text of the document. To redact a PDF reliably we cannot simply search
for the string on the page: line breaks, hyphenation, ligatures and CID
mappings routinely make the extracted string *un-searchable* on the very page
it came from. Instead, we remember where every extracted character sits
(``page_index`` + rectangle), then translate any offset range into the set of
rectangles it covers.

Scanned pages with no text layer are OCRed with Tesseract (``pytesseract``) so
they can be redacted through the same offset-based path. Tesseract is an
optional dependency: if it or its binary is missing, OCR is skipped and a
warning is logged.

Multi-page documents are extracted in parallel across OS processes (one page
range per worker), bounded by :func:`server.concurrency.worker_count` so a
single anonymization job never uses every core on the host. Each worker
process is also capped to a single internal Tesseract thread
(``OMP_THREAD_LIMIT``) so N parallel workers don't each try to use all cores
for their own OCR call — see :func:`_ocr_page`.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from server import concurrency, jobs

logger = logging.getLogger("privacy_filter.pdf_ops")

# Parallel extraction only pays off for OCR (scanned) pages. Extracting a
# text-layer PDF is fast enough sequentially that the process-spawn overhead
# (spawn re-imports the whole ``server`` package, torch included) would make
# the parallel path *slower*. So we parallelize only when at least this many
# pages actually need OCR.
_MIN_OCR_PAGES_FOR_PARALLEL = 3

# Never rasterise below this, even when the embedded image is coarser:
# Tesseract degrades sharply on very low-resolution input.
_MIN_OCR_DPI = 150


def _apply_tessdata_env() -> None:
    """Point Tesseract at the bundled language data, via the environment.

    The builds ship Tesseract inside the app folder and the launchers set
    ``PF_TESSDATA_DIR`` to its ``tessdata``. Nothing happens when that variable
    is unset, which is the system-install case: Tesseract resolves its own data
    as it always did.

    Why the environment and not ``--tessdata-dir``: pytesseract's ``config`` is
    a string it splits with ``shlex.split(config, posix=not_windows)``. On
    Windows that runs in non-POSIX mode, which keeps quotes inside the token, so
    a quoted path arrives at the binary complete with its quotation marks
    (``"D:\\...\\tessdata"/spa.traineddata`` — measured, it is what broke the
    first 2.8.0 build). Dropping the quotes is not a fix either: non-POSIX shlex
    still splits on whitespace, so any install path containing a space — a
    Windows user's Desktop, routinely — would break instead. There is no
    spelling of that argument that survives both platforms.

    ``TESSDATA_PREFIX`` has none of that problem: it is an environment variable,
    so no argument quoting is involved and a path with spaces is just a path.
    Its meaning did shift — the parent of ``tessdata`` in Tesseract 3, the
    ``tessdata`` directory itself from 4 on — but the only thing that sets
    ``PF_TESSDATA_DIR`` is our own launcher, pointing at our own bundled
    Tesseract 5.
    """
    directory = os.environ.get("PF_TESSDATA_DIR", "").strip()
    if not directory:
        return
    if not Path(directory).is_dir():
        logger.warning(
            "PF_TESSDATA_DIR=%r is not a directory; letting Tesseract find its "
            "own language data.", directory,
        )
        return
    os.environ["TESSDATA_PREFIX"] = directory


def _ocr_line_breaks_enabled() -> bool:
    """Whether OCRed pages carry their line breaks (``PF_OCR_LINE_BREAKS``).

    On by default. One line of the page becomes one line of text, which is what
    lets the analyzer run NER per line as well as per paragraph (see
    :func:`server.ner_es._iter_segments`) — the pass that catches a name sitting
    alone on a header line.

    Measured on a real 4-page scanned court order, comparing the same document
    joined by spaces against the same document with line breaks:

    * the person named on the "MENOR: <name>" header line was found only with
      line breaks, in every operating point. Joined by spaces that line sits in
      a header soup ("... Expediente 4242/2016 <field label> MENOR: <name> <next
      heading> ...") and spaCy proposes nothing at all for the region;
    * the addressee's name came out whole instead of as two wrong fragments,
      and the address came out whole too;
    * the case numbers were LOST, because the transformer had been reading them
      out of the surrounding line. That is repaired at the source instead:
      ``ES_CASE_NUMBER`` in :mod:`server.recognizers_es` now matches them
      deterministically, so a number that identifies a case no longer depends
      on how the OCR laid out the page.

    Block and paragraph boundaries deliberately do NOT become blank lines.
    Tesseract splits a noisy scan into blocks freely — a watermark or a column
    becomes its own block — and a blank line there would cut the context both
    models depend on.

    The environment variable stays as the escape hatch: set it to 0 to get the
    previous whole-page-as-one-line behaviour on a document where this reads
    worse.
    """
    return os.environ.get("PF_OCR_LINE_BREAKS", "1").strip() not in ("", "0")


@dataclass(frozen=True, slots=True)
class CharCoord:
    """Where the i-th character of the extracted text lives on the page.

    ``rect`` is ``None`` for line/block/page separators — synthetic characters
    inserted between extracted runs to keep the flat text readable — because
    those don't correspond to any glyph on the page and shouldn't be redacted.
    """

    page_index: int
    rect: object            # fitz.Rect | None; type kept loose to defer import
    from_ocr: bool = False


def has_scan_image(page) -> bool:
    """Ignore logos. Account for scans split into several horizontal strips."""
    area = page.rect.get_area()
    if not area:
        return False
    return sum((page.rect & img["bbox"]).get_area()
               for img in page.get_image_info()) >= 0.45 * area


def needs_ocr(page, native=None) -> bool:
    """A page number, watermark or header does not describe the image body."""
    if native is None:
        native = page.get_text("text")
    if not native.strip():
        return True
    if not has_scan_image(page):
        return False
    # A substantive, distributed text layer already covers the scan.
    if len(native.strip()) < 160:
        return True
    bands = {int(6 * word[1] / max(1, page.rect.height))
             for word in page.get_text("words") if word[4].strip()}
    return len(bands) < 3


def _ocr_additions(page, page_idx, fitz_mod, ocr_threads, native):
    text, coords = _ocr_page(page, page_idx, fitz_mod, ocr_threads=ocr_threads)
    if not text.strip():
        # Mark attempted but unreadable pages, including in parallel workers.
        return "\n", [CharCoord(page_idx, None, True)]
    if not native.strip():
        return text, coords
    # Skip a duplicate line only when native text matches at that location.
    # An identical string elsewhere may itself be PII and needs a rectangle.
    parts, kept = [], []
    offset = 0
    for line in text.splitlines(keepends=True):
        group = coords[offset:offset + len(line)]
        offset += len(line)
        box = fitz_mod.Rect()
        for coord in group:
            if coord.rect is not None:
                box |= coord.rect
        if not box.is_empty:
            region = page.get_textbox(box + (-2, -4, 2, 4))
            if line.split() == region.split():
                continue
        parts.append(line)
        kept.extend(group)
    return "".join(parts), kept


def _extract_page(page, page_idx: int, fitz_mod, *, ocr_threads: int = 1):
    """Return ``(text, [CharCoord, ...])`` for one page using rawdict.

    Falls back to :func:`_ocr_page` when the page has no text layer.
    ``ocr_threads`` bounds Tesseract's own internal threading if OCR runs —
    see :func:`_ocr_page` for why this matters when pages are processed
    concurrently.
    """
    native = page.get_text("text")
    if not native.strip():
        return _ocr_additions(page, page_idx, fitz_mod, ocr_threads, native)

    # Never materialise image bytes just to obtain character positions.
    flags = fitz_mod.TEXTFLAGS_RAWDICT & ~fitz_mod.TEXT_PRESERVE_IMAGES
    raw = page.get_text("rawdict", flags=flags)
    parts: list[str] = []
    coords: list[CharCoord] = []
    found_char = False
    for block in raw.get("blocks", []):
        if block.get("type") != 0:  # skip image / form blocks
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for ch in span.get("chars", []):
                    parts.append(ch["c"])
                    coords.append(CharCoord(page_idx, fitz_mod.Rect(ch["bbox"])))
                    found_char = True
            # Line break: no glyph, no rect.
            parts.append("\n")
            coords.append(CharCoord(page_idx, None))
        parts.append("\n")
        coords.append(CharCoord(page_idx, None))
    if not found_char or needs_ocr(page, native):
        extra, mapping = _ocr_additions(page, page_idx, fitz_mod, ocr_threads, native)
        parts.append(extra)
        coords.extend(mapping)
    return "".join(parts), coords


def _native_dpi(page) -> float:
    """Resolution of the largest image embedded in ``page``, or 0.0 if none.

    Used to avoid upsampling: rasterising a 200-dpi scan at 300 dpi produces
    50% more pixels to encode and recognise while interpolating no new detail.
    """
    try:
        info = page.get_image_info()
    except Exception:  # noqa: BLE001 — never let a probe break extraction
        return 0.0
    best = 0.0
    page_w = page.rect.width or 1.0
    page_h = page.rect.height or 1.0
    for img in info:
        w = img.get("width") or 0
        h = img.get("height") or 0
        if not w or not h:
            continue
        # 72 pt per inch; take the smaller axis so we never overstate.
        best = max(best, min(w * 72.0 / page_w, h * 72.0 / page_h))
    return best


def _effective_dpi(page) -> int:
    """Raster DPI for this page: the configured value, capped at native.

    ``PF_OCR_DPI`` (default 200) is the ceiling. Measured on synthetic scans,
    200 dpi beat 300 dpi on validated-identifier recall (92.9% vs 92.2%,
    McNemar p=0.024) *and* was faster — 300 dpi mostly interpolates noise. But
    a document already stored below the ceiling regressed when it was
    upsampled, so we clamp to the page's own resolution and keep a floor so a
    very low-resolution scan is not made worse.
    """
    ceiling = int(os.environ.get("PF_OCR_DPI", "200"))
    if os.environ.get("PF_OCR_CLAMP_NATIVE", "1").strip() == "0":
        return ceiling
    native = _native_dpi(page)
    if native <= 0:
        return ceiling
    return max(_MIN_OCR_DPI, int(min(ceiling, native)))


def _ocr_page(page, page_idx: int, fitz_mod, *, ocr_threads: int = 1):
    """OCR a page image with Tesseract and produce a compatible char map.

    Returns ``("", [])`` (and logs a warning) if Tesseract is not installed on
    the host, so extraction never crashes on a scanned page.

    ``ocr_threads`` caps Tesseract's internal OpenMP thread count
    (``OMP_THREAD_LIMIT``). When pages are extracted sequentially in one
    process, this can be the full CPU budget (one page OCRs at a time, so it
    may use every core we're allowed). When pages are extracted in parallel
    across N worker processes, each worker passes ``ocr_threads=1`` so the N
    concurrent Tesseract calls don't each also try to use every core — total
    OS-level threads then stays at N, matching the reserved-core budget in
    :mod:`server.concurrency`.
    """
    try:
        import pytesseract
        from PIL import Image
    except ImportError:
        logger.warning(
            "Page %d has no text layer and OCR deps are missing "
            "(pip install pytesseract Pillow, plus the tesseract binary + spa data).",
            page_idx,
        )
        return "", []

    try:
        dpi = _effective_dpi(page)
        lang = os.environ.get("PF_OCR_LANG", "spa+cat+eng")
        os.environ["OMP_THREAD_LIMIT"] = str(max(1, ocr_threads))
        _apply_tessdata_env()
        # Grayscale, and hand the raw samples straight to PIL. Tesseract
        # converts to grayscale internally anyway, so rendering 3 channels
        # produces two thirds of the pixels for nothing; and going through
        # ``tobytes("png")`` makes the bitmap cross three codec passes (MuPDF
        # encodes PNG → PIL decodes → pytesseract re-encodes, because it keys
        # off ``image.format``). Measured together: −18% per page, with
        # byte-identical extracted text and byte-identical rectangles.
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz_mod.csGRAY)
        img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        data = pytesseract.image_to_data(
            img, lang=lang, output_type=pytesseract.Output.DICT
        )
    except (pytesseract.TesseractNotFoundError, RuntimeError) as exc:
        logger.warning("OCR skipped on page %d: %s", page_idx, exc)
        return "", []

    sx = page.rect.width / pix.width if pix.width else 1.0
    sy = page.rect.height / pix.height if pix.height else 1.0
    parts: list[str] = []
    coords: list[CharCoord] = []
    line_breaks = _ocr_line_breaks_enabled()
    previous_line: tuple[int, int, int] | None = None
    for i, word in enumerate(data["text"]):
        if not word:
            continue
        separator = " " if previous_line is not None else ""
        if line_breaks:
            # Tesseract reports which block, paragraph and line each word
            # belongs to, so a line break is read from it rather than guessed.
            line_id = (
                data["block_num"][i], data["par_num"][i], data["line_num"][i]
            )
            if previous_line is not None and line_id != previous_line:
                separator = "\n"
            previous_line = line_id
        else:
            previous_line = ()
        for ch in separator:
            parts.append(ch)
            coords.append(CharCoord(page_idx, None, from_ocr=True))
        left = data["left"][i] * sx
        top = data["top"][i] * sy
        width = data["width"][i] * sx
        height = data["height"][i] * sy
        # Approximate per-char rects by uniform division within the word rect.
        word_len = len(word)
        cw = (width / word_len) if word_len else 0.0
        for j, ch in enumerate(word):
            x0 = left + j * cw
            x1 = left + (j + 1) * cw
            parts.append(ch)
            coords.append(CharCoord(
                page_index=page_idx,
                rect=fitz_mod.Rect(x0, top, x1, top + height),
                from_ocr=True,
            ))
    parts.append("\n")
    coords.append(CharCoord(page_idx, None, from_ocr=True))
    return "".join(parts), coords


def _split_ranges(n: int, workers: int) -> list[tuple[int, int]]:
    """Split ``n`` items into up to ``workers`` contiguous, balanced ranges.

    Never returns more ranges than items (a 2-page doc with workers=8 yields
    2 ranges, not 8 near-empty ones), and never fewer than 1.
    """
    workers = max(1, min(workers, n))
    base, remainder = divmod(n, workers)
    ranges: list[tuple[int, int]] = []
    start = 0
    for i in range(workers):
        size = base + (1 if i < remainder else 0)
        if size == 0:
            continue
        ranges.append((start, start + size))
        start += size
    return ranges


def _extract_page_range(pdf_path: str, start: int, end: int, fitz_mod, *, ocr_threads: int = 1):
    """Extract text+coords for pages ``[start, end)``, opening the doc once."""
    doc = fitz_mod.open(pdf_path)
    try:
        results = []
        for page_idx in range(start, end):
            # No-op inside OCR worker processes (nothing is bound there); in the
            # sequential path it lets an abandoned request stop between pages.
            jobs.check()
            page = doc[page_idx]
            text, coords = _extract_page(page, page_idx, fitz_mod, ocr_threads=ocr_threads)
            results.append((page_idx, text, coords))
        return results
    finally:
        doc.close()


def _extract_page_range_worker(pdf_path: str, start: int, end: int):
    """``ProcessPoolExecutor`` entry point: re-imports fitz in the worker
    process and returns plain-tuple coordinates (a ``fitz.Rect`` isn't a type
    we want to rely on being picklable across the process boundary).

    Runs with ``ocr_threads=1`` — see :func:`_ocr_page` for why concurrent
    workers must not each also multithread their own Tesseract call.
    """
    import fitz
    chunk = _extract_page_range(pdf_path, start, end, fitz, ocr_threads=1)
    return [
        (
            page_idx,
            text,
            [
                (
                    c.page_index,
                    None if c.rect is None else (c.rect.x0, c.rect.y0, c.rect.x1, c.rect.y1),
                    c.from_ocr,
                )
                for c in coords
            ],
        )
        for page_idx, text, coords in chunk
    ]


_pdf_pool_lock = threading.Lock()
_pdf_pool: Optional[ProcessPoolExecutor] = None
_pdf_pool_size = 0

# Request-local reuse (including Markdown and evaluation capture). Review
# across requests retains only the selected rectangles in server.pdf_review.
_EXTRACT_CACHE_SIZE = 2
_extract_cache: list[tuple[tuple[str, int], tuple[str, list[CharCoord]]]] = []
_extract_cache_lock = threading.Lock()


def _cache_key(pdf_path: str) -> Optional[tuple[str, int]]:
    """Identify the *content*, not the path.

    Keying on the path meant the /api/redact-file/apply endpoint — which
    re-uploads identical bytes to a new mkstemp path — always missed and paid
    for a second full OCR pass. A size + digest key makes that a hit.
    """
    try:
        st = os.stat(pdf_path)
        with open(pdf_path, "rb") as fh:
            hasher = hashlib.blake2b(digest_size=16)
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                hasher.update(block)
            for key in ("PF_OCR_LANG", "PF_OCR_DPI", "PF_OCR_LINE_BREAKS",
                        "PF_OCR_CLAMP_NATIVE", "PF_TESSDATA_DIR"):
                hasher.update(b"\0" + os.environ.get(key, "").encode())
            digest = hasher.hexdigest()
    except OSError:
        return None
    return (digest, st.st_size)


def _cache_get(key: tuple) -> Optional[tuple[str, list[CharCoord]]]:
    with _extract_cache_lock:
        for k, v in _extract_cache:
            if k == key:
                return v
    return None


def _cache_put(key: tuple, value: tuple[str, list[CharCoord]]) -> None:
    with _extract_cache_lock:
        _extract_cache[:] = [
            (k, v) for k, v in _extract_cache if k != key
        ]
        _extract_cache.append((key, value))
        del _extract_cache[:-_EXTRACT_CACHE_SIZE]


def clear_extract_cache() -> None:
    """Drop every cached extraction; call this after the request is done so
    PII text doesn't linger in memory longer than needed."""
    with _extract_cache_lock:
        _extract_cache.clear()


def _get_pdf_pool(size: int) -> ProcessPoolExecutor:
    """Return a page-extraction process pool sized at least ``size``.

    Reused across calls — a single upload re-extracts its PDF more than once
    (initial detection, rebuilding the offset map for redaction, then
    post-redaction leak verification), so a persistent pool avoids paying
    process-spawn overhead on every one of those passes. Recreated only if a
    larger pool is requested than the one already running.
    """
    global _pdf_pool, _pdf_pool_size
    with _pdf_pool_lock:
        if _pdf_pool is None or size > _pdf_pool_size:
            if _pdf_pool is not None:
                _pdf_pool.shutdown(wait=False)
            _pdf_pool = ProcessPoolExecutor(max_workers=size)
            _pdf_pool_size = size
        return _pdf_pool


def _shutdown_pdf_pool(*, kill: bool = False) -> None:
    """Drop the page-extraction pool so the next call builds a fresh one.

    A broken pool stays broken: every later submit raises immediately. Without
    this, one failed document would push the whole process onto the sequential
    path for good.

    It is also called after every parallel extraction. Each worker is a full
    re-import of the app, a few hundred MB that used to stay resident for the
    whole session on top of the model; on an 8 GB laptop that was part of what
    pushed the process into an out-of-memory kill. Re-spawning per document
    costs seconds against minutes of OCR.

    ``kill`` terminates workers that are still OCRing, for a cancelled job:
    ``shutdown`` alone lets them finish their page ranges first.
    """
    global _pdf_pool, _pdf_pool_size
    with _pdf_pool_lock:
        pool = _pdf_pool
        _pdf_pool = None
        _pdf_pool_size = 0
    if pool is None:
        return
    if kill:
        # Private attribute, but the only handle on the worker processes; if a
        # future Python renames it we just fall back to a graceful shutdown.
        for proc in list(getattr(pool, "_processes", {}).values()):
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
    pool.shutdown(wait=False, cancel_futures=True)


def _wait_for_ranges(futures) -> list:
    """Collect worker results in submission order, checking for cancellation."""
    from concurrent.futures import FIRST_EXCEPTION, wait

    pending = set(futures)
    while pending:
        jobs.check()
        done, pending = wait(pending, timeout=1.0, return_when=FIRST_EXCEPTION)
        for future in done:
            if future.exception() is not None:
                raise future.exception()
    return [f.result() for f in futures]


def extract_with_map(pdf_path: str) -> Optional[tuple[str, list[CharCoord]]]:
    """Extract text + char coordinates from every page. ``None`` on failure.

    Pages are split into contiguous ranges and extracted in parallel across
    OS processes when the document has enough pages to be worth it (see
    :data:`_MIN_OCR_PAGES_FOR_PARALLEL`) and the host has spare cores (see
    :mod:`server.concurrency`) — otherwise this runs sequentially in the
    current process, identically to before parallel extraction existed.

    Results are cached by content and OCR settings until request teardown.
    """
    key = _cache_key(pdf_path)
    if key is not None:
        cached = _cache_get(key)
        if cached is not None:
            return cached
    try:
        import fitz
    except ImportError as exc:
        logger.error("PyMuPDF is not installed: %s", exc)
        return None
    try:
        probe = fitz.open(pdf_path)
        num_pages = len(probe)
        # Cheap classification: a page with no extractable text will need OCR.
        # This read is far cheaper than the OCR it lets us decide to parallelize.
        ocr_pages = 0
        for page in probe:
            if needs_ocr(page):
                ocr_pages += 1
        probe.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("PDF open failed: %s", exc)
        return None

    if num_pages == 0:
        return "", []

    workers = min(concurrency.ocr_worker_count(), num_pages)
    all_parts: list[str] = []
    all_coords: list[CharCoord] = []

    def _sequential() -> list:
        # One process, one page at a time. Tesseract may use the full core
        # budget for each page's own OCR since nothing else is running
        # concurrently. Text-layer PDFs always take this path — they're fast
        # enough that process-spawn overhead would only slow them down.
        logger.info(
            "PDF extract sequential: %d pages (%d need OCR), workers=%d",
            num_pages, ocr_pages, concurrency.worker_count(),
        )
        return _extract_page_range(
            pdf_path, 0, num_pages, fitz, ocr_threads=concurrency.worker_count()
        )

    chunks: list[list] = []
    if workers <= 1 or ocr_pages < _MIN_OCR_PAGES_FOR_PARALLEL:
        chunks = [_sequential()]
    else:
        ranges = _split_ranges(num_pages, workers)
        logger.info(
            "PDF extract parallel: %d pages (%d OCR) → %d workers, ranges=%s",
            num_pages, ocr_pages, len(ranges), ranges,
        )
        try:
            pool = _get_pdf_pool(len(ranges))
            futures = [
                pool.submit(_extract_page_range_worker, pdf_path, start, end)
                for start, end in ranges
            ]
            chunks = _wait_for_ranges(futures)
            _shutdown_pdf_pool()
        except jobs.Cancelled:
            _shutdown_pdf_pool(kill=True)
            raise
        except Exception as exc:  # noqa: BLE001
            # Parallel extraction is an optimisation; losing it must not lose
            # the document. A worker dying takes the whole pool down with it
            # (BrokenProcessPool) and every pending page with it — reproduced on
            # a real 4-page scanned court order, where each spawned worker
            # re-imports the server package, torch included, and the machine
            # could not carry four of those at once. The pages themselves
            # extract fine one at a time.
            logger.warning(
                "Parallel PDF extraction failed (%s: %s); "
                "falling back to sequential.", type(exc).__name__, exc,
            )
            _shutdown_pdf_pool()
            chunks = [_sequential()]

    # Workers hand back plain tuples (a fitz.Rect is not something to rely on
    # pickling across a process boundary); the in-process path hands back
    # CharCoord directly. Accept both so the fallback needs no special casing.
    for chunk in chunks:
        for page_idx, page_text, page_coords in chunk:
            all_parts.append(page_text)
            all_coords.extend(
                coord if isinstance(coord, CharCoord) else CharCoord(
                    coord[0],
                    None if coord[1] is None else fitz.Rect(*coord[1]),
                    coord[2],
                )
                for coord in page_coords
            )
            all_parts.append("\n")
            all_coords.append(CharCoord(page_idx, None))

    text = "".join(all_parts)
    assert len(text) == len(all_coords), "coord map / text length mismatch"
    result = (text, all_coords)
    if key is not None:
        _cache_put(key, result)
    return result


def extract_text(pdf_path: str) -> Optional[str]:
    """Public: just the text (map dropped). ``None`` on failure."""
    result = extract_with_map(pdf_path)
    return None if result is None else result[0]


def _merge_rects_by_line(rects, y_tolerance: float = 1.0):
    """Group char rects sharing a baseline into one line-wide rect each."""
    import fitz
    if not rects:
        return []
    lines: dict[int, list] = {}
    for r in rects:
        key = int(round(r.y0 / y_tolerance))
        lines.setdefault(key, []).append(r)
    merged = []
    for group in lines.values():
        group.sort(key=lambda r: r.x0)
        combined = fitz.Rect(group[0])
        for r in group[1:]:
            combined |= r
        merged.append(combined)
    return merged


def span_rectangles(coords, spans):
    """Keep only the geometry needed to review these particular offsets."""
    result = {}
    for span in spans:
        start, end = int(span.start), int(span.end)
        if not 0 <= start < end <= len(coords):
            raise ValueError("Invalid PDF offsets")
        per_page = defaultdict(list)
        for i in range(start, end):
            c = coords[i]
            if c.rect is not None:
                per_page[c.page_index].append(c.rect)
        result[start, end] = [(page, rect) for page, rects in per_page.items()
                              for rect in _merge_rects_by_line(rects)]
    return result


def redact_by_offsets(input_path: str, output_path: str, detected_spans, geometry=None) -> None:
    """Apply original coordinates, including when a reviewer deselects spans."""
    import fitz
    detected_spans = list(detected_spans)
    if geometry is None:
        result = extract_with_map(input_path)
        if result is None:
            raise RuntimeError("Could not re-extract PDF for redaction")
        geometry = span_rectangles(result[1], detected_spans)
    doc = fitz.open(input_path)
    try:
        annotations = defaultdict(list)
        for span in detected_spans:
            for page_idx, rect in geometry[span.start, span.end]:
                annotations[page_idx].append((rect, span.placeholder))

        jpeg_scan = _has_jpeg_images(doc, annotations.keys())
        for page_idx, annots in annotations.items():
            jobs.check()
            page = doc[page_idx]
            for rect, placeholder in annots:
                page.add_redact_annot(
                    rect,
                    text=placeholder,
                    fontsize=9,
                    fontname="helv",
                    fill=(1, 1, 1),
                    text_color=(0, 0, 0),
                    align=0,
                )
            page.apply_redactions()
        # ``apply_redactions`` re-encodes every touched page, and on a scanned
        # document that means a full-page raster per page. PyMuPDF's default
        # save writes those uncompressed: measured on a 24-page scan, an 8.3 MB
        # input produced a 286.9 MB output (~12 MB/page, i.e. ~2.8 GB for a
        # 232-page file). deflate + garbage collection brings that to 7.8 MB
        # (~37x smaller) for ~1.3 s per 24 pages, and makes the leak-check
        # re-read about 10x faster.
        if jpeg_scan:
            _recompress_redacted_images(doc)
        doc.save(output_path, deflate=True, garbage=3)
    finally:
        doc.close()


_JPEG_FILTERS = frozenset({"/DCTDecode", "/JPXDecode"})


def _has_jpeg_images(doc, page_indexes) -> bool:
    """Whether any of these pages carries a JPEG (or JPEG 2000) image."""
    for page_idx in page_indexes:
        for img in doc[page_idx].get_images(full=True):
            try:
                if doc.xref_get_key(img[0], "Filter")[1] in _JPEG_FILTERS:
                    return True
            except Exception:  # noqa: BLE001 - malformed xref: just skip it
                continue
    return False


def _recompress_redacted_images(doc) -> None:
    """Re-encode the images ``apply_redactions`` rewrote back to JPEG.

    Covering text on a scanned page edits the page image's pixels, and MuPDF
    stores the edited image losslessly (Flate) whatever its original codec.
    For the usual office scan, a JPEG page, that made the anonymised file
    several times larger than the original: a 375 KB synthetic 4-page scan
    came out at 1.2 MB, and users saw 1 MB documents turn into 8 MB ones.
    Re-encoding the lossless images as JPEG brings it back to ~350 KB.

    Only lossless colour/grey images are touched: images that are still JPEG
    were not edited and are left alone, and 1-bit (black-and-white) scans stay
    1-bit, where Flate is already compact and JPEG would blur the text.
    """
    quality = int(os.environ.get("PF_PDF_JPEG_QUALITY", "80"))
    try:
        doc.rewrite_images(
            quality=quality,
            lossy=False,
            lossless=True,
            bitonal=False,
            color=True,
            gray=True,
        )
    except Exception as exc:  # noqa: BLE001 - a bigger file beats no file
        logger.warning("Could not recompress redacted images: %s", exc)
