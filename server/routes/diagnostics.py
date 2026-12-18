"""Support bundle download and the 'Quit' button."""

from __future__ import annotations

import logging
import os
import threading

from fastapi import APIRouter, Response

from server import inference, markdown_export

logger = logging.getLogger("privacy_filter")

router = APIRouter()


@router.get("/api/diagnostics")
def api_diagnostics() -> Response:
    """Export allowlisted operational data. Never attach raw logs or paths."""
    import io
    import json
    import platform
    import zipfile
    from app_update import get_local_version

    status = inference.status()
    parts = status["components"]
    info = {
        "version": get_local_version(),
        "platform": platform.system(),
        "python": platform.python_version(),
        "ready": status["ready"],
        "device": status["device"],
        "markdown_available": markdown_export.available(),
        "components": {
            name: {key: value for key, value in part.items()
                   if key in {"available", "loaded", "installing", "install_pct",
                              "downloading", "download_pct", "warm", "warming"}
                   and isinstance(value, (bool, int, float))}
            for name, part in parts.items()
        },
        "failed_components": [key for key, part in parts.items() if part.get("error")],
        "ner_model_count": len(parts["ner"]["models"]),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("info.json", json.dumps(info, indent=2))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": "attachment; filename=privacy-filter-diagnostics.zip"
        },
    )


@router.post("/api/shutdown")
def api_shutdown() -> dict:
    """Stop the server (the 'Quit' button; the process has no console)."""
    logger.info("Shutdown requested via API")
    threading.Timer(0.4, lambda: os._exit(0)).start()
    return {"status": "stopping"}
