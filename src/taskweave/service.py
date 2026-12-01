"""Headless service layer shared identically by CLI, MCP, and interactive mode."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import os
from pathlib import Path
import time
from typing import Any

from .config import ProjectContext, resolve_project, write_project_config
from .graph import (
    analyze_graph,
    apply_invalidation,
    build_roadmap,
    critical_path_and_bottlenecks,
    link_tasks_in_memory,
    open_blockers_for,
    recommend_next,
    render_graph_mermaid,
    task_subgraph,
)
from .models import (
    DEFAULT_TERMINAL_STATUSES,
    PRIORITY_WEIGHT,
    RELATION_KEYS,
    TaskRecord,
    normalize_acceptance,
    normalize_files,
    normalize_links,
    normalize_priority,
    normalize_ref_id,
    normalize_relations,
    normalize_status,
    normalize_tags,
    now_utc_iso,
    parse_task_id,
    today_iso,
)
from .render import clean_previews, render_markdown, render_roadmap_markdown, write_temp_preview
from .schema import (
    build_task_json_schema,
    compile_validator,
    load_baseline_ids,
    validate_project_config,
    validate_task,
)
from .store import (
    ScanResult,
    allocate_next_number,
    import_markdown_tasks,
    load_tasks,
    prune_migrated_markdown,
    save_task,
    target_path_for_task,
    verify_markdown_migration,
    write_new_task,
)
from .similarity import find_similar, upsert_task_in_codesearch


def _terminal_statuses(ctx: ProjectContext) -> set[str]:
    return set(ctx.config.get("terminal_statuses") or DEFAULT_TERMINAL_STATUSES)


def _resolve_priority(raw: str, ctx: ProjectContext) -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return ""
    configured = {str(p).strip().lower() for p in (ctx.config.get("priorities") or []) if str(p).strip()}
    if cleaned in configured:
        return cleaned
    return normalize_priority(cleaned)


def _require_task(scan: ScanResult, raw_id: str) -> TaskRecord:
    _, _, cid = parse_task_id(raw_id)
    by_id = scan.by_id()
    if cid in by_id:
        return by_id[cid]
    if raw_id in by_id:
        return by_id[raw_id]
    raise KeyError(f"Task '{raw_id}' not found")


def _filter_tags(task: TaskRecord, req_tags: list[str], any_tag: bool) -> bool:
    if not req_tags:
        return True
    task_set = set(task.tags)
    if any_tag:
        return any(t in task_set for t in req_tags)
    return all(t in task_set for t in req_tags)


def _task_summary(task: TaskRecord, by_id: dict[str, TaskRecord], terminal: set[str]) -> dict[str, Any]:
    acc = task.sections.get("acceptance") or []
    acc_done = sum(1 for item in acc if isinstance(item, dict) and item.get("done"))
    children_ids = list(task.relations.get("children") or [])
    children_progress = ""
    if children_ids:
        done_children = sum(
            1 for cid in children_ids
            if cid in by_id and by_id[cid].status in terminal
        )
        children_progress = f"{done_children}/{len(children_ids)}"
    summary = {
        "id": task.id,
        "kind": task.kind,
        "title": task.title,
        "status": task.status,
        "priority": task.priority,
        "area": task.area,
        "horizon": task.horizon,
        "tags": list(task.tags),
        "acceptance_progress": f"{acc_done}/{len(acc)}" if acc else "0/0",
        "open_blockers": open_blockers_for(task, by_id, terminal),
        "superseded_by": list(task.relations.get("superseded_by") or []),
        "format": task.source_format,
        "path": str(task.source_path) if task.source_path else "",
    }
    if children_progress:
        summary["children_progress"] = children_progress
    return summary


def _toggle_acceptance(items: list[dict[str, Any]], targets: list[str], done: bool) -> None:
    for target in targets:
        token = str(target).strip()
        if not token:
            continue
        if token.lower() in {"all", "*"}:
            for item in items:
                item["done"] = done
            continue
        if token.isdigit():
            idx = int(token) - 1
            if 0 <= idx < len(items):
                items[idx]["done"] = done
            continue
        low = token.lower()
        for item in items:
            if low in item.get("text", "").lower():
                item["done"] = done


def init_project(
    project: str | Path | None = None,
    *,
    preset: str = "core",
    fmt: str = "yaml",
    storage_dir: str = "tasks",
    project_name: str = "",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Initialize per-project taskweave template configuration and tasks directory."""
    ctx = write_project_config(
        project,
        preset=preset,
        fmt=fmt,
        storage_dir=storage_dir,
        project_name=project_name,
        overwrite=overwrite,
    )
    return {
        "project": ctx.config.get("project"),
        "project_root": str(ctx.project_root),
        "tasks_dir": str(ctx.tasks_dir),
        "config_path": str(ctx.config_path) if ctx.config_path else "",
        "preset": ctx.config.get("preset"),
    }


def get_schema(project: str | Path | None = None, *, include_json_schema: bool = True) -> dict[str, Any]:
    """Return active project config template and synthesized JSON Schema."""
    ctx = resolve_project(project)
    out: dict[str, Any] = {
        "project": ctx.config.get("project"),
        "project_root": str(ctx.project_root),
        "tasks_dir": str(ctx.tasks_dir),
        "config_path": str(ctx.config_path) if ctx.config_path else None,
        "template": ctx.config,
    }
    if include_json_schema:
        out["json_schema"] = build_task_json_schema(ctx)
    return out


