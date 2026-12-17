"""Job lifecycle workflow handlers mirroring board.json mutations into the SQLite/Postgres store."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit.config import detect_project, load_repo_policy, utc_now_iso, utc_today_str
from factory_kit.db.models import Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import (
    RepoBoardStore,
    atomic_write_text,
    ingest_project,
    mutate_repo_check,
    set_stage,
    sync_projects_from_config,
    verify_all_repo_checks,
)

VALID_STAGES = (
    "spec",
    "spec-review",
    "build",
    "review",
    "approve",
    "merged",
    "pr-open",
    "needs-human",
    "failed",
)

VALID_VERDICTS = ("pending", "PASS", "CHANGES", "SKIP")


def resolve_repo_root(explicit_root: str | None = None, cwd: Path | None = None) -> Path:
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()
    cur = (cwd or Path.cwd()).resolve()
    for parent in (cur, *cur.parents):
        if (parent / "factory" / "config.json").exists() or (parent / "factory" / "board.json").exists():
            return parent
        if (parent / ".git").exists():
            return parent
    return cur


def _load_store(root: Path, project_slug: str | None = None) -> RepoBoardStore:
    slug = project_slug
    if not slug:
        slug = detect_project(root)["slug"]
    return RepoBoardStore(root, project_slug=slug)


def sync_repo_to_db(root: Path) -> None:
    """Best-effort re-ingest of root's board.json/events.jsonl if registered in ~/.factory-kit."""
    try:
        resolved = str(root.resolve())
        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.root_path == resolved)).scalar_one_or_none()
            if proj is not None:
                ingest_project(session, proj)
    except Exception:
        # Repo-local CLI calls must still succeed even if DB is locked or unconfigured
        pass


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = pattern.replace("\\", "/").strip("/")
    i = 0
    out = ["^"]
    n = len(norm)
    while i < n:
        c = norm[i]
        if c == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def match_any(path: str, globs: list[str]) -> bool:
    norm = path.replace("\\", "/").lstrip("./")
    for pat in globs:
        if _glob_to_regex(pat).match(norm):
            return True
    return False


def is_test_file(path: str, policy: dict[str, Any]) -> bool:
    return match_any(path, policy.get("test_ignore_globs", []))


def git_output(cwd: Path, args: list[str]) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def git_diff_files(worktree: Path, rev_range: str) -> list[str]:
    out = git_output(worktree, ["diff", "--name-only", rev_range])
    return [line.strip() for line in out.splitlines() if line.strip()]


def parse_spec(spec_path: Path) -> dict[str, Any]:
    text = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
    ui_impact = False
    user_facing_copy = False
    ac_count = 0
    assumptions: list[str] = []
    questions: list[str] = []

    in_aq = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        m_ui = re.match(r"^UI\s+impact\s*:\s*(yes|no)\b", line, re.IGNORECASE)
        if m_ui:
            ui_impact = m_ui.group(1).lower() == "yes"
        m_copy = re.match(r"^User-facing\s+copy\s*:\s*(yes|no)\b", line, re.IGNORECASE)
        if m_copy:
            user_facing_copy = m_copy.group(1).lower() == "yes"
        if re.match(r"^-\s*\[[ xX]\]\s*AC\d+\b", line):
            ac_count += 1
        if re.match(r"^##\s+Assumptions\s*/\s*questions\b", line, re.IGNORECASE):
            in_aq = True
            continue
        if in_aq and re.match(r"^##\s+", line):
            in_aq = False
        if in_aq:
            m_q = re.match(r"^-\s*(Q\d+\s*:.*)$", line)
            m_a = re.match(r"^-\s*(A\d+\s*:.*)$", line)
            if m_q:
                questions.append(m_q.group(1).strip())
            elif m_a:
                assumptions.append(m_a.group(1).strip())

    return {
        "ui_impact": ui_impact,
        "user_facing_copy": user_facing_copy,
        "ac_count": ac_count,
        "assumptions": assumptions,
        "questions": questions,
    }


