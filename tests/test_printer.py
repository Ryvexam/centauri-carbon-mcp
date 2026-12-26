import asyncio
import errno

import pytest
from fake_printer import EXISTING, JPEG, FakePrinter

from centauri_carbon_mcp.printer import UPLOAD_CHUNK, Printer, PrinterError

GCODE = b"; printer_model = Elegoo Centauri Carbon\nM104 S210\nM140 S60\n"


@pytest.fixture
def gcode(tmp_path):
    path = tmp_path / "part.gcode"
    path.write_bytes(GCODE)
    return path


async def ready_to_print(printer):
    await printer.snapshot()
    return {"path": EXISTING, "plate_is_clear": True, "bed_leveling": True, "timelapse": False, "plate_side": "textured"}


# --- reading ---


async def test_status_of_a_running_print(fake, printer):
    fake.print_job(13)
    status = await printer.get_status()
    assert not status["idle"] and status["print_state"] == "printing"
    assert status["print"] == {"file": EXISTING, "progress_percent": 25, "layer": 25, "total_layers": 100,
                               "elapsed_min": 10.0, "remaining_min": 30.0, "speed_percent": 100}


async def test_status_warns_about_forgotten_heat(fake, printer):
    fake.status["TempTargetNozzle"] = 200
    assert "Heaters are on" in (await printer.get_status())["warnings"][0]


async def test_info_files_and_history(fake, printer):
    assert (await printer.get_info())["free_storage_mb"] == 6000
    assert [f["path"] for f in await printer.list_files()] == [EXISTING]
    assert (await printer.file_info(EXISTING))["estimated_min"] == 20.5
    assert (await printer.history(5))[0] | {"started": ""} == {
        "file": EXISTING, "started": "", "duration_min": 60.0, "result": "completed", "layers_printed": 100}
    fake.history = []
    assert await printer.history(5) == []


async def test_unknown_file_is_never_sent_to_the_printer(fake, printer):
    with pytest.raises(PrinterError, match="No file"):
        await printer.file_info("/local/nope.gcode")
    assert fake.sent(260) == []


# --- camera ---


async def test_snapshot_lights_the_chamber_then_restores_it(fake, printer):
    assert await printer.snapshot() == JPEG
    assert [d["LightStatus"]["SecondLight"] for d in fake.sent(403)] == [1, 0]


async def test_snapshot_leaves_a_lit_chamber_alone(fake, printer):
    fake.status["LightStatus"]["SecondLight"] = 1
    await printer.snapshot()
    assert fake.sent(403) == []


async def test_viewers_share_one_stream_which_closes_when_unused(fake, printer):
    views = await asyncio.gather(*(printer.live() for _ in range(8)))
    assert all(v["picture"] and v["status"]["idle"] for v in views)
    assert fake.camera_connections == 1 and fake.sent(386) == [{"Enable": 1}]
    await asyncio.sleep(0.8)
    assert fake.camera_connections == 0 and fake.sent(386) == [{"Enable": 1}, {"Enable": 0}]
    assert (await printer.live())["picture"], "the stream must reopen on demand"


async def test_live_view_shows_a_change_at_once(fake, printer):
    assert not (await printer.live())["status"]["light_on"]
    await printer.set_light(True)
    assert (await printer.live())["status"]["light_on"]


async def test_live_view_survives_a_dead_camera(fake, printer):
    printer.camera_port = 1
    view = await printer.live()
    assert view["picture"] is None and view["camera_error"] and view["status"]["idle"]


# --- printing ---


async def test_start_print_sends_the_exact_payload(fake, printer):
    result = await printer.start_print(**await ready_to_print(printer))
    assert result["confirmed"] and result["status"]["print_state"] == "preheating"
    assert fake.sent(128) == [{"Filename": EXISTING, "StartLayer": 0, "Calibration_switch": 1, "PrintPlatformType": 0,
                               "Tlp_Switch": 0, "slot_map": []}]


async def test_start_print_refusals(fake, printer):
    job = {"path": EXISTING, "plate_is_clear": True, "bed_leveling": True, "timelapse": False, "plate_side": "textured"}
    with pytest.raises(PrinterError, match="centauri_snapshot"):
        await printer.start_print(**job)
    await printer.snapshot()
    with pytest.raises(PrinterError, match="plate must be empty"):
        await printer.start_print(**job | {"plate_is_clear": False})
    with pytest.raises(PrinterError, match="No file"):
        await printer.start_print(**job | {"path": "/local/nope.gcode"})
    fake.print_job(13)
    with pytest.raises(PrinterError, match="busy"):
        await printer.start_print(**job)
    assert fake.sent(128) == []


