"""Product barcodes: decoding photos/frames and looking codes up in Open Food Facts."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{code}"
# Open Food Facts asks API clients to identify themselves; this names the app, not the household.
USER_AGENT = "PantryAgent/1 (Home Assistant add-on)"


def normalize(code: str) -> str:
    """Digits only; UPC-A (12) becomes EAN-13 with a leading 0, the form scanners report."""
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if len(digits) == 12:
        digits = "0" + digits
    if len(digits) not in (8, 13, 14):
        raise ValueError("that doesn't look like a product barcode")
    return digits


def decode(image_bytes: bytes) -> list[str]:
    """Product barcodes found in a photo or camera frame (normalized, in reading order)."""
    import zxingcpp
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("L")
    if max(img.size) > 1600:  # phone photos: smaller is faster and reads just as well
        img.thumbnail((1600, 1600))
    formats = (zxingcpp.BarcodeFormat.EAN13 | zxingcpp.BarcodeFormat.EAN8
               | zxingcpp.BarcodeFormat.UPCA | zxingcpp.BarcodeFormat.UPCE)
    out = []
    for r in zxingcpp.read_barcodes(img, formats=formats, try_rotate=True, try_downscale=True):
        try:
            code = normalize(r.text)
        except ValueError:
            continue
        if code not in out:
            out.append(code)
    return out


@dataclass
class OffProduct:
    name: str
    brand: str
    size: str
    category: str

    def display_name(self) -> str:
        brand = self.brand.split(",")[0].strip()
        name = self.name if not brand or brand.lower() in self.name.lower() else f"{brand} {self.name}"
        return f"{name} {self.size}".strip() if self.size and self.size.lower() not in name.lower() else name


class OpenFoodFacts:
    def __init__(self, timeout: float = 8):
        self._http = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT})

    async def lookup(self, code: str) -> OffProduct | None:
        """None when the code isn't in the database. Raises on network errors (don't cache those)."""
        r = await self._http.get(OFF_URL.format(code=code),
                                 params={"fields": "product_name,product_name_en,brands,quantity,categories_tags"})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        data = r.json()
        p = data.get("product") or {}
        name = (p.get("product_name_en") or p.get("product_name") or "").strip()
        if data.get("status") != 1 or not name:
            return None
        cats = [c.split(":", 1)[-1].replace("-", " ") for c in p.get("categories_tags") or []]
        return OffProduct(name=name, brand=(p.get("brands") or "").strip(), size=(p.get("quantity") or "").strip(),
                          category=cats[-1] if cats else "")

    async def aclose(self) -> None:
        await self._http.aclose()