def list_tasks(
    project: str | Path | None = None,
    *,
    status: str = "",
    area: str = "",
    kind: str = "",
    priority: str = "",
    horizon: str = "",
    blocked: bool | None = None,
    tag: str = "",
    tags: list[str] | None = None,
    any_tag: bool = False,
    query: str = "",
    created_after: str = "",
    created_before: str = "",
    updated_after: str = "",
    updated_before: str = "",
    include_terminal: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """Filter and list tasks across JSON and Markdown task files."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    by_id = scan.by_id()
    terminal = _terminal_statuses(ctx)

    tags_cfg = ctx.config.get("tags") or {}
    combined_tags = list(tags or [])
    if tag:
        combined_tags.append(tag)
    req_tags = normalize_tags(
        combined_tags,
        mode=str(tags_cfg.get("normalize") or "lowercase_kebab"),
        aliases=dict(tags_cfg.get("aliases") or {}),
    )
    q_low = query.strip().lower()
    st_filters = {normalize_status(p) for p in status.split(",") if p.strip()} if status.strip() else set()
    area_filters = {p.strip().lower() for p in area.split(",") if p.strip()} if area.strip() else set()
    kind_filters = {p.strip().lower() for p in kind.split(",") if p.strip()} if kind.strip() else set()
    prio_filters = {_resolve_priority(p, ctx) for p in priority.split(",") if p.strip()} if priority.strip() else set()
    horizon_filters = {p.strip().lower() for p in horizon.split(",") if p.strip()} if horizon.strip() else set()
    created_after_bound = created_after.strip()[:10]
    created_before_bound = created_before.strip()[:10]
    updated_after_bound = updated_after.strip()[:10]
    updated_before_bound = updated_before.strip()[:10]

    matched: list[TaskRecord] = []
    for task in scan.tasks:
        if not include_terminal and not st_filters and task.status in terminal:
            continue
        if st_filters and task.status not in st_filters:
            continue
        if area_filters and task.area not in area_filters:
            continue
        if kind_filters and task.kind not in kind_filters:
            continue
        if prio_filters and task.priority not in prio_filters:
            continue
        if horizon_filters:
            t_hor = (task.horizon or "").strip().lower() or "unscheduled"
            if t_hor not in horizon_filters:
                continue
        if blocked is not None:
            has_open_blockers = bool(open_blockers_for(task, by_id, terminal))
            if blocked and not has_open_blockers:
                continue
            if not blocked and has_open_blockers:
                continue
        if created_after_bound and (not task.created or task.created[:10] < created_after_bound):
            continue
        if created_before_bound and (not task.created or task.created[:10] > created_before_bound):
            continue
        if updated_after_bound and (not task.updated or task.updated[:10] < updated_after_bound):
            continue
        if updated_before_bound and (not task.updated or task.updated[:10] > updated_before_bound):
            continue
        if not _filter_tags(task, req_tags, any_tag):
            continue
        if q_low and q_low not in task.searchable_text().lower():
            continue
        matched.append(task)

    matched.sort(key=lambda t: (-PRIORITY_WEIGHT.get(t.priority, 2), t.kind, t.number or 10**9, t.id))
    return {
        "project": ctx.config.get("project"),
        "tasks_dir": str(ctx.tasks_dir),
        "total": len(matched),
        "tasks": [_task_summary(t, by_id, terminal) for t in matched[:limit]],
    }


def get_task(
    task_id: str,
    project: str | Path | None = None,
    *,
    include_preview: bool = False,
) -> dict[str, Any]:
    """Load full task JSON payload plus path, resolved relation summaries, and optional Markdown preview."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    by_id = scan.by_id()
    terminal = _terminal_statuses(ctx)
    task = _require_task(scan, task_id)
    resolved_relations: dict[str, list[dict[str, Any]]] = {}
    for rel_key in RELATION_KEYS:
        val = task.relations.get(rel_key)
        ids = [val] if isinstance(val, str) and val else (list(val) if isinstance(val, list) else [])
        if ids:
            resolved_relations[rel_key] = [
                {
                    "id": tid,
                    "title": by_id[tid].title if tid in by_id else "(missing)",
                    "status": by_id[tid].status if tid in by_id else "missing",
                    "priority": by_id[tid].priority if tid in by_id else "",
                }
                for tid in ids
            ]
    out: dict[str, Any] = {
        "project": ctx.config.get("project"),
        "source_format": task.source_format,
        "source_path": str(task.source_path) if task.source_path else "",
        "open_blockers": open_blockers_for(task, by_id, terminal),
        "resolved_relations": resolved_relations,
        "task": task.to_json_dict(),
    }
    if include_preview:
        out["markdown_preview"] = render_markdown(task, include_frontmatter=True)
    return out


def create_task(
    title: str,
    project: str | Path | None = None,
    *,
    kind: str | None = None,
    area: str = "",
    priority: str | None = None,
    status: str | None = None,
    horizon: str = "",
    effort: str = "",
    goal: str = "",
    tags: list[str] | str | None = None,
    what: str = "",
    why: str = "",
    how: str = "",
    verify: str = "",
    acceptance: Any = None,
    files: Any = None,
    relations: dict[str, Any] | None = None,
    links: dict[str, Any] | None = None,
    custom_sections: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
    check_similar: bool = True,
    use_semantic: bool | None = None,
    force: bool = False,
    allow_stubs: bool = False,
) -> dict[str, Any]:
    """Create a validated JSON task card, check duplicates, and sync inverse links."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    by_id = scan.by_id()
    defaults = (ctx.config.get("fields") or {}).get("defaults") or {}
    tags_cfg = ctx.config.get("tags") or {}

    eff_kind = (kind or defaults.get("kind") or "task").strip().lower()
    eff_status = normalize_status(status or defaults.get("status") or "todo")
    eff_prio = _resolve_priority(priority or defaults.get("priority") or "medium", ctx)
    eff_area = area.strip().lower()
    norm_tags = normalize_tags(
        tags,
        mode=str(tags_cfg.get("normalize") or "lowercase_kebab"),
        aliases=dict(tags_cfg.get("aliases") or {}),
    )
    norm_files = normalize_files(files)
    norm_acc = normalize_acceptance(acceptance)

    similarity_report: dict[str, Any] | None = None
    if check_similar and scan.tasks:
        similarity_report = find_similar(
            scan.tasks,
            ctx,
            query_title=title,
            query_body="\n".join(p for p in (what, why, how, goal) if p),
            query_area=eff_area,
            query_tags=norm_tags,
            query_files=norm_files,
            include_code=True,
            use_semantic=use_semantic,
            limit=5,
        )
        if similarity_report["has_potential_duplicate"] and not force:
            return {
                "created": False,
                "blocked_by_duplicate": True,
                "similar": similarity_report,
            }

    number = allocate_next_number(scan.tasks, eff_kind)
    task_id = f"{eff_kind}-{number}"
    sections: dict[str, Any] = {
        "what": str(what or "").strip(),
        "why": str(why or "").strip(),
        "how": str(how or "").strip(),
        "verify": str(verify or "").strip(),
        "acceptance": norm_acc,
        "files": norm_files,
        "custom": dict(custom_sections or {}),
    }

    rel_dict = normalize_relations(relations)
    for rel_key in RELATION_KEYS:
        val = rel_dict.get(rel_key)
        targets = [val] if isinstance(val, str) and val else (val if isinstance(val, list) else [])
        for dst in targets:
            if dst not in by_id:
                return {
                    "created": False,
                    "errors": [f"Referenced {rel_key} target '{dst}' does not exist in project"],
                }

    today = today_iso()
    record = TaskRecord(
        id=task_id,
        kind=eff_kind,
        number=number,
        title=title.strip(),
        status=eff_status,
        priority=eff_prio,
        area=eff_area,
        tags=norm_tags,
        created=today,
        updated=today,
        horizon=horizon or str(defaults.get("horizon") or ""),
        effort=effort or str(defaults.get("effort") or ""),
        goal=goal,
        relations=normalize_relations(None),
        sections=sections,
        links=normalize_links(links),
        evidence=[],
        extra=dict(extra or {}),
    )

    validation = validate_task(record, ctx, strict=True, allow_stubs=allow_stubs)
    if validation["errors"]:
        return {
            "created": False,
            "errors": validation["errors"],
            "warnings": validation["warnings"],
        }

    # Wire relations cleanly onto both the new task and existing targets before writing.
    touched_existing: list[TaskRecord] = []
    for rel_key in RELATION_KEYS:
        val = rel_dict.get(rel_key)
        targets = [val] if isinstance(val, str) and val else (val if isinstance(val, list) else [])
        for dst in targets:
            changed = link_tasks_in_memory(record, rel_key, by_id[dst], remove=False)
            for item in changed:
                if item.id != record.id and item not in touched_existing:
                    touched_existing.append(item)

    written_path = write_new_task(ctx, record)
    for other in touched_existing:
        save_task(ctx, other, relocate=False)

    return {
        "created": True,
        "id": record.id,
        "path": str(written_path),
        "warnings": validation["warnings"],
        "similar": similarity_report,
        "task": record.to_json_dict(),
    }


def update_task(
    task_id: str,
    project: str | Path | None = None,
    *,
    title: str | None = None,
    priority: str | None = None,
    area: str | None = None,
    horizon: str | None = None,
    effort: str | None = None,
    goal: str | None = None,
    set_tags: list[str] | str | None = None,
    add_tags: list[str] | str | None = None,
    remove_tags: list[str] | str | None = None,
    what: str | None = None,
    why: str | None = None,
    how: str | None = None,
    verify: str | None = None,
    acceptance: Any = None,
    check_acceptance: list[str] | None = None,
    uncheck_acceptance: list[str] | None = None,
    files: Any = None,
    custom_sections: dict[str, str] | None = None,
    evidence: list[str] | None = None,
    add_evidence: list[str] | None = None,
    links: dict[str, Any] | None = None,
    wiki: list[str] | str | None = None,
    extra: dict[str, Any] | None = None,
    allow_stubs: bool = False,
) -> dict[str, Any]:
    """Update fields, tags, sections, acceptance checkboxes, or links on a task."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    task = _require_task(scan, task_id)
    tags_cfg = ctx.config.get("tags") or {}
    norm_mode = str(tags_cfg.get("normalize") or "lowercase_kebab")
    aliases = dict(tags_cfg.get("aliases") or {})

    if title is not None:
        task.title = title.strip()
    if priority is not None:
        task.priority = _resolve_priority(priority, ctx)
    if area is not None:
        task.area = area.strip().lower()
    if horizon is not None:
        task.horizon = horizon.strip().lower()
    if effort is not None:
        task.effort = effort.strip().lower()
    if goal is not None:
        task.goal = goal.strip()

    if set_tags is not None:
        task.tags = normalize_tags(set_tags, mode=norm_mode, aliases=aliases)
    if add_tags is not None:
        added = normalize_tags(add_tags, mode=norm_mode, aliases=aliases)
        task.tags = list(dict.fromkeys(task.tags + added))
    if remove_tags is not None:
        rm = set(normalize_tags(remove_tags, mode=norm_mode, aliases=aliases))
        task.tags = [t for t in task.tags if t not in rm]

    for sec_key, sec_val in (("what", what), ("why", why), ("how", how), ("verify", verify)):
        if sec_val is not None:
            task.sections[sec_key] = sec_val.strip()
    if acceptance is not None:
        task.sections["acceptance"] = normalize_acceptance(acceptance)
    if check_acceptance:
        _toggle_acceptance(task.sections["acceptance"], check_acceptance, True)
    if uncheck_acceptance:
        _toggle_acceptance(task.sections["acceptance"], uncheck_acceptance, False)
    if files is not None:
        task.sections["files"] = normalize_files(files)
    if custom_sections:
        custom = dict(task.sections.get("custom") or {})
        custom.update(custom_sections)
        task.sections["custom"] = custom

    if evidence is not None:
        task.evidence = [str(item).strip() for item in evidence if str(item).strip()]
    if add_evidence:
        task.evidence = list(dict.fromkeys(task.evidence + [str(item).strip() for item in add_evidence if str(item).strip()]))

    if links is not None:
        merged_links = dict(task.links)
        norm_links = normalize_links(links)
        for lkey, lval in norm_links.items():
            if lkey in links:
                merged_links[lkey] = lval
        task.links = normalize_links(merged_links)
    if wiki is not None:
        task.links["wiki"] = [wiki.strip()] if isinstance(wiki, str) and wiki.strip() else [str(w).strip() for w in wiki if str(w).strip()]
    if extra:
        task.extra.update(extra)

    task.updated = today_iso()
    validation = validate_task(task, ctx, strict=True, allow_stubs=allow_stubs)
    if validation["errors"]:
        return {"updated": False, "errors": validation["errors"], "warnings": validation["warnings"]}

    written = save_task(ctx, task, relocate=True)
    return {
        "updated": True,
        "id": task.id,
        "path": str(written),
        "warnings": validation["warnings"],
        "task": task.to_json_dict(),
    }


def move_task(
    task_id: str,
    status: str,
    project: str | Path | None = None,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Change task status and relocate its JSON card accordingly."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    task = _require_task(scan, task_id)
    target_status = normalize_status(status)
    allowed_statuses = list(ctx.config.get("statuses") or [])
    if allowed_statuses and target_status not in allowed_statuses:
        return {
            "moved": False,
            "errors": [f"Unknown status '{status}'. Expected one of: {', '.join(allowed_statuses)}"],
        }

    terminal = _terminal_statuses(ctx)
    old_status = task.status
    task.status = target_status
    task.updated = today_iso()
    # Reopening a superseded/invalidated/cancelled task clears stale invalidation metadata
    # while preserving the full audit trail in task.history.
    if old_status in {"superseded", "invalidated", "cancelled"} and target_status not in terminal:
        task.invalidation = None
    validation = validate_task(task, ctx, strict=(target_status == "done"), allow_stubs=False)
    if validation["errors"]:
        return {"moved": False, "errors": validation["errors"], "warnings": validation["warnings"]}

    track_history = bool((ctx.config.get("rules") or {}).get("track_status_history", True))
    if track_history and old_status != target_status:
        entry: dict[str, Any] = {"from": old_status, "to": target_status, "at": now_utc_iso()}
        if reason.strip():
            entry["reason"] = reason.strip()
        task.history.append(entry)

    written = save_task(ctx, task, relocate=True)
    return {
        "moved": True,
        "id": task.id,
        "from_status": old_status,
        "to_status": target_status,
        "path": str(written),
        "warnings": validation["warnings"],
    }


@contextmanager
def _claim_lock(tasks_dir: Path, timeout_seconds: float = 5.0, stale_seconds: float = 30.0):
    """Cross-process atomic lockfile for safe parallel task claiming."""
    lock_path = tasks_dir / ".taskweave.claim.lock"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.2, float(timeout_seconds))
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {now_utc_iso()}\n".encode("utf-8"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_seconds:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for task claim lock: {lock_path}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def start_task(
    task_id: str,
    project: str | Path | None = None,
    *,
    agent_id: str = "",
    model: str = "",
    predicted_outcome: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Atomically claim a task and move it to inprogress so parallel agents never collide."""
    ctx = resolve_project(project)
    claimer = (agent_id or "").strip() or f"pid-{os.getpid()}"
    with _claim_lock(ctx.tasks_dir):
        scan = load_tasks(ctx)
        task = _require_task(scan, task_id)
        existing_claimer = str((task.extra or {}).get("claimed_by") or "").strip()
        if task.status == "inprogress" and existing_claimer and existing_claimer != claimer:
            suggestions = next_tasks(project=project, limit=3).get("next", [])
            return {
                "started": False,
                "conflict": True,
                "id": task.id,
                "claimed_by": existing_claimer,
                "claimed_at": (task.extra or {}).get("claimed_at", ""),
                "error": f"Task '{task.id}' is already claimed by '{existing_claimer}'.",
                "suggested_next": [
                    {"id": s["id"], "title": s["title"], "priority": s["priority"]}
                    for s in suggestions
                    if s.get("id") != task.id
                ],
            }
        if task.status == "inprogress" and not existing_claimer:
            suggestions = next_tasks(project=project, limit=3).get("next", [])
            return {
                "started": False,
                "conflict": True,
                "id": task.id,
                "claimed_by": "unknown",
                "error": f"Task '{task.id}' is already inprogress.",
                "suggested_next": [
                    {"id": s["id"], "title": s["title"], "priority": s["priority"]}
                    for s in suggestions
                    if s.get("id") != task.id
                ],
            }

        old_status = task.status
        task.status = "inprogress"
        task.updated = today_iso()
        now_iso = now_utc_iso()
        task.extra["claimed_by"] = claimer
        task.extra["claimed_at"] = now_iso
        if model.strip():
            task.extra["claimed_model"] = model.strip()
        if predicted_outcome.strip():
            task.sections.setdefault("custom", {})["predicted_outcome"] = predicted_outcome.strip()
        if model.strip() or agent_id.strip():
            prov = f"Claimed by {claimer}" + (f" ({model.strip()})" if model.strip() else "") + f" at {now_iso}"
            if not (task.sections.setdefault("custom", {}).get("provenance") or "").strip():
                task.sections.setdefault("custom", {})["provenance"] = prov

        entry: dict[str, Any] = {"from": old_status, "to": "inprogress", "at": now_iso, "by": claimer}
        if reason.strip():
            entry["reason"] = reason.strip()
        task.history.append(entry)

        written = save_task(ctx, task, relocate=True)
        return {
            "started": True,
            "conflict": False,
            "id": task.id,
            "from_status": old_status,
            "to_status": "inprogress",
            "claimed_by": claimer,
            "claimed_at": now_iso,
            "path": str(written),
        }


def log_task_progress(
    task_id: str,
    note: str,
    project: str | Path | None = None,
    *,
    agent_id: str = "",
    issue: str = "",
    observed_outcome: str = "",
) -> dict[str, Any]:
    """Append a timestamped mid-flight progress note or blocker to a task card."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    task = _require_task(scan, task_id)
    now_iso = now_utc_iso()
    log = list(task.extra.get("progress_log") or [])
    item: dict[str, Any] = {"at": now_iso, "note": note.strip()}
    if agent_id.strip():
        item["by"] = agent_id.strip()
    if issue.strip():
        item["issue"] = issue.strip()
    log.append(item)
    task.extra["progress_log"] = log
    if observed_outcome.strip():
        task.sections.setdefault("custom", {})["observed_outcome"] = observed_outcome.strip()
    task.updated = today_iso()
    written = save_task(ctx, task, relocate=False)
    return {
        "logged": True,
        "id": task.id,
        "entries": len(log),
        "path": str(written),
    }


def complete_task(
    task_id: str,
    project: str | Path | None = None,
    *,
    status: str = "done",
    observed_outcome: str = "",
    evidence: list[str] | None = None,
    check_all_acceptance: bool = False,
    provenance: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Advance an inprogress task to review or done, enforcing SIM fields and clearing the claim."""
    ctx = resolve_project(project)
    target_status = normalize_status(status)
    if target_status not in ("review", "done"):
        return {"completed": False, "errors": [f"complete_task target status must be 'review' or 'done', got '{status}'"]}

    with _claim_lock(ctx.tasks_dir):
        scan = load_tasks(ctx)
        task = _require_task(scan, task_id)
        old_status = task.status
        if observed_outcome.strip():
            task.sections.setdefault("custom", {})["observed_outcome"] = observed_outcome.strip()
        if provenance.strip():
            task.sections.setdefault("custom", {})["provenance"] = provenance.strip()
        if evidence:
            existing_ev = list(task.evidence or [])
            for ev in evidence:
                s = str(ev).strip()
                if s and s not in existing_ev:
                    existing_ev.append(s)
            task.evidence = existing_ev
        if check_all_acceptance:
            for item in task.sections.get("acceptance") or []:
                if isinstance(item, dict):
                    item["done"] = True

        task.status = target_status
        task.updated = today_iso()
        validation = validate_task(task, ctx, strict=(target_status == "done"), allow_stubs=False)
        if validation["errors"]:
            return {"completed": False, "errors": validation["errors"], "warnings": validation["warnings"]}

        task.extra.pop("claimed_by", None)
        task.extra.pop("claimed_at", None)
        now_iso = now_utc_iso()
        entry: dict[str, Any] = {"from": old_status, "to": target_status, "at": now_iso}
        if reason.strip():
            entry["reason"] = reason.strip()
        task.history.append(entry)

        written = save_task(ctx, task, relocate=True)
        return {
            "completed": True,
            "id": task.id,
            "from_status": old_status,
            "to_status": target_status,
            "path": str(written),
            "warnings": validation["warnings"],
        }


def release_task(
    task_id: str,
    project: str | Path | None = None,
    *,
    reason: str = "",
    agent_id: str = "",
) -> dict[str, Any]:
    """Release a claimed task back to todo with a logged reason so another agent can claim it."""
    ctx = resolve_project(project)
    with _claim_lock(ctx.tasks_dir):
        scan = load_tasks(ctx)
        task = _require_task(scan, task_id)
        old_status = task.status
        now_iso = now_utc_iso()
        task.extra.pop("claimed_by", None)
        task.extra.pop("claimed_at", None)
        log = list(task.extra.get("progress_log") or [])
        log.append({"at": now_iso, "by": agent_id.strip() or "agent", "note": f"Released: {reason.strip() or 'unclaimed'}"})
        task.extra["progress_log"] = log
        task.status = "todo"
        task.updated = today_iso()
        entry: dict[str, Any] = {"from": old_status, "to": "todo", "at": now_iso}
        if reason.strip():
            entry["reason"] = reason.strip()
        task.history.append(entry)
        written = save_task(ctx, task, relocate=True)
        return {
            "released": True,
            "id": task.id,
            "from_status": old_status,
            "to_status": "todo",
            "path": str(written),
        }


def link_tasks(
    source_id: str,
    relation: str,
    target_id: str,
    project: str | Path | None = None,
    *,
    remove: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Create or remove a canonical relationship link (plus its inverse) across tasks."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    by_id = scan.by_id()
    terminal = _terminal_statuses(ctx)
    source = _require_task(scan, source_id)
    target = _require_task(scan, target_id)
    for rec in (source, target):
        if rec.source_format != "json":
            raise ValueError(
                f"Task '{rec.id}' is a legacy Markdown file; run import_markdown before mutating relations"
            )

    pre_diag = analyze_graph(scan.tasks, terminal_statuses=terminal)
    pre_cycles = {
        tuple(c)
        for c in (
            pre_diag["dependency_cycles"]
            + pre_diag["hierarchy_cycles"]
            + pre_diag["supersession_cycles"]
        )
    }

    changed = link_tasks_in_memory(source, relation, target, remove=remove, by_id=by_id)

    post_diag = analyze_graph(scan.tasks, terminal_statuses=terminal)
    new_cycle_msgs: list[str] = []
    for label, cycles in (
        ("dependency cycle", post_diag["dependency_cycles"]),
        ("hierarchy cycle", post_diag["hierarchy_cycles"]),
        ("supersession cycle", post_diag["supersession_cycles"]),
    ):
        for cyc in cycles:
            if tuple(cyc) not in pre_cycles:
                new_cycle_msgs.append(f"{label} introduced: {' -> '.join(cyc)}")

    if strict and new_cycle_msgs:
        raise ValueError("; ".join(new_cycle_msgs))

    for rec in changed:
        save_task(ctx, rec, relocate=False)
    return {
        "updated_ids": [rec.id for rec in changed],
        "source": source.id,
        "relation": relation,
        "target": target.id,
        "removed": remove,
        "warnings": new_cycle_msgs,
    }


def invalidate_task(
    target_id: str,
    project: str | Path | None = None,
    *,
    replaced_by: str = "",
    reason: str = "",
    mode: str = "superseded",
    retarget_dependents: bool = False,
) -> dict[str, Any]:
    """Mark a task invalidated/superseded, wire replacement links, and optionally retarget dependents."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    target = _require_task(scan, target_id)
    old_status = target.status
    by_canonical = ""
    if replaced_by.strip():
        by_canonical = _require_task(scan, replaced_by).id

    allowed_statuses = {str(s).strip() for s in (ctx.config.get("statuses") or []) if str(s).strip()} or None
    terminal_statuses = _terminal_statuses(ctx)
    result = apply_invalidation(
        scan.tasks,
        target.id,
        by_id=by_canonical or None,
        reason=reason,
        mode=mode,
        retarget_dependents=retarget_dependents,
        allowed_statuses=allowed_statuses,
        terminal_statuses=terminal_statuses,
    )
    track_history = bool((ctx.config.get("rules") or {}).get("track_status_history", True))
    if track_history and old_status != target.status:
        hist_entry: dict[str, Any] = {"from": old_status, "to": target.status, "at": now_utc_iso()}
        if reason.strip():
            hist_entry["reason"] = reason.strip()
        target.history.append(hist_entry)

    saved_paths: list[str] = []
    for rec in result["modified_records"]:
        saved_paths.append(str(save_task(ctx, rec, relocate=True)))

    return {
        "invalidated": result["invalidated"],
        "mode": result["mode"],
        "status": result["status"],
        "replaced_by": result["replaced_by"],
        "impacted_tasks": result["impacted_tasks"],
        "retargeted_tasks": result["retargeted_tasks"],
        "warnings": result["warnings"],
        "saved_paths": saved_paths,
    }


def find_similar_tasks(
    query_or_id: str,
    project: str | Path | None = None,
    *,
    include_code: bool = True,
    include_terminal: bool = True,
    use_semantic: bool | None = None,
    explain: bool = False,
    limit: int = 8,
) -> dict[str, Any]:
    """Find similar/duplicate tasks and related code files by task ID or freeform query."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    by_id = scan.by_id()
    _, _, maybe_id = parse_task_id(query_or_id)
    if maybe_id in by_id:
        task = by_id[maybe_id]
        query_desc = f"{task.title}\n{task.searchable_text()}"
        res = find_similar(
            scan.tasks,
            ctx,
            query_title=task.title,
            query_body=task.searchable_text(),
            query_area=task.area,
            query_tags=task.tags,
            query_files=task.sections.get("files") or [],
            exclude_id=task.id,
            include_code=include_code,
            include_terminal=include_terminal,
            use_semantic=use_semantic,
            limit=limit,
        )
    else:
        query_desc = query_or_id
        res = find_similar(
            scan.tasks,
            ctx,
            query_title=query_or_id,
            query_body=query_or_id,
            include_code=include_code,
            include_terminal=include_terminal,
            use_semantic=use_semantic,
            limit=limit,
        )
    if explain:
        from .llm import explain_task_comparison

        res["llm_explanation"] = explain_task_comparison(ctx, query_desc, res.get("matches") or [])
    return res


def draft_summary(raw_text: str, project: str | Path | None = None) -> dict[str, Any]:
    """Optionally draft a concise summary using configured local/API LLM, degrading cleanly offline."""
    from .llm import draft_task_summary

    ctx = resolve_project(project)
    return draft_task_summary(ctx, raw_text)


def next_tasks(
    project: str | Path | None = None,
    *,
    area: str = "",
    tag: str = "",
    horizon: str = "",
    kind: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """Recommend top ready/unblocked tasks ranked by DAG unblock leverage and priority."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    terminal = _terminal_statuses(ctx)
    tags_cfg = ctx.config.get("tags") or {}
    items = recommend_next(
        scan.tasks,
        area=area,
        tag=tag,
        horizon=horizon,
        kind=kind,
        tag_mode=str(tags_cfg.get("normalize") or "lowercase_kebab"),
        tag_aliases=dict(tags_cfg.get("aliases") or {}),
        limit=limit,
        terminal_statuses=terminal,
    )
    return {"project": ctx.config.get("project"), "count": len(items), "next": items}


def get_roadmap(project: str | Path | None = None, *, out_path: str | Path | None = None) -> dict[str, Any]:
    """Build structured horizon/blocked roadmap, optionally exporting Markdown."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    terminal = _terminal_statuses(ctx)
    roadmap = build_roadmap(scan.tasks, terminal_statuses=terminal)
    if out_path:
        dest = Path(out_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            render_roadmap_markdown(roadmap, str(ctx.config.get("project") or ctx.project_root.name)),
            encoding="utf-8",
            newline="\n",
        )
        roadmap["written_to"] = str(dest)
    return roadmap


def get_graph(
    project: str | Path | None = None,
    *,
    repair_inverse: bool = False,
    focus_id: str = "",
    depth: int = 3,
    include_mermaid: bool = False,
) -> dict[str, Any]:
    """Analyze the project task graph, critical path, optional focus subgraph, and Mermaid export."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    terminal = _terminal_statuses(ctx)
    repaired = 0
    if repair_inverse:
        by_id = scan.by_id()
        diag = analyze_graph(scan.tasks, terminal_statuses=terminal)
        for asym in diag["asymmetric_links"]:
            src = by_id.get(asym["source"])
            dst = by_id.get(asym["target"])
            if src and dst and src.source_format == "json" and dst.source_format == "json":
                changed = link_tasks_in_memory(src, asym["relation"], dst, remove=False, by_id=by_id)
                for rec in changed:
                    save_task(ctx, rec, relocate=False)
                repaired += len(changed)

    final_diag = analyze_graph(scan.tasks, terminal_statuses=terminal)
    cp_info = critical_path_and_bottlenecks(scan.tasks, terminal_statuses=terminal)
    out: dict[str, Any] = {
        "project": ctx.config.get("project"),
        "node_count": final_diag["node_count"],
        "edge_count": final_diag["edge_count"],
        "dependency_cycles": final_diag["dependency_cycles"],
        "hierarchy_cycles": final_diag["hierarchy_cycles"],
        "supersession_cycles": final_diag["supersession_cycles"],
        "broken_refs": final_diag["broken_refs"],
        "self_refs": final_diag["self_refs"],
        "asymmetric_links": final_diag["asymmetric_links"],
        "stale_invalidated_refs": final_diag["stale_invalidated_refs"],
        "critical_path": cp_info["critical_path"],
        "top_bottlenecks": cp_info["top_bottlenecks"],
        "repaired_records": repaired,
    }
    node_filter: set[str] | None = None
    if focus_id.strip():
        sub = task_subgraph(scan.tasks, focus_id.strip(), depth=depth, terminal_statuses=terminal)
        out["subgraph"] = sub
        node_filter = set(sub["node_ids"])
    if include_mermaid:
        out["mermaid"] = render_graph_mermaid(
            scan.tasks,
            edges=final_diag["edges"],
            terminal_statuses=terminal,
            node_filter=node_filter,
        )
    return out


def list_tags(project: str | Path | None = None) -> dict[str, Any]:
    """Return tag frequency counts and any project tag-policy mismatches."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    counts: Counter[str] = Counter()
    for task in scan.tasks:
        for tag in task.tags:
            counts[tag] += 1
    tags_cfg = ctx.config.get("tags") or {}
    allowed = set(tags_cfg.get("allowed") or [])
    disallowed = sorted(tag for tag in counts if allowed and tag not in allowed)
    return {
        "project": ctx.config.get("project"),
        "distinct_tags": len(counts),
        "counts": dict(counts.most_common()),
        "disallowed_tags": disallowed,
    }


def retag_tasks(
    project: str | Path | None = None,
    *,
    mapping: dict[str, str] | None = None,
    apply_aliases: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Batch rename, remove, or alias-normalize tags across JSON tasks."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    tags_cfg = ctx.config.get("tags") or {}
    mode = str(tags_cfg.get("normalize") or "lowercase_kebab")
    cfg_aliases = dict(tags_cfg.get("aliases") or {}) if apply_aliases else {}

    explicit_map: dict[str, str] = {}
    for old_key, new_val in (mapping or {}).items():
        norm_old = normalize_tags([old_key], mode=mode)
        if not norm_old:
            continue
        norm_new = normalize_tags([new_val], mode=mode) if str(new_val).strip() else []
        explicit_map[norm_old[0]] = norm_new[0] if norm_new else ""

    changes: list[dict[str, Any]] = []
    updated_ids: list[str] = []
    for task in scan.tasks:
        if task.source_format != "json":
            continue
        before = list(task.tags)
        remapped: list[str] = []
        for tag in before:
            mapped = explicit_map.get(tag, tag)
            if mapped:
                remapped.append(mapped)
        after = normalize_tags(remapped, mode=mode, aliases=cfg_aliases)
        if after == before:
            continue
        changes.append({"id": task.id, "before": before, "after": after})
        updated_ids.append(task.id)
        if not dry_run:
            task.tags = after
            task.updated = today_iso()
            save_task(ctx, task, relocate=False)

    return {
        "project": ctx.config.get("project"),
        "dry_run": dry_run,
        "updated_count": len(updated_ids),
        "updated_ids": updated_ids,
        "changes": changes,
    }


def relocate_tasks(
    project: str | Path | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Relocate misplaced or stale-slug JSON task files to their canonical layout paths."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    moves: list[dict[str, str]] = []
    written_paths: list[Path] = []
    removed_paths: list[Path] = []
    for task in scan.tasks:
        if task.source_format != "json" or task.source_path is None:
            continue
        current = task.source_path.resolve()
        expected = target_path_for_task(task, ctx, ext=".json").resolve()
        if current == expected:
            continue
        moves.append({"id": task.id, "from": str(current), "to": str(expected)})
        if not dry_run:
            old_path = task.source_path
            dest = save_task(ctx, task, relocate=True, sync_codesearch=False)
            written_paths.append(dest)
            if old_path is not None and old_path.resolve() != dest.resolve():
                removed_paths.append(old_path)
    if not dry_run and (written_paths or removed_paths):
        upsert_task_in_codesearch(ctx, written_paths, removed_paths=removed_paths)
    return {
        "project": ctx.config.get("project"),
        "dry_run": dry_run,
        "moved_count": len(moves),
        "moves": moves,
    }


def batch_update_tasks(
    task_ids: list[str],
    project: str | Path | None = None,
    *,
    status: str | None = None,
    priority: str | None = None,
    area: str | None = None,
    horizon: str | None = None,
    add_tags: list[str] | str | None = None,
    remove_tags: list[str] | str | None = None,
    check_all_acceptance: bool = False,
    add_evidence: list[str] | None = None,
    reason: str = "",
    atomic: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply uniform updates/status moves across multiple JSON tasks in one scan and batched codesearch sync."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    terminal = _terminal_statuses(ctx)
    allowed_statuses = list(ctx.config.get("statuses") or [])
    tags_cfg = ctx.config.get("tags") or {}
    norm_mode = str(tags_cfg.get("normalize") or "lowercase_kebab")
    aliases = dict(tags_cfg.get("aliases") or {})
    track_history = bool((ctx.config.get("rules") or {}).get("track_status_history", True))

    target_status = normalize_status(status) if (status is not None and status.strip()) else None
    if target_status is not None and allowed_statuses and target_status not in allowed_statuses:
        return {
            "ok": False,
            "updated_count": 0,
            "updated_ids": [],
            "errors": [f"Unknown status '{status}'. Expected one of: {', '.join(allowed_statuses)}"],
        }

    records: list[TaskRecord] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in task_ids:
        try:
            rec = _require_task(scan, raw_id)
        except KeyError as exc:
            errors.append(str(exc))
            continue
        if rec.id in seen_ids:
            continue
        if rec.source_format != "json":
            errors.append(f"{rec.id}: legacy Markdown task cannot be batch-updated before import_markdown")
            continue
        seen_ids.add(rec.id)
        records.append(rec)

    if errors and atomic:
        return {"ok": False, "dry_run": dry_run, "updated_count": 0, "updated_ids": [], "errors": errors}

    compiled = compile_validator(ctx)
    prepared: list[tuple[TaskRecord, str, str]] = []
    warnings: list[str] = []
    norm_add = normalize_tags(add_tags, mode=norm_mode, aliases=aliases) if add_tags is not None else []
    norm_rm = set(normalize_tags(remove_tags, mode=norm_mode, aliases=aliases)) if remove_tags is not None else set()
    norm_ev = [str(item).strip() for item in (add_evidence or []) if str(item).strip()]

    for rec in records:
        old_status = rec.status
        if priority is not None and priority.strip():
            rec.priority = _resolve_priority(priority, ctx)
        if area is not None:
            rec.area = area.strip().lower()
        if horizon is not None:
            rec.horizon = horizon.strip().lower()
        if norm_add:
            rec.tags = list(dict.fromkeys(rec.tags + norm_add))
        if norm_rm:
            rec.tags = [t for t in rec.tags if t not in norm_rm]
        if check_all_acceptance:
            _toggle_acceptance(rec.sections["acceptance"], ["all"], True)
        if norm_ev:
            rec.evidence = list(dict.fromkeys(rec.evidence + norm_ev))
        if target_status is not None:
            rec.status = target_status
            if old_status in {"superseded", "invalidated", "cancelled"} and target_status not in terminal:
                rec.invalidation = None
        rec.updated = today_iso()

        val = validate_task(rec, ctx, strict=(rec.status == "done"), allow_stubs=False, validator=compiled)
        if val["errors"]:
            errors.extend(val["errors"])
            if atomic:
                return {
                    "ok": False,
                    "dry_run": dry_run,
                    "updated_count": 0,
                    "updated_ids": [],
                    "errors": errors,
                    "warnings": warnings + val["warnings"],
                }
            continue
        warnings.extend(val["warnings"])
        prepared.append((rec, old_status, rec.status))

    written_paths: list[Path] = []
    removed_paths: list[Path] = []
    updated_ids: list[str] = []
    for rec, old_status, new_status in prepared:
        updated_ids.append(rec.id)
        if not dry_run:
            if track_history and old_status != new_status:
                entry: dict[str, Any] = {"from": old_status, "to": new_status, "at": now_utc_iso()}
                if reason.strip():
                    entry["reason"] = reason.strip()
                rec.history.append(entry)
            old_path = rec.source_path
            dest = save_task(ctx, rec, relocate=True, sync_codesearch=False)
            written_paths.append(dest)
            if old_path is not None and old_path.resolve() != dest.resolve():
                removed_paths.append(old_path)

    if not dry_run and (written_paths or removed_paths):
        upsert_task_in_codesearch(ctx, written_paths, removed_paths=removed_paths)

    return {
        "ok": len(errors) == 0,
        "project": ctx.config.get("project"),
        "dry_run": dry_run,
        "updated_count": len(updated_ids),
        "updated_ids": updated_ids,
        "errors": errors,
        "warnings": warnings,
    }


def validate_project(
    project: str | Path | None = None,
    *,
    strict: bool = False,
    allow_stubs: bool = False,
) -> dict[str, Any]:
    """Validate every task in a project against its template JSON Schema, graph, and rules."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    terminal = _terminal_statuses(ctx)
    baseline_ids = load_baseline_ids(ctx)

    cfg_check = validate_project_config(ctx)
    errors: list[str] = list(cfg_check["errors"]) + list(scan.duplicate_ids)
    warnings: list[str] = list(cfg_check["warnings"]) + list(scan.folder_anomalies)
    compiled = compile_validator(ctx)
    for task in scan.tasks:
        res = validate_task(
            task,
            ctx,
            strict=strict,
            allow_stubs=allow_stubs,
            in_baseline=(task.id in baseline_ids),
            validator=compiled,
        )
        errors.extend(res["errors"])
        warnings.extend(res["warnings"])

    graph_diag = analyze_graph(scan.tasks, terminal_statuses=terminal)
    rules = ctx.config.get("rules") or {}

    if rules.get("require_valid_relations", True):
        for ref in graph_diag["broken_refs"]:
            msg = f"{ref['task']}: broken {ref['relation']} reference '{ref['missing']}'"
            if (not strict) and ref["task"] in baseline_ids:
                warnings.append(msg)
            else:
                errors.append(msg)
        for sref in graph_diag["self_refs"]:
            errors.append(f"{sref['task']}: self-reference in {sref['relation']}")
        for cycle in graph_diag["dependency_cycles"]:
            errors.append("dependency cycle: " + " -> ".join(cycle))
        for cycle in graph_diag["hierarchy_cycles"]:
            errors.append("hierarchy cycle: " + " -> ".join(cycle))
        for cycle in graph_diag["supersession_cycles"]:
            errors.append("supersession cycle: " + " -> ".join(cycle))

    if rules.get("warn_on_invalidated_refs", True):
        for stale in graph_diag["stale_invalidated_refs"]:
            hint = f" (replaced by {stale['replaced_by']})" if stale["replaced_by"] else ""
            warnings.append(
                f"{stale['task']}: {stale['relation']} references invalidated task {stale['invalidated_target']}{hint}"
            )

    return {
        "ok": len(errors) == 0,
        "project": ctx.config.get("project"),
        "tasks_checked": len(scan.tasks),
        "json_tasks": sum(1 for t in scan.tasks if t.source_format == "json"),
        "markdown_tasks": sum(1 for t in scan.tasks if t.source_format == "markdown"),
        "dual_format_count": len(scan.dual_format),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }


def status_summary(project: str | Path | None = None) -> dict[str, Any]:
    """Return high-level counts by status, format, area, and priority."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    return {
        "project": ctx.config.get("project"),
        "project_root": str(ctx.project_root),
        "tasks_dir": str(ctx.tasks_dir),
        "config_path": str(ctx.config_path) if ctx.config_path else None,
        "total": len(scan.tasks),
        "by_status": dict(Counter(t.status for t in scan.tasks)),
        "by_format": dict(Counter(t.source_format for t in scan.tasks)),
        "by_priority": dict(Counter(t.priority for t in scan.tasks)),
        "by_area": dict(Counter(t.area or "(none)" for t in scan.tasks)),
        "dual_format": len(scan.dual_format),
        "non_task_markdown": len(scan.non_task_markdown),
    }


def preview_task(
    task_id: str,
    project: str | Path | None = None,
    *,
    write_temp: bool = False,
    out_path: str | Path | None = None,
    include_frontmatter: bool = True,
) -> dict[str, Any]:
    """Render Markdown preview from JSON and optionally write a cleanable temp file."""
    ctx = resolve_project(project)
    scan = load_tasks(ctx)
    task = _require_task(scan, task_id)
    md = render_markdown(task, include_frontmatter=include_frontmatter)
    written_to = ""
    if write_temp or out_path:
        written_to = str(write_temp_preview(task, ctx, out_path=out_path, include_frontmatter=include_frontmatter))
    return {
        "id": task.id,
        "written_to": written_to,
        "preview_ttl_minutes": ctx.preview_ttl_minutes,
        "markdown": md,
    }


def clean_task_previews(project: str | Path | None = None, *, expired_only: bool = False) -> dict[str, Any]:
    """Remove generated temporary Markdown preview files (all or expired by TTL)."""
    ctx = resolve_project(project)
    max_age = ctx.preview_ttl_minutes if expired_only else None
    removed = clean_previews(ctx, max_age_minutes=max_age)
    return {
        "project": ctx.config.get("project"),
        "expired_only": expired_only,
        "preview_ttl_minutes": ctx.preview_ttl_minutes,
        "removed_count": len(removed),
        "removed": removed,
    }


def import_markdown(
    project: str | Path | None = None,
    *,
    dry_run: bool = False,
    remove_md: bool = False,
    only_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Convert legacy Markdown task cards into JSON task files."""
    ctx = resolve_project(project)
    id_set = {normalize_ref_id(item) for item in (only_ids or []) if item} or None
    return import_markdown_tasks(ctx, dry_run=dry_run, remove_md=remove_md, only_ids=id_set)


def verify_migration(
    project: str | Path | None = None,
    *,
    only_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Audit dual-format Markdown vs JSON task cards to confirm lossless conversion."""
    ctx = resolve_project(project)
    id_set = {normalize_ref_id(item) for item in (only_ids or []) if item} or None
    return verify_markdown_migration(ctx, only_ids=id_set)


def prune_markdown(project: str | Path | None = None, *, apply: bool = False, force: bool = False) -> dict[str, Any]:
    """Clean up legacy Markdown cards already verified lossless in JSON form."""
    ctx = resolve_project(project)
    return prune_migrated_markdown(ctx, apply=apply, force=force)
