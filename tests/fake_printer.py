"""A strict stand-in for the Centauri Carbon 1.

Like the real firmware, it dies on any unknown command or unexpected payload.
Payload shapes are those sent by the printer's own web interface.
"""

import asyncio
import copy
import hashlib
import json
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
import websockets
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

BOARD = "0000fake0000"
JPEG = b"\xff\xd8fake-picture\xff\xd9"
EXISTING = "/local/existing.gcode"

IDLE_STATUS = {
    "CurrentStatus": [0], "TempOfHotbed": 19.0, "TempOfNozzle": 21.0, "TempOfBox": 18.0,
    "TempTargetHotbed": 0, "TempTargetNozzle": 0, "TempTargetBox": 0, "CurrenCoord": "0.00,0.00,0.00",
    "CurrentFanSpeed": {"ModelFan": 0, "AuxiliaryFan": 0, "BoxFan": 0},
    "LightStatus": {"SecondLight": 0, "RgbLight": [0, 0, 0]},
    "PrintInfo": {"Status": 0, "CurrentLayer": 0, "TotalLayer": 0, "CurrentTicks": 0, "TotalTicks": 0,
                  "Filename": "", "PrintSpeedPct": 100, "Progress": 0},
}


def _is_set_payload(data: dict[str, Any]) -> bool:
    if len(data) != 1:
        return False
    (key, value), = data.items()
    match key:
        case "TempTargetNozzle" | "TempTargetHotbed":
            return type(value) is int
        case "PrintSpeedPct":
            return value in (50, 100, 130, 160)
        case "TargetFanSpeed":
            return set(value) == {"ModelFan", "AuxiliaryFan", "BoxFan"} and all(type(v) is int for v in value.values())
        case "LightStatus":
            return set(value) == {"SecondLight", "RgbLight"} and value["SecondLight"] in (0, 1)
    return False


PAYLOADS = {
    0: lambda d: d == {}, 1: lambda d: d == {}, 129: lambda d: d == {}, 130: lambda d: d == {},
    131: lambda d: d == {}, 320: lambda d: d == {},
    128: lambda d: set(d) == {"Filename", "StartLayer", "Calibration_switch", "PrintPlatformType", "Tlp_Switch",
                              "slot_map"} and d["StartLayer"] == 0,
    258: lambda d: d == {"Url": "/local"},
    259: lambda d: set(d) == {"FileList"} and isinstance(d["FileList"], list),
    260: lambda d: set(d) == {"Url"},
    321: lambda d: set(d) == {"Id"} and isinstance(d["Id"], list),
    386: lambda d: d in ({"Enable": 0}, {"Enable": 1}),
    401: lambda d: set(d) == {"Axis", "Step"} and d["Axis"] in "XYZ" and abs(d["Step"]) in (0.1, 1, 10, 100),
    402: lambda d: d.get("Axis") in ("XYZ", "X", "Y", "Z") and len(d) == 1,
    403: _is_set_payload,
}