def read_review_needs_human(review_path: Path) -> list[str]:
    if not review_path.exists():
        return []
    lines = review_path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        return []
    verdict_line = lines[0].strip().upper()
    is_pass = "VERDICT: PASS" in verdict_line or verdict_line == "PASS"
    reasons: list[str] = []

    for line in lines[1:6]:
        m = re.match(r"^NEEDS_HUMAN\s*:\s*(.+)$", line.strip(), re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            if val.lower().startswith("no"):
                continue
            reasons.append(f"{review_path.name}: {val}")

    if is_pass:
        in_findings = False
        for line in lines:
            stripped = line.strip()
            if re.match(r"^##\s+Findings\b", stripped, re.IGNORECASE):
                in_findings = True
                continue
            if in_findings and re.match(r"^##\s+", stripped):
                break
            if in_findings and re.match(r"^-\s*\[(?:blocker|major)\b", stripped, re.IGNORECASE):
                reasons.append(f"{review_path.name} flagged severity on PASS: {stripped[:120]}")
    return reasons


def open_manual_checks_in_build(build_path: Path) -> list[str]:
    if not build_path.exists():
        return []
    items: list[str] = []
    in_ac = False
    for raw in build_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if re.match(r"^##\s+Acceptance criteria\b", line, re.IGNORECASE):
            in_ac = True
            continue
        if in_ac and re.match(r"^##\s+", line):
            break
        if in_ac and line.startswith("- [ ] "):
            items.append(line[6:].strip())
    return items


def workflow_init_job(
    root: Path,
    slug: str,
    title: str,
    idea_slug: str | None = None,
    idea_n: int | None = None,
    idea_m: int | None = None,
    feature_file: str | None = None,
    feature: str | None = None,
    ui: bool = False,
) -> dict[str, Any]:
    clean_slug = re.sub(r"[^a-z0-9-]+", "-", slug.strip().lower()).strip("-")
    if not clean_slug:
        raise ValueError("Slug must contain alphanumeric characters")

    store = _load_store(root)
    num = store.next_job_number()
    job_id = f"{num:03d}-{clean_slug}"
    job_dir = store.factory_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    feature_text: str | None = None
    if feature_file:
        feature_text = Path(feature_file).read_text(encoding="utf-8")
    elif feature is not None:
        feature_text = feature
    if feature_text is not None:
        atomic_write_text(job_dir / "feature.md", feature_text.rstrip() + "\n")

    idea = None
    if idea_slug:
        if idea_n is None or idea_m is None:
            raise ValueError("--idea-slug requires --idea-n and --idea-m")
        idea = {"slug": idea_slug, "n": idea_n, "m": idea_m}

    now = utc_now_iso()
    job = {
        "project": store.project_name,
        "id": job_id,
        "title": title,
        "branch": f"factory/{job_id}",
        "worktree": f".worktrees/{job_id}",
        "stage": "spec",
        "round": 0,
        "ui": bool(ui),
        "reviews": {},
        "history": [],
        "idea": idea,
        "decision": None,
        "draft_pr": False,
        "note": "",
        "started_at": now,
        "stage_entered_at": now,
        "stage_durations": {},
        "skipped_gates": [],
        "updated": now,
        "checks": [],
    }
    store.create_job(job)
    sync_repo_to_db(root)
    return {
        "id": job_id,
        "job_dir": str(job_dir),
        "branch": job["branch"],
        "worktree": job["worktree"],
    }


def workflow_transition(
    root: Path,
    job_id: str,
    stage: str,
    round_num: int | None = None,
    decision: str | None = None,
    pr: str | None = None,
    draft_pr: bool | None = None,
    note: str | None = None,
    clear_note: bool = False,
    skip_gate: str | None = None,
) -> dict[str, Any]:
    if stage not in VALID_STAGES:
        raise ValueError(f"Invalid stage '{stage}'. Valid: {', '.join(VALID_STAGES)}")

    store = _load_store(root)
    now_iso = utc_now_iso()
    old_stage_holder: list[str | None] = []

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        old_stage, _ = set_stage(job, stage, now_iso)
        old_stage_holder.append(old_stage)
        if round_num is not None:
            job["round"] = round_num
        if decision is not None:
            job["decision"] = None if decision.lower() == "null" else decision
        if pr is not None:
            job["pr"] = pr
        if draft_pr is not None:
            job["draft_pr"] = draft_pr
        if clear_note:
            job["note"] = ""
        elif note is not None:
            job["note"] = note
        if skip_gate:
            skipped = job.setdefault("skipped_gates", [])
            if skip_gate not in skipped:
                skipped.append(skip_gate)
        job["updated"] = now_iso
        return job

    updated = store.update_job(job_id, mutate)
    old_stage = old_stage_holder[0] if old_stage_holder else None
    if old_stage != stage:
        store.emit_event(
            job_id,
            "stage.changed",
            {"from": old_stage, "to": stage, "round": updated.get("round"), "skip_gate": skip_gate},
        )
    else:
        store.emit_event(
            job_id,
            "job.updated",
            {"stage": stage, "round": updated.get("round"), "skip_gate": skip_gate},
        )
    sync_repo_to_db(root)

    out: dict[str, Any] = {
        "id": updated["id"],
        "stage": updated["stage"],
        "round": updated.get("round"),
        "updated": updated["updated"],
    }
    if stage == "pr-open" and not updated.get("pr"):
        out["warning"] = "Transitioned to pr-open without a --pr URL; pass --pr <url> so /factory sync can track PR status."
    return out


def workflow_set_review(root: Path, job_id: str, reviewer: str, verdict: str) -> dict[str, Any]:
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"Invalid verdict '{verdict}'. Valid: {', '.join(VALID_VERDICTS)}")
    store = _load_store(root)

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        reviews = job.setdefault("reviews", {})
        reviews[reviewer] = verdict
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mutate)
    store.emit_event(job_id, "review.recorded", {"round": updated.get("round"), "reviewer": reviewer, "verdict": verdict})
    sync_repo_to_db(root)
    return {"id": updated["id"], "round": updated.get("round"), "reviews": updated["reviews"]}


