"""Task dependency, relationship, and invalidation graph engine."""
from __future__ import annotations

from typing import Any

from .models import (
    DEFAULT_TERMINAL_STATUSES,
    HORIZON_WEIGHT,
    INVERSE_RELATIONS,
    PRIORITY_WEIGHT,
    RELATION_KEYS,
    TaskRecord,
    normalize_tag,
    now_utc_iso,
    parse_task_id,
    today_iso,
)


def _edge_list(task: TaskRecord, rel_key: str) -> list[str]:
    val = task.relations.get(rel_key)
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val else []
    return list(val)


def _append_rel(task: TaskRecord, rel_key: str, target_id: str) -> bool:
    if rel_key == "parent":
        if task.relations.get("parent") == target_id:
            return False
        task.relations["parent"] = target_id
        return True
    existing = list(task.relations.get(rel_key) or [])
    if target_id in existing:
        return False
    existing.append(target_id)
    task.relations[rel_key] = existing
    return True


def _remove_rel(task: TaskRecord, rel_key: str, target_id: str) -> bool:
    if rel_key == "parent":
        if task.relations.get("parent") == target_id:
            task.relations["parent"] = None
            return True
        return False
    existing = list(task.relations.get(rel_key) or [])
    if target_id not in existing:
        return False
    task.relations[rel_key] = [item for item in existing if item != target_id]
    return True


def link_tasks_in_memory(
    source: TaskRecord,
    relation: str,
    target: TaskRecord,
    *,
    remove: bool = False,
    by_id: dict[str, TaskRecord] | None = None,
) -> list[TaskRecord]:
    """Add or remove a relation edge and its canonical inverse between two TaskRecords."""
    if source.id == target.id:
        raise ValueError(f"Cannot create self-reference on {source.id}")
    if relation not in RELATION_KEYS:
        raise ValueError(f"Unsupported relation '{relation}'. Expected one of: {', '.join(RELATION_KEYS)}")

    changed: list[TaskRecord] = []
    op = _remove_rel if remove else _append_rel

    # Cleanly detach previous parent's children reference when reparenting.
    if not remove and by_id is not None:
        if relation == "parent":
            old_parent_id = source.relations.get("parent")
            if isinstance(old_parent_id, str) and old_parent_id and old_parent_id != target.id:
                old_parent = by_id.get(old_parent_id)
                if old_parent is not None and _remove_rel(old_parent, "children", source.id):
                    old_parent.updated = today_iso()
                    changed.append(old_parent)
        elif relation == "children":
            old_parent_id = target.relations.get("parent")
            if isinstance(old_parent_id, str) and old_parent_id and old_parent_id != source.id:
                old_parent = by_id.get(old_parent_id)
                if old_parent is not None and _remove_rel(old_parent, "children", target.id):
                    old_parent.updated = today_iso()
                    changed.append(old_parent)

    if op(source, relation, target.id):
        source.updated = today_iso()
        if source not in changed:
            changed.append(source)

    if relation == "depends_on":
        if not remove:
            if _append_rel(target, "blocks", source.id):
                target.updated = today_iso()
                if target not in changed:
                    changed.append(target)
        else:
            if target.id not in _edge_list(source, "blocked_by") and _remove_rel(target, "blocks", source.id):
                target.updated = today_iso()
                if target not in changed:
                    changed.append(target)
        return changed

    if relation == "blocked_by" and remove:
        if target.id not in _edge_list(source, "depends_on") and _remove_rel(target, "blocks", source.id):
            target.updated = today_iso()
            if target not in changed:
                changed.append(target)
        return changed

    if relation == "blocks" and remove:
        removed_inv = _remove_rel(target, "blocked_by", source.id)
        removed_dep = _remove_rel(target, "depends_on", source.id)
        if removed_inv or removed_dep:
            target.updated = today_iso()
            if target not in changed:
                changed.append(target)
        return changed

    inverse = INVERSE_RELATIONS.get(relation)
    if inverse and op(target, inverse, source.id):
        target.updated = today_iso()
        if target not in changed:
            changed.append(target)

    return changed


