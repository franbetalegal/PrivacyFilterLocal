import type { DetectedSpan } from "./api";
import { saveBlob } from "./zipFiles";

/** Restoration key: which original text each placeholder replaced.
 *
 *  Downloaded next to an anonymised document so the real data can be put
 *  back later, into the anonymised document or a version of it the user has
 *  edited (pestaña «Restaurar»). The format is checked by
 *  `server/restore.py`; change both together. */
export interface RestoreKey {
  format: "privacy-filter-key";
  version: 1;
  document: string;
  created: string;
  entries: { placeholder: string; value: string }[];
}

export function buildRestoreKey(
  spans: DetectedSpan[],
  documentName: string,
  now: Date = new Date(),
): RestoreKey {
  // One placeholder stands for one value; spelling variants of the same
  // value share it, and the first one in the document is the one put back.
  const seen = new Map<string, string>();
  for (const s of spans) {
    if (!seen.has(s.placeholder)) seen.set(s.placeholder, s.text);
  }
  return {
    format: "privacy-filter-key",
    version: 1,
    document: documentName,
    created: now.toISOString(),
    entries: [...seen].map(([placeholder, value]) => ({ placeholder, value })),
  };
}

export function restoreKeyName(documentName: string): string {
  const dot = documentName.lastIndexOf(".");
  const stem = dot > 0 ? documentName.slice(0, dot) : documentName;
  return `${stem}.clave.json`;
}

export function downloadRestoreKey(spans: DetectedSpan[], documentName: string): void {
  const key = buildRestoreKey(spans, documentName);
  saveBlob(
    new Blob([JSON.stringify(key, null, 2)], { type: "application/json" }),
    restoreKeyName(documentName),
  );
}

export const RESTORE_KEY_HINT =
  "La clave contiene los datos reales que se han tapado. Guárdela en su " +
  "equipo junto al expediente y no la comparta ni la pegue en una IA: con ella " +
  "podrá devolver los datos al documento en la pestaña «Restaurar».";
