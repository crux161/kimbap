#!/usr/bin/env python3
"""Check every requested Kconfig value after Kbuild resolves dependencies."""

import re
import sys
from pathlib import Path


def options(path):
    values = {}
    for line in path.read_text().splitlines():
        enabled = re.fullmatch(r"(CONFIG_\w+)=(.+)", line)
        disabled = re.fullmatch(r"# (CONFIG_\w+) is not set", line)
        if enabled:
            values[enabled[1]] = enabled[2]
        elif disabled:
            values[disabled[1]] = "n"
    return values


requested, resolved = map(Path, sys.argv[1:])
actual = options(resolved)
errors = [
    f"{name}: requested {value}, resolved {actual.get(name, 'unavailable')}"
    for name, value in options(requested).items()
    if actual.get(name, "n") != value
]
if errors:
    sys.exit("\n".join(errors))