def workflow_close_round(root: Path, job_id: str, head_sha: str | None = None) -> dict[str, Any]:
    store = _load_store(root)

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        rnd = int(job.get("round") or 0)
        reviews = dict(job.get("reviews") or {})
        history = list(job.get("history") or [])
        sha = head_sha or job.get("current_round_head_sha")
        entry = {"round": rnd, "reviews": reviews}
        if sha:
            entry["head_sha"] = sha
        replaced = False
        for idx, h in enumerate(history):
            if int(h.get("round", -1)) == rnd:
                history[idx] = entry
                replaced = True
                break
        if not replaced:
            history.append(entry)
        job["history"] = history
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mutate)
    store.emit_event(job_id, "round.closed", {"round": updated.get("round"), "reviews": updated.get("reviews")})
    sync_repo_to_db(root)
    return {"id": updated["id"], "round": updated.get("round"), "history_len": len(updated["history"])}


def workflow_add_check(root: Path, job_id: str, ac: str, text: str, how: str) -> dict[str, Any]:
    store = _load_store(root)
    today = utc_today_str()
    ac_clean = ac.strip()
    existed = [False]

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        checks = job.setdefault("checks", [])
        for existing in checks:
            if str(existing.get("ac", "")).lower() == ac_clean.lower():
                existed[0] = True
                existing["text"] = text
                existing["how"] = how
                break
        if not existed[0]:
            checks.append({"ac": ac_clean, "text": text, "how": how, "status": "open"})
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mutate)
    if not existed[0]:
        checks_md = store.factory_dir / "jobs" / job_id / "checks.md"
        checks_md.parent.mkdir(parents=True, exist_ok=True)
        with checks_md.open("a", encoding="utf-8") as fh:
            fh.write(f"{today} {ac_clean} open: {text}\n")
        store.emit_event(job_id, "check.updated", {"ac": ac_clean, "status": "open"})
    sync_repo_to_db(root)
    return {"id": updated["id"], "ac": ac_clean, "total_checks": len(updated["checks"])}


def workflow_update_check(root: Path, job_id: str, ac: str, status: str, note: str | None = None) -> dict[str, Any]:
    store = _load_store(root)
    store.get_job(job_id)
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        sync_projects_from_config(session)
        proj = session.execute(select(Project).where(Project.root_path == str(store.root))).scalar_one_or_none()
        if proj is not None:
            return mutate_repo_check(session, proj, job_id, ac, status, note=note)

    # Fallback when repo is not registered in global config.toml
    today = utc_today_str()
    ac_target = ac.strip()
    found = [False]

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        for c in job.get("checks", []):
            if str(c.get("ac", "")).lower() == ac_target.lower():
                c["status"] = status
                c["date"] = today
                if note is not None:
                    c["note"] = note
                found[0] = True
                break
        if not found[0]:
            raise KeyError(f"Check '{ac_target}' not found on job '{job_id}'")
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mut)
    checks_md = store.factory_dir / "jobs" / job_id / "checks.md"
    checks_md.parent.mkdir(parents=True, exist_ok=True)
    note_suffix = f": {note}" if note else ""
    with checks_md.open("a", encoding="utf-8") as fh:
        fh.write(f"{today} {ac_target} {status}{note_suffix}\n")
    store.emit_event(job_id, "check.updated", {"ac": ac_target, "status": status, "note": note or ""})
    open_remaining = sum(1 for c in updated.get("checks", []) if c.get("status") in ("open", "failed"))
    return {"job_id": job_id, "ac": ac_target, "status": status, "open_remaining": open_remaining}