def open_blockers_for(task: TaskRecord, by_id: dict[str, TaskRecord], terminal: set[str]) -> list[str]:
    """Return sorted IDs of non-terminal blockers holding this task back."""
    blockers = set(_edge_list(task, "blocked_by") + _edge_list(task, "depends_on"))
    for other in by_id.values():
        if task.id in _edge_list(other, "blocks"):
            blockers.add(other.id)

    open_ids: list[str] = []
    for bid in sorted(blockers):
        blocker = by_id.get(bid)
        if blocker is None or blocker.status not in terminal:
            open_ids.append(bid)
    return open_ids


def _find_cycles(nodes: dict[str, list[str]]) -> list[list[str]]:
    """Detect directed cycles using 3-color DFS."""
    state: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[list[str]] = []
    seen_sigs: set[tuple[str, ...]] = set()

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in nodes.get(node, ()):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 0:
                dfs(nxt)
            elif nxt_state == 1 and nxt in stack:
                idx = stack.index(nxt)
                cycle = stack[idx:] + [nxt]
                sig = tuple(sorted(cycle[:-1]))
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    cycles.append(cycle)
        stack.pop()
        state[node] = 2

    for node in sorted(nodes):
        if state.get(node, 0) == 0:
            dfs(node)
    return cycles


def analyze_graph(tasks: list[TaskRecord], *, terminal_statuses: set[str] | None = None) -> dict[str, Any]:
    """Build full typed graph diagnostics: edges, cycles, broken refs, and stale invalidation links."""
    terminal = set(terminal_statuses) if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    by_id = {t.id: t for t in tasks}

    dep_adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    sup_adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    hier_adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    broken_refs: list[dict[str, str]] = []
    self_refs: list[dict[str, str]] = []
    asymmetric_links: list[dict[str, str]] = []
    stale_invalidated_refs: list[dict[str, str]] = []
    edges: list[dict[str, str]] = []

    for task in tasks:
        for rel_key in RELATION_KEYS:
            for dst_id in _edge_list(task, rel_key):
                edges.append({"source": task.id, "relation": rel_key, "target": dst_id})
                if dst_id == task.id:
                    self_refs.append({"task": task.id, "relation": rel_key})
                    continue
                target = by_id.get(dst_id)
                if target is None:
                    broken_refs.append({"task": task.id, "relation": rel_key, "missing": dst_id})
                    continue

                if rel_key == "blocks":
                    if task.id not in _edge_list(target, "blocked_by") and task.id not in _edge_list(target, "depends_on"):
                        asymmetric_links.append({
                            "source": task.id,
                            "relation": rel_key,
                            "target": dst_id,
                            "expected_inverse": "blocked_by",
                        })
                elif rel_key == "depends_on":
                    if task.id not in _edge_list(target, "blocks"):
                        asymmetric_links.append({
                            "source": task.id,
                            "relation": rel_key,
                            "target": dst_id,
                            "expected_inverse": "blocks",
                        })
                else:
                    inverse = INVERSE_RELATIONS.get(rel_key)
                    if inverse and task.id not in _edge_list(target, inverse):
                        asymmetric_links.append({
                            "source": task.id,
                            "relation": rel_key,
                            "target": dst_id,
                            "expected_inverse": inverse,
                        })

                if rel_key == "blocks":
                    dep_adj[task.id].append(dst_id)
                elif rel_key in {"blocked_by", "depends_on"}:
                    dep_adj[dst_id].append(task.id)
                elif rel_key in {"supersedes", "invalidates"}:
                    sup_adj[task.id].append(dst_id)
                elif rel_key == "children":
                    hier_adj[task.id].append(dst_id)
                elif rel_key == "parent":
                    hier_adj[dst_id].append(task.id)

                if (
                    task.status not in terminal
                    and rel_key in {"blocked_by", "depends_on", "parent", "related"}
                    and (target.status in {"superseded", "invalidated"} or target.invalidation is not None)
                ):
                    replacements = _edge_list(target, "superseded_by") + _edge_list(target, "invalidated_by")
                    if target.invalidation and target.invalidation.get("by"):
                        replacements.append(str(target.invalidation["by"]))
                    stale_invalidated_refs.append({
                        "task": task.id,
                        "relation": rel_key,
                        "invalidated_target": dst_id,
                        "replaced_by": replacements[0] if replacements else "",
                    })

    # Deduplicate adjacency lists for clean DFS and metrics.
    dep_adj = {k: sorted(set(v)) for k, v in dep_adj.items()}
    sup_adj = {k: sorted(set(v)) for k, v in sup_adj.items()}
    hier_adj = {k: sorted(set(v)) for k, v in hier_adj.items()}

    dependency_cycles = _find_cycles(dep_adj)
    supersession_cycles = _find_cycles(sup_adj)
    hierarchy_cycles = _find_cycles(hier_adj)

    return {
        "node_count": len(tasks),
        "edge_count": len(edges),
        "edges": edges,
        "dep_adjacency": dep_adj,
        "sup_adjacency": sup_adj,
        "hier_adjacency": hier_adj,
        "dependency_cycles": dependency_cycles,
        "supersession_cycles": supersession_cycles,
        "hierarchy_cycles": hierarchy_cycles,
        "broken_refs": broken_refs,
        "self_refs": self_refs,
        "asymmetric_links": asymmetric_links,
        "stale_invalidated_refs": stale_invalidated_refs,
    }


