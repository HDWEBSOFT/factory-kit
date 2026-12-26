"""Remote machine transport helpers over herdr-core (`hc machine`, `hc exec`, `hc file`)."""

from __future__ import annotations

import base64
import secrets
from typing import Any

from factory_kit.adapters.herdr.core import (
    HerdrError,
    _extract_error_message,
    _parse_json_output,
    _pkg_attr,
    _require_hc_backend,
    _run_herdr,
)

REMOTE_CHUNK_BYTES: int = 2 * 1024 * 1024  # 2 MiB raw (~2.67 MiB base64, safely under hc's 8 MB RPC cap)


def list_machines(*, timeout: float = 5.0) -> list[dict[str, Any]]:
    """Return configured remote machines from `hc machine ls`."""
    _require_hc_backend()
    _k, proc = _run_herdr(["machine", "ls"], timeout=timeout)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(msg, code=code, status_code=502)
    parsed = _parse_json_output(proc.stdout)
    raw_items: list[Any] = []
    if isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict):
        for key in ("machines", "items", "result"):
            cand = parsed.get(key)
            if isinstance(cand, list):
                raw_items = cand
                break
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            continue
        status = str(item.get("status") or item.get("state") or "unknown").strip().lower()
        online = status in ("connected", "online", "ready", "ok", "live", "up") or bool(item.get("connected", False))
        if status in ("needs_login", "disconnected", "offline", "error", "failed", "down"):
            online = False
        out.append(
            {
                "name": name,
                "status": status,
                "online": online,
                "keeps_running_after_logout": item.get("keeps_running_after_logout"),
                "raw": item,
            }
        )
    return out


