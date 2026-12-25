"""Shared CLI package facade (`factory_kit.cli:main`)."""

from __future__ import annotations

from factory_kit.cli.common import parse_bool_flag
from factory_kit.cli.parser import DISPATCH, build_parser, main

__all__ = ["DISPATCH", "build_parser", "main", "parse_bool_flag"]