def _downstream_metrics(task_id: str, adj: dict[str, list[str]], active_ids: set[str]) -> tuple[int, int]:
    """Compute (unique reachable active dependents, longest path depth)."""
    reachable: set[str] = set()
    memo: dict[str, int] = {}

    def depth(node: str, visiting: set[str]) -> int:
        if node in memo:
            return memo[node]
        best = 0
        for nxt in adj.get(node, ()):
            if nxt not in active_ids or nxt in visiting:
                continue
            reachable.add(nxt)
            cand = 1 + depth(nxt, visiting | {nxt})
            if cand > best:
                best = cand
        memo[node] = best
        return best

    longest = depth(task_id, {task_id})
    return len(reachable), longest


def apply_invalidation(
    tasks: list[TaskRecord],
    target_id: str,
    *,
    by_id: str | None = None,
    reason: str = "",
    mode: str = "superseded",
    retarget_dependents: bool = False,
    allowed_statuses: set[str] | None = None,
    terminal_statuses: set[str] | None = None,
) -> dict[str, Any]:
    """Invalidate or supersede target_id, wire replacement edges, and inspect/retarget impact."""
    by_map = {t.id: t for t in tasks}
    if target_id not in by_map:
        raise KeyError(f"Task '{target_id}' not found")

    target = by_map[target_id]
    replacement: TaskRecord | None = None
    if by_id:
        if by_id == target_id:
            raise ValueError("Replacement task cannot be the same as the invalidated task")
        if by_id not in by_map:
            raise KeyError(f"Replacement task '{by_id}' not found")
        replacement = by_map[by_id]

    terminal = terminal_statuses if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    if mode == "cancelled":
        target_status = "cancelled"
    elif mode == "invalidated":
        target_status = "invalidated" if (allowed_statuses is None or "invalidated" in allowed_statuses) else "superseded"
    else:
        target_status = "superseded"
    modified: dict[str, TaskRecord] = {target.id: target}

    target.status = target_status
    target.updated = today_iso()
    target.invalidation = {
        "mode": mode,
        "by": replacement.id if replacement else None,
        "reason": reason.strip(),
        "at": now_utc_iso(),
    }

    if replacement is not None:
        rel_pair = ("invalidates", "invalidated_by") if mode == "invalidated" else ("supersedes", "superseded_by")
        _append_rel(replacement, rel_pair[0], target.id)
        _append_rel(target, rel_pair[1], replacement.id)
        if mode == "superseded" and replacement.id not in _edge_list(target, "superseded_by"):
            _append_rel(target, "superseded_by", replacement.id)
        replacement.updated = today_iso()
        modified[replacement.id] = replacement

    impacted: list[dict[str, str]] = []
    retargeted: list[str] = []
    warnings: list[str] = []
    for other in tasks:
        if other.id in {target.id, replacement.id if replacement else ""}:
            continue
        if other.status in terminal:
            continue
        refs_found = [
            rel_key for rel_key in ("blocked_by", "depends_on", "parent", "related")
            if target.id in _edge_list(other, rel_key)
        ]
        if not refs_found:
            continue
        impacted.append({"id": other.id, "status": other.status, "relations": refs_found})

        if retarget_dependents and replacement is not None:
            touched = False
            for rel_key in ("blocked_by", "depends_on"):
                if _remove_rel(other, rel_key, target.id):
                    _remove_rel(target, "blocks", other.id)
                    _append_rel(other, rel_key, replacement.id)
                    _append_rel(replacement, "blocks", other.id)
                    touched = True
            if _remove_rel(other, "parent", target.id):
                _remove_rel(target, "children", other.id)
                _append_rel(other, "parent", replacement.id)
                _append_rel(replacement, "children", other.id)
                touched = True
            if touched:
                other.updated = today_iso()
                modified[other.id] = other
                modified[replacement.id] = replacement
                retargeted.append(other.id)
        elif "parent" in refs_found:
            if replacement is not None:
                warnings.append(
                    f"Open child {other.id} still points to {target_status} parent {target.id}; "
                    f"pass retarget_dependents=True to reparent onto {replacement.id}"
                )
            else:
                warnings.append(
                    f"Open child {other.id} is orphaned under {target_status} parent {target.id} with no replacement parent"
                )

    return {
        "invalidated": target.id,
        "mode": mode,
        "status": target.status,
        "replaced_by": replacement.id if replacement else None,
        "impacted_tasks": impacted,
        "retargeted_tasks": retargeted,
        "warnings": warnings,
        "modified_records": list(modified.values()),
    }


