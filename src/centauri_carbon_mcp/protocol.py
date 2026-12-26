"""SDCP v3 vocabulary of the Centauri Carbon 1.

Every command and payload here is one the printer's own web interface sends
(firmware V1.4.49). Unknown commands or payload shapes can crash the whole
firmware and kill a running print, so nothing outside this list is ever sent.
"""

from enum import IntEnum
from typing import Any


class Cmd(IntEnum):
    STATUS = 0
    ATTRIBUTES = 1
    START_PRINT = 128
    PAUSE_PRINT = 129
    STOP_PRINT = 130
    RESUME_PRINT = 131
    LIST_FILES = 258
    DELETE_FILES = 259
    FILE_DETAIL = 260
    HISTORY = 320
    HISTORY_DETAIL = 321
    VIDEO = 386
    MOVE_AXIS = 401
    HOME_AXES = 402
    SET = 403


MACHINE_STATES = {
    0: "idle", 1: "printing", 2: "transferring_file", 3: "exposure_testing", 4: "self_check",
    5: "auto_leveling", 6: "resonance_testing", 7: "busy", 8: "checking_file", 9: "homing",
    10: "unloading_filament", 11: "pid_tuning",
}

PRINT_STATES = {
    0: "idle", 1: "homing", 5: "pausing", 6: "paused", 7: "stopping", 8: "stopped", 9: "completed",
    10: "checking_file", 11: "checking_printer", 12: "resuming", 13: "printing", 14: "error",
    15: "auto_leveling", 16: "preheating", 17: "resonance_testing", 18: "starting",
    19: "auto_leveling_done", 20: "preheating_done", 21: "homing_done", 22: "resonance_testing_done",
}

# Print states in which no job is using the machine.
FINISHED_PRINT_STATES = {"idle", "stopped", "completed", "error"}

SPEED_MODES = {"silent": 50, "balanced": 100, "sport": 130, "ludicrous": 160}
FANS = {"model": "ModelFan", "auxiliary": "AuxiliaryFan", "chamber": "BoxFan"}

MAX_NOZZLE_C = 300
MAX_BED_C = 110
BUILD_VOLUME_MM = 256.0


def parse_status(raw: dict[str, Any]) -> dict[str, Any]:
    """Turn a raw SDCP status into the compact form tools return."""
    info = raw.get("PrintInfo", {})
    machine = [MACHINE_STATES.get(code, f"unknown_{code}") for code in raw.get("CurrentStatus", [])]
    print_code = info.get("Status", 0)
    print_state = PRINT_STATES.get(print_code, f"unknown_{print_code}")
    idle = all(state == "idle" for state in machine) and print_state in FINISHED_PRINT_STATES

    status: dict[str, Any] = {
        "idle": idle,
        "machine_state": machine,
        "print_state": print_state,
        "temperatures_c": {
            "nozzle": round(raw.get("TempOfNozzle", 0), 1),
            "nozzle_target": raw.get("TempTargetNozzle", 0),
            "bed": round(raw.get("TempOfHotbed", 0), 1),
            "bed_target": raw.get("TempTargetHotbed", 0),
            "chamber": round(raw.get("TempOfBox", 0), 1),
        },
        "fans_percent": {name: raw.get("CurrentFanSpeed", {}).get(key, 0) for name, key in FANS.items()},
        "light_on": bool(raw.get("LightStatus", {}).get("SecondLight")),
        # "CurrenCoord" is the firmware's own spelling.
        "position_mm": dict(zip("xyz", (float(v) for v in raw.get("CurrenCoord", "0,0,0").split(",")))),
        "print": None,
        "warnings": [],
    }
    if info.get("Filename"):
        elapsed, total = info.get("CurrentTicks", 0), info.get("TotalTicks", 0)
        status["print"] = {
            "file": info["Filename"],
            "progress_percent": info.get("Progress", 0),
            "layer": info.get("CurrentLayer", 0),
            "total_layers": info.get("TotalLayer", 0),
            "elapsed_min": round(elapsed / 60, 1),
            "remaining_min": round(max(total - elapsed, 0) / 60, 1),
            "speed_percent": info.get("PrintSpeedPct", 100),
        }
    if idle and (raw.get("TempTargetNozzle") or raw.get("TempTargetHotbed")):
        status["warnings"].append(
            "Heaters are on while nothing is printing. Set both targets to 0 if this is not intended."
        )
    return status