async def test_a_picture_allows_only_one_start_and_expires(fake, printer, monkeypatch):
    job = await ready_to_print(printer)
    printer._snapshot_at -= 601
    with pytest.raises(PrinterError, match="centauri_snapshot"):
        await printer.start_print(**job)
    await printer.snapshot()
    await printer.start_print(**job)
    fake.print_job(9)
    with pytest.raises(PrinterError, match="centauri_snapshot"):
        await printer.start_print(**job)


async def test_pause_resume_speed_stop(fake, printer):
    fake.print_job(13)
    assert (await printer.pause())["status"]["print_state"] == "paused"
    assert (await printer.resume())["status"]["print_state"] == "printing"
    assert (await printer.set_speed("sport"))["status"]["print"]["speed_percent"] == 130
    assert (await printer.stop())["status"]["print_state"] == "stopped"


@pytest.mark.parametrize("action", ["pause", "resume", "stop"])
async def test_job_commands_are_refused_when_idle(fake, printer, action):
    with pytest.raises(PrinterError):
        await getattr(printer, action)()
    assert not {129, 130, 131} & {code for code, _ in fake.commands}


async def test_pushed_status_messages_are_not_mistaken_for_the_current_one(fake, printer):
    fake.pushed = [fake.status | {"TempOfNozzle": 250.0}]
    assert (await printer.get_status())["temperatures_c"]["nozzle"] == 21.0


async def test_blocked_local_network_is_explained(monkeypatch):
    def blocked(*_):
        raise OSError(errno.EHOSTUNREACH, "No route to host")
    monkeypatch.setattr("socket.socket.sendto", blocked)
    with pytest.raises(PrinterError, match="Local Network"):
        await Printer().get_status()


async def test_stop_does_not_wait_for_a_long_command(fake, printer):
    homing = asyncio.create_task(printer.home("XYZ"))
    await asyncio.sleep(0.2)
    fake.print_job(13)
    result = await asyncio.wait_for(printer.stop(), 0.5)
    assert result["status"]["print_state"] == "stopped"
    await homing


# --- settings and motion ---


async def test_settings_send_exact_payloads(fake, printer):
    assert (await printer.set_light(True))["confirmed"]
    assert (await printer.set_temperature(200, 60))["confirmed"]
    fake.status["CurrentFanSpeed"]["BoxFan"] = 30
    assert (await printer.set_fans(model=50, auxiliary=None, chamber=None))["confirmed"]
    assert fake.sent(403) == [
        {"LightStatus": {"SecondLight": 1, "RgbLight": [0, 0, 0]}}, {"TempTargetNozzle": 200}, {"TempTargetHotbed": 60},
        {"TargetFanSpeed": {"ModelFan": 50, "AuxiliaryFan": 0, "BoxFan": 30}}]


@pytest.mark.parametrize("nozzle, bed", [(301, None), (-1, None), (None, 111), (200, 111), (None, None)])
async def test_unsafe_temperatures_are_refused(fake, printer, nozzle, bed):
    with pytest.raises(PrinterError):
        await printer.set_temperature(nozzle, bed)
    assert fake.commands == []


async def test_unconfirmed_change_is_reported(fake, printer):
    fake._apply = lambda cmd, data: {}
    result = await printer.set_light(True)
    assert result["confirmed"] is False and "does not show" in result["status"]["warnings"][0]


async def test_move_needs_homing_and_stays_inside_the_volume(fake, printer):
    with pytest.raises(PrinterError, match="centauri_home_axes"):
        await printer.move("X", 10)
    homed = await printer.home("XYZ")
    assert homed["confirmed"] and not fake.homing and homed["status"]["temperatures_c"]["nozzle_target"] == 0
    assert (await printer.move("X", 10))["status"]["position_mm"]["x"] == 212
    with pytest.raises(PrinterError, match="outside"):
        await printer.move("Y", 1)
    assert (await printer.move("Y", -1))["status"]["position_mm"]["y"] == 263.5
    with pytest.raises(PrinterError, match="outside"):
        await printer.move("Z", -100)
    with pytest.raises(PrinterError, match="distance"):
        await printer.move("X", 25)
    assert fake.sent(401) == [{"Axis": "X", "Step": 10}, {"Axis": "Y", "Step": -1}]


async def test_move_is_refused_after_a_restart_of_the_printer(fake, printer):
    await printer.home("XYZ")
    fake.status["CurrenCoord"] = "0.00,0.00,0.00"
    with pytest.raises(PrinterError, match="centauri_home_axes"):
        await printer.move("X", 10)


async def test_homing_that_never_ends_is_not_confirmed(fake, printer, monkeypatch):
    monkeypatch.setattr(printer, "homing_seconds", 1.0)
    assert not (await printer.home("XYZ"))["confirmed"]
    with pytest.raises(PrinterError, match="centauri_home_axes"):
        await printer.move("X", 10)


