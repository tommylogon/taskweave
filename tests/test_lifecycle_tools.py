"""Unit tests for atomic start_task, log_task_progress, complete_task, and release_task."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from taskweave import service


def _init_project(tmp_path):
    service.init_project(tmp_path, preset="core")
    t1 = service.create_task(
        "Implement atomic claiming",
        project=tmp_path,
        what="Add atomic start_task and release_task",
        why="Prevent parallel agents from colliding",
        how="Lockfile + claim metadata",
        verify="pytest tests/test_lifecycle_tools.py",
        acceptance=["Single agent claims cleanly", "Second agent gets conflict"],
        files=["src/taskweave/service.py"],
        check_similar=False,
    )
    t2 = service.create_task(
        "Follow-up task",
        project=tmp_path,
        what="Second queued task for suggestions",
        why="Ensure suggested_next has another candidate",
        how="Simple stub",
        verify="pytest",
        acceptance=["Exists in queue"],
        files=["src/taskweave/service.py"],
        check_similar=False,
    )
    assert t1["created"] and t2["created"]
    return t1["id"], t2["id"]


def test_start_progress_release_and_complete_lifecycle(tmp_path):
    tid1, tid2 = _init_project(tmp_path)

    # 1. Agent 1 claims tid1
    r1 = service.start_task(
        tid1,
        project=tmp_path,
        agent_id="agent-1",
        model="gemini-4",
        predicted_outcome="Atomic claim succeeds",
    )
    assert r1["started"] is True
    assert r1["to_status"] == "inprogress"
    assert r1["claimed_by"] == "agent-1"

    # 2. Agent 2 tries to claim the same task -> conflict + suggestion
    r2 = service.start_task(tid1, project=tmp_path, agent_id="agent-2")
    assert r2["started"] is False
    assert r2["conflict"] is True
    assert r2["claimed_by"] == "agent-1"
    assert any(s["id"] == tid2 for s in r2["suggested_next"])

    # 3. Log mid-flight progress
    p = service.log_task_progress(tid1, "Wired lockfile", project=tmp_path, agent_id="agent-1", issue="none")
    assert p["logged"] is True
    assert p["entries"] == 1

    # 4. Release back to todo, then agent-2 can claim it
    rel = service.release_task(tid1, project=tmp_path, reason="handing off", agent_id="agent-1")
    assert rel["released"] is True
    assert rel["to_status"] == "todo"

    r3 = service.start_task(tid1, project=tmp_path, agent_id="agent-2")
    assert r3["started"] is True
    assert r3["claimed_by"] == "agent-2"

    # 5. Complete to done with acceptance + evidence + observed_outcome
    comp = service.complete_task(
        tid1,
        project=tmp_path,
        status="done",
        observed_outcome="All lifecycle transitions passed",
        evidence=["pytest tests/test_lifecycle_tools.py: passed"],
        check_all_acceptance=True,
    )
    assert comp["completed"] is True
    assert comp["to_status"] == "done"

    loaded = service.get_task(tid1, project=tmp_path)["task"]
    assert "claimed_by" not in loaded["extra"]
    assert len(loaded["extra"]["progress_log"]) == 2


def test_parallel_start_task_only_one_winner(tmp_path):
    tid1, _ = _init_project(tmp_path)

    def _try(idx: int):
        return service.start_task(tid1, project=tmp_path, agent_id=f"worker-{idx}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_try, range(6)))

    winners = [r for r in results if r["started"]]
    conflicts = [r for r in results if r.get("conflict")]
    assert len(winners) == 1
    assert len(conflicts) == 5