def get_machine_status(machine: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Check whether a named remote machine is configured in `hc` and currently online."""
    machines = _pkg_attr("list_machines", list_machines)(timeout=timeout)
    for item in machines:
        if item["name"] == machine:
            return {
                "name": machine,
                "configured": True,
                "online": bool(item["online"]),
                "status": item["status"],
                "raw": item["raw"],
            }
    return {
        "name": machine,
        "configured": False,
        "online": False,
        "status": "not_configured",
        "raw": None,
    }


def exec_remote(
    machine: str,
    cmd: list[str] | str,
    *,
    cwd: str | None = None,
    stdin_text: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run a short bounded command on a remote machine via `hc exec --on <machine>`."""
    _require_hc_backend()
    clamped_timeout = max(5, min(600, int(timeout)))
    args = ["exec", "--on", machine, "--timeout", str(clamped_timeout)]
    if cwd:
        args.extend(["--cwd", str(cwd)])
    if stdin_text is not None:
        args.append("-i")
    args.append("--")
    if isinstance(cmd, str):
        args.extend(["sh", "-c", cmd])
    else:
        args.extend([str(part) for part in cmd])

    _k, proc = _run_herdr(args, timeout=float(clamped_timeout) + 15.0, stdin_text=stdin_text)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def write_remote_file(machine: str, remote_path: str, content: str, *, timeout: float = 20.0) -> None:
    """Write a UTF-8 text file on a remote machine via `hc file write --on <machine>`."""
    _require_hc_backend()
    _k, proc = _run_herdr(
        ["file", "write", "--on", machine, str(remote_path)],
        timeout=timeout,
        stdin_text=content,
    )
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(f"hc file write failed for {machine}:{remote_path}: {msg}", code=code, status_code=502)


def read_remote_file(machine: str, remote_path: str, *, timeout: float = 20.0) -> str:
    """Read a UTF-8 text file from a remote machine via `hc file read --on <machine>`."""
    _require_hc_backend()
    _k, proc = _run_herdr(
        ["file", "read", "--on", machine, str(remote_path)],
        timeout=timeout,
    )
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if proc.returncode == 3 or "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(f"hc file read failed for {machine}:{remote_path}: {msg}", code=code, status_code=status)
    return proc.stdout


def write_remote_bytes(
    machine: str,
    remote_path: str,
    data: bytes,
    *,
    timeout: float = 60.0,
    chunk_size: int = REMOTE_CHUNK_BYTES,
) -> None:
    """Binary-safe, chunked remote file write over `hc exec -i` using base64 + Python 3.

    Payloads larger than `chunk_size` are streamed in chunks to a temporary sibling file
    and atomically moved into place so large git bundles never hit `hc`'s 8 MB RPC limit.
    """
    run_remote = _pkg_attr("exec_remote", exec_remote)
    eff_chunk = max(64 * 1024, int(chunk_size))
    if len(data) <= eff_chunk:
        b64 = base64.b64encode(data).decode("ascii")
        py_script = (
            "import base64, pathlib, sys; "
            "p = pathlib.Path(sys.argv[1]); "
            "p.parent.mkdir(parents=True, exist_ok=True); "
            "p.write_bytes(base64.b64decode(sys.stdin.read()))"
        )
        res = run_remote(
            machine,
            ["python3", "-c", py_script, str(remote_path)],
            stdin_text=b64,
            timeout=timeout,
        )
        if not res["ok"]:
            raise HerdrError(
                f"Remote binary write failed for {machine}:{remote_path}: {res['stderr'].strip() or res['stdout'].strip()}",
                code="remote_write_failed",
                status_code=502,
            )
        return

    tmp_path = f"{remote_path}.fkpart-{secrets.token_hex(4)}"
    py_chunk = (
        "import base64, pathlib, sys\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "mode = sys.argv[2]\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "chunk = base64.b64decode(sys.stdin.read())\n"
        "with p.open(mode) as fh:\n"
        "    fh.write(chunk)\n"
    )
    try:
        for offset in range(0, len(data), eff_chunk):
            part = data[offset : offset + eff_chunk]
            mode = "wb" if offset == 0 else "ab"
            b64 = base64.b64encode(part).decode("ascii")
            res = run_remote(
                machine,
                ["python3", "-c", py_chunk, tmp_path, mode],
                stdin_text=b64,
                timeout=timeout,
            )
            if not res["ok"]:
                raise HerdrError(
                    f"Remote chunked write failed for {machine}:{remote_path} at offset {offset}: "
                    f"{res['stderr'].strip() or res['stdout'].strip()}",
                    code="remote_write_failed",
                    status_code=502,
                )
        mv_res = run_remote(
            machine,
            ["python3", "-c", "import os, sys; os.replace(sys.argv[1], sys.argv[2])", tmp_path, str(remote_path)],
            timeout=20.0,
        )
        if not mv_res["ok"]:
            raise HerdrError(
                f"Remote finalize rename failed for {machine}:{remote_path}: "
                f"{mv_res['stderr'].strip() or mv_res['stdout'].strip()}",
                code="remote_write_failed",
                status_code=502,
            )
    except Exception:
        try:
            run_remote(machine, ["rm", "-f", tmp_path], timeout=10.0)
        except HerdrError:
            pass
        raise


def read_remote_bytes(
    machine: str,
    remote_path: str,
    *,
    timeout: float = 60.0,
    chunk_size: int = REMOTE_CHUNK_BYTES,
) -> bytes:
    """Binary-safe, chunked remote file read over `hc exec` using base64 + Python 3."""
    run_remote = _pkg_attr("exec_remote", exec_remote)
    eff_chunk = max(64 * 1024, int(chunk_size))
    size_res = run_remote(
        machine,
        ["python3", "-c", "import pathlib, sys; print(pathlib.Path(sys.argv[1]).stat().st_size)", str(remote_path)],
        timeout=15.0,
    )
    if not size_res["ok"]:
        raise HerdrError(
            f"Remote binary stat failed for {machine}:{remote_path}: {size_res['stderr'].strip() or size_res['stdout'].strip()}",
            code="remote_read_failed",
            status_code=502,
        )
    try:
        total_size = int((size_res["stdout"] or "0").strip())
    except ValueError as exc:
        raise HerdrError(
            f"Invalid remote file size for {machine}:{remote_path}: {size_res['stdout']!r}",
            code="remote_read_failed",
            status_code=502,
        ) from exc

    if total_size == 0:
        return b""

    py_slice = (
        "import base64, sys\n"
        "p, off, ln = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n"
        "with open(p, 'rb') as fh:\n"
        "    fh.seek(off)\n"
        "    data = fh.read(ln)\n"
        "sys.stdout.write(base64.b64encode(data).decode('ascii'))\n"
    )
    out = bytearray()
    for offset in range(0, total_size, eff_chunk):
        length = min(eff_chunk, total_size - offset)
        res = run_remote(
            machine,
            ["python3", "-c", py_slice, str(remote_path), str(offset), str(length)],
            timeout=timeout,
        )
        if not res["ok"]:
            raise HerdrError(
                f"Remote binary read failed for {machine}:{remote_path} at offset {offset}: "
                f"{res['stderr'].strip() or res['stdout'].strip()}",
                code="remote_read_failed",
                status_code=502,
            )
        try:
            out.extend(base64.b64decode(res["stdout"].strip()))
        except Exception as exc:
            raise HerdrError(
                f"Invalid base64 payload from {machine}:{remote_path} at offset {offset}: {exc}",
                code="remote_decode_failed",
            ) from exc
    return bytes(out)


def remote_path_exists(machine: str, remote_path: str, *, timeout: float = 10.0) -> bool:
    """Check whether a file exists on a remote machine."""
    run_remote = _pkg_attr("exec_remote", exec_remote)
    res = run_remote(machine, ["test", "-e", str(remote_path)], timeout=timeout)
    return bool(res["ok"])
