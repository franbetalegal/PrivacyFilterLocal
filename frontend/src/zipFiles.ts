import { unzipSync, zipSync, strToU8 } from "fflate";

// Limits against a malicious or accidental "zip bomb": a small archive that
// expands to gigabytes would otherwise freeze the browser tab.
export const MAX_ZIP_ENTRIES = 500;
export const MAX_ZIP_BYTES = 1024 * 1024 * 1024; // 1 GB expanded

export class ZipTooLargeError extends Error {
  constructor() {
    super(
      `El .zip es demasiado grande para abrirlo aquí (más de ${MAX_ZIP_ENTRIES} ` +
        "archivos o más de 1 GB descomprimido). Divídalo en varios .zip.",
    );
    this.name = "ZipTooLargeError";
  }
}

export function fileExt(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot < 0 ? "" : name.slice(dot).toLowerCase();
}

function baseName(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

/** Name for each entry: its own name, made unique when two folders of the
 *  archive hold files with the same name. */
function uniqueName(name: string, taken: Set<string>): string {
  if (!taken.has(name)) return name;
  const ext = fileExt(name);
  const stem = name.slice(0, name.length - ext.length);
  let n = 2;
  while (taken.has(`${stem} (${n})${ext}`)) n++;
  return `${stem} (${n})${ext}`;
}

/** Expand the .zip files in `files` into the documents they contain.
 *
 *  Only entries whose extension is in `accepted` are kept; folders, macOS
 *  metadata and anything else are dropped and counted in `skipped`. Nested
 *  zips are not opened. Non-zip files pass through unchanged. */
export async function expandZips(
  files: File[],
  accepted: Set<string>,
): Promise<{ files: File[]; skipped: number }> {
  const out: File[] = [];
  let skipped = 0;
  for (const file of files) {
    if (fileExt(file.name) !== ".zip") {
      out.push(file);
      continue;
    }
    const data = new Uint8Array(await file.arrayBuffer());
    let count = 0;
    let bytes = 0;
    // The filter sees each entry's declared size before inflating it, so an
    // archive over the limits is refused without being expanded.
    const entries = unzipSync(data, {
      filter: (entry) => {
        count++;
        bytes += entry.originalSize;
        if (count > MAX_ZIP_ENTRIES || bytes > MAX_ZIP_BYTES) {
          throw new ZipTooLargeError();
        }
        const name = baseName(entry.name);
        // Folders and system metadata (macOS __MACOSX/, .DS_Store, ._ files)
        // are dropped silently: the user never put them there.
        const noise =
          entry.name.endsWith("/") ||
          entry.name.startsWith("__MACOSX/") ||
          name.startsWith(".");
        if (noise) return false;
        if (accepted.has(fileExt(name))) return true;
        skipped++;
        return false;
      },
    });
    const taken = new Set<string>();
    for (const [path, content] of Object.entries(entries)) {
      const name = uniqueName(baseName(path), taken);
      taken.add(name);
      out.push(new File([content as Uint8Array<ArrayBuffer>], name));
    }
  }
  return { files: out, skipped };
}

/** Build a .zip from text files (name → content). */
export function makeZip(files: { name: string; text: string }[]): Blob {
  const taken = new Set<string>();
  const entries: Record<string, Uint8Array> = {};
  for (const f of files) {
    const name = uniqueName(f.name, taken);
    taken.add(name);
    // Copied into this realm's Uint8Array: fflate tells files from folders
    // with instanceof, and TextEncoder output can come from another realm.
    entries[name] = new Uint8Array(strToU8(f.text));
  }
  return new Blob([zipSync(entries) as Uint8Array<ArrayBuffer>], {
    type: "application/zip",
  });
}

/** Hand a Blob to the browser as a download. */
export function saveBlob(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
