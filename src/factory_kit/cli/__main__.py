"""Allow `python -m factory_kit.cli ...` execution."""

from __future__ import annotations

from factory_kit.cli.parser import main

if __name__ == "__main__":
    raise SystemExit(main())
