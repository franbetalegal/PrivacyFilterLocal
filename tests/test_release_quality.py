"""Regression cases for detection, review and privacy in 2.12."""
import io
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import fitz
import pytest
from docx import Document
from fastapi.testclient import TestClient

from server import (evaluation, inference, logging_setup, markdown_export,
                    ner_es, pdf_ops, pdf_review, pipeline, redaction, verify)
from server.dataset import Example, GoldSpan
from server.main import app

client = TestClient(app)


def _scan(number=True):
    with fitz.open() as doc:
        page = doc.new_page()
        pix = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 595, 842), False)
        pix.clear_with(255)
        page.insert_image(page.rect, pixmap=pix)
        if number:
            page.insert_text((50, 810), "1")
        return doc.tobytes()


def _fake_ocr(page, page_idx, fitz_mod, **kwargs):
    value = "12345678Z"
    return value, [pdf_ops.CharCoord(page_idx, fitz.Rect(50 + i * 10, 90, 60 + i * 10, 107), True)
                   for i in range(len(value))]


def test_retry_keeps_offsets_without_repeating_ocr(tmp_path, monkeypatch, caplog):
    calls = []

    def ocr(*args, **kwargs):
        calls.append(1)
        return _fake_ocr(*args, **kwargs)

    async def detect(text, mode):
        assert mode == "conservative"
        assert "1\n" in text
        pos = text.index("12345678Z")
        from opf._api import RedactionResult
        from opf._core.runtime import DetectedSpan
        span = DetectedSpan("DNI", pos, pos + 9, "12345678Z", "[DNI_1]")
        return RedactionResult(1, {}, text, (span,), text.replace(span.text, span.placeholder), None)

    pdf_ops.clear_extract_cache()
    monkeypatch.setattr(pdf_ops, "_ocr_page", ocr)
    monkeypatch.setattr(inference, "redact", detect)
    files = {"file": ("confidential-name.pdf", _scan())}
    response = client.post("/api/redact-file", files=files,
                           data={"review": "true", "mode": "conservative"})
    assert response.status_code == 200
    body = response.json()
    assert body["verified"] is False
    assert body["review_token"]
    assert {w["code"] for w in body["warnings"]} == {"verification_unavailable_scanned"}
    assert not pdf_ops._extract_cache
    assert "12345678Z" not in repr(pdf_review._plans)
    assert "confidential-name.pdf" not in caplog.text
    data = {"review_token": body["review_token"], "spans_json": json.dumps(body["detected_spans"])}
    again = client.post("/api/redact-file/apply", files=files, data=data).json()
    assert again["verified"] is False
    assert again["warnings"] == body["warnings"]
    assert len(calls) == 1
    # Deliberately simulate the output OCR reporting a residual DNI.
    check = client.post("/api/redact-file/apply", files=files,
                        data={**data, "verify_ocr": "true"}).json()
    assert check["leaked_pii_count"] == 1
    assert len(calls) == 2
    assert "12345678Z" not in caplog.text
    client.post("/api/review/discard", data={"token": body["review_token"]})
    assert body["review_token"] not in pdf_review._plans
    for result in (body, again, check):
        assert client.get("/api/download/" + result["download_token"]).status_code == 200


def test_cache_requires_matching_file_options_and_offsets(monkeypatch, tmp_path):
    path = tmp_path / "input.pdf"
    path.write_bytes(b"synthetic A")
    plan = pdf_review.Plan({(3, 5): []}, frozenset([0]), frozenset())
    token = pdf_review.register(path, plan)
    spans = [SimpleNamespace(start=3, end=5)]
    assert pdf_review.lookup(token, path, spans) == plan
    assert not pdf_review.lookup(token, path, [SimpleNamespace(start=3, end=6)])
    path.write_bytes(b"synthetic B")
    assert not pdf_review.lookup(token, path, spans)
    path.write_bytes(b"synthetic A")
    with monkeypatch.context() as m:
        m.setenv("PF_OCR_LANG", "other")
        assert not pdf_review.lookup(token, path, spans)
    monkeypatch.setattr(pdf_review.time, "monotonic", lambda: float("inf"))
    assert not pdf_review.lookup(token, path, spans)


