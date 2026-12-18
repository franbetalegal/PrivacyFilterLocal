"""Check detected strings against output, keeping partial checks explicit."""
from __future__ import annotations

from pathlib import Path
import re

from server import jobs

_PLACEHOLDER = re.compile(r"\[[A-ZÁÉÍÓÚÜÑÇ0-9_]+_\d+\]")


def _pdf_check(path, scanned=(), verify_ocr=False):
    import fitz
    from server import pdf_ops

    parts = []
    complete = True
    used_ocr = False
    try:
        with fitz.open(path) as doc:
            for page in doc:
                jobs.check()
                native = page.get_text("text")
                parts.append(native)
                if (page.number in scanned or pdf_ops.has_scan_image(page)
                        or not _PLACEHOLDER.sub("", native).strip()):
                    if verify_ocr:
                        visible, _ = pdf_ops._ocr_page(page, page.number, fitz)
                        used_ocr = True
                        parts.append(visible)
                        if _PLACEHOLDER.sub("", visible).strip():
                            continue
                    complete = False
    except Exception:
        complete = False
    return "\n".join(parts), complete and bool(parts), used_ocr


def _extract_pdf_text_layer(path: str) -> str:
    return _pdf_check(path)[0]


def can_verify(output_path: str, ext: str) -> bool:
    return ext.lower() != ".pdf" or _pdf_check(output_path)[1]


def inspect_output(output_path, ext, detected_spans, scanned=(), verify_ocr=False):
    """Return (leaks, complete, used_ocr). Never skip searchable pages."""
    used_ocr = False
    if ext.lower() == ".pdf":
        text, complete, used_ocr = _pdf_check(output_path, scanned, verify_ocr)
    elif ext.lower() == ".docx":
        from server import docx_ops
        text = docx_ops.extract_text(output_path)
        complete = text is not None
    else:
        try:
            text = Path(output_path).read_text(encoding="utf-8", errors="replace")
            complete = True
        except OSError:
            text, complete = "", False
    candidates = {s.text for s in detected_spans if getattr(s, "text", None)
                  and s.text != getattr(s, "placeholder", "")}
    return sorted(c for c in candidates if c in (text or "")), complete, used_ocr


def find_leaks(output_path: str, ext: str, detected_spans) -> list[str]:
    return inspect_output(output_path, ext, detected_spans)[0]
