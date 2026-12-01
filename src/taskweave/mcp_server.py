"""Taskweave MCP server (stdio) supporting multiple projects via path or registered alias."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "taskweave"

from . import registry, service  # noqa: E402
from .config import resolve_project  # noqa: E402

MCP_INSTRUCTIONS = """\
Multi-project JSON-first task graph, schema validation, invalidation, and similarity MCP server.

CRITICAL WORKFLOW RULES (READ BEFORE CALLING TOOLS):
1. ALWAYS pass `project` explicitly (alias from `list_projects()` like `'viwo'`, `'codesearch'`, `'taskweave'`, or an absolute repo path). Never guess which project is active — call `list_projects()` first if unsure.
2. BEFORE creating any task in an unfamiliar project, call `get_project_schema(project=...)` so you use valid `area`, `kind`, `priority`, `status`, `tags`, and required sections (`what`, `why`, `how`, `verify`, `acceptance`).
3. PREVENT DUPLICATES: Keep `check_duplicates=True` (default) on `create_task(...)` or call `find_similar_tasks(query_or_id=..., project=...)` first. If a high-overlap task already exists, update or link to it instead of minting a duplicate (`force=True` overrides only when intentionally creating a distinct task).
4. UPDATE vs MOVE vs INVALIDATE:
   - Use `update_task(...)` to edit title, priority, area, tags, sections, files, evidence, or check off acceptance items (`check_acceptance=[...]`).
   - Use `move_task(task_id=..., status=..., project=...)` to change workflow status (`todo`, `inprogress`, `review`, `done`, `cancelled`, `superseded`, `invalidated`). Status transitions are logged in `history`.
   - Use `invalidate_task(target_id=..., replaced_by=..., reason=..., mode='superseded'|'invalidated', retarget_dependents=True)` when newer work replaces older work — never leave conflicting/obsolete `todo` tasks open.
   - Use `link_tasks(source_id=..., relation=..., target_id=...)` for typed graph edges (`blocks`, `blocked_by`, `related`, `parent`, `supersedes`, `invalidates`); inverse edges sync automatically.
5. FINDING WORK TO DO:
   - Call `next_tasks(project=...)` for ready, unblocked tasks ranked by priority, horizon, and downstream unblock leverage.
   - Call `list_tasks(project=..., status=..., area=..., tag=..., query=..., created_after=..., updated_after=...)` for filtered browsing (pass `include_terminal=True` to see `done`/`cancelled`/`superseded`/`invalidated` tasks).
