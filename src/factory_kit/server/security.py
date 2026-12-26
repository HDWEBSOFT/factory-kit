"""Local-only mutation guards, CSRF verification, and static asset discovery."""

from __future__ import annotations

import hmac
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request

_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})


def _server_attr(name: str, fallback: Any) -> Any:
    """Resolve an attribute via the top-level `factory_kit.server` package if loaded.

    Preserves compatibility with tests that monkeypatch `factory_kit.server.<fn>`.
    """
    pkg = sys.modules.get("factory_kit.server")
    if pkg is not None:
        return getattr(pkg, name, fallback)
    return fallback


def _is_local_host(raw_host: str | None) -> bool:
    if not raw_host:
        return False
    host_only = raw_host.strip().lower()
    if host_only.startswith("["):
        end = host_only.find("]")
        host_only = host_only[1:end] if end != -1 else host_only
    elif ":" in host_only:
        host_only = host_only.split(":", 1)[0]
    return host_only in _ALLOWED_LOCAL_HOSTS


def _is_local_origin(raw_origin: str | None) -> bool:
    if not raw_origin:
        return True
    parsed = urlparse(raw_origin)
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.hostname or "").lower() in _ALLOWED_LOCAL_HOSTS


def _enforce_local_mutation(request: Request, expected_token: str) -> None:
    if not _is_local_host(request.headers.get("host")):
        raise HTTPException(status_code=403, detail="Disallowed Host header for local agent control")
    origin = request.headers.get("origin")
    if origin and not _is_local_origin(origin):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    provided = request.headers.get("x-factory-token") or ""
    if not provided or not hmac.compare_digest(provided, expected_token):
        raise HTTPException(status_code=403, detail="Missing or invalid X-Factory-Token")


def _resolve_web_dist() -> Path | None:
    env_dist = os.environ.get("FACTORY_KIT_WEB_DIST")
    if env_dist:
        p = Path(env_dist).expanduser().resolve()
        if p.exists():
            return p
    pkg_root = Path(__file__).resolve().parents[1]
    pkg_dist = pkg_root / "web_dist"
    if pkg_dist.exists():
        return pkg_dist
    repo_dist = Path(__file__).resolve().parents[3] / "web" / "dist"
    if repo_dist.exists():
        return repo_dist
    return None
