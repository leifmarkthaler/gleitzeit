"""The packaged default configuration keeps log lines as long as documented.

An installation without its own gleitzeit.yaml loads the packaged default
(`gleitzeit/config/gleitzeit.yaml.default`), and `gleitzeit docker init` writes
it as the setup's configuration. Its `logging.ttl` must be the retention the
documentation states and the code falls back to: debug 6 hours, info 48 hours,
warning 7 days, error 30 days (docs/features/logs.md, docs/configuration.md).
"""
from importlib import resources

import yaml

from gleitzeit.core.stateless_log_service import DEFAULT_TTL


def _packaged_ttl():
    text = resources.files("gleitzeit.config").joinpath("gleitzeit.yaml.default").read_text()
    return (yaml.safe_load(text).get("logging") or {}).get("ttl") or {}


def test_the_documented_retention_is_the_code_default():
    assert DEFAULT_TTL == {"debug": 6 * 3600, "info": 48 * 3600, "warning": 7 * 86400, "error": 30 * 86400}


def test_the_packaged_default_configuration_keeps_the_documented_retention():
    assert _packaged_ttl() == DEFAULT_TTL
