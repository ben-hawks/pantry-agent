"""Turn retailer order emails into compact text an LLM can extract items from.

Retail emails are mostly layout tables, tracking links and CSS. We keep the
visible text plus image alt text (Walmart shows many items only as product
images whose alt text is the item name), and drop everything else. Costco
also embeds the full order as JSON inside an HTML comment, which we keep.
"""

from __future__ import annotations

import html
import re

from bs4 import BeautifulSoup, Comment, Doctype

_WS = re.compile(r"[ \t ­​‌‍﻿]+")
_BLANKS = re.compile(r"\n\s*\n+")
_COSTCO_PAYLOAD = re.compile(r"Start of context\.source and payload\s*-->\s*<!--\s*(\{.*?\})\s*-->", re.S)

# Alt text that is decoration, not an item.
_ALT_NOISE = re.compile(
    r"\blogo\b|^(icon|image [\d.]+|spacer|walmart|costco|costco wholesale|aldi|instacart|facebook|instagram|x|"
    r"twitter|youtube|pinterest|tiktok|app store|google play|download.*app|star|rating|\W*)$",
    re.I,
)


def embedded_json_payload(raw_html: str) -> str | None:
    """Costco order emails carry the order as JSON in an HTML comment."""
    m = _COSTCO_PAYLOAD.search(raw_html)
    return html.unescape(m.group(1)) if m else None


def html_to_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["style", "script", "head", "noscript"]):
        tag.decompose()
    for c in soup.find_all(string=lambda s: isinstance(s, (Comment, Doctype))):
        c.extract()
    # Source newlines are just whitespace in HTML; structure comes from tags below.
    for s in soup.find_all(string=True):
        s.replace_with(re.sub(r"\s+", " ", str(s)))
    for img in soup.find_all("img"):
        alt = (img.get("alt") or "").strip()
        img.replace_with(f" [item image: {alt}] " if alt and not _ALT_NOISE.search(alt) else " ")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    # Block-level boundaries become newlines; table cells become separators.
    for tag in soup.find_all(["p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table"]):
        tag.insert_after("\n")
    for tag in soup.find_all(["td", "th"]):
        tag.insert_after(" | ")
    text = soup.get_text()
    lines = []
    for line in text.splitlines():
        line = _WS.sub(" ", line).strip(" |")
        line = re.sub(r"(\s*\|\s*)+", " | ", line).strip()
        if line:
            lines.append(line)
    return _BLANKS.sub("\n", "\n".join(lines))


def email_to_llm_text(subject: str, sender: str, date: str, raw_html: str | None, plain: str | None) -> str:
    """Everything the extractor needs, with no truncation."""
    parts = [f"Subject: {subject}", f"From: {sender}", f"Date: {date}", ""]
    if raw_html:
        payload = embedded_json_payload(raw_html)
        if payload:
            parts += ["Embedded order data (JSON):", payload, ""]
        parts.append(html_to_text(raw_html))
    elif plain:
        parts.append(plain)
    return "\n".join(parts)
