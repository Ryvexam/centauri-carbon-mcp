"""MCP tools for the Elegoo Centauri Carbon 1, over stdio or authenticated HTTP."""

import argparse
import asyncio
import hmac
import os
import secrets
import webbrowser
from pathlib import Path
from typing import Annotated, Any, Literal

import uvicorn
from mcp.server.apps import Apps
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from . import slicer
from .printer import Printer
from .protocol import MAX_BED_C, MAX_NOZZLE_C

TOKEN_FILE = Path.home() / ".config/centauri-carbon-mcp/token"
DEFAULT_PORT = 8787
PANEL_URI = "ui://centauri/panel.html"
PANEL_HTML = (Path(__file__).parent / "panel.html").read_text(encoding="utf-8")

INSTRUCTIONS = """\
Controls one Elegoo Centauri Carbon 1 (FDM, 256 x 256 x 256 mm, 0.4 mm nozzle) on the local network.

From a model to a part: centauri_slice_model -> centauri_upload_file -> centauri_snapshot (look at the
picture: the plate must be empty) -> centauri_start_print -> centauri_get_status and centauri_snapshot to follow it.
When the user wants to see or control the printer themselves, call centauri_open_panel (live camera and buttons).
File paths given to slice_model and upload_file are paths on the computer that runs this server.

Watch the first layers with centauri_snapshot. If the part has come loose or plastic is piling up, call
centauri_stop_print. This is a normal stop, not an emergency stop: only the power switch is.
In results, "confirmed" says whether the printer's own status shows the change. If it is false, read the status
again before repeating a command. Turn heaters off after heating by hand.
Filament loading, free G-code and power are not available remotely.
"""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ADJUST = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
ACT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
DESTROY = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)

PrinterPath = Annotated[str, Field(description="Exact path from centauri_list_files, e.g. '/local/part.gcode'")]
PlateSide = Annotated[
    Literal["textured", "smooth"], Field(description="Side of the build plate facing up. Textured PEI is the usual one")
]