def recommend_next(
    tasks: list[TaskRecord],
    *,
    area: str = "",
    tag: str = "",
    horizon: str = "",
    kind: str = "",
    tag_mode: str = "lowercase_kebab",
    tag_aliases: dict[str, str] | None = None,
    limit: int = 10,
    terminal_statuses: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Rank unblocked non-terminal tasks by priority, horizon, and unblock leverage."""
    terminal = set(terminal_statuses) if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    by_id = {t.id: t for t in tasks}
    active_ids = {t.id for t in tasks if t.status not in terminal}
    diag = analyze_graph(tasks, terminal_statuses=terminal)
    adj = diag["dep_adjacency"]

    area_tokens = {part.strip().lower() for part in area.split(",") if part.strip()} if area else set()
    horizon_tokens = {part.strip().lower() for part in horizon.split(",") if part.strip()} if horizon else set()
    kind_tokens = {part.strip().lower() for part in kind.split(",") if part.strip()} if kind else set()
    norm_tag = normalize_tag(tag, mode=tag_mode, aliases=tag_aliases) if tag.strip() else ""

    ready: list[dict[str, Any]] = []
    for task in tasks:
        if task.id not in active_ids:
            continue
        if area_tokens and task.area not in area_tokens:
            continue
        if horizon_tokens and task.horizon.strip().lower() not in horizon_tokens:
            continue
        if kind_tokens and task.kind.strip().lower() not in kind_tokens:
            continue
        if norm_tag and norm_tag not in task.tags:
            continue
        blockers = open_blockers_for(task, by_id, terminal)
        if blockers:
            continue

        unblocks_total, longest_chain = _downstream_metrics(task.id, adj, active_ids)
        score = (
            PRIORITY_WEIGHT.get(task.priority, 2) * 100
            + HORIZON_WEIGHT.get(task.horizon, 0) * 30
            + (20 if task.status == "inprogress" else 0)
            + longest_chain * 15
            + unblocks_total * 5
        )
        ready.append({
            "id": task.id,
            "kind": task.kind,
            "title": task.title,
            "status": task.status,
            "priority": task.priority,
            "area": task.area,
            "horizon": task.horizon,
            "tags": list(task.tags),
            "unblocks_total": unblocks_total,
            "longest_chain": longest_chain,
            "score": score,
            "path": str(task.source_path) if task.source_path else "",
        })

    ready.sort(key=lambda item: (-item["score"], item["id"]))
    return ready[:limit]


def critical_path_and_bottlenecks(
    tasks: list[TaskRecord],
    terminal_statuses: set[str] | None = None,
    *,
    top_k: int = 10,
) -> dict[str, Any]:
    """Compute longest active dependency chain (critical_path) and top active bottleneck tasks."""
    terminal = set(terminal_statuses) if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    by_id = {t.id: t for t in tasks}
    active_ids = {t.id for t in tasks if t.status not in terminal}
    diag = analyze_graph(tasks, terminal_statuses=terminal)
    adj = diag["dep_adjacency"]

    best_path_memo: dict[str, list[str]] = {}

    def longest_path_from(node: str, visiting: set[str]) -> list[str]:
        if node in best_path_memo:
            return best_path_memo[node]
        best_tail: list[str] = []
        for nxt in adj.get(node, ()):
            if nxt not in active_ids or nxt in visiting:
                continue
            cand_tail = longest_path_from(nxt, visiting | {nxt})
            if len(cand_tail) > len(best_tail) or (len(cand_tail) == len(best_tail) and cand_tail < best_tail):
                best_tail = cand_tail
        path = [node] + best_tail
        if len(visiting) == 1:
            best_path_memo[node] = path
        return path

    critical_path: list[str] = []
    bottlenecks: list[dict[str, Any]] = []
    for task_id in sorted(active_ids):
        path = longest_path_from(task_id, {task_id})
        if len(path) >= 2:
            if len(path) > len(critical_path) or (len(path) == len(critical_path) and path < critical_path):
                critical_path = path

        unblocks_total, longest_chain = _downstream_metrics(task_id, adj, active_ids)
        if unblocks_total > 0:
            rec = by_id[task_id]
            bottlenecks.append({
                "id": rec.id,
                "title": rec.title,
                "status": rec.status,
                "priority": rec.priority,
                "area": rec.area,
                "unblocks_total": unblocks_total,
                "longest_chain": longest_chain,
            })

    bottlenecks.sort(
        key=lambda item: (
            -item["unblocks_total"],
            -item["longest_chain"],
            -PRIORITY_WEIGHT.get(item["priority"], 2),
            item["id"],
        )
    )
    return {
        "critical_path": critical_path,
        "top_bottlenecks": bottlenecks[:top_k],
    }


def task_subgraph(
    tasks: list[TaskRecord],
    focus_id: str,
    *,
    depth: int = 3,
    terminal_statuses: set[str] | None = None,
) -> dict[str, Any]:
    """Extract transitive blockers, dependents, hierarchy, lineage, and neighborhood edges around focus_id."""
    terminal = set(terminal_statuses) if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    by_id = {t.id: t for t in tasks}
    _, _, canonical_focus = parse_task_id(focus_id)
    resolved_id = canonical_focus if canonical_focus in by_id else focus_id
    if resolved_id not in by_id:
        raise KeyError(f"Task '{focus_id}' not found")

    diag = analyze_graph(tasks, terminal_statuses=terminal)
    dep_adj = diag["dep_adjacency"]
    rev_dep_adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    for src_id, targets in dep_adj.items():
        for dst_id in targets:
            if dst_id in rev_dep_adj:
                rev_dep_adj[dst_id].append(src_id)
    rev_dep_adj = {k: sorted(set(v)) for k, v in rev_dep_adj.items()}

    parent_adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    child_adj = diag["hier_adjacency"]
    for src_id, children_ids in child_adj.items():
        for child_id in children_ids:
            if child_id in parent_adj:
                parent_adj[child_id].append(src_id)
    parent_adj = {k: sorted(set(v)) for k, v in parent_adj.items()}

    sup_adj = diag["sup_adjacency"]
    rev_sup_adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    for src_id, targets in sup_adj.items():
        for dst_id in targets:
            if dst_id in rev_sup_adj:
                rev_sup_adj[dst_id].append(src_id)
    for task in tasks:
        for rel_key in ("superseded_by", "invalidated_by"):
            for repl_id in _edge_list(task, rel_key):
                if repl_id in by_id:
                    rev_sup_adj[task.id].append(repl_id)
                    sup_adj.setdefault(repl_id, []).append(task.id)
    sup_adj = {k: sorted(set(v)) for k, v in sup_adj.items()}
    rev_sup_adj = {k: sorted(set(v)) for k, v in rev_sup_adj.items()}

    max_hops = max(1, int(depth))

    def _bfs_layers(adj_map: dict[str, list[str]]) -> list[dict[str, Any]]:
        seen = {resolved_id}
        frontier = [resolved_id]
        collected: list[dict[str, Any]] = []
        for hop in range(1, max_hops + 1):
            next_frontier: list[str] = []
            for curr in frontier:
                for nxt in adj_map.get(curr, ()):
                    if nxt in seen or nxt not in by_id:
                        continue
                    seen.add(nxt)
                    next_frontier.append(nxt)
                    rec = by_id[nxt]
                    collected.append({
                        "id": rec.id,
                        "title": rec.title,
                        "status": rec.status,
                        "priority": rec.priority,
                        "is_terminal": rec.status in terminal,
                        "distance": hop,
                    })
            if not next_frontier:
                break
            frontier = next_frontier
        return collected

    upstream_blockers = _bfs_layers(rev_dep_adj)
    downstream_dependents = _bfs_layers(dep_adj)
    ancestors = _bfs_layers(parent_adj)
    descendants = _bfs_layers(child_adj)
    replaces = _bfs_layers(sup_adj)
    replaced_by = _bfs_layers(rev_sup_adj)

    neighborhood_ids = {resolved_id}
    for group in (upstream_blockers, downstream_dependents, ancestors, descendants, replaces, replaced_by):
        for entry in group:
            neighborhood_ids.add(entry["id"])
    for rel_id in _edge_list(by_id[resolved_id], "related"):
        if rel_id in by_id:
            neighborhood_ids.add(rel_id)

    local_edges = [
        edge for edge in diag["edges"]
        if edge["source"] in neighborhood_ids and edge["target"] in neighborhood_ids
    ]

    focus_rec = by_id[resolved_id]
    return {
        "focus_id": resolved_id,
        "title": focus_rec.title,
        "status": focus_rec.status,
        "depth": max_hops,
        "upstream_blockers": upstream_blockers,
        "downstream_dependents": downstream_dependents,
        "hierarchy": {
            "ancestors": ancestors,
            "descendants": descendants,
        },
        "lineage": {
            "replaces": replaces,
            "replaced_by": replaced_by,
        },
        "node_ids": sorted(neighborhood_ids),
        "edges": local_edges,
    }


def _mermaid_node_id(task_id: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in task_id)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"n_{cleaned}"
    return cleaned


def _mermaid_escape_label(text: str) -> str:
    sanitized = (text or "").replace("\\", "/").replace('"', "'").replace("\r", " ").replace("\n", " ")
    return " ".join(sanitized.split())


def render_graph_mermaid(
    tasks: list[TaskRecord],
    edges: list[dict[str, str]] | None = None,
    *,
    terminal_statuses: set[str] | None = None,
    node_filter: set[str] | None = None,
) -> str:
    """Render a valid Mermaid `flowchart LR` diagram with safely quoted labels."""
    terminal = set(terminal_statuses) if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    by_id = {t.id: t for t in tasks}
    if edges is None:
        edges = analyze_graph(tasks, terminal_statuses=terminal)["edges"]

    visible_ids = set(node_filter) if node_filter is not None else set(by_id)
    lines = ["flowchart LR"]

    for task_id in sorted(visible_ids):
        rec = by_id.get(task_id)
        node_key = _mermaid_node_id(task_id)
        if rec is None:
            lines.append(f'    {node_key}["{_mermaid_escape_label(task_id)}"]')
            continue
        short_title = rec.title[:48] + ("..." if len(rec.title) > 48 else "")
        label = _mermaid_escape_label(f"{rec.id}: {short_title} [{rec.status}]")
        lines.append(f'    {node_key}["{label}"]')

    seen_rendered: set[tuple[str, str, str]] = set()
    for edge in edges:
        src = edge["source"]
        rel = edge["relation"]
        dst = edge["target"]
        if src not in visible_ids or dst not in visible_ids:
            continue
        src_key = _mermaid_node_id(src)
        dst_key = _mermaid_node_id(dst)
        if rel == "blocks":
            sig = (src_key, "blocks", dst_key)
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {src_key} -->|blocks| {dst_key}")
        elif rel in {"blocked_by", "depends_on"}:
            sig = (dst_key, "blocks", src_key)
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {dst_key} -->|blocks| {src_key}")
        elif rel == "parent":
            sig = (dst_key, "parent_of", src_key)
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {dst_key} -.->|parent_of| {src_key}")
        elif rel == "children":
            sig = (src_key, "parent_of", dst_key)
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {src_key} -.->|parent_of| {dst_key}")
        elif rel in {"supersedes", "invalidates"}:
            sig = (src_key, rel, dst_key)
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {src_key} ==>|{rel}| {dst_key}")
        elif rel in {"superseded_by", "invalidated_by"}:
            inv_label = "supersedes" if rel == "superseded_by" else "invalidates"
            sig = (dst_key, inv_label, src_key)
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {dst_key} ==>|{inv_label}| {src_key}")
        elif rel == "related":
            pair = tuple(sorted((src_key, dst_key)))
            sig = (pair[0], "related", pair[1])
            if sig not in seen_rendered:
                seen_rendered.add(sig)
                lines.append(f"    {pair[0]} ---|related| {pair[1]}")

    return "\n".join(lines) + "\n"


def build_roadmap(
    tasks: list[TaskRecord],
    *,
    terminal_statuses: set[str] | None = None,
) -> dict[str, Any]:
    """Group active tasks into buckets (now, next, later, blocked, unscheduled)."""
    terminal = set(terminal_statuses) if terminal_statuses is not None else set(DEFAULT_TERMINAL_STATUSES)
    by_id = {t.id: t for t in tasks}
    buckets: dict[str, list[dict[str, Any]]] = {
        "now": [],
        "next": [],
        "later": [],
        "blocked": [],
        "unscheduled": [],
    }

    for task in tasks:
        if task.status in terminal:
            continue
        blockers = open_blockers_for(task, by_id, terminal)
        entry = {
            "id": task.id,
            "title": task.title,
            "status": task.status,
            "priority": task.priority,
            "area": task.area,
            "horizon": task.horizon,
            "tags": list(task.tags),
            "open_blockers": blockers,
        }
        if blockers:
            buckets["blocked"].append(entry)
        elif task.horizon in {"now", "next", "later"}:
            buckets[task.horizon].append(entry)
        else:
            buckets["unscheduled"].append(entry)

    for bucket_items in buckets.values():
        bucket_items.sort(key=lambda item: (-PRIORITY_WEIGHT.get(item["priority"], 2), item["id"]))

    return {
        "counts": {name: len(items) for name, items in buckets.items()},
        "buckets": buckets,
    }
