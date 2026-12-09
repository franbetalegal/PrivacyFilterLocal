"""Put the real data back into a document that was worked on anonymised.

The workflow this serves: an adviser anonymises a document, works on the
anonymised copy (edits it in Word, or pastes the Markdown into an AI and keeps
the answer), and then needs the result with the real names, IDs and addresses
back in place. Anonymisation is one-way by design, so the app hands out a
*restoration key* next to the anonymised file: a small JSON file mapping each
placeholder (``[NOMBRE_1]``) to the text it replaced. Keeping that key safe is
the user's job; it holds exactly the personal data the anonymised file does
not. This module reads such a key and substitutes the placeholders back.

The key is produced by the frontend from the spans the server already returns
(see ``frontend/src/restoreKey.ts``), so its format is defined there and
checked here:

    {
      "format": "privacy-filter-key",
      "version": 1,
      "document": "<original file name>",
      "created": "<ISO 8601 timestamp>",
      "entries": [{"placeholder": "[NOMBRE_1]", "value": "<original text>"}]
    }
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

KEY_FORMAT = "privacy-filter-key"
KEY_VERSION = 1

#: Text formats restored by plain substitution.
TEXT_EXTS = frozenset({".md", ".txt"})
#: Every format :func:`restore_file` accepts.
RESTORE_EXTS = TEXT_EXTS | {".docx"}

# Shape of any placeholder the app writes: ``[LABEL_N]`` with an upper-case
# label that may itself contain underscores (``[SEG_SOCIAL_2]``). Markdown
# tools often escape the underscores (``[NOMBRE\_1]``), so those count too.
_PLACEHOLDER_SHAPE = re.compile(r"\[([A-ZÁÉÍÓÚÑ]+(?:\\?_[A-ZÁÉÍÓÚÑ0-9]+)+)\]")


class InvalidKey(ValueError):
    """The uploaded file is not a restoration key this version understands."""


@dataclass
class RestoreReport:
    #: placeholder -> number of times it was put back
    replaced: dict[str, int] = field(default_factory=dict)
    #: placeholder-shaped tokens in the document that the key does not know
    unknown: set[str] = field(default_factory=set)

    @property
    def total(self) -> int:
        return sum(self.replaced.values())


def parse_key(data: bytes) -> dict[str, str]:
    """Return ``{placeholder: original text}`` from a key file's bytes."""
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidKey("not JSON") from exc
    if not isinstance(payload, dict) or payload.get("format") != KEY_FORMAT:
        raise InvalidKey("not a restoration key")
    if payload.get("version") != KEY_VERSION:
        raise InvalidKey(f"unsupported version {payload.get('version')!r}")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise InvalidKey("no entries")
    mapping: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidKey("malformed entry")
        placeholder = entry.get("placeholder")
        value = entry.get("value")
        if not isinstance(placeholder, str) or not isinstance(value, str):
            raise InvalidKey("malformed entry")
        if not _PLACEHOLDER_SHAPE.fullmatch(placeholder):
            raise InvalidKey("malformed placeholder")
        mapping.setdefault(placeholder, value)
    if not mapping:
        raise InvalidKey("empty key")
    return mapping


def _canonical(token: str) -> str:
    """``[NOMBRE\\_1]`` -> ``[NOMBRE_1]``."""
    return token.replace("\\_", "_")


def restore_text(text: str, mapping: dict[str, str], report: RestoreReport) -> str:
    """Substitute every known placeholder in ``text``, recording what happened."""

    def sub(match: re.Match) -> str:
        token = _canonical(match.group(0))
        if token not in mapping:
            report.unknown.add(token)
            return match.group(0)
        report.replaced[token] = report.replaced.get(token, 0) + 1
        return mapping[token]

    # One pass over the original text: a restored value is never re-scanned,
    # so a value that happens to look like a placeholder cannot cascade.
    return _PLACEHOLDER_SHAPE.sub(sub, text)


def restore_docx(in_path: str, out_path: str, mapping: dict[str, str],
                 report: RestoreReport) -> None:
    """Restore placeholders in every text container of a DOCX.

    Word splits a paragraph into runs wherever formatting, spell-check marks or
    edit history change, so a placeholder typed or edited by the user can be
    spread over several runs. Each match is located in the paragraph's joined
    text and replaced run-aware, keeping the surrounding formatting, by the
    same routine that wrote the placeholders in the first place.
    """
    from docx import Document

    from server import docx_ops
    from server.redaction import _replace_text_in_paragraph

    doc = Document(in_path)
    for para in docx_ops.iter_all_paragraphs(doc):
        text = para.text
        if "[" not in text:
            continue
        # Work through the matches of the paragraph as it stands before any
        # replacement, so restored values are never re-scanned.
        for match in list(_PLACEHOLDER_SHAPE.finditer(text)):
            raw = match.group(0)
            token = _canonical(raw)
            if token not in mapping:
                report.unknown.add(token)
                continue
            _replace_text_in_paragraph(para, raw, mapping[token])
            report.replaced[token] = report.replaced.get(token, 0) + 1
    doc.save(out_path)


def restore_file(in_path: str, out_path: str, ext: str,
                 mapping: dict[str, str]) -> RestoreReport:
    """Restore ``in_path`` into ``out_path``; ``ext`` must be in RESTORE_EXTS."""
    report = RestoreReport()
    ext = ext.lower()
    if ext == ".docx":
        restore_docx(in_path, out_path, mapping, report)
    elif ext in TEXT_EXTS:
        with open(in_path, encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(restore_text(text, mapping, report))
    else:
        raise ValueError(f"unsupported extension {ext}")
    return report
