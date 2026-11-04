#!/usr/bin/env python3
"""
batch_probe.py

Fast, UNAUTHENTICATED, parallel probe of a name,url CSV.
For each endpoint it does a single-shot MCP `initialize` (no OAuth, no browser)
and records:
  - serverInfo.name / title / version  (only from the live server response)
  - negotiated protocolVersion
  - a status classification:
        OK                -> open, name captured
        AUTH-GATED(401)   -> needs a token / OAuth
        NO-URL            -> row had no http(s) URL
        SKIPPED(ssrf)     -> private/localhost target blocked
        <other>           -> verbatim failure note (timeout, 404, parse, ...)

Zero-assumption: name/title/version are copied verbatim from the server's
`initialize` result; if the server does not answer, the name cells stay blank.

Usage:
  python3 batch_probe.py servers.csv --out results [--workers 12] [--timeout 8]
"""

import argparse
import csv
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    print("ERROR: 'requests' is required.  pip install requests")
    sys.exit(1)

TIMEOUT = 8
CLIENT_INFO = {"name": "mcp-batch-probe", "version": "1.0.0"}
# Widely-deployed current version first, then the newest as a fallback.
VERSIONS = ["2025-11-25", "2026-07-28"]

BLOCKED_RE = re.compile(
    r"^(127\.|10\.|192\.168\.|169\.254\.|0\.0\.0\.0|::1|localhost|.*\.local|.*\.internal)"
)


def is_blocked(url):
    host = urlparse(url).hostname or ""
    return bool(BLOCKED_RE.match(host))


def _sse_payloads(body):
    for block in body.split("\n\n"):
        data = [l[5:].strip() for l in block.splitlines() if l.startswith("data:")]
        if not data:
            continue
        try:
            yield json.loads("".join(data))
        except json.JSONDecodeError:
            pass


def extract_json(text):
    if not text:
        return None
    if text.lstrip().startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    for obj in _sse_payloads(text):
        return obj
    return None


def probe_streamable(session, url, version):
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {},
                       "clientInfo": CLIENT_INFO}}
    try:
        r = session.post(url, json=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        return False, {}, f"network error: {e}"
    if r.status_code in (401, 403):
        return False, {}, "HTTP %d auth required" % r.status_code
    if r.status_code != 200:
        return False, {}, "HTTP %d" % r.status_code
    doc = extract_json(r.text)
    if doc is None:
        return False, {}, "unparseable response"
    if "error" in doc:
        err = doc["error"]
        if err.get("code") == -32022:
            return False, {}, "unsupported protocol version"
        return False, {}, "jsonrpc error %s" % err.get("code")
    res = doc.get("result", {})
    if not res.get("serverInfo"):
        return False, {}, "no serverInfo in result"
    return True, {"serverInfo": res.get("serverInfo", {}),
                  "protocolVersion": res.get("protocolVersion")}, "ok"


def probe_sse(session, url, version):
    try:
        with session.get(url, headers={"Accept": "text/event-stream"},
                         stream=True, timeout=(TIMEOUT, TIMEOUT)) as stream:
            first = b""
            endpoint = None
            for chunk in stream.iter_content(chunk_size=None):
                if not chunk:
                    continue
                first += chunk
                m = re.search(r"^data:\s*(\S+)$", first.decode("utf-8", "replace"), re.MULTILINE)
                if m:
                    endpoint = m.group(1)
                    break
                if len(first) > 100000:
                    break
            if not endpoint:
                return False, {}, "no SSE endpoint event"
            if not endpoint.startswith("http"):
                endpoint = url.split(url.rsplit("/", 1)[-1])[0] + endpoint
            headers = {"Content-Type": "application/json"}
            body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": version, "capabilities": {},
                               "clientInfo": CLIENT_INFO}}
            resp = session.post(endpoint, json=body, headers=headers, timeout=TIMEOUT)
            doc = extract_json(resp.text)
            if doc is None:
                doc = extract_json(first.decode("utf-8", "replace"))
            if doc and "error" in doc:
                err = doc["error"]
                return False, {}, ("unsupported protocol version" if err.get("code") == -32022
                                   else "jsonrpc error %s" % err.get("code"))
            if doc and doc.get("result", {}).get("serverInfo"):
                res = doc["result"]
                return True, {"serverInfo": res.get("serverInfo", {}),
                              "protocolVersion": res.get("protocolVersion")}, "ok"
            return False, {}, "no serverInfo over SSE"
    except requests.RequestException as e:
        return False, {}, "network error: %s" % e