6. VERIFY INTEGRITY: Run `validate_tasks(project=...)` after batch edits, and `task_graph(project=..., repair_inverse=True)` if asymmetric links appear.
7. MARKDOWN PREVIEWS: Tasks live as JSON. Only use `preview_task_markdown(..., write_temp=True)` when a human needs a temporary `.md` view under `.previews/`, and clean up with `clean_task_previews()`.
"""

mcp = FastMCP("taskweave", instructions=MCP_INSTRUCTIONS)


def _err(exc: Exception) -> dict[str, Any]:
    return {"error": str(exc)}


@mcp.tool()
def list_projects() -> dict[str, Any]:
    """List named projects registered in ~/.taskweave/projects.json and the active default."""
    return registry.list_projects()


@mcp.tool()
def register_project(name: str, path: str, set_default: bool = False, description: str = "") -> dict[str, Any]:
    """Register a project directory under a short alias for future CLI and MCP calls."""
    try:
        entry = registry.register_project(name, path, set_default=set_default, description=description)
        return {"registered": entry, "default": registry.load_registry().get("default", "")}
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def init_project(
    project: str = "",
    preset: str = "core",
    fmt: str = "yaml",
    storage_dir: str = "tasks",
    project_name: str = "",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Initialize a <project>/tasks/taskweave.(yaml|json) config template from core, strict, or virtualworld."""
    try:
        return service.init_project(
            project or None,
            preset=preset,
            fmt=fmt,
            storage_dir=storage_dir,
            project_name=project_name,
            overwrite=overwrite,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def get_project_schema(project: str = "", include_json_schema: bool = True) -> dict[str, Any]:
    """Inspect the resolved project template rules, areas, tag policy, and effective JSON Schema."""
    try:
        return service.get_schema(project or None, include_json_schema=include_json_schema)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def remove_project(name: str) -> dict[str, Any]:
    """Remove a registered project alias from ~/.taskweave/projects.json."""
    try:
        removed = registry.remove_project(name)
        return {"removed": removed, "name": name}
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def set_default_project(name: str) -> dict[str, Any]:
    """Set the default project alias used when `project` is omitted."""
    try:
        return registry.set_default_project(name)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def project_status(project: str = "") -> dict[str, Any]:
    """Return high-level counts by status, format, priority, and area without listing every task."""
    try:
        return service.status_summary(project or None)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def list_tasks(
    project: str = "",
    status: str = "",
    area: str = "",
    kind: str = "",
    priority: str = "",
    horizon: str = "",
    blocked: bool | None = None,
    tag: str = "",
    any_tag: bool = False,
    query: str = "",
    created_after: str = "",
    created_before: str = "",
    updated_after: str = "",
    updated_before: str = "",
    include_terminal: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """Filter and list tasks in a project (JSON tasks plus readable legacy Markdown cards)."""
    try:
        tags = [t.strip() for t in tag.split(",") if t.strip()] if tag else None
        return service.list_tasks(
            project or None,
            status=status,
            area=area,
            kind=kind,
            priority=priority,
            horizon=horizon,
            blocked=blocked,
            tags=tags,
            any_tag=any_tag,
            query=query,
            created_after=created_after,
            created_before=created_before,
            updated_after=updated_after,
            updated_before=updated_before,
            include_terminal=include_terminal,
            limit=limit,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def get_task(task_id: str, project: str = "", include_preview: bool = False) -> dict[str, Any]:
    """Retrieve full JSON details (and optional Markdown preview) for one task."""
    try:
        return service.get_task(task_id, project or None, include_preview=include_preview)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def create_task(
    title: str,
    project: str = "",
    kind: str = "",
    area: str = "",
    priority: str = "",
    status: str = "",
    horizon: str = "",
    effort: str = "",
    goal: str = "",
    tags: list[str] | None = None,
    what: str = "",
    why: str = "",
    how: str = "",
    verify: str = "",
    acceptance: list[str] | None = None,
    files: list[str] | None = None,
    relations: dict[str, Any] | None = None,
    links: dict[str, Any] | None = None,
    custom_sections: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
    check_duplicates: bool = True,
    use_semantic: bool | None = None,
    force: bool = False,
    allow_stubs: bool = False,
) -> dict[str, Any]:
    """Create a schema-validated JSON task with duplicate checking and inverse relation syncing."""
    try:
        return service.create_task(
            title,
            project or None,
            kind=kind or None,
            area=area,
            priority=priority or None,
            status=status or None,
            horizon=horizon,
            effort=effort,
            goal=goal,
            tags=tags,
            what=what,
            why=why,
            how=how,
            verify=verify,
            acceptance=acceptance,
            files=files,
            relations=relations,
            links=links,
            custom_sections=custom_sections,
            extra=extra,
            check_similar=check_duplicates,
            use_semantic=use_semantic,
            force=force,
            allow_stubs=allow_stubs,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def update_task(
    task_id: str,
    project: str = "",
    title: str | None = None,
    priority: str | None = None,
    area: str | None = None,
    horizon: str | None = None,
    effort: str | None = None,
    goal: str | None = None,
    set_tags: list[str] | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    what: str | None = None,
    why: str | None = None,
    how: str | None = None,
    verify: str | None = None,
    acceptance: list[str] | None = None,
    check_acceptance: list[str] | None = None,
    uncheck_acceptance: list[str] | None = None,
    files: list[str] | None = None,
    custom_sections: dict[str, str] | None = None,
    evidence: list[str] | None = None,
    add_evidence: list[str] | None = None,
    links: dict[str, Any] | None = None,
    wiki: list[str] | str | None = None,
    extra: dict[str, Any] | None = None,
    allow_stubs: bool = False,
) -> dict[str, Any]:
    """Update fields, tags, sections, links, evidence, or acceptance checkboxes on a JSON task."""
    try:
        return service.update_task(
            task_id,
            project or None,
            title=title,
            priority=priority,
            area=area,
            horizon=horizon,
            effort=effort,
            goal=goal,
            set_tags=set_tags,
            add_tags=add_tags,
            remove_tags=remove_tags,
            what=what,
            why=why,
            how=how,
            verify=verify,
            acceptance=acceptance,
            check_acceptance=check_acceptance,
            uncheck_acceptance=uncheck_acceptance,
            files=files,
            custom_sections=custom_sections,
            evidence=evidence,
            add_evidence=add_evidence,
            links=links,
            wiki=wiki,
            extra=extra,
            allow_stubs=allow_stubs,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def move_task(task_id: str, status: str, project: str = "", reason: str = "") -> dict[str, Any]:
    """Move a task to another workflow status (todo, inprogress, review, done, cancelled, superseded, invalidated) and record the transition in history."""
    try:
        return service.move_task(task_id, status, project or None, reason=reason)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def start_task(
    task_id: str,
    project: str = "",
    agent_id: str = "",
    model: str = "",
    predicted_outcome: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Atomically claim a task and move it to inprogress so parallel agents never start the same task."""
    try:
        return service.start_task(
            task_id,
            project or None,
            agent_id=agent_id,
            model=model,
            predicted_outcome=predicted_outcome,
            reason=reason,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def log_task_progress(
    task_id: str,
    note: str,
    project: str = "",
    agent_id: str = "",
    issue: str = "",
    observed_outcome: str = "",
) -> dict[str, Any]:
    """Append a timestamped mid-flight progress note, issue/blocker, or partial observed outcome to a task."""
    try:
        return service.log_task_progress(
            task_id,
            note,
            project or None,
            agent_id=agent_id,
            issue=issue,
            observed_outcome=observed_outcome,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def complete_task(
    task_id: str,
    project: str = "",
    status: str = "done",
    observed_outcome: str = "",
    evidence: list[str] | None = None,
    check_all_acceptance: bool = False,
    provenance: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Advance an inprogress task to review or done, enforcing SIM observed_outcome/evidence/acceptance and clearing the claim."""
    try:
        return service.complete_task(
            task_id,
            project or None,
            status=status,
            observed_outcome=observed_outcome,
            evidence=evidence,
            check_all_acceptance=check_all_acceptance,
            provenance=provenance,
            reason=reason,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def release_task(
    task_id: str,
    project: str = "",
    reason: str = "",
    agent_id: str = "",
) -> dict[str, Any]:
    """Release a claimed inprogress task back to todo with a logged reason so another parallel agent can claim it."""
    try:
        return service.release_task(
            task_id,
            project or None,
            reason=reason,
            agent_id=agent_id,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def link_tasks(
    source_id: str,
    relation: str,
    target_id: str,
    project: str = "",
    remove: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Add or remove a typed edge (blocks, blocked_by, depends_on, related, parent, children, supersedes, invalidates) plus inverse."""
    try:
        return service.link_tasks(source_id, relation, target_id, project or None, remove=remove, strict=strict)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def invalidate_task(
    target_id: str,
    project: str = "",
    replaced_by: str = "",
    reason: str = "",
    mode: str = "superseded",
    retarget_dependents: bool = False,
) -> dict[str, Any]:
    """Supersede or invalidate an older task, link its replacement, and inspect or retarget dependents."""
    try:
        return service.invalidate_task(
            target_id,
            project or None,
            replaced_by=replaced_by,
            reason=reason,
            mode=mode,
            retarget_dependents=retarget_dependents,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def find_similar_tasks(
    query_or_id: str,
    project: str = "",
    include_code: bool = True,
    include_terminal: bool = True,
    use_semantic: bool | None = None,
    explain: bool = False,
    limit: int = 8,
) -> dict[str, Any]:
    """Compare an idea or existing task against project tasks (plus codesearch code hits when indexed)."""
    try:
        return service.find_similar_tasks(
            query_or_id,
            project or None,
            include_code=include_code,
            include_terminal=include_terminal,
            use_semantic=use_semantic,
            explain=explain,
            limit=limit,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def next_tasks(
    project: str = "",
    area: str = "",
    tag: str = "",
    horizon: str = "",
    kind: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """Return unblocked active tasks ranked by priority, horizon, and downstream unblock leverage."""
    try:
        return service.next_tasks(
            project or None,
            area=area,
            tag=tag,
            horizon=horizon,
            kind=kind,
            limit=limit,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def task_graph(
    project: str = "",
    repair_inverse: bool = False,
    focus_id: str = "",
    depth: int = 3,
    include_mermaid: bool = False,
) -> dict[str, Any]:
    """Analyze dependency/hierarchy cycles, critical path, bottlenecks, optional focus_id subgraph, and Mermaid export."""
    try:
        return service.get_graph(
            project or None,
            repair_inverse=repair_inverse,
            focus_id=focus_id,
            depth=depth,
            include_mermaid=include_mermaid,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def task_tags(project: str = "") -> dict[str, Any]:
    """Summarize tag frequencies and flag any tag-policy mismatches in the project."""
    try:
        return service.list_tags(project or None)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def retag_tasks(
    project: str = "",
    mapping: dict[str, str] | None = None,
    apply_aliases: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Batch rename, remove, or alias-normalize tags across JSON tasks."""
    try:
        return service.retag_tasks(
            project or None,
            mapping=mapping,
            apply_aliases=apply_aliases,
            dry_run=dry_run,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def relocate_tasks(project: str = "", dry_run: bool = False) -> dict[str, Any]:
    """Move misplaced or stale-slug JSON task files to their canonical layout paths and sync codesearch."""
    try:
        return service.relocate_tasks(project or None, dry_run=dry_run)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def batch_update_tasks(
    task_ids: list[str],
    project: str = "",
    status: str | None = None,
    priority: str | None = None,
    area: str | None = None,
    horizon: str | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    check_all_acceptance: bool = False,
    add_evidence: list[str] | None = None,
    reason: str = "",
    atomic: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically update or move multiple JSON tasks in one scan and batched codesearch sync."""
    try:
        return service.batch_update_tasks(
            task_ids,
            project or None,
            status=status,
            priority=priority,
            area=area,
            horizon=horizon,
            add_tags=add_tags,
            remove_tags=remove_tags,
            check_all_acceptance=check_all_acceptance,
            add_evidence=add_evidence,
            reason=reason,
            atomic=atomic,
            dry_run=dry_run,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def validate_tasks(project: str = "", strict: bool = False, allow_stubs: bool = False) -> dict[str, Any]:
    """Validate all tasks in a project against its JSON/YAML template and graph integrity rules."""
    try:
        return service.validate_project(project or None, strict=strict, allow_stubs=allow_stubs)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def preview_task_markdown(
    task_id: str,
    project: str = "",
    write_temp: bool = False,
    include_frontmatter: bool = True,
) -> dict[str, Any]:
    """Render Markdown from a JSON task and optionally write a temporary file under .previews/."""
    try:
        return service.preview_task(
            task_id,
            project or None,
            write_temp=write_temp,
            include_frontmatter=include_frontmatter,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def clean_task_previews(project: str = "", expired_only: bool = False) -> dict[str, Any]:
    """Delete temporary Markdown preview files (all or expired by configured TTL) under .previews/."""
    try:
        return service.clean_task_previews(project or None, expired_only=expired_only)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def get_roadmap(project: str = "", out_path: str = "") -> dict[str, Any]:
    """Build structured horizon and blocked buckets for active tasks in the project, optionally writing Markdown."""
    try:
        return service.get_roadmap(project or None, out_path=out_path or None)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def import_markdown(
    project: str = "",
    dry_run: bool = False,
    remove_md: bool = False,
    only_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Convert legacy Markdown task cards into schema-aligned JSON files with lossless verification."""
    try:
        return service.import_markdown(
            project or None,
            dry_run=dry_run,
            remove_md=remove_md,
            only_ids=only_ids,
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def verify_migration(project: str = "", only_ids: list[str] | None = None) -> dict[str, Any]:
    """Audit legacy Markdown cards vs converted JSON tasks to confirm lossless conversion."""
    try:
        return service.verify_migration(project or None, only_ids=only_ids)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def prune_markdown(project: str = "", apply: bool = False, force: bool = False) -> dict[str, Any]:
    """Safely prune legacy Markdown cards only after verifying lossless JSON counterparts."""
    try:
        return service.prune_markdown(project or None, apply=apply, force=force)
    except Exception as exc:
        return _err(exc)


@mcp.resource("taskweave://schema")
def default_schema_resource() -> str:
    """Return resolved template and JSON Schema for the current default project."""
    ctx = resolve_project(None)
    return json.dumps(service.get_schema(ctx.project_root), indent=2)


_TOOL_PARAM_DOCS: list[tuple[Any, dict[str, str]]] = [
    (register_project, {
        "name": "Short alias for future CLI and MCP calls (e.g. 'viwo', 'codesearch', 'taskweave').",
        "path": "Absolute path to the project repository or tasks root directory.",
        "set_default": "If true, make this alias the default project when `project` is omitted.",
        "description": "Optional one-line human description of what this project contains.",
    }),
    (init_project, {
        "project": "Target repo path or registered alias (defaults to current working directory).",
        "preset": "Schema template preset: 'core' (lightweight), 'strict' (enforces rich sections/tags), or 'virtualworld'.",
        "fmt": "Config file format: 'yaml' (default) or 'json'.",
        "storage_dir": "Subdirectory inside the repo where task JSON files live (default 'tasks').",
        "project_name": "Human-readable project name written into taskweave config.",
        "overwrite": "If true, overwrite an existing taskweave.(yaml|json) config.",
    }),
    (get_project_schema, {
        "project": "Project alias (from list_projects()) or repo path.",
        "include_json_schema": "If true (default), include the full effective JSON Schema alongside allowed areas, kinds, statuses, and tag policy.",
    }),
    (list_tasks, {
        "project": "Project alias (from list_projects(), e.g. 'viwo', 'codesearch', 'taskweave') or repo path.",
        "status": "Optional exact workflow status filter (e.g. 'todo', 'inprogress', 'review', 'done', 'cancelled', 'superseded', 'invalidated').",
        "area": "Optional area/domain folder filter (check get_project_schema() for valid areas).",
        "kind": "Optional task kind filter (e.g. 'task', 'bug', 'feature', 'epic', 'chore').",
        "priority": "Optional priority filter (e.g. 'p0', 'p1', 'p2', 'p3' or 'high', 'medium', 'low').",
        "tag": "Optional comma-separated tags (e.g. 'search,mcp'). Matches ALL tags unless `any_tag=True`.",
        "any_tag": "If true, match tasks containing ANY tag in `tag` (OR) instead of requiring ALL tags (AND).",
        "query": "Optional substring/keyword search across task title, id, tags, and body sections.",
        "created_after": "Optional lower bound on task creation date ('YYYY-MM-DD' or ISO-8601 timestamp).",
        "updated_after": "Optional lower bound on task last-updated date ('YYYY-MM-DD' or ISO-8601 timestamp).",
        "include_terminal": "If false (default), hides terminal tasks (done, cancelled, superseded, invalidated). Set true to include them.",
        "limit": "Maximum number of tasks to return (default 50).",
    }),
    (get_task, {
        "task_id": "Exact task ID (e.g. 'task-12', 'bug-3').",
        "project": "Project alias (from list_projects()) or repo path.",
        "include_preview": "If true, include a rendered Markdown string preview alongside the structured JSON payload.",
    }),
    (create_task, {
        "title": "Clear, concise task title (e.g. 'Add stage-2 reranker support').",
        "project": "Project alias (from list_projects()) or repo path.",
        "kind": "Task kind from project schema (e.g. 'task', 'bug', 'feature'). Leave empty for project default.",
        "area": "Domain/folder area from get_project_schema() (e.g. 'engine', 'ui', 'search').",
        "priority": "Priority level from project schema (e.g. 'p0', 'p1', 'p2', 'p3').",
        "status": "Initial workflow status (default 'todo').",
        "horizon": "Planning horizon bucket (e.g. 'now', 'next', 'later').",
        "effort": "Optional effort estimate (e.g. 'S', 'M', 'L').",
        "goal": "Optional parent goal or milestone name.",
        "tags": "List of lowercase tags (e.g. ['search', 'performance']). Check task_tags() or get_project_schema() for existing tags.",
        "what": "Concrete description of what needs to be built or fixed.",
        "why": "Rationale / user impact explaining why this task matters.",
        "how": "Implementation notes, design approach, or edge cases.",
        "verify": "Exact verification steps or test commands that prove the task is done.",
        "acceptance": "List of concrete acceptance criteria strings (stored as checkable items).",
        "files": "List of repo-relative file paths relevant to this task (forward slashes).",
        "relations": "Optional typed graph edges dict, e.g. {'blocks': ['task-4'], 'parent': 'task-1', 'related': ['bug-2']}.",
        "links": "Optional external links dict (PRs, docs, issues).",
        "custom_sections": "Optional project-specific extra markdown/text sections dict.",
        "extra": "Optional project-specific metadata fields dict.",
        "check_duplicates": "If true (default), checks existing tasks (and codesearch if indexed) for high overlap and warns/blocks duplicates unless force=True.",
        "use_semantic": "Optional override to enable/disable embedding similarity during duplicate checking.",
        "force": "If true, bypass duplicate-detection guard and create the task anyway.",
        "allow_stubs": "If true, allow creating minimal draft tasks without filling all strict required sections.",
    }),
    (update_task, {
        "task_id": "Exact task ID to update (e.g. 'task-12').",
        "project": "Project alias (from list_projects()) or repo path.",
        "title": "New task title (leave null to keep current).",
        "priority": "New priority level (leave null to keep current).",
        "area": "New area/domain (leave null to keep current).",
        "horizon": "New horizon bucket (leave null to keep current).",
        "effort": "New effort estimate (leave null to keep current).",
        "goal": "New goal/milestone (leave null to keep current).",
        "set_tags": "Replace the entire tag list with these tags.",
        "add_tags": "Append these tags without removing existing ones.",
        "remove_tags": "Remove these specific tags from the task.",
        "what": "Updated 'what' section text.",
        "why": "Updated 'why' section text.",
        "how": "Updated 'how' section text.",
        "verify": "Updated 'verify' section text.",
        "acceptance": "Replace the full acceptance criteria list.",
        "check_acceptance": "List of acceptance item substrings or 1-based indices to mark as checked/done.",
        "uncheck_acceptance": "List of acceptance item substrings or 1-based indices to uncheck.",
        "files": "Replace the list of associated repo-relative file paths.",
        "add_evidence": "Append completion/verification evidence notes (e.g. test output, commit SHA, PR link).",
        "allow_stubs": "If true, skip strict required-section completeness checks during this update.",
    }),
    (move_task, {
        "task_id": "Exact task ID to move (e.g. 'task-12').",
        "status": "Target workflow status: 'todo', 'inprogress', 'review', 'done', 'cancelled', 'superseded', or 'invalidated'.",
        "project": "Project alias (from list_projects()) or repo path.",
    }),
    (link_tasks, {
        "source_id": "Source task ID (e.g. 'task-10').",
        "relation": "Typed edge kind: 'blocks', 'blocked_by', 'related', 'parent', 'supersedes', or 'invalidates'. Inverse edge is synced automatically.",
        "target_id": "Target task ID (e.g. 'task-12').",
        "project": "Project alias (from list_projects()) or repo path.",
        "remove": "If true, remove this edge (and its inverse) instead of adding it.",
    }),
    (invalidate_task, {
        "target_id": "Task ID being superseded or invalidated.",
        "project": "Project alias (from list_projects()) or repo path.",
        "replaced_by": "Optional task ID that replaces `target_id` (creates supersedes/superseded_by link).",
        "reason": "Human-readable explanation of why this task is no longer valid.",
        "mode": "Terminal status to apply: 'superseded' (replaced by newer task) or 'invalidated' (obsolete/disproven).",
        "retarget_dependents": "If true and `replaced_by` is provided, automatically re-point open dependents and child subtasks from `target_id` onto `replaced_by`.",
    }),
    (find_similar_tasks, {
        "query_or_id": "Either a free-text idea/description (e.g. 'prune stale vector cache') OR an existing task ID (e.g. 'task-5').",
        "project": "Project alias (from list_projects()) or repo path.",
        "include_code": "If true (default), also query codesearch (when indexed) to surface related code files/functions.",
        "use_semantic": "Optional override to enable/disable vector similarity.",
        "limit": "Maximum number of similar tasks to return (default 8).",
    }),
    (next_tasks, {
        "project": "Project alias (from list_projects()) or repo path.",
        "area": "Optional area filter.",
        "tag": "Optional single tag filter.",
        "limit": "Maximum number of ready unblocked tasks to return (default 10).",
    }),
    (task_graph, {
        "project": "Project alias (from list_projects()) or repo path.",
        "repair_inverse": "If true, automatically add missing inverse edges (e.g. missing blocked_by for a blocks edge).",
    }),
    (task_tags, {
        "project": "Project alias (from list_projects()) or repo path.",
    }),
    (validate_tasks, {
        "project": "Project alias (from list_projects()) or repo path.",
        "strict": "If true, treat warnings as errors.",
        "allow_stubs": "If true, allow stub tasks with incomplete sections during validation.",
    }),
    (preview_task_markdown, {
        "task_id": "Exact task ID to render as Markdown.",
        "project": "Project alias (from list_projects()) or repo path.",
        "write_temp": "If true, also write a temporary .md file under .previews/ (clean up with clean_task_previews()).",
        "include_frontmatter": "If true (default), include YAML frontmatter at top of rendered Markdown.",
    }),
    (clean_task_previews, {
        "project": "Project alias (from list_projects()) or repo path.",
        "expired_only": "If true, delete only preview files older than the configured TTL; if false (default), delete all previews.",
    }),
    (get_roadmap, {
        "project": "Project alias (from list_projects()) or repo path.",
    }),
    (import_markdown, {
        "project": "Project alias (from list_projects()) or repo path.",
        "dry_run": "If true, report what would be imported without writing JSON files.",
        "remove_md": "If true, delete legacy .md files after lossless JSON conversion.",
        "only_ids": "Optional list of specific task IDs to import.",
    }),
    (verify_migration, {
        "project": "Project alias (from list_projects()) or repo path.",
        "only_ids": "Optional list of specific task IDs to verify.",
    }),
    (prune_markdown, {
        "project": "Project alias (from list_projects()) or repo path.",
        "apply": "If false (default), dry-run only; set true to actually delete verified legacy .md files.",
        "force": "If true, prune even if minor non-lossless diff warnings exist.",
    }),
]
for _tool_obj, _pdocs in _TOOL_PARAM_DOCS:
    _props = _tool_obj.parameters.get("properties", {})
    for _pname, _pdesc in _pdocs.items():
        if _pname in _props:
            _props[_pname]["description"] = _pdesc


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
