import { useRef, useState } from "react";
import {
  downloadUrl,
  isAbort,
  restoreDocument,
  type RestoreResult,
} from "../api";
import DropZone from "../components/DropZone";
import { renderMessages } from "../messages";

const DOC_ACCEPT = [".docx", ".md", ".txt"];
const KEY_ACCEPT = [".json"];

export default function RestoreTab() {
  const [doc, setDoc] = useState<File | null>(null);
  const [key, setKey] = useState<File | null>(null);
  const [result, setResult] = useState<RestoreResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  function reset() {
    setResult(null);
    setError(null);
  }

  async function onRestore() {
    if (!doc || !key) return;
    const controller = new AbortController();
    abortRef.current = controller;
    setBusy(true);
    reset();
    try {
      setResult(await restoreDocument(doc, key, controller.signal));
    } catch (e) {
      if (!isAbort(e)) setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      abortRef.current = null;
    }
  }

  const warning = result ? renderMessages(result.warnings) : null;

  return (
    <div className="tab-content">
      <p className="muted">
        Devuelve los datos reales a un documento que se ha trabajado en su
        versión anonimizada. Por ejemplo: anonimiza un contrato, lo edita en
        Word o le pide cambios a una IA con la versión anónima, y aquí vuelve a
        poner los nombres, DNI y direcciones en el resultado.
      </p>
      <ol className="muted small">
        <li>
          En la pestaña <em>Archivos</em>, al anonimizar, descargue también la{" "}
          <strong>clave de restauración</strong> (archivo <code>.clave.json</code>).
        </li>
        <li>
          Trabaje sobre el documento anonimizado. Puede cambiar el texto
          libremente, pero deje los marcadores como <code>[NOMBRE_1]</code>{" "}
          tal cual en los sitios donde quiera el dato real.
        </li>
        <li>Suba aquí el documento trabajado y su clave.</li>
      </ol>

      <DropZone
        accept={DOC_ACCEPT}
        disabled={busy}
        label="Documento trabajado (.docx, .md o .txt)"
        onFiles={(files) => {
          setDoc(files[0] ?? null);
          reset();
        }}
      />
      {doc && <p className="muted small">Documento: {doc.name}</p>}

      <DropZone
        accept={KEY_ACCEPT}
        disabled={busy}
        label="Clave de restauración (.clave.json)"
        onFiles={(files) => {
          setKey(files[0] ?? null);
          reset();
        }}
      />
      {key && <p className="muted small">Clave: {key.name}</p>}

      <div className="row">
        <button
          className="btn primary"
          onClick={onRestore}
          disabled={busy || !doc || !key}
        >
          {busy ? "Restaurando…" : "Restaurar datos"}
        </button>
      </div>

      {error && <p className="error">Error: {error}</p>}

      {result && (
        <div className="result">
          <p>
            Se han repuesto <strong>{result.replaced}</strong> dato(s) (
            {result.placeholders_restored} de {result.placeholders_in_key}{" "}
            marcadores de la clave).
          </p>
          {warning && <p className="warning">⚠ {warning}</p>}
          {result.placeholders_not_found.length > 0 && (
            <p className="muted small">
              No aparecen en el documento (quizá se borraron al editarlo):{" "}
              {result.placeholders_not_found.join(", ")}.
            </p>
          )}
          <p>
            <a
              className="btn primary"
              href={downloadUrl(result.download_token)}
              download={result.download_name}
            >
              ⬇ Descargar {result.download_name}
            </a>
          </p>
          <p className="warning">
            Este documento ya contiene los datos reales. Trátelo como el
            original: no lo pegue en una IA ni lo comparta fuera del despacho.
          </p>
        </div>
      )}
    </div>
  );
}
