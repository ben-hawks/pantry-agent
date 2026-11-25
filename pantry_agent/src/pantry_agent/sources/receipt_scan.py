"""Scanned receipts: photos or PDFs dropped in the receipts folder or uploaded
through the Pantry panel. Processed files move to `done/` (or `failed/`)."""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path

SUPPORTED = {"image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf"}


def pending_files(folder: Path) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    return sorted(p for p in folder.iterdir() if p.is_file() and media_type(p) in SUPPORTED)


def media_type(path: Path) -> str | None:
    mt, _ = mimetypes.guess_type(path.name)
    return "image/jpeg" if mt == "image/jpg" else mt


def content_id(data: bytes) -> str:
    """Stable id for receipts with no order number, so re-uploads dedupe."""
    return "scan-" + hashlib.sha256(data).hexdigest()[:16]


def archive(path: Path, ok: bool) -> None:
    dest = path.parent / ("done" if ok else "failed")
    dest.mkdir(exist_ok=True)
    path.rename(dest / path.name)
