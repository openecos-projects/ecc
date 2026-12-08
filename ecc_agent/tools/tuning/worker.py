"""Drive a local session independently of its MCP client and polling policy."""

import os
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from ecc_agent.mcp.registry import Arguments
from ecc_agent.policy import PolicyTier
from ecc_agent.tools.local_mutate import LocalMutate
from ecc_agent.tools.local_project import LocalProject
from ecc_agent.tools.local_read import LocalRead
from ecc_agent.tools.local_tune import ACTIVE, DONE, LocalTune, elapsed, rank_finished, refresh
from ecc_agent.tools.runner import EccSubprocessRunner, resolve_ecc_bin

from .evidence import evidence
from .store import Store


def expired(state: Arguments) -> bool:
    return elapsed(state) >= state["budget"].get("maxWallSec", float("inf"))


def finish_round(engine: LocalTune, project: LocalProject, state: Arguments, store: Store) -> None:
    best = state["bestCandidateWorkspaceId"]
    budget = state["budget"]
    state["_stagnant"] = state["_stagnant"] + 1 if best == state["_previousBest"] else 0
    state["_previousBest"] = best
    for r in state["rounds"]:
        for c in r["candidates"]:
            name = c["workspaceId"]
            if name == best or c.get("removed") or c.get("revision") is None:
                continue
            # Only remove our own completed fork at its observed completion revision.
            if project.entry(name).get("source_workspace_id") == state["workspaceId"]:
                engine.writer.validate_candidate(project, name)
                try:
                    engine.writer.delete_candidate(project, name, c["revision"])
                except (OSError, ValueError):
                    continue
                c["removed"] = True
    if best and state["bestGoalSatisfied"]:
        reason = "goal_satisfied"
    elif state["roundsCount"] >= budget["maxRounds"]:
        reason = "max_rounds"
    elif budget["stagnationLimit"] and state["_stagnant"] >= budget["stagnationLimit"]:
        reason = "stagnation"
    else:
        engine.create_round(project, state, store)
        return
    state.update(status="completed", stopReason=reason)


def stop_child(child: subprocess.Popen) -> None:
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def drive(engine: LocalTune, store: Store, session_id: str) -> None:
    child = None
    try:
        while True:
            with store.locked():
                state = store.load(session_id)
                if state["status"] not in ACTIVE or state.get("_workerPid") != os.getpid():
                    return
                project = engine.read.project({})
                if state["plannerMode"] == "step_approval":
                    refresh(project, state)
                else:
                    rank_finished(state)
                    state["wallSec"] = elapsed(state)
                if expired(state):
                    state.update(status="completed", stopReason="wall_limit")
                    store.save(state)
                    return
                candidate = next(
                    (c for c in state["rounds"][-1]["candidates"] if c["status"] not in DONE), None
                )
                if candidate is None:
                    finish_round(engine, project, state, store)
                elif state["plannerMode"] != "step_approval":
                    name = candidate["workspaceId"]
                    if child is None:
                        command = engine.writer.candidate_run_args(
                            project,
                            {"candidateId": name, "from": state["fromStep"], "to": state["toStep"]},
                        )
                        child = subprocess.Popen(
                            [*engine.writer.runner.command, *command],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        candidate["status"] = "running"
                    code = child.poll()
                    metrics, steps, revision = evidence(project, name)
                    if code is not None:
                        succeeded = code == 0 and steps.get(state["toStep"]) in {
                            "Success",
                            "Warning",
                        }
                        candidate.update(
                            status="succeeded" if succeeded else "failed",
                            metrics=metrics,
                            revision=revision,
                        )
                        child = None
                    elif (
                        state["budget"]["enableStagePruning"]
                        and steps.get("post_floorplan") == "Success"
                        and (area := metrics.get("dieAreaUm2")) is not None
                        and area > state["targets"].get("maxDieAreaUm2", float("inf"))
                    ):
                        stop_child(child)
                        child = None
                        candidate.update(status="pruned", metrics=metrics, revision=revision)
                store.save(state)
            time.sleep(1)
    finally:
        if child is not None:
            stop_child(child)


def run_worker(root: Path, session_id: str, binary: str | None) -> int:
    store = Store(root)
    runner = EccSubprocessRunner(resolve_ecc_bin(binary), Path.cwd())
    engine = LocalTune(LocalMutate(LocalRead(root, runner, {}), PolicyTier.CANDIDATE))
    try:
        drive(engine, store, session_id)
    except Exception:
        with store.locked():
            state = store.load(session_id)
            if state["status"] in ACTIVE:
                state.update(status="failed", stopReason="worker_failed", wallSec=elapsed(state))
                store.save(state)
        return 1
    return 0
