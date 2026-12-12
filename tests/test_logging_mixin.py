"""LoggingMixin logged through get_log_collector(), defined nowhere: every
call to its file-log path raised NameError."""

import logging

from gleitzeit.core.logging_mixin import LoggingMixin, LogLevel


class Component(LoggingMixin):
    pass


async def test_logging_reaches_standard_logging(caplog):
    c = Component()
    with caplog.at_level(logging.DEBUG):
        await c._log(LogLevel.INFO, "Component.op", {"k": "v"})
    assert any("Component.op" in r.getMessage() for r in caplog.records)
