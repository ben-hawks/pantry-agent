"""Scanned receipts: photos or PDFs dropped in the receipts folder or uploaded
through the Pantry panel. Processed files move to `done/` (or `failed/`).

The panel saves each receipt as a folder (`receipt-<time>-<n>/`): its photos in order
(a long receipt photographed in sections) and `meta.json` with the store, if one was
picked. Loose files dropped in the folder are still read one receipt per file."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import time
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


SKIP_DIRS = {"done", "failed"}
MAX_EDGE = 2400  # px: plenty for receipt text, and well under Claude's image limits


def pending_groups(folder: Path) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    return sorted(p for p in folder.iterdir() if p.is_dir() and p.name not in SKIP_DIRS
                  and (p / "meta.json").exists())


def save_group(folder: Path, files: list[tuple[str, bytes]], store: str | None) -> Path:
    """One receipt: its parts in order, plus the store if the person picked one."""
    folder.mkdir(parents=True, exist_ok=True)
    n = 0
    while (dest := folder / f"receipt-{int(time.time() * 1000)}-{n}").exists():
        n += 1
    tmp = folder / f".{dest.name}.tmp"  # written fully before the scanner can see it
    tmp.mkdir()
    for i, (name, data) in enumerate(files, 1):
        suffix = Path(name).suffix.lower() or ".jpg"
        (tmp / f"{i:02d}{suffix}").write_bytes(data)
    (tmp / "meta.json").write_text(json.dumps({"store": store or None, "parts": len(files)}))
    tmp.rename(dest)
    return dest


def group_parts(group: Path) -> list[Path]:
    return sorted(p for p in group.iterdir() if p.is_file() and media_type(p) in SUPPORTED)


def group_meta(group: Path) -> dict:
    try:
        return json.loads((group / "meta.json").read_text())
    except (OSError, ValueError):
        return {}


def prepare(data: bytes, media: str) -> tuple[bytes, str]:
    """Shrink big phone photos (and fix their rotation) before sending them to Claude."""
    if media == "application/pdf":
        return data, media
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        if max(img.size) <= MAX_EDGE and len(data) <= 4_000_000 and media in ("image/jpeg", "image/png"):
            return data, media
        img = img.convert("RGB")
        img.thumbnail((MAX_EDGE, MAX_EDGE))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return data, media
