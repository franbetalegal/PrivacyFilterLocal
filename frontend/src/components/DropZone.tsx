import { useId, useRef, useState } from "react";
import { expandZips, fileExt } from "../zipFiles";

interface Props {
  /** Extensions accepted, with the dot: [".pdf", ".docx"]. */
  accept: string[];
  multiple?: boolean;
  /** Open .zip files and take the accepted documents inside. */
  allowZip?: boolean;
  disabled?: boolean;
  label: string;
  onFiles: (files: File[]) => void;
}

/** File picker that also takes files dragged onto it, and opens .zip files. */
export default function DropZone({
  accept,
  multiple = false,
  allowZip = false,
  disabled = false,
  label,
  onFiles,
}: Props) {
  const inputId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const accepted = new Set(accept);
  const pickerAccept = [...accept, ...(allowZip ? [".zip"] : [])].join(",");

  async function take(list: FileList | null) {
    setNote(null);
    setError(null);
    if (!list || !list.length) return;
    let files = Array.from(list);
    if (!multiple) files = files.slice(0, 1);
    try {
      let skipped = 0;
      if (allowZip) {
        const expanded = await expandZips(files, accepted);
        files = expanded.files;
        skipped = expanded.skipped;
      }
      const usable = files.filter((f) => accepted.has(fileExt(f.name)));
      skipped += files.length - usable.length;
      if (!multiple && usable.length > 1) usable.splice(1);
      if (skipped > 0) {
        setNote(
          skipped === 1
            ? "Se ha omitido 1 archivo de un formato no admitido."
            : `Se han omitido ${skipped} archivos de formatos no admitidos.`,
        );
      }
      if (!usable.length) {
        setError("Ninguno de los archivos tiene un formato admitido.");
        return;
      }
      onFiles(usable);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      // Allow choosing the same file again after a reset.
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  return (
    <div>
      <label
        htmlFor={inputId}
        className={`dropzone ${over ? "over" : ""} ${disabled ? "disabled" : ""}`}
        onDragOver={(e) => {
          if (disabled) return;
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          if (!disabled) void take(e.dataTransfer.files);
        }}
      >
        <span>{label}</span>
        <span className="muted small">
          Arrastre {multiple ? "los archivos" : "el archivo"} aquí o haga clic para
          elegir{allowZip ? " (también .zip)" : ""}.
        </span>
      </label>
      <input
        id={inputId}
        ref={inputRef}
        className="visually-hidden"
        type="file"
        accept={pickerAccept}
        multiple={multiple}
        disabled={disabled}
        onChange={(e) => void take(e.target.files)}
      />
      {note && <p className="muted small">{note}</p>}
      {error && <p className="error">{error}</p>}
    </div>
  );
}
