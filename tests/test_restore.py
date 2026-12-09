"""Tests for putting real data back into an edited anonymised document.

Every value here is synthetic.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import messages, restore

KEY = {
    "format": "privacy-filter-key",
    "version": 1,
    "document": "contrato.docx",
    "created": "2026-12-09T10:00:00Z",
    "entries": [
        {"placeholder": "[NOMBRE_1]", "value": "Juan Pérez Martínez"},
        {"placeholder": "[DNI_1]", "value": "12345678Z"},
        {"placeholder": "[SEG_SOCIAL_1]", "value": "28/12345678/90"},
    ],
}
MAPPING = {e["placeholder"]: e["value"] for e in KEY["entries"]}


def _key_bytes(**changes) -> bytes:
    return json.dumps({**KEY, **changes}).encode()


# --- key parsing -------------------------------------------------------------

def test_parse_key_returns_the_mapping():
    assert restore.parse_key(_key_bytes()) == MAPPING


@pytest.mark.parametrize("data", [
    b"not json",
    json.dumps({"entries": []}).encode(),
    _key_bytes(format="something-else"),
    _key_bytes(version=99),
    _key_bytes(entries=[]),
    _key_bytes(entries=[{"placeholder": "NOMBRE_1", "value": "x"}]),
    _key_bytes(entries=[{"placeholder": "[NOMBRE_1]", "value": 3}]),
])
def test_parse_key_rejects_anything_else(data):
    with pytest.raises(restore.InvalidKey):
        restore.parse_key(data)


# --- text ----------------------------------------------------------------------

def test_restore_text_replaces_every_occurrence_and_reports():
    report = restore.RestoreReport()
    out = restore.restore_text(
        "[NOMBRE_1], con DNI [DNI_1], firma. Fdo.: [NOMBRE_1]. NSS [SEG_SOCIAL_1].",
        MAPPING, report,
    )
    assert out == ("Juan Pérez Martínez, con DNI 12345678Z, firma. "
                   "Fdo.: Juan Pérez Martínez. NSS 28/12345678/90.")
    assert report.replaced == {"[NOMBRE_1]": 2, "[DNI_1]": 1, "[SEG_SOCIAL_1]": 1}
    assert report.total == 4
    assert not report.unknown


def test_restore_text_understands_markdown_escaped_underscores():
    report = restore.RestoreReport()
    out = restore.restore_text(r"Cliente: [NOMBRE\_1] ([SEG\_SOCIAL\_1])", MAPPING, report)
    assert out == "Cliente: Juan Pérez Martínez (28/12345678/90)"


def test_unknown_placeholders_are_left_and_reported():
    report = restore.RestoreReport()
    out = restore.restore_text("[NOMBRE_1] y [NOMBRE_7]", MAPPING, report)
    assert out == "Juan Pérez Martínez y [NOMBRE_7]"
    assert report.unknown == {"[NOMBRE_7]"}


def test_a_restored_value_is_never_rescanned():
    report = restore.RestoreReport()
    out = restore.restore_text("[NOMBRE_1]", {"[NOMBRE_1]": "[DNI_1]", "[DNI_1]": "x"}, report)
    assert out == "[DNI_1]"


# --- docx ----------------------------------------------------------------------

docx = pytest.importorskip("docx")


def _docx(tmp_path: Path) -> Path:
    doc = docx.Document()
    para = doc.add_paragraph()
    # Word splits text into runs on any formatting change or edit; here the
    # placeholder itself is spread over three runs, one of them bold.
    para.add_run("Comparece [NOM")
    para.add_run("BRE_").bold = True
    para.add_run("1], con DNI [DNI_1].")
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Firmado: [NOMBRE_1]"
    doc.sections[0].header.paragraphs[0].text = "Expediente de [NOMBRE_1]"
    path = tmp_path / "trabajado.docx"
    doc.save(path)
    return path


def test_restore_docx_handles_split_runs_tables_and_headers(tmp_path: Path):
    out = tmp_path / "out.docx"
    report = restore.restore_file(str(_docx(tmp_path)), str(out), ".docx", MAPPING)
    result = docx.Document(out)
    assert result.paragraphs[0].text == "Comparece Juan Pérez Martínez, con DNI 12345678Z."
    assert result.tables[0].cell(0, 0).text == "Firmado: Juan Pérez Martínez"
    assert result.sections[0].header.paragraphs[0].text == "Expediente de Juan Pérez Martínez"
    assert report.replaced == {"[NOMBRE_1]": 3, "[DNI_1]": 1}


# --- endpoint --------------------------------------------------------------------

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from server.main import app  # noqa: E402

try:
    client = TestClient(app)
except TypeError as exc:  # pragma: no cover
    pytest.skip(f"TestClient unavailable: {exc}", allow_module_level=True)


def _post(name: str, data: bytes, key: bytes):
    return client.post("/api/restore", files={
        "file": (name, io.BytesIO(data), "application/octet-stream"),
        "key": ("contrato.clave.json", io.BytesIO(key), "application/json"),
    })


def test_endpoint_restores_markdown_and_reports():
    r = _post("respuesta_ia.md", "# Informe\n\n[NOMBRE_1] y [NOMBRE_7]\n".encode(), _key_bytes())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["download_name"] == "respuesta_ia_restaurado.md"
    assert body["replaced"] == 1
    assert body["placeholders_not_found"] == ["[DNI_1]", "[SEG_SOCIAL_1]"]
    assert body["warnings"][0]["code"] == messages.RESTORE_UNKNOWN_PLACEHOLDERS
    assert body["warnings"][0]["params"]["placeholders"] == ["[NOMBRE_7]"]
    dl = client.get(f"/api/download/{body['download_token']}")
    assert dl.text == "# Informe\n\nJuan Pérez Martínez y [NOMBRE_7]\n"


def test_endpoint_restores_docx(tmp_path: Path):
    r = _post("trabajado.docx", _docx(tmp_path).read_bytes(), _key_bytes())
    assert r.status_code == 200, r.text
    dl = client.get(f"/api/download/{r.json()['download_token']}")
    restored = docx.Document(io.BytesIO(dl.content))
    assert "Juan Pérez Martínez" in restored.paragraphs[0].text


def test_endpoint_rejects_pdf_and_bad_keys():
    r = _post("x.pdf", b"%PDF-1.4", _key_bytes())
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == messages.RESTORE_UNSUPPORTED_FORMAT
    r = _post("x.md", b"[NOMBRE_1]", b"{}")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == messages.RESTORE_INVALID_KEY


def test_endpoint_reports_unreadable_docx():
    r = _post("roto.docx", b"not a zip", _key_bytes())
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == messages.RESTORE_UNREADABLE
