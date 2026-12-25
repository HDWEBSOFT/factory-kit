"""Hatchling build hook: bundle `web/dist` into the wheel only when present (allows headless remote installs)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        web_dist = Path(self.root) / "web" / "dist"
        if web_dist.is_dir():
            build_data["force_include"][str(web_dist)] = "factory_kit/web_dist"
