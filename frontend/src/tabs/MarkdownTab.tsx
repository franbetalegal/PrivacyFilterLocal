import { useRef, useState } from "react";
import {
  convertToMarkdown,
  downloadUrl,
  isAbort,
} from "../api";
import DropZone from "../components/DropZone";
import Processing from "../components/Processing";
import { makeZip, saveBlob } from "../zipFiles";

const ACCEPT = [
  ".pdf", ".docx", ".doc", ".pptx", ".xlsx", ".xls", ".html", ".htm", ".csv",
  ".json", ".xml", ".txt", ".md",
  // Images and scanned PDFs go through OCR.
  ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp",
];

const NOT_ANONYMISED_CONFIRM =
  "AVISO: este archivo Markdown NO está anonimizado y puede contener " +
  "datos personales del documento original.\n\n" +
  "No lo pegue en una IA externa ni lo comparta fuera de su equipo sin " +
  "revisarlo antes.\n\n¿Descargar de todas formas?";

type Status = "pending" | "processing" | "done" | "error" | "cancelled";

interface Item {
  file: File;
  status: Status;
  name?: string;
  text?: string;
  usedOcr?: boolean;
  elapsed?: number;
  error?: string;
}

export default function MarkdownTab() {
  const [items, setItems] = useState<Item[]>([]);
  const [busy, setBusy] = useState(false);
  const stopRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);

  function update(index: number, patch: Partial<Item>) {
    setItems((cur) => cur.map((it, i) => (i === index ? { ...it, ...patch } : it)));
  }

  function onCancel() {
    stopRef.current = true;
    abortRef.current?.abort();
  }

  async function convertOne(index: number, file: File) {
    const controller = new AbortController();
    abortRef.current = controller;
    update(index, { status: "processing", error: undefined });
    try {
      const res = await convertToMarkdown(file, controller.signal);
      // Fetch the text now: download links are single-use, and keeping it in
      // memory lets the user download each file and the .zip of all of them.
      const r = await fetch(downloadUrl(res.download_token), { signal: controller.signal });
      if (!r.ok) throw new Error(`No se pudo recuperar el resultado (${r.status}).`);
      update(index, {
        status: "done",
        name: res.download_name,
        text: await r.text(),
        usedOcr: res.used_ocr ?? false,
        elapsed: res.elapsed,
      });
    } catch (e) {
      if (isAbort(e)) update(index, { status: "cancelled" });
      else update(index, { status: "error", error: e instanceof Error ? e.message : String(e) });
    } finally {
      abortRef.current = null;
    }
  }

  async function onConvert() {
    setBusy(true);
    stopRef.current = false;
    try {
      for (let i = 0; i < items.length; i++) {
        if (stopRef.current) break;
        if (items[i].status === "done") continue;
        await convertOne(i, items[i].file);
      }
    } finally {
      setBusy(false);
    }
  }

  function download(item: Item) {
    if (!item.text || !item.name) return;
    if (!window.confirm(NOT_ANONYMISED_CONFIRM)) return;
    saveBlob(new Blob([item.text], { type: "text/markdown" }), item.name);
  }

  function downloadAll() {
    const done = items.filter((it) => it.status === "done" && it.text && it.name);
    if (!done.length || !window.confirm(NOT_ANONYMISED_CONFIRM)) return;
    saveBlob(
      makeZip(done.map((it) => ({ name: it.name!, text: it.text! }))),
      "markdown.zip",
    );
  }

  const doneCount = items.filter((it) => it.status === "done").length;
  const allFinished = items.length > 0 && items.every((it) => it.status === "done");
  const ocrCount = items.filter((it) => it.usedOcr).length;

  return (
    <div className="tab-content">
      <p className="muted">
        Convierte cualquier documento (PDF, DOCX, PPTX, XLSX, HTML…) a Markdown
        sin pasar por la anonimización. Útil para tener una versión en formato
        limpio y con menos tokens. Los PDF escaneados y las imágenes se leen con
        OCR. Puede convertir varios archivos a la vez o un .zip entero.
      </p>

      <div className="warning md-warning">
        <strong>⚠ Este resultado NO está anonimizado.</strong>
        <br />
        El .md conserva todos los datos del original. No lo pegue en una IA
        externa ni lo comparta fuera del despacho sin revisar. Si necesita una
        versión anónima, use la pestaña <em>Archivos</em> con la opción
        «Convertir también a Markdown».
      </div>

      <DropZone
        accept={ACCEPT}
        multiple
        allowZip
        disabled={busy}
        label="Documentos a convertir"
        onFiles={(files) =>
          setItems(files.map((file) => ({ file, status: "pending" as const })))
        }
      />

      <div className="row">
        <button
          className="btn primary"
          onClick={onConvert}
          disabled={busy || !items.length || allFinished}
        >
          {busy
            ? `Convirtiendo ${doneCount + 1}/${items.length}…`
            : items.length > 1
              ? `Convertir ${items.length} archivos a Markdown`
              : "Convertir a Markdown"}
        </button>
        {busy && (
          <button className="btn" onClick={onCancel}>
            Cancelar
          </button>
        )}
        {doneCount > 1 && !busy && (
          <button className="btn" onClick={downloadAll}>
            ⬇ Descargar todos (.zip, {doneCount})
          </button>
        )}
      </div>

      {busy && items.length === 1 && <Processing label="Convirtiendo a Markdown…" />}

      {items.length > 0 && (
        <table className="dict-table queue-table">
          <thead>
            <tr>
              <th>Archivo</th>
              <th>Estado</th>
              <th>Tiempo</th>
              <th>Descargar</th>
            </tr>
          </thead>
          <tbody>
            {items.map((it, i) => (
              <tr key={i}>
                <td className="mono">{it.file.name}</td>
                <td>
                  <span className={`tag status-${it.status}`}>{STATUS[it.status]}</span>
                  {it.usedOcr && (
                    <span
                      className="tag"
                      title="Texto leído con OCR: sin títulos ni tablas. Revíselo."
                    >
                      OCR
                    </span>
                  )}
                </td>
                <td className="muted">
                  {it.elapsed != null ? `${it.elapsed.toFixed(1)}s` : "—"}
                </td>
                <td>
                  {it.status === "done" ? (
                    <button className="btn small" onClick={() => download(it)}>
                      ⬇ {it.name}
                    </button>
                  ) : it.status === "error" ? (
                    <span className="error small">{it.error}</span>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {ocrCount > 0 && (
        <p className="muted small">
          {ocrCount === 1 ? "Un archivo se ha leído" : `${ocrCount} archivos se han leído`}{" "}
          con OCR: el texto sale plano, sin títulos ni tablas, y puede tener
          errores de lectura. Revíselo antes de usarlo.
        </p>
      )}
      {items.length > 0 && (
        <p className="muted small">
          Al descargar se le pedirá confirmar, porque los archivos contienen los
          datos originales sin anonimizar.
        </p>
      )}
    </div>
  );
}

const STATUS: Record<Status, string> = {
  pending: "En espera",
  processing: "Convirtiendo…",
  done: "Hecho",
  error: "Error",
  cancelled: "Cancelado",
};
