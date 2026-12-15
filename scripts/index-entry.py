#!/usr/bin/env python3
"""Print the anotherme-plugins catalog entry for this app at one image digest.

Usage: scripts/index-entry.py sha256:<64 hex> [image repository]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

DEFAULT_REPOSITORY = "ghcr.io/matousvavra/anotherme-app-diary"


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    digest = sys.argv[1]
    repository = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_REPOSITORY
    plugin = json.loads((Path(__file__).resolve().parent.parent / "plugin.json").read_text())
    entry = {**plugin, "image": f"{repository}@{digest}", "digest": digest}
    print(json.dumps(entry, indent=2))


if __name__ == "__main__":
    main()
