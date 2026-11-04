#!/usr/bin/env python3
"""
fetch_mcp_server_info.py

Fetch serverInfo.name and serverInfo.title from a live MCP `initialize` handshake.

- Input: one or more MCP servers, each given as an endpoint URL and/or a server name
  (name only -> you will be prompted for the endpoint URL; no endpoint guessing).
- Transport: Streamable HTTP (POST) and HTTP/SSE (GET /sse + POST /message) auto-detected.
- Protocol: negotiate-latest-first over the version ladder, records each offer/outcome.
- Auth: if the server answers 401 with `WWW-Authenticate: Bearer resource_metadata=...`,
  runs the full OAuth 2.1 flow (Protected Resource Metadata -> Auth Server Metadata ->
  dynamic client registration -> PKCE S256 -> browser authorize -> localhost callback ->
  token exchange), mirroring the OAuth handling in generate_mcp_config_from_oauth.py.
  A pre-existing token can also be passed with --token or the MCP_TOKEN env var.
- Output: console table + optional JSON and CSV (--out).

Zero-assumption policy: only values present in the server's live response are reported;
anything missing is printed as "NA" (never filled from the domain/traffic name).

Usage:
  python3 fetch_mcp_server_info.py https://mcp.better-auth.com/mcp
  python3 fetch_mcp_server_info.py --name "Canva MCP" https://mcp.canva.com/mcp
  python3 fetch_mcp_server_info.py --name "Tavily MCP" --url https://mcp.tavily.com/mcp
  python3 fetch_mcp_server_info.py a.csv --token <BEARER> --out server_info.json
  (CSV input: header row may contain endpoint/url and name columns; one server per row)
"""

import argparse
import base64
import csv
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

try:
    import requests
except ImportError:
    print("ERROR: 'requests' is required.  pip install requests")
    sys.exit(1)

LADDER = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
TIMEOUT = 15
CALLBACK_PORT = 8765
CLIENT_INFO = {"name": "mcp-server-inspector", "version": "1.0.0"}

BLOCKED_RE = re.compile(
    r"^(127\.|10\.|192\.168\.|169\.254\.|0\.0\.0\.0|::1|localhost|.*\.local|.*\.internal)"
)


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def sse_field(body, field="data"):
    """Extract a field from an SSE body (may carry multiple events)."""
    lines = [l for l in body.splitlines() if l.startswith(field + ":")]
    return lines[0][len(field) + 1:].strip() if lines else ""


def parse_sse_events(body):
    """Yield parsed JSON payloads from an SSE body."""
    for block in body.split("\n\n"):
        data = [l[5:].strip() for l in block.splitlines() if l.startswith("data:")]
        if not data:
            continue
        try:
            yield json.loads("".join(data))
        except json.JSONDecodeError:
            pass


def extract_json(text):
    """Return the JSON-RPC result payload from a JSON or SSE response body."""
    if not text:
        return None
    if text.lstrip().startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    for obj in parse_sse_events(text):
        return obj
    return None


def is_blocked(url):
    host = urllib.parse.urlparse(url).hostname or ""
    return bool(BLOCKED_RE.match(host))


# ----------------------------------------------------------------------
# Streamable HTTP / SSE handshake
# ----------------------------------------------------------------------