def probe_one(label, url, match):
    row = {"catalog_name": label, "endpoint_url": url, "match": match,
           "server_info_name": "", "server_info_title": "",
           "server_info_version": "", "negotiated_protocol": "",
           "transport": "", "status": ""}
    if not url or not url.strip().startswith(("http://", "https://")):
        row["status"] = "NO-URL"
        return row
    url = url.strip()
    if is_blocked(url):
        row["status"] = "SKIPPED(ssrf)"
        return row
    is_sse = url.rstrip("/").endswith(("/sse", "/events"))
    session = requests.Session()
    last = ""
    for version in VERSIONS:
        try:
            ok, info, note = (probe_sse(session, url, version) if is_sse
                              else probe_streamable(session, url, version))
        except Exception as e:  # noqa: BLE001
            ok, info, note = False, {}, "error %s" % e
        last = note
        if ok:
            si = info.get("serverInfo", {})
            row.update({
                "server_info_name": si.get("name", "") or "NA",
                "server_info_title": si.get("title", "") or "NA",
                "server_info_version": si.get("version", "") or "NA",
                "negotiated_protocol": info.get("protocolVersion", "") or "NA",
                "transport": "sse" if is_sse else "streamable-http",
                "status": "OK",
            })
            return row
        if "auth required" in note:
            row["status"] = "AUTH-GATED(401)"
            return row
        # unsupported version -> try next; any other error -> stop
        if note != "unsupported protocol version":
            break
    row["status"] = last
    return row


def main():
    ap = argparse.ArgumentParser(description="Parallel unauthenticated MCP name probe")
    ap.add_argument("csv", help="input CSV with name,url (and optional match) columns")
    ap.add_argument("--out", help="output CSV/JSON stem")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--timeout", type=int, default=8)
    args = ap.parse_args()
    global TIMEOUT
    TIMEOUT = args.timeout

    name_key = url_key = match_key = None
    with open(args.csv) as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        name_key = next((c for c in cols if c.lower() in ("name", "catalog_name", "server_name", "label")), cols[0])
        url_key = next((c for c in cols if c.lower() in ("url", "endpoint", "endpoint_url")), None)
        match_key = next((c for c in cols if c.lower() == "match"), None)
        rows = list(reader)
    if not url_key:
        # fall back: any column whose first non-empty value looks like a URL
        for c in cols:
            vals = [r[c].strip() for r in rows if r.get(c, "").strip().startswith("http")]
            if vals:
                url_key = c
                break
    if not url_key:
        print("ERROR: could not find a URL column in", args.csv)
        sys.exit(1)

    print(f"Probing {len(rows)} server(s) with {args.workers} workers, {args.timeout}s timeout...\n")
    results = [None] * len(rows)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(probe_one, r.get(name_key, "").strip(),
                          r.get(url_key, "").strip(),
                          r.get(match_key, "").strip() if match_key else ""): i
                for i, r in enumerate(rows)}
        done = 0
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                results[i] = fut.result()
            except Exception as e:  # noqa: BLE001
                results[i] = {"catalog_name": rows[i].get(name_key, ""),
                              "endpoint_url": rows[i].get(url_key, ""), "status": "error %s" % e}
            done += 1
            if done % 20 == 0 or done == len(rows):
                print(f"  ...{done}/{len(rows)}  ({time.time()-t0:.0f}s)")

    # summary
    from collections import Counter
    counts = Counter(r["status"] for r in results if r)
    print("\nSummary:", dict(counts))

    cols_out = ["catalog_name", "endpoint_url", "match", "server_info_name",
                "server_info_title", "server_info_version", "negotiated_protocol",
                "transport", "status"]
    if args.out:
        with open(args.out + ".json", "w") as fh:
            json.dump(results, fh, indent=2)
        with open(args.out + ".csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols_out)
            w.writeheader()
            for r in results:
                w.writerow({c: (r or {}).get(c, "") for c in cols_out})
        print(f"Saved: {args.out}.json / {args.out}.csv")

    # console table of the ones we actually got a name for
    got = [r for r in results if r and r.get("server_info_name")]
    print(f"\nCaptured serverInfo.name for {len(got)}/{len(rows)}:")
    for r in sorted(got, key=lambda x: x["catalog_name"].lower()):
        print(f"  {r['catalog_name']:<28} -> {r['server_info_name']}  "
              f"(v{r['server_info_version']}, {r['negotiated_protocol']})")


if __name__ == "__main__":
    main()
