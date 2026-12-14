"""
M9-6 / M9-20 (MT-2): the 0.5.9 changelog lists every known limitation that
stays for 0.5.10 - GPT-31 to GPT-37, F3, cancelling, idempotent submit and
replay, and F2, F5, F6, F7, GPT-42 and F8 to F11 - under "targeted for 0.5.10".
"""

import re
from pathlib import Path

import pytest

CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"


def _limitations():
    text = CHANGELOG.read_text()
    release = text.split("\n## 0.5.9", 1)[1].split("\n## ", 1)[0]
    assert "**Known limitations, targeted for 0.5.10**" in release
    return release.split("**Known limitations, targeted for 0.5.10**", 1)[1]


@pytest.mark.parametrize("item", ["GPT-31", "GPT-32 to GPT-36", "GPT-37", "F3", "Cancelling",
                                  "Submit and replay are not idempotent",
                                  "F2", "F5", "F6", "F7", "GPT-42", "F8", "F9", "F10", "F11"])
def test_a_known_limitation_is_listed_for_0_5_10(item):
    items = re.findall(r"^- (.+?)(?=^- |\Z)", _limitations(), re.S | re.M)
    assert any(i.startswith(item + ":") or i.startswith(item + " ") for i in items), item
