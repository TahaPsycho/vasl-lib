"""Fail when the package version and the release tag disagree.

Usage: python scripts/check_version.py v0.3.0
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: check_version.py <tag>", file=sys.stderr)
        return 2
    tag = sys.argv[1].lstrip("v")
    config = (ROOT / "vasl" / "config.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', config)
    if not match:
        print("__version__ not found in vasl/config.py", file=sys.stderr)
        return 1
    version = match.group(1)
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project_version = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    if not project_version or project_version.group(1) != version:
        print(
            "pyproject.toml version does not match vasl/config.py "
            f"({project_version.group(1) if project_version else None} != {version})",
            file=sys.stderr,
        )
        return 1
    if version != tag:
        print(f"tag {sys.argv[1]} does not match version {version}", file=sys.stderr)
        return 1
    print(f"version ok: {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
