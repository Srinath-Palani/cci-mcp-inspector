"""
Regression tests for the serverInfo title + name capture work:

- stdio-path handshake parse keeps `title` (parity with the HTTP fetcher)
- report_builder persists handshake identity into metadata.server_info
- report_builder derives self_reported_names (title preferred, name fallback)
- report_builder fills server_version from the handshake
"""
import sys as _s, os as _o
_s.path.insert(0, _o.path.dirname(_o.path.dirname(_o.path.abspath(__file__))))


import sys
import types
from unittest.mock import patch

sys.path.insert(0, ".")

ok = fail = 0


def check(label, cond, extra=""):
    global ok, fail
    if cond:
        print(f"  ✓ {label}")
        ok += 1
    else:
        print(f"  ✗ {label} {extra}")
        fail += 1


from src.graph.report_builder import build_final_report


# ---------------------------------------------------------------
# report_builder — handshake identity, self_reported_names, server_version
# ---------------------------------------------------------------

def _discovery_result(server_info_nested):
    return {
        "server_name": "config-name",
        "connection_type": "streamable_http",
        "status": "pass",
        "endpoint_url": "https://example.com/mcp",
        "repository": None,
        "transport_info": {"streamable_http": True},
        "capabilities": {},
        "tools_discovered": [],
        "resources_discovered": [],
        "prompts_discovered": [],
        "server_info": {"server_info": server_info_nested} if server_info_nested is not None else {"server_info": None},
    }


def test_report_builder_title_name():
    print("report_builder: handshake identity + self_reported_names")

    # Case 1 — title present: title wins for self_reported_names
    report = build_final_report(
        _discovery_result({"name": "linear", "version": "1.2.3", "title": "Linear MCP"}),
        {"status": "done", "tools_analyzed": [], "resources_analyzed": [], "prompts_analyzed": []},
        None, None,
    )
    meta = report.get("metadata") or {}
    sinfo = meta.get("server_info") or {}
    check("metadata.server_info carries name", sinfo.get("name") == "linear")
    check("metadata.server_info carries title", sinfo.get("title") == "Linear MCP")
    check("metadata.server_info carries version", sinfo.get("version") == "1.2.3")
    check("self_reported_names prefers title", meta.get("self_reported_names") == ["Linear MCP"])
    check("server_version filled from handshake", report.get("server_version") == "1.2.3")

    # Case 2 — title absent: name is the fallback
    report = build_final_report(
        _discovery_result({"name": "linear", "version": "1.2.3", "title": None}),
        {"status": "done", "tools_analyzed": [], "resources_analyzed": [], "prompts_analyzed": []},
        None, None,
    )
    meta = report.get("metadata") or {}
    check("self_reported_names falls back to name", meta.get("self_reported_names") == ["linear"])
    check("server_info.title is None (key present)", ("title" in (meta.get("server_info") or {})) and meta["server_info"]["title"] is None)

    # Case 3 — no handshake identity at all: empty list, null fields
    report = build_final_report(
        _discovery_result(None),
        {"status": "done", "tools_analyzed": [], "resources_analyzed": [], "prompts_analyzed": []},
        None, None,
    )
    meta = report.get("metadata") or {}
    check("self_reported_names empty when no handshake", meta.get("self_reported_names") == [])
    check("server_version None when no handshake", report.get("server_version") is None)


# ---------------------------------------------------------------
# stdio connection manager — serverInfo parse keeps title
# ---------------------------------------------------------------

def test_stdio_parse_keeps_title():
    print("mcp_connection_manager: stdio handshake parse keeps title")

    import asyncio
    from src.utility.mcp_connection_manager import MCPConnectionManager

    init_result = types.SimpleNamespace(
        serverInfo=types.SimpleNamespace(name="example", version="2.0.0", title="Example MCP"),
        capabilities=None,
        protocolVersion="2025-11-25",
    )

    class _FakeSession:
        # get_server_info reads session._initialize_result (never re-initializes)
        _initialize_result = init_result

    manager = MCPConnectionManager.__new__(MCPConnectionManager)
    manager.server_name = "config-name"
    manager.connection_type = "stdio"
    server_info = asyncio.run(manager.get_server_info(_FakeSession()))

    parsed = server_info.get("server_info") or {}
    check("stdio parse keeps name", parsed.get("name") == "example")
    check("stdio parse keeps version", parsed.get("version") == "2.0.0")
    check("stdio parse keeps title", parsed.get("title") == "Example MCP")

    # Title-less serverInfo (older SDK / server omits title): key present, None
    init_result.serverInfo = types.SimpleNamespace(name="example2", version="2.0.1", title=None)
    server_info = asyncio.run(manager.get_server_info(_FakeSession()))
    parsed = server_info.get("server_info") or {}
    check("stdio parse title None when server sends none", "title" in parsed and parsed["title"] is None)


# ---------------------------------------------------------------
# attribute report generator — Name row uses server-declared identity
# ---------------------------------------------------------------

def test_report_generator_name_row():
    print("attribute_report_generator: Name row = user-supplied input name (unchanged)")

    from src.utility.attribute_report_generator import AttributeReportGenerator

    def _report(handshake_name, handshake_title):
        return {
            "server_name": "config-label",
            "server_attributes": {
                "server_info": {
                    "handshake_name": handshake_name,
                    "handshake_title": handshake_title,
                },
            },
            "metadata": {"server_input": {"endpoint_url": "https://example.com/mcp"}},
        }

    # Name row is always the user-supplied input name, regardless of handshake
    gen = AttributeReportGenerator(_report("better-auth", "Better Auth MCP"))
    md = gen.generate_markdown_checklist()
    csv_text = gen.generate_attributes_csv()
    check("MD Name = input name (not handshake title)", "**Name**: config-label" in md)
    check("CSV Name = input name", "Server Info,Name,config-label" in csv_text.replace('"', ''))
    check("Handshake name row carries server response verbatim",
          "Handshake name" in csv_text and "better-auth" in csv_text)
    check("Handshake title row carries server response verbatim",
          "Handshake title" in csv_text and "Better Auth MCP" in csv_text)

    # no title -> Name still the input name; title row is NA
    gen = AttributeReportGenerator(_report("better-auth", None))
    md = gen.generate_markdown_checklist()
    check("MD Name = input name when no title", "**Name**: config-label" in md)


def run_all():
    test_report_builder_title_name()
    test_stdio_parse_keeps_title()
    test_report_generator_name_row()
    print(f"\n{'='*60}")
    if fail == 0:
        print(f"ALL PASSED ({ok} checks)")
        return 0
    print(f"FAILURES: {fail}/{ok+fail}")
    return 1


if __name__ == "__main__":
    sys.exit(run_all())
