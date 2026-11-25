#!/usr/bin/env python3
"""Shrink and scrub a browser HAR file before sharing it for debugging.

    python3 sanitize_har.py costco.har > costco-sanitized.har

Keeps only API-style requests (XHR/fetch, JSON, GraphQL) to costco.com hosts,
and for each one: method, URL (sensitive query values redacted), request
header NAMES (values kept only for a short list of harmless headers),
GraphQL query text and variable names, response status, and the SHAPE of
JSON responses (keys and types, first item of each list, all values blanked).

Removes: cookies, Authorization/token headers, form posts (passwords),
response values (names, addresses, membership numbers, purchases), and
everything that isn't an API call (pages, images, scripts, ads).
Read the output before you share it.
"""

import json
import re
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

KEEP_HOSTS = re.compile(r"(^|\.)costco\.com$", re.I)
SAFE_HEADER_VALUES = {
    "content-type", "accept", "costco.service", "costco.env", "x-requested-with",
    "content-encoding", "cache-control", "access-control-allow-origin", "access-control-allow-headers",
}
SENSITIVE_PARAM = re.compile(r"token|code|auth|session|key|secret|password|email|member|id_token|state", re.I)


def shape(value, depth=0):
    """Same structure, no data: strings -> "<str:N>", numbers -> 0, lists -> first item."""
    if depth > 12:
        return "<deep>"
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0], depth + 1), f"<{len(value)} items>"] if value else []
    if isinstance(value, str):
        return f"<str:{len(value)}>"
    if isinstance(value, bool) or value is None:
        return value
    return 0


def clean_url(url):
    parts = urlsplit(url)
    q = [(k, "<redacted>" if SENSITIVE_PARAM.search(k) else v) for k, v in parse_qsl(parts.query, True)]
    return urlunsplit(parts._replace(query=urlencode(q)))


def clean_headers(headers):
    out = []
    for h in headers:
        name = h["name"]
        if name.lower() in ("cookie", "set-cookie"):
            continue
        keep = name.lower() in SAFE_HEADER_VALUES
        out.append({"name": name, "value": h["value"] if keep else f"<redacted:{len(h['value'])} chars>"})
    return out


def clean_post(post):
    if not post:
        return None
    text = post.get("text") or ""
    mime = post.get("mimeType", "")
    try:
        body = json.loads(text)
    except ValueError:
        return {"mimeType": mime, "text": f"<non-JSON body removed: {len(text)} chars>"}
    bodies = body if isinstance(body, list) else [body]
    cleaned = []
    for b in bodies:
        if isinstance(b, dict) and "query" in b:  # GraphQL: the query text itself is not personal
            cleaned.append({"operationName": b.get("operationName"), "query": b["query"],
                            "variables": {k: f"<{type(v).__name__}>" if k.lower() not in
                                          ("startdate", "enddate", "documenttype", "documentsubtype") else v
                                          for k, v in (b.get("variables") or {}).items()}})
        else:
            cleaned.append(shape(b))
    return {"mimeType": mime, "json": cleaned if isinstance(body, list) else cleaned[0]}


def is_api(entry):
    req, resp = entry["request"], entry["response"]
    host = urlsplit(req["url"]).hostname or ""
    if not KEEP_HOSTS.search(host):
        return False
    mime = (resp.get("content", {}).get("mimeType") or "").lower()
    return ("json" in mime or "graphql" in req["url"].lower()
            or entry.get("_resourceType") in ("xhr", "fetch") or req["method"] != "GET" and "html" not in mime)


def main(path):
    har = json.load(open(path, encoding="utf-8"))
    entries = []
    for e in har["log"]["entries"]:
        if not is_api(e):
            continue
        req, resp = e["request"], e["response"]
        content = resp.get("content", {})
        try:
            body = shape(json.loads(content.get("text") or ""))
        except ValueError:
            body = f"<{content.get('mimeType', '?')}: {content.get('size', 0)} bytes, not shown>"
        entries.append({
            "started": e.get("startedDateTime"),
            "request": {"method": req["method"], "url": clean_url(req["url"]),
                        "headers": clean_headers(req.get("headers", [])), "post": clean_post(req.get("postData"))},
            "response": {"status": resp.get("status"), "headers": clean_headers(resp.get("headers", [])),
                         "body_shape": body},
        })
    json.dump({"sanitized": True, "entries": entries}, sys.stdout, indent=1)
    print(f"\n{len(entries)} API requests kept out of {len(har['log']['entries'])}", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1])
