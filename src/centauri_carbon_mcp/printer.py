"""Network client for the Centauri Carbon 1, including every safety rule."""

import asyncio
import base64
import errno
import hashlib
import json
import socket
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import websockets
from mcp.server.mcpserver.exceptions import ToolError

from .protocol import (
    BUILD_VOLUME_MM,
    FANS,
    MAX_BED_C,
    MAX_NOZZLE_C,
    SPEED_MODES,
    Cmd,
    parse_status,
)
from .slicer import check_gcode

UPLOAD_CHUNK = 1024 * 1024
SNAPSHOT_VALID_S = 600
LISTING_GRACE_S = 5
FILE_CHECK_MAX_S = 180
MOVE_STEPS_MM = (0.1, 1, 10, 100)
HOMING_NOZZLE_C = 140


class PrinterError(ToolError):
    """An anticipated failure or refusal whose message the agent should read."""


class CommandRefused(PrinterError):
    """The printer answered a command with an error code."""


@dataclass
class Session:
    """One open WebSocket to the printer."""

    ws: Any
    board_id: str
    address: str
    timeout: float

    async def _exchange(self, cmd: Cmd, data: dict[str, Any], wanted: Callable[[dict, str], Any]) -> Any:
        request_id = uuid.uuid4().hex
        await self.ws.send(json.dumps({
            "Id": "",
            "Data": {
                "Cmd": int(cmd),
                "Data": data,
                "RequestID": request_id,
                "MainboardID": self.board_id,
                "TimeStamp": int(time.time() * 1000),
                "From": 1,
            },
        }))
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    message = json.loads(await self.ws.recv())
                    if (found := wanted(message, request_id)) is not None:
                        return found
        except TimeoutError:
            raise PrinterError(f"The printer did not answer {cmd.name} within {self.timeout:g} s.") from None

    async def call(self, cmd: Cmd, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a command and return its answer. Ack 0 means received, not carried out."""

        def answer(message: dict, request_id: str) -> dict | None:
            body = message.get("Data", {})
            return body.get("Data", {}) if body.get("RequestID") == request_id else None

        result = await self._exchange(cmd, data or {}, answer)
        if result.get("Ack") != 0:
            hint = ", it is busy" if result.get("Ack") == 3 else ""
            raise CommandRefused(f"The printer refused {cmd.name} (error code {result.get('Ack')}{hint}).")
        return result

    async def raw_status(self) -> dict[str, Any]:
        """Read the status sent after the answer to our own request.

        The printer also pushes a status at each change. Those wait in the queue and are out of date once read.
        """
        answered = False

        def fresh(message: dict, request_id: str) -> dict | None:
            nonlocal answered
            answered = answered or message.get("Data", {}).get("RequestID") == request_id
            return message.get("Status") if answered else None

        return await self._exchange(Cmd.STATUS, {}, fresh)

    async def attributes(self) -> dict[str, Any]:
        return await self._exchange(Cmd.ATTRIBUTES, {}, lambda message, _: message.get("Attributes"))

    async def status(self) -> dict[str, Any]:
        return parse_status(await self.raw_status())

    async def wait_for(self, reached: Callable[[dict], bool], seconds: float) -> tuple[bool, dict[str, Any]]:
        """Poll the status until `reached` holds. Returns (reached, last status)."""
        deadline = time.monotonic() + seconds
        while True:
            status = await self.status()
            if reached(status) or time.monotonic() >= deadline:
                return reached(status), status
            await asyncio.sleep(0.5)

    async def require_idle(self, action: str) -> dict[str, Any]:
        status = await self.status()
        if not status["idle"]:
            raise PrinterError(
                f"Refused: cannot {action} while the printer is busy "
                f"(machine: {', '.join(status['machine_state'])}; print: {status['print_state']})."
            )
        return status


class Camera:
    """One camera stream shared by every viewer, closed when nobody has asked for a picture for a while.

    The printer has few camera slots and is slow to free abandoned ones, so viewers never open their own.
    """

    def __init__(self, printer: "Printer") -> None:
        self._printer = printer
        self._task: asyncio.Task[None] | None = None
        self._picture: tuple[float, bytes] | None = None
        self._opened_at = 0.0
        self._wanted_at = 0.0

    async def picture(self, settled_since: float | None = None) -> bytes:
        """Return the latest picture.

        With `settled_since`, wait for one taken after the exposure has adapted, counting from that moment
        or from the opening of the stream, whichever is later.
        """
        warmup = self._printer.camera_warmup
        deadline = time.monotonic() + warmup + 8
        while True:
            now = self._wanted_at = time.monotonic()
            if self._task is None or self._task.done():
                if self._task is not None and not self._task.cancelled() and (error := self._task.exception()):
                    self._task = None
                    raise error
                self._picture = None
                self._task = asyncio.create_task(self._stream())
            if self._picture:
                taken_at, picture = self._picture
                oldest = now - 3 if settled_since is None else max(settled_since, self._opened_at) + warmup
                if taken_at >= oldest:
                    return picture
            if now >= deadline:
                raise PrinterError("The camera sent no picture. Other viewers may be using all its connections.")
            await asyncio.sleep(0.05)

    async def _stream(self) -> None:
        async with self._printer.session() as s:
            await s.call(Cmd.VIDEO, {"Enable": 1})
            host = s.address
        try:
            await self._read(host)
        except (OSError, TimeoutError) as exc:
            raise PrinterError(f"The camera stream failed: {exc or type(exc).__name__}") from None
        finally:
            async with self._printer.session() as s:
                await s.call(Cmd.VIDEO, {"Enable": 0})

    async def _read(self, host: str) -> None:
        port = self._printer.camera_port
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
        try:
            writer.write(f"GET /video HTTP/1.1\r\nHost: {host}:{port}\r\nAccept: */*\r\n\r\n".encode())
            await writer.drain()
            self._opened_at, buffer = time.monotonic(), b""
            while time.monotonic() - self._wanted_at < self._printer.camera_idle_seconds:
                chunk = await asyncio.wait_for(reader.read(65536), 5)
                if not chunk:
                    return
                buffer += chunk
                while (start := buffer.find(b"\xff\xd8")) >= 0 and (end := buffer.find(b"\xff\xd9", start)) >= 0:
                    self._picture = (time.monotonic(), buffer[start:end + 2])
                    buffer = buffer[end + 2:]
        finally:
            writer.close()


@dataclass
class Printer:
    """The printer. Opens one short connection per operation (it accepts only 5 clients)."""

    host: str | None = None
    discovery_port: int = 3000
    ws_port: int = 3030
    camera_port: int = 3031
    http_port: int = 80
    timeout: float = 6.0
    confirm_seconds: float = 5.0
    camera_warmup: float = 2.0
    camera_idle_seconds: float = 8.0
    homing_seconds: float = 240.0
    homing_settle_seconds: float = 5.0

    _found: dict[str, Any] | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _homed: bool = field(default=False, init=False)
    _snapshot_at: float | None = field(default=None, init=False)
    _recent_status: tuple[float, dict[str, Any]] | None = field(default=None, init=False)
    _changed_at: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.camera = Camera(self)

    # --- connection -------------------------------------------------------

    def _discover(self) -> dict[str, Any]:
        """Find the printer with its UDP discovery message."""
        found: dict[str, dict[str, Any]] = {}
        blocked = False
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.7)
            for _ in range(4):
                try:
                    sock.sendto(b"M99999", (self.host or "255.255.255.255", self.discovery_port))
                    while True:
                        data = json.loads(sock.recv(8192)).get("Data", {})
                        if data.get("MachineName") == "Centauri Carbon":
                            found[data["MainboardID"]] = data
                            if self.host:
                                return data
                except OSError as exc:  # Includes the normal end of the wait, a TimeoutError.
                    blocked = blocked or exc.errno == errno.EHOSTUNREACH
                except ValueError:
                    pass
                if found:
                    break
        if not found and blocked:
            raise PrinterError(
                "This computer cannot reach its local network. On macOS, if the wifi works, the system is blocking this "
                "program: allow it under System Settings > Privacy & Security > Local Network."
            )
        if not found and self.host:
            raise PrinterError(
                f"No Centauri Carbon answers at {self.host}, the address set in CENTAURI_HOST. Check that it is on, and "
                "compare with the address on its screen: the router may have given it a new one."
            )
        if not found:
            raise PrinterError(
                "No Centauri Carbon found on the network. Check that it is on and on the same network as this computer."
            )
        if len(found) > 1:
            addresses = ", ".join(sorted(d["MainboardIP"] for d in found.values()))
            raise PrinterError(f"Several printers found ({addresses}). Set CENTAURI_HOST to the right one.")
        return next(iter(found.values()))

    async def _connect(self) -> Session:
        for attempt in range(2):
            found = self._found = self._found or await asyncio.to_thread(self._discover)
            address = found["MainboardIP"]
            url = f"ws://{address}:{self.ws_port}/websocket"
            try:
                ws = await websockets.connect(url, open_timeout=self.timeout, max_size=None, proxy=None)
                return Session(ws, found["MainboardID"], address, self.timeout)
            except websockets.InvalidStatus:
                raise PrinterError(
                    "The printer has too many open connections (5 at most). "
                    "Close ElegooSlicer's Device tab or the printer's web page, then retry."
                ) from None
            except (OSError, TimeoutError, websockets.WebSocketException) as exc:
                self._found = None  # The address may have changed: look for the printer again.
                if attempt:
                    raise PrinterError(f"Cannot connect to the printer: {exc or type(exc).__name__}") from None

    @asynccontextmanager
    async def session(self, exclusive: bool = False) -> AsyncIterator[Session]:
        """Open a connection. Commands are exclusive; reading and stopping never wait for a long command."""
        async with self._lock if exclusive else nullcontext():
            session = await self._connect()
            try:
                yield session
            except websockets.ConnectionClosed:
                raise PrinterError(
                    "The printer closed the connection. Read the status before sending the command again."
                ) from None
            finally:
                await session.ws.close()

    # --- reading ----------------------------------------------------------

    async def get_status(self) -> dict[str, Any]:
        async with self.session() as s:
            return await s.status()

    async def get_info(self) -> dict[str, Any]:
        async with self.session() as s:
            a = await s.attributes()
        return {
            "name": a.get("Name"),
            "model": a.get("MachineName"),
            "firmware": a.get("FirmwareVersion"),
            "ip": a.get("MainboardIP"),
            "camera_connected": bool(a.get("CameraStatus")),
            "usb_drive_connected": bool(a.get("UsbDiskStatus")),
            "free_storage_mb": round(a.get("RemainingMemory", 0) / 1e6),
            "build_volume_mm": [BUILD_VOLUME_MM] * 3,
            "limits": {"nozzle_max_c": MAX_NOZZLE_C, "bed_max_c": MAX_BED_C},
        }

    async def _files(self, s: Session) -> list[dict[str, Any]]:
        listing = (await s.call(Cmd.LIST_FILES, {"Url": "/local"})).get("FileList", [])
        files = [f for f in listing if f.get("type") == 1]
        return sorted(files, key=lambda f: f.get("CreateTime", 0), reverse=True)

    async def list_files(self) -> list[dict[str, Any]]:
        async with self.session() as s:
            files = await self._files(s)
        return [
            {
                "path": f["name"],
                "size_mb": round(f.get("FileSize", 0) / 1e6, 2),
                "layers": f.get("TotalLayers"),
                "added": time.strftime("%Y-%m-%d %H:%M", time.localtime(f.get("CreateTime", 0))),
            }
            for f in files
        ]

    async def _require_file(self, s: Session, path: str) -> dict[str, Any]:
        """Return the details of a file, or refuse.

        Being listed is not enough: a file renamed from the printer's own interface stays listed under its old name.
        """
        if path in {f["name"] for f in await self._files(s)}:
            try:
                return (await s.call(Cmd.FILE_DETAIL, {"Url": path}))["FileInfo"]
            except CommandRefused:
                raise PrinterError(f"{path!r} is still listed but no longer exists on the printer.") from None
        raise PrinterError(f"No file {path!r} on the printer. Use the exact path from centauri_list_files.")

    async def file_info(self, path: str) -> dict[str, Any]:
        async with self.session() as s:
            info = await self._require_file(s, path)
        return {
            "path": path,
            "estimated_min": round(info.get("EstTime", 0) / 60, 1),
            "estimated_weight_g": round(info.get("EstWeight", 0), 1),
            "layers": info.get("TotalLayers"),
        }

    async def history(self, limit: int) -> list[dict[str, Any]]:
        async with self.session() as s:
            ids = (await s.call(Cmd.HISTORY)).get("HistoryData", [])[:limit]
            if not ids:
                return []
            tasks = (await s.call(Cmd.HISTORY_DETAIL, {"Id": ids})).get("HistoryDetailList", [])
        results = {1: "completed", 3: "stopped"}
        return [
            {
                "file": t.get("TaskName"),
                "started": time.strftime("%Y-%m-%d %H:%M", time.localtime(t.get("BeginTime", 0))),
                "duration_min": round(max(t.get("EndTime", 0) - t.get("BeginTime", 0), 0) / 60, 1),
                "result": results.get(t.get("TaskStatus"), f"code_{t.get('TaskStatus')}"),
                "layers_printed": t.get("AlreadyPrintLayer"),
            }
            for t in tasks
        ]

    async def snapshot(self) -> bytes:
        """Take a picture, with the chamber light on for the duration of the shot."""
        was_lit = (await self.get_status())["light_on"]
        since = 0.0
        if not was_lit:
            await self.set_light(True)
            since = time.monotonic()
        try:
            picture = await self.camera.picture(settled_since=since)
        finally:
            if not was_lit:
                await self.set_light(False)
        self._snapshot_at = time.monotonic()
        return picture

    async def live(self) -> dict[str, Any]:
        """Status and current picture, for the panel. Cheap enough to call several times per second."""
        now = time.monotonic()
        if self._recent_status is None or self._recent_status[0] < max(now - 1.5, self._changed_at):
            self._recent_status = (now, await self.get_status())
        result: dict[str, Any] = {"status": self._recent_status[1], "picture": None, "camera_error": None}
        try:
            result["picture"] = base64.b64encode(await self.camera.picture()).decode()
        except PrinterError as exc:
            result["camera_error"] = str(exc)
        return result

    # --- printing ---------------------------------------------------------

    async def upload(self, local_path: str, overwrite: bool = False) -> dict[str, Any]:
        source = Path(local_path).expanduser()
        if source.suffix.lower() != ".gcode" or not source.is_file():
            raise PrinterError(f"Not an existing .gcode file on this computer: {source}")
        gcode = await asyncio.to_thread(check_gcode, source)
        remote = f"/local/{source.name}"
        async with self.session(exclusive=True) as s:
            await s.require_idle("upload a file")
            if not overwrite and remote in {f["name"] for f in await self._files(s)}:
                raise PrinterError(f"{remote} already exists on the printer. Rename it or pass overwrite=true.")
            await self._send_file(s.address, source)
            await self._wait_until_listed(s, remote)
        return {"path": remote, "size_mb": round(source.stat().st_size / 1e6, 2), **gcode}

    async def _wait_until_listed(self, s: Session, remote: str) -> None:
        """The printer answers the upload, then checks the file, and only lists it after that."""
        started = busy_at = time.monotonic()
        while True:
            await asyncio.sleep(0.3)
            idle = (await s.status())["idle"]
            if idle and remote in {f["name"] for f in await self._files(s)}:
                return
            now = time.monotonic()
            if not idle:
                busy_at = now
            if now - busy_at > LISTING_GRACE_S or now - started > FILE_CHECK_MAX_S:
                raise PrinterError(f"The upload finished but the printer did not accept {remote}: it is not usable.")

    async def _send_file(self, address: str, source: Path) -> None:
        url = f"http://{address}:{self.http_port}/uploadFile/upload"
        with source.open("rb") as f:
            md5 = await asyncio.to_thread(lambda: hashlib.file_digest(f, "md5").hexdigest())
        fields = {"TotalSize": str(source.stat().st_size), "Uuid": uuid.uuid4().hex, "Check": "1", "S-File-MD5": md5}
        try:
            async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
                with source.open("rb") as f:
                    offset = 0
                    while chunk := f.read(UPLOAD_CHUNK):
                        answer = await client.post(
                            url,
                            data={**fields, "Offset": str(offset)},
                            files={"File": (source.name, chunk, "application/octet-stream")},
                        )
                        answer.raise_for_status()
                        if answer.json().get("code") != "000000":
                            raise PrinterError(f"The printer rejected the upload: {answer.text[:200]}")
                        offset += len(chunk)
        except (httpx.HTTPError, ValueError) as exc:
            raise PrinterError(f"The upload failed: {exc or type(exc).__name__}") from None

    async def start_print(
        self, path: str, plate_is_clear: bool, bed_leveling: bool, timelapse: bool, plate_side: str
    ) -> dict[str, Any]:
        if self._snapshot_at is None or time.monotonic() - self._snapshot_at > SNAPSHOT_VALID_S:
            raise PrinterError(
                "Refused: take a picture with centauri_snapshot first (less than 10 min ago) and check the plate."
            )
        if not plate_is_clear:
            raise PrinterError("Refused: the plate must be empty. Ask someone to remove the previous part.")
        async with self.session(exclusive=True) as s:
            await s.require_idle("start a print")
            await self._require_file(s, path)
            self._snapshot_at, self._homed = None, False
            await s.call(Cmd.START_PRINT, {
                "Filename": path,
                "StartLayer": 0,
                "Calibration_switch": int(bed_leveling),
                "PrintPlatformType": {"textured": 0, "smooth": 1}[plate_side],
                "Tlp_Switch": int(timelapse),
                "slot_map": [],
            })
            return self._outcome(*await s.wait_for(lambda st: not st["idle"], 15))

    async def _job_command(self, cmd: Cmd, allowed: set[str], reached: set[str], seconds: float) -> dict[str, Any]:
        async with self.session(exclusive=True) as s:
            status = await s.status()
            if status["idle"] or status["print_state"] not in allowed:
                raise PrinterError(f"Refused: {cmd.name} makes no sense now (print state: {status['print_state']}).")
            await s.call(cmd)
            return self._outcome(*await s.wait_for(lambda st: st["print_state"] in reached, seconds))

    async def pause(self) -> dict[str, Any]:
        return await self._job_command(Cmd.PAUSE_PRINT, {"printing"}, {"paused"}, 30)

    async def resume(self) -> dict[str, Any]:
        return await self._job_command(Cmd.RESUME_PRINT, {"paused"}, {"printing"}, 30)

    async def stop(self) -> dict[str, Any]:
        async with self.session() as s:
            status = await s.status()
            if status["idle"]:
                raise PrinterError("Nothing to stop: the printer is idle.")
            await s.call(Cmd.STOP_PRINT)
            return self._outcome(*await s.wait_for(lambda st: st["idle"], 30))

    # --- settings and motion ----------------------------------------------

    def _outcome(self, confirmed: bool, status: dict[str, Any]) -> dict[str, Any]:
        """`confirmed` tells whether the printer's own status shows the requested change."""
        self._changed_at = time.monotonic()  # Older statuses must not reach the panel any more.
        if not confirmed:
            status["warnings"].append("The printer accepted the command but its status does not show the change yet.")
        return {"confirmed": confirmed, "status": status}

    async def _send_light(self, s: Session, on: bool) -> tuple[bool, dict[str, Any]]:
        light = (await s.raw_status()).get("LightStatus", {})
        # The firmware toggles the light whatever the value sent: asking for the current state would reverse it.
        if bool(light.get("SecondLight")) != on:
            await s.call(Cmd.SET, {"LightStatus": {"SecondLight": int(on), "RgbLight": light.get("RgbLight", [0, 0, 0])}})
        return await s.wait_for(lambda st: st["light_on"] == on, self.confirm_seconds)

    async def set_light(self, on: bool) -> dict[str, Any]:
        async with self.session(exclusive=True) as s:
            return self._outcome(*await self._send_light(s, on))

    async def set_temperature(self, nozzle_c: int | None, bed_c: int | None) -> dict[str, Any]:
        wanted = {}
        for label, value, limit in (("nozzle", nozzle_c, MAX_NOZZLE_C), ("bed", bed_c, MAX_BED_C)):
            if value is None:
                continue
            if not 0 <= value <= limit:
                raise PrinterError(f"Refused: {label} temperature must be between 0 and {limit} °C.")
            wanted[label] = value
        if not wanted:
            raise PrinterError("Give nozzle_c, bed_c or both.")
        keys = {"nozzle": "TempTargetNozzle", "bed": "TempTargetHotbed"}
        async with self.session(exclusive=True) as s:
            for label, value in wanted.items():
                await s.call(Cmd.SET, {keys[label]: value})
            return self._outcome(*await s.wait_for(
                lambda st: all(st["temperatures_c"][f"{k}_target"] == v for k, v in wanted.items()),
                self.confirm_seconds,
            ))

    async def set_fans(self, **percent: int | None) -> dict[str, Any]:
        wanted = {name: value for name, value in percent.items() if value is not None}
        if not wanted:
            raise PrinterError("Give at least one fan speed.")
        if any(not 0 <= value <= 100 for value in wanted.values()):
            raise PrinterError("Refused: fan speeds must be between 0 and 100 %.")
        async with self.session(exclusive=True) as s:
            speeds = {**(await s.status())["fans_percent"], **wanted}
            await s.call(Cmd.SET, {"TargetFanSpeed": {FANS[name]: value for name, value in speeds.items()}})
            return self._outcome(*await s.wait_for(
                lambda st: all(abs(st["fans_percent"][k] - v) <= 2 for k, v in wanted.items()), self.confirm_seconds
            ))

    async def set_speed(self, mode: str) -> dict[str, Any]:
        percent = SPEED_MODES[mode]
        async with self.session(exclusive=True) as s:
            if (await s.status())["idle"]:
                raise PrinterError("Refused: the speed mode only applies to a running print.")
            await s.call(Cmd.SET, {"PrintSpeedPct": percent})
            return self._outcome(*await s.wait_for(
                lambda st: bool(st["print"]) and st["print"]["speed_percent"] == percent, self.confirm_seconds
            ))

    async def home(self, axes: str) -> dict[str, Any]:
        async with self.session(exclusive=True) as s:
            await s.require_idle("home the axes")
            self._homed = False
            await s.call(Cmd.HOME_AXES, {"Axis": axes})
            finished, status = await self._wait_until_homed(s)
            self._homed = finished and axes == "XYZ"
            return self._outcome(finished, status)

    async def _wait_until_homed(self, s: Session) -> tuple[bool, dict[str, Any]]:
        """The printer says it is idle while homing, so wait for the end of its heating and of its moves.

        It heats the nozzle to 140 °C by itself, wipes it, touches the plate, then turns the heater off.
        """
        started = changed_at = time.monotonic()
        position = None
        while True:
            status = await s.status()
            now = time.monotonic()
            heating = status["temperatures_c"]["nozzle_target"] == HOMING_NOZZLE_C
            if not status["idle"] or heating or status["position_mm"] != position:
                position, changed_at = status["position_mm"], now
            if now - changed_at >= self.homing_settle_seconds:
                return any(position.values()), status
            if now - started > self.homing_seconds:
                return False, status
            await asyncio.sleep(0.5)

    async def move(self, axis: str, distance_mm: float) -> dict[str, Any]:
        if abs(distance_mm) not in MOVE_STEPS_MM:
            raise PrinterError("Refused: distance must be ±0.1, ±1, ±10 or ±100 mm, the steps the printer supports.")
        async with self.session(exclusive=True) as s:
            status = await s.require_idle("move an axis")
            if not self._homed or not any(status["position_mm"].values()):
                raise PrinterError("Refused: the position is unknown. Call centauri_home_axes with axes=XYZ first.")
            key = axis.lower()
            target = status["position_mm"][key] + distance_mm
            # Homing ends outside the volume (Y 264.5), so moves back towards it are allowed.
            if (target < 0 and distance_mm < 0) or (target > BUILD_VOLUME_MM and distance_mm > 0):
                raise PrinterError(f"Refused: {axis} would reach {target:.1f} mm, outside 0-{BUILD_VOLUME_MM:g} mm.")
            await s.call(Cmd.MOVE_AXIS, {"Axis": axis, "Step": distance_mm})
            return self._outcome(*await s.wait_for(
                lambda st: abs(st["position_mm"][key] - target) < 0.06, max(self.confirm_seconds, 15)
            ))

    # --- files ------------------------------------------------------------

    async def rename_file(self, path: str, new_name: str) -> dict[str, Any]:
        stem = new_name.removesuffix(".gcode")
        if not stem or "/" in stem or stem.startswith("."):
            raise PrinterError("Refused: new_name must be a plain file name without '/'.")
        target = f"/local/{stem}.gcode"
        async with self.session(exclusive=True) as s:
            await s.require_idle("rename a file")
            await self._require_file(s, path)
            if target in {f["name"] for f in await self._files(s)}:
                raise PrinterError(f"Refused: {target} already exists.")
            # The firmware's own rename command moves the file but keeps listing the old name, so copy then delete.
            with tempfile.TemporaryDirectory() as folder:
                copy = Path(folder) / f"{stem}.gcode"
                await self._download(s.address, path, copy)
                await self._send_file(s.address, copy)
            await self._wait_until_listed(s, target)
            await s.call(Cmd.DELETE_FILES, {"FileList": [path]})
        return {"path": target}

    async def _download(self, address: str, path: str, target: Path) -> None:
        url = f"http://{address}:{self.http_port}{quote(path)}"
        try:
            async with httpx.AsyncClient(timeout=60, trust_env=False) as client, client.stream("GET", url) as answer:
                answer.raise_for_status()
                with target.open("wb") as f:
                    async for chunk in answer.aiter_bytes():
                        f.write(chunk)
        except httpx.HTTPError as exc:
            raise PrinterError(f"The download failed: {exc or type(exc).__name__}") from None

    async def delete_files(self, paths: list[str]) -> dict[str, Any]:
        if not paths:
            raise PrinterError("Give at least one file path.")
        async with self.session(exclusive=True) as s:
            await s.require_idle("delete files")
            for path in paths:
                await self._require_file(s, path)
            await s.call(Cmd.DELETE_FILES, {"FileList": paths})
            left = {f["name"] for f in await self._files(s)}.intersection(paths)
        if left:
            raise PrinterError(f"The printer did not delete: {', '.join(sorted(left))}")
        return {"deleted": paths}