def workflow_verify_all(root: Path, job_id: str, note: str | None = None) -> dict[str, Any]:
    store = _load_store(root)
    store.get_job(job_id)
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        sync_projects_from_config(session)
        proj = session.execute(select(Project).where(Project.root_path == str(store.root))).scalar_one_or_none()
        if proj is not None:
            return verify_all_repo_checks(session, proj, job_id, note=note)

    today = utc_today_str()
    count = [0]

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        for c in job.get("checks", []):
            if c.get("status") == "open":
                c["status"] = "verified"
                c["date"] = today
                if note is not None:
                    c["note"] = note
                count[0] += 1
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mut)
    if count[0] > 0:
        checks_md = store.factory_dir / "jobs" / job_id / "checks.md"
        checks_md.parent.mkdir(parents=True, exist_ok=True)
        note_suffix = f": {note}" if note else ""
        with checks_md.open("a", encoding="utf-8") as fh:
            fh.write(f"{today} ALL ({count[0]} checks) verified{note_suffix}\n")
        store.emit_event(job_id, "check.updated", {"ac": "ALL", "status": "verified", "count": count[0], "note": note or ""})
    open_remaining = sum(1 for c in updated.get("checks", []) if c.get("status") in ("open", "failed"))
    return {"job_id": job_id, "verified_count": count[0], "open_remaining": open_remaining}


def workflow_check_spec_gate(root: Path, job_id: str) -> dict[str, Any]:
    store = _load_store(root)
    job = store.get_job(job_id)
    spec_path = store.factory_dir / "jobs" / job_id / "spec.md"
    parsed = parse_spec(spec_path)
    has_idea = job.get("idea") is not None
    questions = parsed["questions"]
    auto_ready = bool(has_idea and len(questions) == 0)

    if auto_ready:
        reason = "ADR/brief-backed slice with zero open Q items; assumptions logged"
    elif not has_idea:
        reason = "Standalone job (not an ADR/brief slice) requires human spec-review"
    else:
        reason = f"Spec has {len(questions)} open question(s) requiring human answer"

    return {
        "auto_ready": auto_ready,
        "reason": reason,
        "ui_impact": parsed["ui_impact"],
        "user_facing_copy": parsed["user_facing_copy"],
        "ac_count": parsed["ac_count"],
        "assumptions": parsed["assumptions"],
        "questions": questions,
    }


def _reviewers_for_policy(policy: dict[str, Any]) -> tuple[str, ...]:
    if policy.get("e2e_enabled"):
        return ("principal", "security", "uiux", "e2e")
    return ("principal", "security", "uiux")


