"""Every ErrorCode the code raises exists - a missing one fails when the error
is built, so the real message is lost ("Unexpected error: VALIDATION_FAILED")."""

import pathlib
import re

from gleitzeit.core.errors import ErrorCode

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "gleitzeit"


def test_error_codes_exist():
    missing = [f"{path.relative_to(SRC)}:{n}: ErrorCode.{code}"
               for path in SRC.rglob("*.py")
               for n, line in enumerate(path.read_text().splitlines(), 1)
               for code in re.findall(r"ErrorCode\.([A-Z_]+)", line)
               if code not in ErrorCode.__members__]
    assert not missing, "\n".join(missing)