def build_server(printer: Printer) -> MCPServer:
    apps = Apps()
    apps.add_html_resource(PANEL_URI, PANEL_HTML, name="centauri_panel", title="Centauri Carbon", prefers_border=True)

    @apps.tool(resource_uri=PANEL_URI, title="Printer panel", annotations=READ)
    async def centauri_open_panel() -> dict[str, Any]:
        """Show the user an interactive panel: live camera, print progress, and buttons for light, pause, stop,
        speed, temperatures, fans, axes and printing a stored file. Also returns the current status."""
        return {
            "status": await printer.get_status(),
            "note": "The panel shows in apps that support MCP Apps. Elsewhere, run `centauri-carbon-mcp --open` on the computer.",
        }

    @apps.tool(resource_uri=PANEL_URI, visibility=["app"], title="Live view", annotations=READ)
    async def centauri_live_view() -> CallToolResult:
        """Feed of the panel (status and camera picture). Agents: use centauri_get_status and centauri_snapshot."""
        return CallToolResult(
            content=[TextContent(type="text", text="Live view for the panel.")], structured_content=await printer.live()
        )

    mcp = MCPServer("centauri_carbon_mcp", title="Elegoo Centauri Carbon", instructions=INSTRUCTIONS, extensions=[apps])

    # --- see ---

    @mcp.tool(annotations=READ)
    async def centauri_get_status() -> dict[str, Any]:
        """Current state: idle or not, print progress and time left, temperatures, fans, light, position, warnings."""
        return await printer.get_status()

    @mcp.tool(annotations=READ)
    async def centauri_get_printer_info() -> dict[str, Any]:
        """Model, firmware, IP address, free storage, camera and USB presence, build volume and temperature limits."""
        return await printer.get_info()

    @mcp.tool(annotations=READ)
    async def centauri_snapshot() -> Image:
        """Take a picture of the chamber (640x360). Lights the chamber for the shot if needed.

        Required less than 10 minutes before centauri_start_print, to check that the plate is empty.
        """
        return Image(data=await printer.snapshot(), format="jpeg")

    @mcp.tool(annotations=READ)
    async def centauri_list_files(
        search: Annotated[str, Field(description="Keep only paths containing this text (case-insensitive)")] = "",
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> dict[str, Any]:
        """List the G-code files stored on the printer, newest first."""
        files = [f for f in await printer.list_files() if search.lower() in f["path"].lower()]
        page = files[offset:offset + limit]
        return {"total": len(files), "has_more": offset + len(page) < len(files), "files": page}

    @mcp.tool(annotations=READ)
    async def centauri_get_file_info(path: PrinterPath) -> dict[str, Any]:
        """Estimated print time, filament weight and layer count of a file on the printer."""
        return await printer.file_info(path)

    @mcp.tool(annotations=READ)
    async def centauri_get_print_history(limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict[str, Any]:
        """Past prints, newest first, with their duration and result. Empty if the printer has cleared its history."""
        return {"prints": await printer.history(limit)}

    @mcp.tool(annotations=READ)
    async def centauri_list_slicer_presets() -> dict[str, Any]:
        """Filament and process presets usable by centauri_slice_model, and the defaults (last used in ElegooSlicer)."""
        return await asyncio.to_thread(slicer.list_presets)

    # --- print ---

    @mcp.tool(annotations=ACT)
    async def centauri_slice_model(
        model_path: Annotated[str, Field(description="STL, 3MF, STEP or OBJ file on this computer")],
        filament: Annotated[str | None, Field(description="Filament preset name. Must match the loaded spool")] = None,
        process: Annotated[str | None, Field(description="Process preset name (layer height, strength...)")] = None,
        plate_side: PlateSide = "textured",
        supports: Annotated[bool | None, Field(description="Force supports on or off. Omit to follow the preset")] = None,
        infill_percent: Annotated[int | None, Field(ge=0, le=100)] = None,
        copies: Annotated[int, Field(ge=1, le=50)] = 1,
        scale: Annotated[float, Field(gt=0, le=100, description="1.0 keeps the size, 0.5 halves it")] = 1.0,
        auto_orient: Annotated[bool, Field(description="Let the slicer choose the orientation")] = False,
    ) -> dict[str, Any]:
        """Slice a 3D model into G-code with ElegooSlicer. Does not touch the printer.

        Returns, per plate, the G-code path to give to centauri_upload_file, the time, weight and temperatures.
        """
        return await asyncio.to_thread(
            slicer.slice_model, model_path, filament, process, plate_side,
            supports, infill_percent, copies, scale, auto_orient,
        )

    @mcp.tool(annotations=ACT)
    async def centauri_upload_file(
        gcode_path: Annotated[str, Field(description=".gcode file on this computer")],
        overwrite: Annotated[bool, Field(description="Replace a file of the same name on the printer")] = False,
    ) -> dict[str, Any]:
        """Send a G-code file to the printer. Does not start it.

        Refuses files sliced for another printer or hotter than the limits. The printer must be idle.
        """
        return await printer.upload(gcode_path, overwrite)

    @mcp.tool(annotations=DESTROY)
    async def centauri_start_print(
        path: PrinterPath,
        plate_is_clear: Annotated[
            bool, Field(description="True only if a centauri_snapshot you just looked at shows an empty plate")
        ],
        bed_leveling: Annotated[bool, Field(description="Measure the bed first. Slower, better first layer")] = True,
        timelapse: bool = False,
        plate_side: PlateSide = "textured",
    ) -> dict[str, Any]:
        """Start printing a file stored on the printer. Heats and moves the machine.

        Needs an idle printer and a centauri_snapshot less than 10 minutes old.
        """
        return await printer.start_print(path, plate_is_clear, bed_leveling, timelapse, plate_side)

    @mcp.tool(annotations=ADJUST)
    async def centauri_pause_print() -> dict[str, Any]:
        """Pause the running print. Use centauri_resume_print to continue."""
        return await printer.pause()

    @mcp.tool(annotations=ACT)
    async def centauri_resume_print() -> dict[str, Any]:
        """Resume a paused print."""
        return await printer.resume()

    @mcp.tool(annotations=DESTROY)
    async def centauri_stop_print() -> dict[str, Any]:
        """Cancel the current print for good. It cannot be resumed. Not an emergency stop."""
        return await printer.stop()

    # --- adjust ---

    @mcp.tool(annotations=ADJUST)
    async def centauri_set_temperature(
        nozzle_c: Annotated[int | None, Field(ge=0, le=MAX_NOZZLE_C, description="0 turns it off")] = None,
        bed_c: Annotated[int | None, Field(ge=0, le=MAX_BED_C, description="0 turns it off")] = None,
    ) -> dict[str, Any]:
        """Set the nozzle and/or bed target temperature. Returns at once, without waiting for the heat-up."""
        return await printer.set_temperature(nozzle_c, bed_c)

    @mcp.tool(annotations=ADJUST)
    async def centauri_set_fans(
        model: Annotated[int | None, Field(ge=0, le=100, description="Part cooling fan, %")] = None,
        auxiliary: Annotated[int | None, Field(ge=0, le=100, description="Side fan, %")] = None,
        chamber: Annotated[int | None, Field(ge=0, le=100, description="Chamber exhaust fan, %")] = None,
    ) -> dict[str, Any]:
        """Set fan speeds. Fans left out keep their speed."""
        return await printer.set_fans(model=model, auxiliary=auxiliary, chamber=chamber)

    @mcp.tool(annotations=ADJUST)
    async def centauri_set_light(on: bool) -> dict[str, Any]:
        """Turn the chamber light on or off."""
        return await printer.set_light(on)

    @mcp.tool(annotations=ADJUST)
    async def centauri_set_print_speed(
        mode: Annotated[
            Literal["silent", "balanced", "sport", "ludicrous"], Field(description="50, 100, 130 or 160 % speed")
        ],
    ) -> dict[str, Any]:
        """Change the speed mode of the running print."""
        return await printer.set_speed(mode)

    @mcp.tool(annotations=ACT)
    async def centauri_home_axes(axes: Literal["XYZ", "X", "Y", "Z"] = "XYZ") -> dict[str, Any]:
        """Home the axes and wait until done. XYZ takes about 1.5 min and is needed before centauri_move_axis.

        The plate must be empty and nobody's hands inside: the printer heats its nozzle to 140 °C by itself,
        touches the plate with it, then turns the heater off.
        """
        return await printer.home(axes)

    @mcp.tool(annotations=ACT)
    async def centauri_move_axis(
        axis: Literal["X", "Y", "Z"],
        distance_mm: Annotated[float, Field(description="Relative: 0.1, 1, 10 or 100, positive or negative")],
    ) -> dict[str, Any]:
        """Move one axis by a relative distance. Needs an idle, homed printer, and stays inside 0-256 mm."""
        return await printer.move(axis, distance_mm)

    # --- files ---

    @mcp.tool(annotations=ACT)
    async def centauri_rename_file(
        path: PrinterPath, new_name: Annotated[str, Field(description="New file name, without folder")]
    ) -> dict[str, Any]:
        """Rename a file on the printer, by copying it through this computer. The printer must be idle."""
        return await printer.rename_file(path, new_name)

    @mcp.tool(annotations=DESTROY)
    async def centauri_delete_files(
        paths: Annotated[list[str], Field(min_length=1, max_length=20, description="Exact paths from centauri_list_files")],
    ) -> dict[str, Any]:
        """Delete files from the printer for good. The printer must be idle."""
        return await printer.delete_files(paths)

    return mcp


# --- HTTP -----------------------------------------------------------------


def load_token(path: Path = TOKEN_FILE) -> str:
    """Return the access token, creating it on first use in a file only its owner can read."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32))
    token = path.read_text().strip()
    if len(token) < 32:
        raise SystemExit(f"The token in {path} is too short. Delete the file to get a new one.")
    return token


class Gate:
    """ASGI middleware: serves the panel page to anyone, and everything else only with the token.

    The page itself holds no data. It asks for the token and sends it with each tool call.
    """

    PAGE_HEADERS = [
        (b"content-type", b"text/html; charset=utf-8"),
        (b"cache-control", b"no-cache"),
        (b"content-security-policy", b"default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                                     b"script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"),
    ]

    def __init__(self, app: Any, token: str) -> None:
        self.app, self.expected = app, f"Bearer {token}".encode()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
        elif scope["method"] == "GET" and scope["path"] == "/":
            await self._answer(send, 200, self.PAGE_HEADERS, PANEL_HTML.encode())
        elif hmac.compare_digest(dict(scope["headers"]).get(b"authorization", b""), self.expected):
            await self.app(scope, receive, send)
        else:
            headers = [(b"www-authenticate", b"Bearer"), (b"content-type", b"text/plain")]
            await self._answer(send, 401, headers, b"Missing or wrong token\n")

    @staticmethod
    async def _answer(send: Any, status: int, headers: list[tuple[bytes, bytes]], body: bytes) -> None:
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def http_app(mcp: MCPServer, token: str, public_host: str | None = None) -> Gate:
    security = TransportSecuritySettings(
        allowed_hosts=["127.0.0.1:*", "localhost:*", *([public_host] if public_host else [])],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", *([f"https://{public_host}"] if public_host else [])],
    )
    # Stateless JSON lets the panel call a tool with a single request.
    return Gate(mcp.streamable_http_app(transport_security=security, stateless_http=True, json_response=True), token)


def main() -> None:
    parser = argparse.ArgumentParser(prog="centauri-carbon-mcp", description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--http", action="store_true", help="serve HTTP on 127.0.0.1 instead of stdio")
    mode.add_argument("--open", action="store_true", help="open the panel of the running HTTP server in the browser")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--public-host", help="host name, with its port if not 443, of the HTTPS proxy that forwards here")
    args = parser.parse_args()

    if args.open:
        webbrowser.open(f"http://127.0.0.1:{args.port}/#token={load_token()}")
        return
    printer = Printer(host=os.environ.get("CENTAURI_HOST"))
    mcp = build_server(printer)
    if args.http:
        app = http_app(mcp, load_token(), args.public_host)
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
