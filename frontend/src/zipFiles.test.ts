import { describe, expect, it } from "vitest";
import { strToU8, unzipSync, zipSync } from "fflate";
import { expandZips, makeZip, MAX_ZIP_ENTRIES, ZipTooLargeError } from "./zipFiles";
import { buildRestoreKey, restoreKeyName } from "./restoreKey";

const ACCEPTED = new Set([".pdf", ".docx", ".txt"]);

function zipFile(name: string, entries: Record<string, string>): File {
  const data: Record<string, Uint8Array> = {};
  for (const [k, v] of Object.entries(entries)) data[k] = new Uint8Array(strToU8(v));
  return new File([zipSync(data) as Uint8Array<ArrayBuffer>], name);
}

describe("expandZips", () => {
  it("takes the accepted documents out of a zip, from any folder", async () => {
    const zip = zipFile("lote.zip", {
      "a.pdf": "A",
      "carpeta/b.docx": "B",
      "carpeta/notas.exe": "X",
      "__MACOSX/carpeta/._b.docx": "meta",
      ".DS_Store": "meta",
    });
    const { files, skipped } = await expandZips([zip], ACCEPTED);
    expect(files.map((f) => f.name).sort()).toEqual(["a.pdf", "b.docx"]);
    expect(skipped).toBe(1);
    expect(await files.find((f) => f.name === "a.pdf")!.text()).toBe("A");
  });

  it("keeps same-named files from different folders apart", async () => {
    const zip = zipFile("lote.zip", { "x/doc.txt": "1", "y/doc.txt": "2" });
    const { files } = await expandZips([zip], ACCEPTED);
    expect(files.map((f) => f.name).sort()).toEqual(["doc (2).txt", "doc.txt"]);
  });

  it("passes plain files through untouched", async () => {
    const pdf = new File(["%PDF"], "suelto.pdf");
    const { files } = await expandZips([pdf], ACCEPTED);
    expect(files).toEqual([pdf]);
  });

  it("refuses an archive with too many entries", async () => {
    const entries: Record<string, string> = {};
    for (let i = 0; i <= MAX_ZIP_ENTRIES; i++) entries[`f${i}.txt`] = "x";
    await expect(expandZips([zipFile("big.zip", entries)], ACCEPTED)).rejects.toBeInstanceOf(
      ZipTooLargeError,
    );
  });
});

describe("makeZip", () => {
  it("bundles text files, renaming duplicates", async () => {
    const blob = makeZip([
      { name: "a.md", text: "uno" },
      { name: "a.md", text: "dos" },
    ]);
    const entries = unzipSync(new Uint8Array(await blob.arrayBuffer()));
    expect(Object.keys(entries).sort()).toEqual(["a (2).md", "a.md"]);
  });
});

describe("restore key", () => {
  it("maps each placeholder to the first text it replaced", () => {
    const span = (placeholder: string, text: string) => ({
      label: "NOMBRE", start: 0, end: 1, placeholder, text,
    });
    const key = buildRestoreKey(
      [span("[NOMBRE_1]", "Juan Pérez"), span("[NOMBRE_1]", "JUAN PÉREZ"), span("[DNI_1]", "12345678Z")],
      "contrato.pdf",
      new Date("2026-12-09T10:00:00Z"),
    );
    expect(key).toEqual({
      format: "privacy-filter-key",
      version: 1,
      document: "contrato.pdf",
      created: "2026-12-09T10:00:00.000Z",
      entries: [
        { placeholder: "[NOMBRE_1]", value: "Juan Pérez" },
        { placeholder: "[DNI_1]", value: "12345678Z" },
      ],
    });
    expect(restoreKeyName("contrato.final.pdf")).toBe("contrato.final.clave.json");
  });
});
