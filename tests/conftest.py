import pytest
from fake_printer import FakePrinter

from centauri_carbon_mcp.printer import Printer


@pytest.fixture
async def fake():
    async with FakePrinter().run() as running:
        yield running
        assert running.crashed is None, f"The firmware would have crashed on {running.crashed}"


@pytest.fixture
async def printer(fake):
    return Printer(host="127.0.0.1", **fake.ports, timeout=2, confirm_seconds=1.5, camera_warmup=0.1,
                   camera_idle_seconds=0.3, homing_seconds=5, homing_settle_seconds=0.6)