def test_failed_ocr_is_visible_even_with_page_number(monkeypatch, tmp_path):
    path = tmp_path / "input.pdf"
    path.write_bytes(_scan())
    monkeypatch.setattr(pdf_ops, "_ocr_page", lambda *a, **k: ("", []))
    pdf_ops.clear_extract_cache()
    text, coords = pdf_ops.extract_with_map(str(path))
    assert text.strip() == "1"
    assert pdf_review.prepare(coords, []).unreadable == {0}
    assert markdown_export._pdf_needs_ocr(str(path))
    assert not verify.can_verify(str(path), ".pdf")
    pdf_ops.clear_extract_cache()


def test_blank_and_placeholder_pages_do_not_certify_an_image(tmp_path):
    path = tmp_path / "sample.pdf"
    with fitz.open(stream=_scan(False), filetype="pdf") as doc:
        doc[0].insert_text((70, 120), "[NOMBRE_1]")
        doc.new_page().insert_text((70, 120), "12345678Z")
        doc.save(path)
    leaks, complete, used = verify.inspect_output(str(path), ".pdf",
                                                 [SimpleNamespace(text="12345678Z")])
    assert not complete and not used
    assert leaks == ["12345678Z"]


def test_distributed_layer_does_not_repeat_ocr():
    with fitz.open(stream=_scan(False), filetype="pdf") as doc:
        page = doc[0]
        for y in range(90, 750, 100):
            page.insert_text((30, y), "This is a full native line across the page.")
        assert not pdf_ops.needs_ocr(page)


def test_support_export_never_attaches_logs_or_paths(monkeypatch, tmp_path):
    secret = "PRIVATE-VALUE-DO-NOT-EXPORT"
    log = tmp_path / "privacy-filter.log"
    log.write_text(secret)
    monkeypatch.setattr(logging_setup, "_log_path", log)
    monkeypatch.setenv("OPF_CHECKPOINT", str(tmp_path / secret))
    monkeypatch.setitem(inference._warm_state, "error", secret)
    with zipfile.ZipFile(io.BytesIO(client.get("/api/diagnostics").content)) as z:
        assert z.namelist() == ["info.json"]
        data = z.read("info.json")
        assert secret.encode() not in data
        assert "warmup" in json.loads(data)["failed_components"]


def test_basic_install_has_no_conversion(monkeypatch):
    monkeypatch.setattr(markdown_export, "available", lambda: False)
    assert client.get("/api/health").json()["markdown_available"] is False
    assert client.post("/api/markdown", files={"file": ("a.txt", b"sample")}).status_code == 503


def test_docx_review_preserves_selected_occurrence_and_format(tmp_path):
    path = tmp_path / "input.docx"
    doc = Document()
    p = doc.add_paragraph()
    p.add_run("Ada Mora y ").italic = True
    p.add_run("Ada ").bold = True
    p.add_run("Mora.")
    doc.save(path)
    span = SimpleNamespace(start=11, end=19, text="Ada Mora", placeholder="[NOMBRE_1]")
    reviewed = Document(redaction.redact_docx(str(path), [span], True)).paragraphs[0]
    assert reviewed.text == "Ada Mora y [NOMBRE_1]."
    assert reviewed.runs[0].italic and reviewed.runs[1].bold
    auto = Document(redaction.redact_docx(str(path), [span])).paragraphs[0]
    assert auto.text == "[NOMBRE_1] y [NOMBRE_1]."


def test_docx_across_paragraphs(tmp_path):
    path = tmp_path / "input.docx"
    doc = Document()
    doc.add_paragraph("Testigo Ada")
    doc.add_paragraph("Mora firma")
    doc.save(path)
    span = SimpleNamespace(start=8, end=16, text="Ada\nMora", placeholder="[NOMBRE_1]")
    result = Document(redaction.redact_docx(str(path), [span]))
    assert [p.text for p in result.paragraphs] == ["Testigo [NOMBRE_1]", " firma"]


