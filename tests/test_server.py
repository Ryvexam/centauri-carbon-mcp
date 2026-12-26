import re
import stat

import httpx
import pytest
from fake_printer import EXISTING, serve_app
from mcp import Client

from centauri_carbon_mcp.server import PANEL_URI, build_server, http_app, load_token

TOKEN = "t" * 43
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "centauri_get_status", "arguments": {}}}


async def test_tools_describe_themselves(printer):
    async with Client(build_server(printer)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert len(tools) == 23
    assert all(name.startswith("centauri_") and t.description and t.annotations for name, t in tools.items())
    assert {n for n, t in tools.items() if t.annotations.destructive_hint} == {
        "centauri_start_print", "centauri_stop_print", "centauri_delete_files"}
    assert tools["centauri_live_view"].meta["ui"]["visibility"] == ["app"]


async def test_full_job_through_mcp(fake, printer):
    async with Client(build_server(printer)) as client:
        picture = await client.call_tool("centauri_snapshot", {})
        assert picture.content[0].mime_type == "image/jpeg"
        job = {"path": EXISTING, "plate_is_clear": True}
        assert (await client.call_tool("centauri_start_print", job)).structured_content["confirmed"]
        refused = await client.call_tool("centauri_delete_files", {"paths": [EXISTING]})
        assert refused.is_error and "busy" in refused.content[0].text
        assert not (await client.call_tool("centauri_stop_print", {})).is_error


async def test_out_of_range_arguments_never_reach_the_printer(fake, printer):
    async with Client(build_server(printer)) as client:
        for name, arguments in [
            ("centauri_set_temperature", {"nozzle_c": 400}), ("centauri_set_fans", {"model": 101}),
            ("centauri_set_print_speed", {"mode": "warp"}), ("centauri_home_axes", {"axes": "E"}),
        ]:
            assert (await client.call_tool(name, arguments)).is_error
    assert fake.commands == []


async def test_panel_is_served_as_an_app_and_calls_only_real_tools(printer):
    async with Client(build_server(printer)) as client:
        page = (await client.read_resource(PANEL_URI)).contents[0]
        tools = {t.name for t in (await client.list_tools()).tools}
        view = (await client.call_tool("centauri_live_view", {})).structured_content
    assert page.mime_type == "text/html;profile=mcp-app"
    assert set(re.findall(r'"(centauri_\w+)"', page.text)) <= tools
    assert set(view) == {"status", "picture", "camera_error"}


async def test_http_needs_the_token_and_a_known_host(printer):
    app = http_app(build_server(printer), TOKEN, public_host="mac.example.ts.net")
    good = {"Authorization": f"Bearer {TOKEN}"}
    async with serve_app(app) as port, httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as http:
        async def status(**headers):
            return (await http.post("/mcp", json=CALL, headers={k.replace("_", "-"): v for k, v in headers.items()})).status_code

        assert await status() == 401
        assert await status(Authorization="Bearer wrong") == 401
        assert await status(**good) == 200
        assert await status(**good, Host="mac.example.ts.net", Origin="https://mac.example.ts.net") == 200
        assert await status(**good, Host="evil.example") == 421
        assert await status(**good, Origin="https://evil.example") == 403
        page = await http.get("/")
        assert page.status_code == 200 and TOKEN not in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert (await http.get("/mcp")).status_code == 401


async def test_http_works_with_a_real_mcp_client(printer):
    from mcp.client.streamable_http import streamable_http_client

    async with serve_app(http_app(build_server(printer), TOKEN)) as port:
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, trust_env=False) as http:
            async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as client:
                assert (await client.call_tool("centauri_get_status", {})).structured_content["idle"]


def test_token_is_private_and_stable(tmp_path):
    path = tmp_path / "conf/token"
    token = load_token(path)
    assert len(token) >= 32 and load_token(path) == token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.write_text("short")
    with pytest.raises(SystemExit):
        load_token(path)