async def test_everything_risky_is_refused_during_a_print(fake, printer, gcode):
    await printer.home("XYZ")
    fake.print_job(13)
    for action in (printer.home("XYZ"), printer.move("X", 10), printer.upload(str(gcode)),
                   printer.rename_file(EXISTING, "b"), printer.delete_files([EXISTING])):
        with pytest.raises(PrinterError, match="busy"):
            await action
    assert fake.files == {EXISTING: 1000}


# --- files ---


async def test_upload_in_chunks(fake, printer, gcode):
    gcode.write_bytes(GCODE + b"G1 X1\n" * (UPLOAD_CHUNK // 4))
    result = await printer.upload(str(gcode))
    assert result["path"] == "/local/part.gcode" and result["max_nozzle_c"] == 210
    assert fake.files["/local/part.gcode"] == gcode.stat().st_size > UPLOAD_CHUNK
    with pytest.raises(PrinterError, match="already exists"):
        await printer.upload(str(gcode))
    await printer.upload(str(gcode), overwrite=True)


async def test_upload_the_printer_does_not_list(fake, printer, gcode, monkeypatch):
    monkeypatch.setattr("centauri_carbon_mcp.printer.LISTING_GRACE_S", 0.5)
    fake.rejects_files = True
    with pytest.raises(PrinterError, match="did not accept"):
        await printer.upload(str(gcode))


async def test_upload_accepts_only_gcode(fake, printer, tmp_path):
    secret = tmp_path / "id_rsa"
    secret.write_text("secret")
    with pytest.raises(PrinterError, match=r"\.gcode"):
        await printer.upload(str(secret))


async def test_failed_rename_keeps_the_original(fake, printer, monkeypatch):
    monkeypatch.setattr("centauri_carbon_mcp.printer.LISTING_GRACE_S", 0.5)
    fake.rejects_files = True
    with pytest.raises(PrinterError, match="did not accept"):
        await printer.rename_file(EXISTING, "new name")
    assert fake.files == {EXISTING: 1000}


async def test_rename_a_name_with_accents_and_symbols(fake, printer):
    name = "/local/Pièce #1 50% (été).gcode"
    fake.files = {name: 500}
    await printer.rename_file(name, "Pièce 2 & fin")
    assert fake.files == {"/local/Pièce 2 & fin.gcode": 500}


async def test_file_renamed_from_the_printer_interface_is_not_printable(fake, printer):
    fake.ghosts = {"/local/old name.gcode": 1000}
    await printer.snapshot()
    with pytest.raises(PrinterError, match="no longer exists"):
        await printer.start_print("/local/old name.gcode", True, True, False, "textured")
    assert not fake.sent(128)


async def test_rename_and_delete(fake, printer):
    assert await printer.rename_file(EXISTING, "new name") == {"path": "/local/new name.gcode"}
    assert fake.files == {"/local/new name.gcode": 1000}
    with pytest.raises(PrinterError):
        await printer.rename_file("/local/new name.gcode", "../evil")
    with pytest.raises(PrinterError, match="No file"):
        await printer.delete_files(["/local/new name.gcode", "/local/nope.gcode"])
    assert len(fake.files) == 1
    await printer.delete_files(["/local/new name.gcode"])
    assert fake.files == {}


# --- connection ---


async def test_refusal_and_dropped_connection_are_explained(fake, printer):
    fake.ack = 3
    with pytest.raises(PrinterError, match="refused SET .error code 3"):
        await printer.set_light(True)
    fake.ack, fake.drop_next_command = 0, True
    with pytest.raises(PrinterError, match="closed the connection"):
        await printer.set_light(True)
    assert (await printer.set_light(True))["confirmed"]


async def test_printer_is_found_again_after_an_address_change(printer):
    await printer.get_status()
    printer._found["MainboardIP"] = "127.0.0.2"
    printer.timeout = 0.5
    assert (await printer.get_status())["idle"]
    assert printer._found["MainboardIP"] == "127.0.0.1"


async def test_absent_printer_is_explained():
    async with FakePrinter().run() as fake:
        ports = fake.ports
    with pytest.raises(PrinterError, match="answers at 127.0.0.1, the address set in CENTAURI_HOST"):
        await Printer(host="127.0.0.1", **ports).get_status()


async def test_no_printer_on_the_network_is_explained(monkeypatch):
    monkeypatch.setattr("socket.socket.sendto", lambda *_: 0)
    with pytest.raises(PrinterError, match="No Centauri Carbon found on the network"):
        await Printer().get_status()


async def test_asking_for_the_current_light_does_not_toggle_it(fake, printer):
    for on in (False, True, True, False, False):
        result = await printer.set_light(on)
        assert result["confirmed"] and result["status"]["light_on"] is on