def _has_screenshots(worktree: Path, job_id: str) -> bool:
    ev_dir = worktree / ".pr-evidence" / job_id
    if not ev_dir.exists():
        return False
    return any(p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") for p in ev_dir.rglob("*"))


def _check_evidence_ready(root: Path) -> bool:
    cfg_path = root / "factory" / "config.json"
    if not cfg_path.exists():
        return False
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    storage_map = cfg.get("evidence", {}).get("storageState", {})
    if not isinstance(storage_map, dict):
        return False
    for raw_path in storage_map.values():
        if not raw_path:
            continue
        p = Path(str(raw_path))
        if not p.is_absolute():
            p = root / p
        if p.exists() and p.is_file() and p.stat().st_size > 2:
            return True
    return False


def workflow_plan_review(
    root: Path,
    job_id: str,
    worktree_path: Path,
    rnd: int,
    base_override: str | None = None,
) -> dict[str, Any]:
    if rnd < 1:
        raise ValueError("--round must be >= 1")
    store = _load_store(root)
    job = store.get_job(job_id)
    policy = load_repo_policy(store.root)
    base = base_override or policy["base_branch"]
    worktree = worktree_path.expanduser().resolve()

    head_sha = git_output(worktree, ["rev-parse", "HEAD"])
    full_diff = git_diff_files(worktree, f"{base}...HEAD")

    spec_path = store.factory_dir / "jobs" / job_id / "spec.md"
    spec_info = parse_spec(spec_path) if spec_path.exists() else {"ui_impact": bool(job.get("ui")), "user_facing_copy": False}

    ui_globs = policy.get("ui_globs", [])
    security_globs = policy.get("security_review_globs", [])
    e2e_enabled = bool(policy.get("e2e_enabled", False))
    reviewers = _reviewers_for_policy(policy)

    def surface_analysis(files: list[str]) -> dict[str, Any]:
        non_test = [f for f in files if not is_test_file(f, policy)]
        sensitive = [f for f in non_test if match_any(f, security_globs)]
        ui_files = [f for f in files if match_any(f, ui_globs)]
        return {"sensitive": sensitive, "ui_files": ui_files}

    full_surf = surface_analysis(full_diff)
    ev_ready = _check_evidence_ready(store.root) if e2e_enabled else False
    screenshots_exist = _has_screenshots(worktree, job_id) if e2e_enabled else False
    has_ui_or_copy = bool(full_surf["ui_files"] or spec_info["user_facing_copy"])
    has_ui_impact = bool(job.get("ui") or spec_info["ui_impact"] or full_surf["ui_files"])

    prev_verdicts: dict[str, str] = {}
    inc_surf = full_surf
    if rnd > 1:
        prev_entry = next((h for h in job.get("history", []) if int(h.get("round", 0)) == rnd - 1), None)
        if prev_entry:
            prev_verdicts = dict(prev_entry.get("reviews") or {})
            prev_sha = prev_entry.get("head_sha")
            if prev_sha:
                try:
                    inc_surf = surface_analysis(git_diff_files(worktree, f"{prev_sha}..HEAD"))
                except subprocess.CalledProcessError:
                    inc_surf = full_surf

    verdicts: dict[str, str] = {}
    picked: list[str] = []
    reused_pass: list[str] = []
    skipped_lines: list[str] = []

    if rnd == 1:
        verdicts["principal"] = "pending"
        picked.append("principal")

        if full_surf["sensitive"]:
            verdicts["security"] = "pending"
            picked.append("security")
        else:
            verdicts["security"] = "SKIP"
            skipped_lines.append("security: no high-risk security or API paths touched; covered by principal review")

        if e2e_enabled:
            if has_ui_or_copy and screenshots_exist:
                verdicts["uiux"] = "pending"
                picked.append("uiux")
            elif not has_ui_or_copy:
                verdicts["uiux"] = "SKIP"
                skipped_lines.append("uiux: no UI files or user-facing copy changed")
            else:
                verdicts["uiux"] = "SKIP"
                skipped_lines.append("uiux: no rendered screenshots available under .pr-evidence/")

            if has_ui_impact and ev_ready and screenshots_exist:
                verdicts["e2e"] = "pending"
                picked.append("e2e")
            else:
                verdicts["e2e"] = "SKIP"
                skipped_lines.append("e2e: skipped (no UI impact, storageState, or screenshots)")
        else:
            if has_ui_or_copy:
                verdicts["uiux"] = "pending"
                picked.append("uiux")
            else:
                verdicts["uiux"] = "SKIP"
                skipped_lines.append("uiux: no UI files or user-facing copy changed")
    else:
        for rev in reviewers:
            prev = prev_verdicts.get(rev, "SKIP")
            if prev == "CHANGES":
                verdicts[rev] = "pending"
                picked.append(rev)
            elif prev == "PASS":
                newly_triggered = False
                if rev == "security" and inc_surf["sensitive"]:
                    newly_triggered = True
                elif rev == "uiux" and inc_surf["ui_files"] and (not e2e_enabled or screenshots_exist):
                    newly_triggered = True
                elif rev == "e2e" and inc_surf["ui_files"] and ev_ready and screenshots_exist:
                    newly_triggered = True

                if newly_triggered:
                    verdicts[rev] = "pending"
                    picked.append(rev)
                else:
                    verdicts[rev] = "PASS"
                    reused_pass.append(rev)
                    skipped_lines.append(f"{rev}: carried forward PASS from round {rnd - 1} (no new relevant surface changed)")
            else:
                eligible = False
                reason = f"remained SKIP from round {rnd - 1}"
                if rev == "security" and full_surf["sensitive"]:
                    eligible = True
                elif rev == "uiux" and has_ui_or_copy and (not e2e_enabled or screenshots_exist):
                    eligible = True
                elif rev == "e2e" and has_ui_impact and ev_ready and screenshots_exist:
                    eligible = True
                elif rev == "security":
                    reason = "no high-risk security or API paths touched; covered by principal review"
                elif rev == "uiux":
                    reason = "no UI files or user-facing copy changed"

                if eligible:
                    verdicts[rev] = "pending"
                    picked.append(rev)
                else:
                    verdicts[rev] = "SKIP"
                    skipped_lines.append(f"{rev}: {reason}")

    round_dir = store.factory_dir / "jobs" / job_id / f"round-{rnd}"
    round_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(round_dir / "skipped.md", "\n".join(skipped_lines) + "\n" if skipped_lines else "None.\n")

    now_iso = utc_now_iso()

    def mutate(j: dict[str, Any]) -> dict[str, Any]:
        set_stage(j, "review", now_iso)
        j["round"] = rnd
        j["reviews"] = verdicts
        j["current_round_head_sha"] = head_sha
        j["updated"] = now_iso
        return j

    store.update_job(job_id, mutate)
    store.emit_event(
        job_id,
        "review.planned",
        {"round": rnd, "head_sha": head_sha, "picked": picked, "reused_pass": reused_pass},
    )
    sync_repo_to_db(root)

    return {
        "round": rnd,
        "head_sha": head_sha,
        "picked": picked,
        "skipped": [k for k, v in verdicts.items() if v == "SKIP"],
        "reused_pass": reused_pass,
        "sensitive_files": full_surf["sensitive"],
    }


def workflow_risk_gate(
    root: Path,
    job_id: str,
    worktree_path: Path,
    base_override: str | None = None,
) -> dict[str, Any]:
    store = _load_store(root)
    job = store.get_job(job_id)
    policy = load_repo_policy(store.root)
    base = base_override or policy["base_branch"]
    worktree = worktree_path.expanduser().resolve()

    changed = git_diff_files(worktree, f"{base}...HEAD")
    non_test = [f for f in changed if not is_test_file(f, policy)]

    triggers: list[str] = []

    mig_files = [f for f in non_test if match_any(f, policy.get("migration_or_model_globs", []))]
    if mig_files:
        triggers.append(f"Touches migration or data models: {', '.join(mig_files[:5])}")

    sens_files = [
        f
        for f in non_test
        if match_any(f, policy.get("escalate_globs", [])) and f not in mig_files
    ]
    if sens_files:
        triggers.append(f"Touches high-risk auth/billing/config/CI paths: {', '.join(sens_files[:5])}")

    adr_dir = str(policy.get("adr_dir", "docs/adr")).rstrip("/") + "/"
    adr_readme = str(policy.get("adr_readme", "docs/adr/README.md"))
    adr_template = str(policy.get("adr_template", f"{adr_dir}TEMPLATE.md"))
    adr_edits = [f for f in changed if f.startswith(adr_dir) and f != adr_readme and f.endswith(".md")]
    if adr_edits:
        idea = job.get("idea")
        if not idea:
            triggers.append(f"Unexpected ADR edit on non-idea job: {', '.join(adr_edits)}")
        else:
            slug = str(idea.get("slug", ""))
            n = int(idea.get("n", 0))
            m = int(idea.get("m", 0))
            if n not in (1, m):
                triggers.append(f"ADR edited on middle slice {n}/{m}: {', '.join(adr_edits)}")
            else:
                bad_adrs = [f for f in adr_edits if slug not in Path(f).name and not (n == 1 and f == adr_template)]
                if bad_adrs:
                    triggers.append(f"Edited ADR not matching idea slug '{slug}': {', '.join(bad_adrs)}")

    rnd = int(job.get("round") or 0)
    reviews = job.get("reviews") or {}
    if rnd >= 3:
        triggers.append(f"Reached maximum rework rounds (round {rnd})")
    unresolved = [f"{k}={v}" for k, v in reviews.items() if v not in ("PASS", "SKIP")]
    if unresolved:
        triggers.append(f"Unresolved review verdicts: {', '.join(unresolved)}")

    job_dir = store.factory_dir / "jobs" / job_id
    round_dir = job_dir / f"round-{rnd}" if rnd > 0 else None
    if round_dir and round_dir.exists():
        for rev_file in sorted(round_dir.glob("review-*.md")):
            triggers.extend(read_review_needs_human(rev_file))

    verify_info = job.get("verify")
    if isinstance(verify_info, dict):
        if verify_info.get("status") != "PASS":
            regs = verify_info.get("regressions") or []
            detail = f"{len(regs)} regression(s)" if regs else "build or test runner failure"
            triggers.append(f"Full-suite verification failed (verify.md): {detail}")
        else:
            v_sha = verify_info.get("head_sha")
            try:
                curr_sha = git_output(worktree, ["rev-parse", "HEAD"])
            except subprocess.CalledProcessError:
                curr_sha = None
            if v_sha and curr_sha and v_sha != curr_sha:
                triggers.append(
                    f"Full-suite verification is stale (verified {str(v_sha)[:9]} != HEAD {str(curr_sha)[:9]})"
                )

    decision = "ESCALATE" if triggers else "APPROVE"
    decision_path = job_dir / "decision.md"
    manual_checks = open_manual_checks_in_build(job_dir / "build.md")

    lines = [decision, "", "## Reason"]
    if triggers:
        lines.append(f"Deterministic risk gate escalated due to {len(triggers)} trigger(s):")
        lines.extend(f"- {t}" for t in triggers)
        lines.extend(["", "## What a human should check"])
        lines.extend(f"- [ ] {t}" for t in triggers)
        for mc in manual_checks:
            lines.append(f"- [ ] Unverified manual AC in build.md: {mc}")
    else:
        lines.append(
            f"All picked reviews in round {rnd} passed, and no migrations, high-risk auth/billing/CI paths, "
            "rework exhaustion, or reviewer escalation flags were detected."
        )
    atomic_write_text(decision_path, "\n".join(lines) + "\n")

    now = utc_now_iso()
    first_note = triggers[0] if triggers else ""

    def mutate(j: dict[str, Any]) -> dict[str, Any]:
        j["decision"] = decision
        if decision == "ESCALATE":
            set_stage(j, "needs-human", now)
            j["note"] = first_note
        else:
            set_stage(j, "approve", now)
        j["updated"] = now
        return j

    store.update_job(job_id, mutate)
    store.emit_event(job_id, "risk_gate.decided", {"decision": decision, "triggers": triggers})
    sync_repo_to_db(root)

    return {"decision": decision, "triggers": triggers, "decision_file": str(decision_path)}


def load_known_entries(kf_path: Path, component: str | None = None) -> set[str]:
    entries: set[str] = set()
    if not kf_path.exists():
        return entries
    for raw in kf_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if component:
            prefix = f"{component}:"
            if line.startswith(prefix):
                entries.add(line[len(prefix) :].strip())
            elif ":" not in line or line.startswith("tests/"):
                entries.add(line)
        else:
            entries.add(line)
    return entries


def workflow_check_known_failures(
    root: Path,
    tests: list[str] | None = None,
    component: str | None = None,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    kf_path = root / "factory" / "known-failures.txt"
    known_entries = load_known_entries(kf_path, component=component)

    test_ids: list[str] = list(tests or [])
    if stdin_text:
        for raw in stdin_text.splitlines():
            s = raw.strip()
            if s:
                test_ids.append(s)

    known: list[str] = []
    new: list[str] = []
    file_matches: dict[str, list[str]] = {}
    for tid in test_ids:
        if tid in known_entries:
            known.append(tid)
        else:
            new.append(tid)
            matches = sorted(
                k for k in known_entries if k.startswith(f"{tid}.") or k.startswith(f"{tid} >") or k.startswith(f"{tid}::")
            )
            if matches:
                file_matches[tid] = matches

    out: dict[str, Any] = {
        "known": known,
        "new": new,
        "total_known_in_file": len(known_entries),
    }
    if component:
        out["component"] = component
    if file_matches:
        out["file_matches"] = file_matches
        out["hint"] = "Passed prefix matched registered exact test IDs above; pass exact test IDs."
    return out
