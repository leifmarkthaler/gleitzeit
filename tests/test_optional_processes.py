"""The processes that are not workers (the Redis monitor, the Loki exporter):
one that fails to start is reported and the server runs on - a bad argument
to the Redis monitor once stopped every service (2026-12-09)."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from gleitzeit.core.async_process_manager import AsyncServiceManager
from conftest import TEST_REDIS_URL


class Config:
    def __init__(self, values):
        self.values = values

    def get_value(self, key):
        return self.values.get(key)


def manager(config):
    m = AsyncServiceManager.__new__(AsyncServiceManager)        # without reading a config file
    m.config_manager = Config(config)
    m.config_file = Path("gleitzeit.yaml")                       # a Path - the cause of that stop
    m.redis_url = TEST_REDIS_URL
    m.smart_manager = None
    return m


@pytest.mark.asyncio
async def test_a_failing_optional_process_does_not_stop_the_server():
    m = manager({"logging": {"loki": {"enabled": True}}})
    m.start_loki_exporter = AsyncMock(side_effect=RuntimeError("no Loki"))
    m.start_redis_monitor = AsyncMock(side_effect=TypeError("expected str instance, PosixPath found"))
    result = await m.start_optional_processes()                  # raised before, and serve stopped all
    assert result["loki_exporter"].startswith("failed: no Loki")
    assert result["redis_monitor"].startswith("failed: expected str")


@pytest.mark.asyncio
async def test_the_monitor_is_on_by_default_and_can_be_turned_off():
    m = manager({})
    m.start_redis_monitor = AsyncMock()
    assert await m.start_optional_processes() == {"loki_exporter": "off", "redis_monitor": "started"}
    m = manager({"redis": {"monitoring": {"enabled": False}}})
    m.start_redis_monitor = AsyncMock()
    assert (await m.start_optional_processes())["redis_monitor"] == "off"
    m.start_redis_monitor.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_monitor_s_command_is_all_text():
    m = manager({})
    m.process_manager = type("PM", (), {})()
    m.process_manager.start_process = AsyncMock(return_value=None)
    await m.start_redis_monitor({"interval_seconds": 15, "keep_hours": 24})
    command = m.process_manager.start_process.await_args.kwargs["command"]
    assert all(isinstance(part, str) for part in command), command
    assert command[command.index("--config") + 1] == "gleitzeit.yaml"
    assert command[command.index("--interval") + 1] == "15"