class FakePrinter:
    def __init__(self) -> None:
        self.status = copy.deepcopy(IDLE_STATUS)
        self.files = {EXISTING: 1000}
        self.history = [{"TaskName": EXISTING, "BeginTime": 1000, "EndTime": 4600, "TaskStatus": 1,
                         "AlreadyPrintLayer": 100}]
        self.commands: list[tuple[int, dict]] = []
        self.crashed: str | None = None
        self.ack = 0
        self.video = False
        self.camera_connections = 0
        self.drop_next_command = False
        self.uploads: dict[str, bytearray] = {}
        self.rejects_files = False
        self.pushed: list[dict] = []  # Status messages nobody asked for, sent before each answer.
        self.homing = False  # The real machine reports itself as idle meanwhile.
        self.ghosts: dict[str, int] = {}  # Listed, but renamed from the printer's own interface.
        self.ports: dict[str, int] = {}

    def sent(self, cmd: int) -> list[dict]:
        return [data for code, data in self.commands if code == cmd]

    def print_job(self, state: int, filename: str = EXISTING) -> None:
        """Put the machine in the given print state."""
        busy = state not in (0, 8, 9, 14)
        self.status["CurrentStatus"] = [1] if busy else [0]
        self.status["PrintInfo"] |= {"Status": state, "Filename": filename, "TotalLayer": 100, "CurrentLayer": 25,
                                     "CurrentTicks": 600, "TotalTicks": 2400, "Progress": 25}

    # --- control channel ---

    async def _control(self, ws: Any) -> None:
        async for text in ws:
            request = json.loads(text)["Data"]
            cmd, data = request["Cmd"], request["Data"]
            self.commands.append((cmd, data))
            if self.crashed or cmd not in PAYLOADS or not PAYLOADS[cmd](data):
                self.crashed = self.crashed or f"Cmd {cmd} with {data}"
                await ws.close()
                return
            if self.drop_next_command and cmd not in (0, 1):
                self.drop_next_command = False
                await ws.close()
                return
            for status in self.pushed:
                await ws.send(json.dumps({"Topic": f"sdcp/status/{BOARD}", "Status": status}))
            result = {"Ack": self.ack if cmd >= 128 else 0}
            if result["Ack"] == 0:
                result |= self._apply(cmd, data)
            await ws.send(json.dumps({"Topic": f"sdcp/response/{BOARD}", "Data": {
                "Cmd": cmd, "Data": result, "RequestID": request["RequestID"], "MainboardID": BOARD}}))
            if cmd == 0:
                await ws.send(json.dumps({"Topic": f"sdcp/status/{BOARD}", "Status": self.status}))
            if cmd == 1:
                await ws.send(json.dumps({"Topic": f"sdcp/attributes/{BOARD}", "Attributes": {
                    "Name": "Fake", "MachineName": "Centauri Carbon", "FirmwareVersion": "V0", "CameraStatus": 1,
                    "MainboardIP": "127.0.0.1", "UsbDiskStatus": 0, "RemainingMemory": 6_000_000_000}}))

    def _apply(self, cmd: int, data: dict[str, Any]) -> dict[str, Any]:
        match cmd:
            case 128:
                self.print_job(16, data["Filename"])
            case 129:
                self.print_job(6)
            case 130:
                self.print_job(8)
            case 131:
                self.print_job(13)
            case 258:
                return {"FileList": [{"name": n, "type": 1, "CreateTime": 1000 + i, "FileSize": size, "TotalLayers": 100}
                                     for i, (n, size) in enumerate((self.files | self.ghosts).items())]}
            case 259:
                for name in data["FileList"]:
                    del self.files[name]
            case 260 if data["Url"] not in self.files:
                return {"Ack": 2}
            case 260:
                return {"FileInfo": {"EstTime": 1229, "EstWeight": 5.29999, "TotalLayers": 44}}
            case 320:
                return {"HistoryData": [str(i) for i in range(len(self.history))]}
            case 321:
                return {"HistoryDetailList": [self.history[int(i)] for i in data["Id"]]}
            case 386:
                self.video = bool(data["Enable"])
            case 401 | 402 if self.homing:
                return {"Ack": 3}
            case 401:
                position = dict(zip("XYZ", map(float, self.status["CurrenCoord"].split(","))))
                position[data["Axis"]] += data["Step"]
                self.status["CurrenCoord"] = ",".join(f"{v:.2f}" for v in position.values())
            case 402:
                loop = asyncio.get_running_loop()
                self.homing = True
                loop.call_later(0.3, self.status.update, {"TempTargetNozzle": 140})
                loop.call_later(1.5, self.status.update, {"CurrenCoord": "202.00,264.50,4.35"})
                loop.call_later(1.8, self._homed)
            case 403:
                (key, value), = data.items()
                match key:
                    case "PrintSpeedPct":
                        self.status["PrintInfo"][key] = value
                    case "TargetFanSpeed":
                        self.status["CurrentFanSpeed"] = value
                    case "LightStatus":  # The real firmware ignores the value and toggles.
                        self.status[key] = value | {"SecondLight": 1 - self.status[key]["SecondLight"]}
                    case _:
                        self.status[key] = value
        return {}

    def _homed(self) -> None:
        self.homing = False
        self.status |= {"TempTargetNozzle": 0, "CurrenCoord": "202.00,264.50,14.35"}

    # --- camera and uploads ---

    async def _camera(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        self.camera_connections += 1
        try:
            if not request.startswith(b"GET /video HTTP/1."):
                return
            writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=--foo\r\n\r\n")
            while self.video:
                writer.write(b"--foo\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG)
                await writer.drain()
                await asyncio.sleep(0.02)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.camera_connections -= 1
            writer.close()

    async def _download(self, request: Request) -> Response:
        size = self.files.get("/local/" + request.path_params["name"])
        return Response(b"G" * size) if size else Response(status_code=404)

    async def _upload(self, request: Request) -> JSONResponse:
        form = await request.form()
        chunk = await form["File"].read()
        content = self.uploads.setdefault(form["Uuid"], bytearray())
        if int(form["Offset"]) != len(content) or form["Check"] != "1" or len(chunk) > 1024 * 1024:
            return JSONResponse({"code": "111111"})
        content += chunk
        if len(content) == int(form["TotalSize"]):
            if hashlib.md5(content).hexdigest() != form["S-File-MD5"]:
                return JSONResponse({"code": "111112"})
            self.status["CurrentStatus"] = [8]
            asyncio.get_running_loop().call_later(0.4, self._checked, f"/local/{form['File'].filename}", len(content))
        return JSONResponse({"code": "000000"})

    def _checked(self, name: str, size: int) -> None:
        """Like the real machine, list a file only once it has been checked."""
        self.status["CurrentStatus"] = [0]
        if not self.rejects_files:
            self.files[name] = size

    # --- lifecycle ---

    @asynccontextmanager
    async def run(self):
        fake = self

        class Discovery(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                if data == b"M99999":
                    self.transport.sendto(json.dumps({"Data": {
                        "MachineName": "Centauri Carbon", "MainboardIP": "127.0.0.1", "MainboardID": BOARD}}).encode(), addr)

        loop = asyncio.get_running_loop()
        udp, _ = await loop.create_datagram_endpoint(Discovery, local_addr=("127.0.0.1", 0))
        camera = await asyncio.start_server(self._camera, "127.0.0.1", 0)
        app = Starlette(routes=[Route("/uploadFile/upload", self._upload, methods=["POST"]),
                                Route("/local/{name}", self._download)])
        async with websockets.serve(self._control, "127.0.0.1", 0) as control, serve_app(app) as http_port:
            fake.ports = {
                "discovery_port": udp.get_extra_info("sockname")[1],
                "ws_port": control.sockets[0].getsockname()[1],
                "camera_port": camera.sockets[0].getsockname()[1],
                "http_port": http_port,
            }
            try:
                yield self
            finally:
                self.video = False
                udp.close()
                camera.close()


@asynccontextmanager
async def serve_app(app: Any):
    """Serve an ASGI app on a free local port and yield that port."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await task
