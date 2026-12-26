import re

import pytest

from centauri_carbon_mcp import slicer
from centauri_carbon_mcp.slicer import SlicerError, check_gcode, slice_model

needs_slicer = pytest.mark.skipif(not slicer.APP.is_dir(), reason="ElegooSlicer is not installed")

CUBE_VERTICES = [(0, 0, 0), (20, 0, 0), (20, 20, 0), (0, 20, 0), (0, 0, 20), (20, 0, 20), (20, 20, 20), (0, 20, 20)]
CUBE_FACES = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5), (2, 3, 7),
              (2, 7, 6), (3, 0, 4), (3, 4, 7)]


@pytest.fixture
def cube(tmp_path, monkeypatch):
    monkeypatch.setattr(slicer, "OUTPUT_DIR", tmp_path / "gcode")
    facets = "".join(
        "facet normal 0 0 0\nouter loop\n" + "".join("vertex %g %g %g\n" % CUBE_VERTICES[i] for i in face)
        + "endloop\nendfacet\n" for face in CUBE_FACES)
    path = tmp_path / "My cube é.stl"
    path.write_text(f"solid c\n{facets}endsolid c\n")
    return path


def gcode(tmp_path, body, model="Elegoo Centauri Carbon"):
    path = tmp_path / "x.gcode"
    path.write_text(f"{body}\n; printer_model = {model}\n")
    return path


@pytest.mark.parametrize("model", ["Bambu Lab A1 mini", "Elegoo Centauri Carbon 2"])
def test_gcode_for_another_printer_is_refused(tmp_path, model):
    with pytest.raises(SlicerError, match="was sliced for"):
        check_gcode(gcode(tmp_path, "M104 S210", model))


def test_gcode_without_a_printer_is_refused(tmp_path):
    path = tmp_path / "x.gcode"
    path.write_text("M104 S210\n")
    with pytest.raises(SlicerError, match="unknown printer"):
        check_gcode(path)


@pytest.mark.parametrize("line", [
    "M104 S350", "M109 T0 S301", "M140 S111", "  M190 S120",
    "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=350", "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=120"])
def test_gcode_hotter_than_the_limits_is_refused(tmp_path, line):
    with pytest.raises(SlicerError, match="limits"):
        check_gcode(gcode(tmp_path, f"M104 S210\n{line}\nG1 X1"))


def test_comments_are_not_heat_commands(tmp_path):
    assert check_gcode(gcode(tmp_path, "; M104 S999\nG1 X1 ; M104 S999\nM104 S210"))["max_nozzle_c"] == 210


def test_wrong_model_file(tmp_path):
    with pytest.raises(SlicerError, match="Not an existing model"):
        slice_model(str(tmp_path / "nope.stl"))


@needs_slicer
def test_presets_belong_to_this_printer():
    presets = slicer.list_presets()
    assert "Elegoo PLA @ECC" in presets["filaments"] and "0.20mm Standard @Elegoo CC 0.4 nozzle" in presets["processes"]
    assert not [n for n in presets["filaments"] + presets["processes"] if "BBL" in n or "0.8 nozzle" in n]
    assert presets["default"]["filament"] in presets["filaments"]
    assert presets["default"]["process"] in presets["processes"]


@needs_slicer
def test_slice_uses_fully_resolved_presets(cube):
    result = slice_model(str(cube), "Elegoo PLA @ECC", "0.20mm Standard @Elegoo CC 0.4 nozzle")
    plate, = result["plates"]
    assert (plate["max_nozzle_c"], plate["max_bed_c"], plate["bed_type"]) == (210, 60, "Textured PEI Plate")
    assert plate["filament_type"] == "PLA" and 3 < float(plate["filament_g"]) < 5
    minutes = int(re.match(r"(\d+)m", plate["estimated_time"])[1])
    assert 7 <= minutes <= 10, "unresolved presets give about 17 min"


@needs_slicer
def test_slice_options(cube):
    base = slice_model(str(cube), "Elegoo PETG @ECC", infill_percent=15, supports=False)["plates"][0]
    more = slice_model(str(cube), "Elegoo PETG @ECC", infill_percent=15, supports=False, copies=3)["plates"][0]
    assert base["filament_type"] == "PETG"
    assert float(more["filament_g"]) > 2.5 * float(base["filament_g"])


@needs_slicer
def test_slice_errors_are_explained(cube):
    with pytest.raises(SlicerError, match="not a filament preset"):
        slice_model(str(cube), filament="Bambu PLA Basic @BBL A1M")
    with pytest.raises(SlicerError, match="could not slice"):
        slice_model(str(cube), scale=50)
    with pytest.raises(SlicerError, match="try fewer"):
        slice_model(str(cube), scale=3, copies=20)
