"""Document text extraction and PII redaction helpers.

Public entry points (kept stable for :mod:`server.main`):

    - :func:`extract_text_from_pdf`  → flat string, or ``None`` on failure.
    - :func:`extract_text_from_docx` → flat string, or ``None`` on failure.
    - :func:`redact_pdf`             → path to a redacted copy.
    - :func:`redact_docx`            → path to a redacted copy.

Since Phase 4, extraction covers every OOXML text container (tables,
headers/footers, text boxes, comments) and every PDF page — falling back to
OCR (Tesseract, ``lang=spa+eng``) when a page has no text layer. Redaction
translates the pipeline's character-offset spans back into rectangles via a
per-char coordinate map, so line-broken or hyphenated PII is still covered.
"""

from __future__ import annotations

import logging
import os
import uuid

from server import docx_ops, jobs, pdf_ops

logger = logging.getLogger("privacy_filter.redaction")


def temp_output_path(input_path: str, ext: str) -> str:
    """Return a unique path under TEMP for a redacted output file.

    Falls back to the input file's directory when TEMP is unavailable.
    ``ext`` is the suffix including the leading dot (e.g. ``".pdf"``).
    """
    base = os.environ.get("TEMP", os.path.dirname(input_path))
    return os.path.join(base, f"redacted_{uuid.uuid4().hex}{ext}")


def extract_text_from_pdf(pdf_path: str) -> str | None:
    """Extract all text from a PDF (OCRs pages that lack a text layer)."""
    return pdf_ops.extract_text(pdf_path)


def extract_text_from_docx(docx_path: str) -> str | None:
    """Extract text from every container in the DOCX."""
    return docx_ops.extract_text(docx_path)


def redact_pdf(input_path: str, detected_spans, geometry=None) -> str:
    """Produce a redacted copy of the PDF using offset-based coordinate lookup."""
    out_path = temp_output_path(input_path, ".pdf")
    pdf_ops.redact_by_offsets(input_path, out_path, detected_spans, geometry)
    return out_path


def redact_docx(input_path: str, detected_spans, reviewed=False) -> str:
    """Visit each Word container once and edit ranges right to left.

    Automatic redaction propagates a known value to all occurrences as before.
    In review, use valid offsets to respect the selected occurrence. Older
    callers sending nominal offsets retain the text-based fallback.
    """
    from bisect import bisect_right
    from docx import Document

    doc = Document(input_path)
    paragraphs = list(docx_ops.iter_all_paragraphs(doc))
    original = [p.text for p in paragraphs]
    text = "\n".join(original)
    starts = []
    cursor = 0
    for value in original:
        starts.append(cursor)
        cursor += len(value) + 1

    edits = {}
    terms = {}
    for span in detected_spans:
        if not span.text or span.text == span.placeholder:
            continue
        if (reviewed and 0 <= span.start < span.end <= len(text)
                and text[span.start:span.end] == span.text):
            edits[span.start, span.end] = span.placeholder
        else:
            terms.setdefault(span.text, span.placeholder)
    for value, replacement in terms.items():
        jobs.check()
        pos = text.find(value)
        while pos >= 0:
            edits[pos, pos + len(value)] = replacement
            pos = text.find(value, pos + len(value))

    # Resolve short substrings inside a longer match before modifying any run.
    by_paragraph = {}
    last_end = 0
    for (start, end), replacement in sorted(edits.items(), key=lambda e: (e[0][0], -e[0][1])):
        start = max(start, last_end)
        if start >= end:
            continue
        last_end = end
        for i in range(bisect_right(starts, start) - 1, bisect_right(starts, end - 1)):
            a = max(0, start - starts[i])
            b = min(len(original[i]), end - starts[i])
            if a < b:
                # A linked header or merged cell may occur several times.
                p = paragraphs[i]
                by_paragraph.setdefault(p._p, (p, {}))[1][a, b] = replacement
                replacement = ""

    for paragraph, ranges in by_paragraph.values():
        jobs.check()
        for (start, end), replacement in sorted(ranges.items(), reverse=True):
            _replace_range(paragraph, start, end, replacement)
    out_path = temp_output_path(input_path, ".docx")
    doc.save(out_path)
    return out_path


def _replace_range(paragraph, start, end, replacement):
    """Edit only intersecting text nodes, preserving runs, links and drawings."""
    from docx.oxml.ns import qn
    from docx.text.run import Run

    cursor = 0
    for part in paragraph.iter_inner_content():
        for run in ([part] if isinstance(part, Run) else part.runs):
            for node in list(run._r):
                if node.tag == qn("w:t"):
                    value = node.text or ""
                elif node.tag in (qn("w:br"), qn("w:cr"), qn("w:tab"), qn("w:ptab"), qn("w:noBreakHyphen")):
                    value = str(node)
                    if not value:
                        continue
                else:
                    continue
                stop = cursor + len(value)
                if cursor < end and start < stop:
                    updated = value[:max(0, start - cursor)] + replacement + value[end - cursor:]
                    if node.tag != qn("w:t"):
                        from docx.oxml import OxmlElement
                        new_node = OxmlElement("w:t")
                        run._r.replace(node, new_node)
                        node = new_node
                    node.text = updated
                    node.set(qn("xml:space"), "preserve")
                    replacement = ""
                cursor = stop
                if cursor >= end:
                    return


def _replace_text_in_paragraph(paragraph, old_text, new_text):
    start = paragraph.text.find(old_text)
    if start >= 0:
        _replace_range(paragraph, start, start + len(old_text), new_text)