def test_duplicate_ner_views_preserve_offset_order(monkeypatch):
    seen = []

    class Nlp:
        def pipe(self, texts, batch_size):
            seen.extend(texts)
            for view in texts:
                yield SimpleNamespace(ents=[SimpleNamespace(start_char=0, end_char=len(view), label_="PER")])

    model = Nlp()
    monkeypatch.setattr(ner_es, "_select_nlps_for", lambda view: [model])
    name = "MARTA FERRER"
    entities = list(ner_es._entities(name + "\n\n" + name))
    assert seen == [name, name.title()]
    assert [e[0] for e in entities] == [0, 0, len(name) + 2, len(name) + 2]


@pytest.mark.parametrize("heading", ["LA RENTA", "BIENES INMUEBLES", "FRUTAS SOCIEDAD LIMITADA",
                                     "IMPUESTOS LOCALES", "RESPONSABILIDAD CIVIL"])
def test_declaration_is_not_a_blanket_person_trigger(heading):
    assert not list(ner_es._judicial_names("DECLARACION DE " + heading + " ANTE EL JUEZ"))


def test_split_name_recovered_only_after_person_trigger():
    for prefix, count in [("La testigo ", 1), ("El expediente ", 2)]:
        text = prefix + "Aurora Contrato Zubiria"
        spans = [pipeline._RawSpan(text.index(w), text.index(w) + len(w), "private_person", w, "opf", .85)
                 for w in ("Aurora", "Zubiria")]
        assert len(pipeline._join_split_names(text, spans)) == count


def test_overlap_recall_counts_each_gold_once():
    ex = Example("abcdef", (GoldSpan(0, 4, "A"), GoldSpan(4, 6, "B")))
    result = SimpleNamespace(detected_spans=[GoldSpan(0, 2, "A"), GoldSpan(2, 4, "A")],
                             redacted_text="ef")
    assert evaluation.score_examples([ex], [result]).overall["recall"] == 0.5


def test_installer_migrates_before_replacing_code():
    body = Path("packaging/windows/installer.nsi").read_text()
    assert body.index(r'Rename "$INSTDIR\app\data" "$INSTDIR\data"') < body.index(r'RMDir /r "$INSTDIR\app"')
    assert "IfErrors migration_conflict" in body
    assert "PF_DATA_DIR=%~dp0data" in Path("build_portable.ps1").read_text()
    assert "markitdown[" not in Path("requirements-base.txt").read_text()


@pytest.mark.parametrize("length", [15, 32, 33, 95, 257])
def test_experimental_attention_matches_reference_at_tile_edges(monkeypatch, length):
    import torch
    from opf._model import model
    from server import attention

    monkeypatch.setattr(attention, "_original", model.sdpa)
    generator = torch.Generator().manual_seed(7)
    q = torch.randn(1, length, 2, 3, 8, generator=generator)
    k = torch.randn(1, length, 2, 8, generator=generator)
    v = torch.randn(1, length, 2, 8, generator=generator)
    args = (q, k, v, torch.randn(6, generator=generator), 0.125, 17)
    options = dict(bidirectional_context=True, bidirectional_left_context=9,
                   bidirectional_right_context=7, attention_mask=torch.ones(1, length, dtype=torch.bool))
    torch.testing.assert_close(attention.tiled_attention(*args, **options),
                               model.sdpa(*args, **options))


def test_incomplete_ner_cannot_serve_a_document(monkeypatch):
    monkeypatch.setattr(ner_es, "_load", lambda: None)
    monkeypatch.setattr(ner_es, "loaded_model_count", lambda: 0)
    with pytest.raises(RuntimeError, match="name detectors"):
        inference._redact_sync("Comparece Aurora Vidalba")


def test_partial_coverage_does_not_count_as_fully_redacted():
    ex = Example("abcdef", (GoldSpan(0, 6, "A"),))
    result = SimpleNamespace(detected_spans=[GoldSpan(0, 2, "A"), GoldSpan(4, 6, "A")],
                             redacted_text="[A]cd[A]")
    report = evaluation.score_examples([ex], [result])
    assert report.overall["recall"] == 1
    assert report.overall["fully_covered"] == 0
