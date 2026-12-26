"""Slicing with the ElegooSlicer installed on this computer (macOS only), and G-code safety checks."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .protocol import MAX_BED_C, MAX_NOZZLE_C

APP = Path(os.environ.get("ELEGOO_SLICER_APP", "/Applications/ElegooSlicer.app"))
USER_DATA = Path.home() / "Library/Application Support/ElegooSlicer"
OUTPUT_DIR = Path.home() / "Library/Application Support/centauri-carbon-mcp/gcode"

PRINTER_MODEL = "Elegoo Centauri Carbon"
MACHINE = f"{PRINTER_MODEL} 0.4 nozzle"
MODEL_TYPES = {".stl", ".3mf", ".step", ".stp", ".obj"}
BED_TYPES = {"textured": "Textured PEI Plate", "smooth": "Cool Plate"}
KINDS = ("machine", "process", "filament")
SLICE_TIMEOUT_S = 600

_HEAT = re.compile(rb"^\s*(M104|M109|M140|M190)\b[^;\n]*?\bS(\d+(?:\.\d+)?)", re.M)
_HEAT_KLIPPER = re.compile(rb"^\s*SET_HEATER_TEMPERATURE\s[^;\n]*", re.M | re.I)
_SETTING = re.compile(r"^; (?:model |total )?([a-z_ ]+?(?: \[\w+\]| \(normal mode\))?) ?[=:] (.+)$")


class SlicerError(ToolError):
    """An anticipated slicing failure whose message the agent should read."""


# --- presets --------------------------------------------------------------


class Presets:
    """Slicer presets with inheritance resolved.

    The ElegooSlicer command line ignores a preset's "inherits" key and silently
    falls back to generic defaults (wrong bed temperature, speeds and flow), so
    presets are flattened here before being handed over.
    """

    def __init__(self) -> None:
        system = APP / "Contents/Resources/profiles"
        if not system.is_dir():
            raise SlicerError(
                f"ElegooSlicer is not installed at {APP}. Slicing works on macOS only: elsewhere, slice the model "
                "yourself for the Centauri Carbon and give the .gcode file to centauri_upload_file."
            )
        self._raw: dict[tuple[str, str], dict[str, Any]] = {}
        self.user_names: set[str] = set()
        roots = [system / "OrcaFilamentLibrary", system / "Elegoo", *sorted((USER_DATA / "user").glob("*/"))]
        for root in roots:
            for kind in KINDS:
                for path in (root / kind).rglob("*.json"):
                    try:
                        preset = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if name := preset.get("name"):
                        self._raw[kind, name] = preset
                        if USER_DATA in path.parents:
                            self.user_names.add(name)

    def flatten(self, kind: str, name: str) -> dict[str, Any]:
        if (kind, name) not in self._raw:
            raise SlicerError(f"Unknown {kind} preset {name!r}. Use a name from centauri_list_slicer_presets.")
        preset = self._raw[kind, name]
        parent = preset.get("inherits")
        return {**(self.flatten(kind, parent) if parent else {}), **preset}

    def compatible(self, kind: str) -> list[str]:
        """Selectable presets for this printer, the user's own first."""
        names = []
        for (preset_kind, name), raw in self._raw.items():
            if preset_kind != kind or (name not in self.user_names and raw.get("instantiation") != "true"):
                continue
            try:
                if MACHINE in self.flatten(kind, name).get("compatible_printers", []):
                    names.append(name)
            except SlicerError:
                continue  # Its parent is missing: the slicer could not use it either.
        return sorted(names, key=lambda n: (n not in self.user_names, n))

    def current(self) -> dict[str, str]:
        """The presets last selected for this printer in ElegooSlicer."""
        chosen = {"filament": "Elegoo PLA @ECC", "process": "0.20mm Standard @Elegoo CC 0.4 nozzle"}
        try:
            text = (USER_DATA / "ElegooSlicer.conf").read_text(encoding="utf-8")
            config, _ = json.JSONDecoder().raw_decode(text)
        except (OSError, ValueError):
            return chosen
        for entry in config.get("elegoo_presets", []):
            if entry.get("machine") == MACHINE:
                chosen |= {k: entry[k] for k in chosen if (k, entry.get(k)) in self._raw}
        return chosen


def list_presets() -> dict[str, Any]:
    presets = Presets()
    return {
        "default": presets.current(),
        "filaments": presets.compatible("filament"),
        "processes": presets.compatible("process"),
    }


# --- G-code ---------------------------------------------------------------