def streamable_initialize(session, url, version, token=None):
    """One initialize attempt against a Streamable HTTP endpoint.

    Returns (ok, info_dict, note). info_dict may contain serverInfo, protocolVersion,
    session_id, sse_endpoint.
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        },
    }
    try:
        r = session.post(url, json=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        return False, {}, f"network error: {e}"

    if r.status_code in (401, 403):
        return False, {}, f"HTTP {r.status_code} auth required (www-authenticate={r.headers.get('WWW-Authenticate', 'none')})"

    if r.status_code != 200:
        return False, {}, f"HTTP {r.status_code}: {r.text[:200]}"

    doc = extract_json(r.text)
    if doc is None:
        return False, {}, f"unparseable response: {r.text[:200]}"
    if "error" in doc:
        err = doc["error"]
        if err.get("code") == -32022:  # UnsupportedProtocolVersionError
            return False, {}, "unsupported protocol version"
        return False, {}, f"jsonrpc error {err.get('code')}: {err.get('message')}"

    result = doc.get("result", {})
    info = {
        "serverInfo": result.get("serverInfo", {}),
        "protocolVersion": result.get("protocolVersion"),
        "capabilities": result.get("capabilities", {}),
        "session_id": r.headers.get("Mcp-Session-Id"),
    }
    return True, info, "ok"


def sse_initialize(session, sse_url, version, token=None):
    """HTTP/SSE transport: open GET /sse, then POST initialize to the message endpoint."""
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with session.get(sse_url, headers={"Accept": "text/event-stream", **auth},
                         stream=True, timeout=(TIMEOUT, TIMEOUT)) as stream:
            endpoint_line = None
            first_chunk = b""
            for chunk in stream.iter_content(chunk_size=None):
                if not chunk:
                    continue
                first_chunk += chunk
                text = first_chunk.decode("utf-8", "replace")
                m = re.search(r"^data:\s*(\S+)$", text, re.MULTILINE)
                if m:
                    endpoint_line = m.group(1)
                    break
                if len(first_chunk) > 100000:
                    break
            if not endpoint_line:
                return False, {}, "no SSE endpoint event received"
            if not endpoint_line.startswith("http"):
                endpoint_line = urllib.parse.urljoin(sse_url, endpoint_line)

            headers = {"Content-Type": "application/json"}
            headers.update(auth)
            body = {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": version, "capabilities": {},
                           "clientInfo": CLIENT_INFO},
            }
            resp = session.post(endpoint_line, json=body, headers=headers, timeout=TIMEOUT)
            # response may arrive over the SSE stream; also check the POST reply
            doc = extract_json(resp.text)
            if doc is None:
                time.sleep(1.0)
                more = b""
                try:
                    for chunk in stream.iter_content(chunk_size=None):
                        if not chunk:
                            break
                        more += chunk
                        if b'"serverInfo"' in more:
                            break
                except Exception:
                    pass
                doc = extract_json(more.decode("utf-8", "replace"))
            if doc and "error" in doc:
                err = doc["error"]
                if err.get("code") == -32022:
                    return False, {}, "unsupported protocol version"
                return False, {}, f"jsonrpc error {err.get('code')}: {err.get('message')}"
            if doc and doc.get("result", {}).get("serverInfo"):
                result = doc["result"]
                return True, {
                    "serverInfo": result.get("serverInfo", {}),
                    "protocolVersion": result.get("protocolVersion"),
                    "capabilities": result.get("capabilities", {}),
                    "session_id": None,
                    "sse_endpoint": endpoint_line,
                }, "ok"
            return False, {}, "initialize response not received over SSE"
    except requests.RequestException as e:
        return False, {}, f"network error: {e}"


def negotiate(name, url, token=None):
    """Walk the protocol ladder; return a result dict for one server."""
    is_sse = url.rstrip("/").endswith(("/sse", "/events"))
    session = requests.Session()
    walk = []
    for version in LADDER:
        if is_sse:
            ok, info, note = sse_initialize(session, url, version, token)
        else:
            ok, info, note = streamable_initialize(session, url, version, token)
        walk.append({"offer": version, "outcome": "accepted" if ok else note})
        if ok:
            return {
                "ok": True,
                "negotiated_protocol": info.get("protocolVersion"),
                "serverInfo": info.get("serverInfo", {}),
                "capabilities": info.get("capabilities", {}),
                "session_id": info.get("session_id"),
                "negotiation": walk,
                "transport": "sse" if is_sse else "streamable-http",
            }
    return {"ok": False, "negotiation": walk, "transport": "sse" if is_sse else "streamable-http"}


# ----------------------------------------------------------------------
# OAuth 2.1 (reference: generate_mcp_config_from_oauth.py auth model —
# authorization-code + PKCE, tokens carried as Bearer on the MCP endpoint)
# ----------------------------------------------------------------------

def parse_www_authenticate(header):
    if not header:
        return None, None
    meta = re.search(r'resource_metadata="([^"]+)"', header)
    auth = re.search(r'authorization_server="([^"]+)"', header)
    return (meta.group(1) if meta else None, auth.group(1) if auth else None)


def fetch_as_metadata(session, as_url):
    """Authorization server metadata: try RFC 8414 path, then OIDC path."""
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
        try:
            r = session.get(as_url.rstrip("/") + path, timeout=TIMEOUT)
            if r.ok:
                return r.json()
        except (requests.RequestException, ValueError):
            continue
    return {}


def oauth_metadata_for_endpoint(session, endpoint_url, www_auth=None):
    """Protected Resource Metadata (RFC 9728) -> authorization server metadata (RFC 8414/8418).

    Priority: the exact resource_metadata URL from the 401 WWW-Authenticate header
    (vendors often version it, e.g. .../oauth-protected-resource/v2), then the
    unversioned /.well-known/oauth-protected-resource path.
    """
    base = urllib.parse.urlparse(endpoint_url)
    resource_meta_url = f"{base.scheme}://{base.netloc}/.well-known/oauth-protected-resource"
    hint = parse_www_authenticate(www_auth)[0] if www_auth else None
    token_url = authorization_endpoint = registration_endpoint = None
    scopes = []
    for meta_url in ([hint] if hint else []) + [resource_meta_url]:
        try:
            r = session.get(meta_url, timeout=TIMEOUT)
            if not r.ok:
                continue
            prm = r.json()
            resource_meta_url = meta_url
            scopes = prm.get("scopes_supported") or []
            auth_servers = prm.get("authorization_servers") or []
            if auth_servers:
                meta = fetch_as_metadata(session, auth_servers[0])
                if meta.get("token_endpoint"):
                    token_url = meta.get("token_endpoint")
                    authorization_endpoint = meta.get("authorization_endpoint")
                    registration_endpoint = meta.get("registration_endpoint")
                    scopes = scopes or (meta.get("scopes_supported") or [])
            if token_url and authorization_endpoint:
                break
        except (requests.RequestException, ValueError):
            continue

    # Fallback: if the primary issuer exposes no DCR, try the other authorization
    # servers listed by the unversioned protected-resource document (vendors like
    # Asana serve a self-contained OAuth proxy there, e.g. mcp.asana.com/register).
    if not registration_endpoint:
        alt = f"{base.scheme}://{base.netloc}/.well-known/oauth-protected-resource"
        if alt != resource_meta_url:
            try:
                r = session.get(alt, timeout=TIMEOUT)
                if r.ok:
                    for a in r.json().get("authorization_servers", []):
                        meta2 = fetch_as_metadata(session, a)
                        if meta2.get("registration_endpoint") and meta2.get("token_endpoint"):
                            token_url = meta2.get("token_endpoint")
                            authorization_endpoint = meta2.get("authorization_endpoint")
                            registration_endpoint = meta2.get("registration_endpoint")
                            break
            except (requests.RequestException, ValueError):
                pass
    return resource_meta_url, authorization_endpoint, token_url, registration_endpoint, scopes


def run_oauth_flow(session, endpoint_url, www_auth, client_id_override=None,
                   client_secret_override=None):
    """Full DCR -> PKCE -> browser -> localhost callback -> token exchange.

    Returns (access_token, client_id) or raises.
    """
    resource_meta_url, auth_endpoint, token_url, registration_endpoint, scopes = \
        oauth_metadata_for_endpoint(session, endpoint_url, www_auth)

    if not (auth_endpoint and token_url):
        # Fall back to an authorization_server hint straight from WWW-Authenticate
        _, auth_hint = parse_www_authenticate(www_auth) if www_auth else (None, None)
        if auth_hint:
            meta = fetch_as_metadata(session, auth_hint)
            auth_endpoint = auth_endpoint or meta.get("authorization_endpoint")
            token_url = token_url or meta.get("token_endpoint")
            registration_endpoint = registration_endpoint or meta.get("registration_endpoint")
            scopes = scopes or (meta.get("scopes_supported") or [])
    if not (auth_endpoint and token_url):
        raise RuntimeError("could not discover OAuth authorization server metadata")

    # 1) client id: pre-registered (--client-id) or dynamic registration
    client_id = client_id_override
    client_secret = client_secret_override
    dcr_tried = []
    if not client_id and registration_endpoint:
        for auth_method in ("none", "client_secret_post", "client_secret_basic"):
            try:
                payload = {
                    "client_name": "mcp-server-inspector",
                    "redirect_uris": [f"http://localhost:{CALLBACK_PORT}/callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": auth_method,
                }
                r = session.post(registration_endpoint, json=payload, timeout=TIMEOUT)
                dcr_tried.append(f"{auth_method}:HTTP {r.status_code}")
                if r.ok:
                    reg = r.json()
                    client_id = reg.get("client_id")
                    client_secret = reg.get("client_secret")
                    if client_id:
                        break
            except (requests.RequestException, ValueError) as e:
                dcr_tried.append(f"{auth_method}:error {e}")
    if not client_id:
        raise RuntimeError(
            "no client_id: DCR unavailable "
            f"(tried: {', '.join(dcr_tried) or 'no registration_endpoint'}) — "
            "register a client with the vendor and pass its id via --client-id")

    # 2) PKCE
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    base = urllib.parse.urlparse(auth_endpoint)
    scope = " ".join(scopes) if scopes else "openid"
    authorize_url = (f"{base.scheme}://{base.netloc}{base.path}"
                     f"?response_type=code&client_id={urllib.parse.quote(client_id)}"
                     f"&redirect_uri={urllib.parse.quote(f'http://localhost:{CALLBACK_PORT}/callback', safe='')}"
                     f"&scope={urllib.parse.quote(scope, safe='')}&state={state}"
                     f"&code_challenge={challenge}&code_challenge_method=S256")

    # 3) one-shot localhost callback listener
    captured = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] != state:
                self.send_response(400); self.end_headers(); return
            if "code" in q:
                captured["code"] = q["code"][0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<h2>Authorization received.</h2>You can close this tab.")
            else:
                captured["error"] = q.get("error", ["unknown"])[0]
                self.send_response(400); self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
    server.timeout = 300
    print("    Opening browser for OAuth authorization...")
    print(f"    If it does not open:  {authorize_url}")
    try:
        webbrowser.open(authorize_url)
    except Exception:
        pass
    server.handle_request()
    server.server_close()

    if "code" not in captured:
        raise RuntimeError(f"authorization failed: {captured.get('error', 'no code received')}")

    # 4) token exchange
    exchange = {
        "grant_type": "authorization_code",
        "code": captured["code"],
        "redirect_uri": f"http://localhost:{CALLBACK_PORT}/callback",
        "client_id": client_id,
        "code_verifier": verifier,
    }
    if client_secret:
        exchange["client_secret"] = client_secret
    r = session.post(token_url, data=exchange, timeout=TIMEOUT)
    if not r.ok:
        raise RuntimeError(f"token exchange failed: HTTP {r.status_code} {r.text[:200]}")
    return r.json().get("access_token"), client_id


# ----------------------------------------------------------------------
# driver
# ----------------------------------------------------------------------

def process_server(session, label, url, token=None, client_id=None, client_secret=None):
    row = {
        "label": label,
        "endpoint_url": url,
        "server_info_name": "",
        "server_info_title": "",
        "server_info_version": "",
        "negotiated_protocol": "",
        "auth": "none",
        "status": "",
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if is_blocked(url):
        row["status"] = "SKIPPED (SSRF-blocked host)"
        return row

    result = negotiate(label, url, token=token)

    if not result["ok"] and not token:
        last = result["negotiation"][-1]["outcome"] if result["negotiation"] else ""
        if "auth required" in last:
            www_auth = last.split("www-authenticate=")[-1].rstrip(")")
            print(f"    OAuth-gated — running OAuth 2.1 flow (DCR+PKCE)...")
            try:
                token, _ = run_oauth_flow(session, url, www_auth,
                                          client_id_override=client_id,
                                          client_secret_override=client_secret)
                row["auth"] = "OAuth 2.1 (browser flow)"
                result = negotiate(label, url, token=token)
            except Exception as e:
                row["status"] = f"AUTH FAILED: {e}"
                return row

    if result["ok"]:
        si = result["serverInfo"] or {}
        row.update({
            "server_info_name": si.get("name", "") or "NA",
            "server_info_title": si.get("title", "") or "NA",
            "server_info_version": si.get("version", "") or "NA",
            "negotiated_protocol": result.get("negotiated_protocol") or "NA",
            "status": "OK (handshake)",
        })
    else:
        row["status"] = "; ".join(f"{w['offer']}:{w['outcome']}" for w in result["negotiation"])[-400:]

    row["negotiation"] = result.get("negotiation", [])
    return row


def collect_entries(args):
    """Return list of (label, url). Accepts URLs, --name/--url, or a CSV file."""
    entries = []
    positional = [a for a in (args.srv or []) if a]

    csv_files = [a for a in positional if a.endswith(".csv")]
    urls = [a for a in positional if a.startswith(("http://", "https://"))]
    unknowns = [a for a in positional if a and not a.endswith(".csv")
                and not a.startswith(("http://", "https://"))]

    if args.name:
        url = args.url or input(f"  Endpoint URL for '{args.name}': ").strip()
        entries.append((args.name, url))

    for u in urls:
        entries.append(("(auto)", u))

    for u in unknowns:
        url = input(f"  Endpoint URL for '{u}': ").strip()
        entries.append((u, url))

    for f in csv_files:
        with open(f) as fh:
            for row in csv.DictReader(fh):
                url = next((v for k, v in row.items()
                            if k.lower() in ("endpoint", "endpoint_url", "url") and v.strip().startswith("http")), None)
                label = next((v for k, v in row.items()
                              if k.lower() in ("name", "server_name", "label") and v.strip()), "") or "(csv)"
                if url:
                    entries.append((label, url.strip()))
                else:
                    url = input(f"  Endpoint URL for '{label}': ").strip()
                    if url:
                        entries.append((label, url))
    return entries


def main():
    ap = argparse.ArgumentParser(description="Fetch serverInfo.name/title from live MCP initialize handshakes")
    ap.add_argument("srv", nargs="*", help="endpoint URLs, CSV files, or bare server names")
    ap.add_argument("--name", help="server name for the endpoint (pair with --url)")
    ap.add_argument("--url", help="endpoint URL for --name")
    ap.add_argument("--token", default=os.getenv("MCP_TOKEN"),
                    help="pre-existing Bearer token (else $MCP_TOKEN); not needed when the OAuth flow succeeds")
    ap.add_argument("--out", help="write JSON + CSV results to this file stem")
    ap.add_argument("--client-id", default=os.getenv("MCP_CLIENT_ID"),
                    help="pre-registered OAuth client id for vendors without DCR (else $MCP_CLIENT_ID)")
    ap.add_argument("--client-secret", default=os.getenv("MCP_CLIENT_SECRET"),
                    help="secret for a pre-registered confidential client (else $MCP_CLIENT_SECRET)")
    args = ap.parse_args()

    entries = collect_entries(args)
    if not entries:
        ap.print_help()
        sys.exit(1)

    session = requests.Session()
    results = []
    for i, (label, url) in enumerate(entries, 1):
        if not url:
            results.append({"label": label, "endpoint_url": "", "status": "SKIPPED (no URL)",
                            "server_info_name": "", "server_info_title": ""})
            continue
        print(f"[{i}/{len(entries)}] {label} -> {url}")
        if is_blocked(url):
            print("    SKIPPED (SSRF-blocked host)")
        row = process_server(session, label, url, token=args.token,
                             client_id=args.client_id, client_secret=args.client_secret)
        results.append(row)
        if row["status"].startswith("OK"):
            print(f"    serverInfo.name  = {row['server_info_name']}")
            print(f"    serverInfo.title = {row['server_info_title']}")
            print(f"    version          = {row['server_info_version']}  "
                  f"protocol = {row['negotiated_protocol']}  auth = {row['auth']}")
        else:
            print(f"    {row['status'][:300]}")

    # console table
    cols = ["label", "endpoint_url", "server_info_name", "server_info_title",
            "server_info_version", "negotiated_protocol", "status"]
    widths = {c: max(len(c), *(len(str(r.get(c, ""))) for r in results)) for c in cols}
    print("\n" + "  ".join(c.ljust(widths[c]) for c in cols))
    print("-" * 110)
    for r in results:
        print("  ".join(str(r.get(c, "")).ljust(widths[c]) for c in cols))

    if args.out:
        with open(args.out + ".json", "w") as fh:
            json.dump(results, fh, indent=2)
        with open(args.out + ".csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols + ["fetched_at", "auth"])
            w.writeheader()
            for r in results:
                r2 = {k: r.get(k, "") for k in cols + ["fetched_at", "auth"]}
                r2.pop("negotiation", None)
                w.writerow(r2)
        print(f"\nSaved: {args.out}.json / {args.out}.csv")


if __name__ == "__main__":
    main()
