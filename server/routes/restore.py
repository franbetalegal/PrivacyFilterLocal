"""Restore real data into a document edited in its anonymised form."""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile

from server import downloads, inference, messages, restore

logger = logging.getLogger("privacy_filter")

router = APIRouter()

# A key lists one entry per distinct value in one document; anything this big
# is not one of ours.
_MAX_KEY_BYTES = 5 * 1024 * 1024


@router.post("/api/restore")
async def api_restore(
    file: UploadFile = File(...),
    key: UploadFile = File(...),
) -> dict:
    """Put the original values back into ``file`` using a restoration key.

    ``file`` is the anonymised document after the user worked on it (DOCX,
    Markdown or plain text); ``key`` is the ``.clave.json`` downloaded next to
    the anonymised copy. The answer carries a one-time download token for the
    restored document and counts of what was put back. Nothing is kept: both
    uploads are deleted when the request ends, and the restored file when it
    is downloaded or expires.
    """
    ext = Path(file.filename or "").suffix.lower()
    if ext not in restore.RESTORE_EXTS:
        raise HTTPException(
            status_code=400,
            detail=messages.message(messages.RESTORE_UNSUPPORTED_FORMAT, ext=ext),
        )

    key_bytes = await key.read(_MAX_KEY_BYTES + 1)
    if len(key_bytes) > _MAX_KEY_BYTES:
        raise HTTPException(
            status_code=400, detail=messages.message(messages.RESTORE_INVALID_KEY),
        )
    try:
        mapping = restore.parse_key(key_bytes)
    except restore.InvalidKey as exc:
        logger.info("Rejected restoration key: %s", exc)
        raise HTTPException(
            status_code=400, detail=messages.message(messages.RESTORE_INVALID_KEY),
        ) from None

    fd, in_path = tempfile.mkstemp(suffix=ext, prefix="restore_in_")
    fd_out, out_path = tempfile.mkstemp(suffix=ext, prefix="restore_out_")
    os.close(fd_out)
    registered = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(await file.read())
        try:
            report = await inference.run_blocking(
                restore.restore_file, in_path, out_path, ext, mapping,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Restoration failed: %s", type(exc).__name__)
            raise HTTPException(
                status_code=422,
                detail=messages.message(messages.RESTORE_UNREADABLE, ext=ext),
            ) from None

        stem = Path(file.filename or "documento").stem or "documento"
        name = f"{stem}_restaurado{ext}"
        token = downloads.register(out_path, name)
        registered = True

        warnings = []
        if report.unknown:
            warnings.append(messages.message(
                messages.RESTORE_UNKNOWN_PLACEHOLDERS,
                count=len(report.unknown),
                placeholders=sorted(report.unknown),
            ))
        missing = sorted(set(mapping) - set(report.replaced))
        return {
            "download_token": token,
            "download_name": name,
            "replaced": report.total,
            "placeholders_restored": len(report.replaced),
            "placeholders_in_key": len(mapping),
            "placeholders_not_found": missing,
            "warnings": warnings,
        }
    finally:
        downloads.safe_unlink(in_path)
        if not registered:
            downloads.safe_unlink(out_path)