def check_gcode(path: Path) -> dict[str, Any]:
    """Refuse G-code made for another printer or hotter than the limits. Returns its summary."""
    content = path.read_bytes()
    summary = _read_settings(content)
    model = summary.get("printer_model")
    if model != PRINTER_MODEL:
        raise SlicerError(
            f"Refused: {path.name} was sliced for {model or 'an unknown printer'}, not for {PRINTER_MODEL}. "
            "Slice the model again with centauri_slice_model."
        )
    nozzle, bed = [0.0], [0.0]
    for command, value in _HEAT.findall(content):
        (nozzle if command in (b"M104", b"M109") else bed).append(float(value))
    for line in _HEAT_KLIPPER.findall(content):
        if target := re.search(rb"TARGET=(\d+(?:\.\d+)?)", line, re.I):
            (bed if b"bed" in line.lower() else nozzle).append(float(target[1]))
    if max(nozzle) > MAX_NOZZLE_C or max(bed) > MAX_BED_C:
        raise SlicerError(
            f"Refused: {path.name} heats to {max(nozzle):g} °C (nozzle) and {max(bed):g} °C (bed). "
            f"The limits are {MAX_NOZZLE_C} and {MAX_BED_C} °C."
        )
    return {
        "max_nozzle_c": max(nozzle),
        "max_bed_c": max(bed),
        "estimated_time": summary.get("estimated printing time (normal mode)"),
        "filament_g": summary.get("filament used [g]"),
        "layers": summary.get("layer number"),
        "bed_type": summary.get("curr_bed_type"),
        "filament_type": summary.get("filament_type"),
    }


def _read_settings(content: bytes) -> dict[str, str]:
    """Read the "; key = value" comments the slicer writes at both ends of the file."""
    window = 256 * 1024
    ends = content if len(content) <= 2 * window else content[:window] + b"\n" + content[-window:]
    settings = {}
    for line in ends.decode("utf-8", "replace").splitlines():
        if match := _SETTING.match(line):
            settings[match[1]] = match[2].strip()
    return settings


# --- slicing --------------------------------------------------------------


def slice_model(
    model_path: str,
    filament: str | None = None,
    process: str | None = None,
    plate_side: str = "textured",
    supports: bool | None = None,
    infill_percent: int | None = None,
    copies: int = 1,
    scale: float = 1.0,
    auto_orient: bool = False,
) -> dict[str, Any]:
    source = Path(model_path).expanduser().resolve()
    if source.suffix.lower() not in MODEL_TYPES or not source.is_file():
        raise SlicerError(f"Not an existing model file ({', '.join(sorted(MODEL_TYPES))}): {source}")

    if copies > 1 and source.suffix.lower() == ".3mf":
        raise SlicerError("copies only works with STL, STEP and OBJ files: a 3MF file already describes its plates.")

    presets = Presets()
    current = presets.current()
    names = {"machine": MACHINE, "process": process or current["process"], "filament": filament or current["filament"]}
    for kind in ("process", "filament"):
        if names[kind] not in presets.compatible(kind):
            raise SlicerError(f"{names[kind]!r} is not a {kind} preset for this printer. "
                              "Use a name from centauri_list_slicer_presets.")
    settings = {kind: presets.flatten(kind, name) for kind, name in names.items()}
    for preset in settings.values():
        preset |= {"inherits": "", "from": "system"}
    if supports is not None:
        settings["process"]["enable_support"] = str(int(supports))
    if infill_percent is not None:
        settings["process"]["sparse_infill_density"] = f"{infill_percent}%"

    with tempfile.TemporaryDirectory(prefix="centauri-slice-") as tmp:
        work = Path(tmp)
        for kind, preset in settings.items():
            preset["type"] = kind
            (work / f"{kind}.json").write_text(json.dumps(preset), encoding="utf-8")
        output = work / "out"
        output.mkdir()
        command = [
            str(APP / "Contents/MacOS/ElegooSlicer"),
            "--debug", "2",
            "--datadir", str(work / "data"),
            "--load-settings", f"{work / 'machine.json'};{work / 'process.json'}",
            "--load-filaments", str(work / "filament.json"),
            "--curr-bed-type", BED_TYPES[plate_side],
            "--arrange", "1",
            "--orient", str(int(auto_orient)),
            "--scale", str(scale),
            "--slice", "0",
            "--outputdir", str(output),
            *[str(source)] * copies,
        ]
        try:
            run = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                 cwd=work, timeout=SLICE_TIMEOUT_S, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise SlicerError(f"Slicing took more than {SLICE_TIMEOUT_S // 60} min and was cancelled.") from None
        plates = sorted(output.glob("*.gcode"))
        if run.returncode or not plates:
            log = (run.stdout + run.stderr).splitlines()
            errors = [line.split("]")[-1].strip() for line in log if "[error]" in line or "[fatal]" in line]
            detail = "; ".join(errors[-4:]) or "no message"
            if copies > 1:
                detail += ". The copies may not fit on one plate: try fewer"
            raise SlicerError(f"ElegooSlicer could not slice {source.name} (exit code {run.returncode}): {detail}")

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^\w.-]+", "_", source.stem).strip("._") or "model"
        results = []
        for number, plate in enumerate(plates, 1):
            summary = check_gcode(plate)
            target = OUTPUT_DIR / (f"{stem}.gcode" if len(plates) == 1 else f"{stem}_plate{number}.gcode")
            target.write_bytes(plate.read_bytes())
            results.append({"gcode_path": str(target), **summary})
    return {"presets": {k: names[k] for k in ("process", "filament")}, "plates": results}
