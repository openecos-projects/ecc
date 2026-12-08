"""Manage durable, parameter-only local tuning sessions."""

import os
import subprocess
import sys
import time
import uuid
from threading import Thread

from ecc_agent.mcp.registry import Arguments, ToolError

from .diagnostics import _number
from .local_mutate import LocalMutate
from .local_project import LocalProject
from .tuning.contract import BUDGET, TARGETS
from .tuning.evidence import evidence, goal_check, rank
from .tuning.managed import managed_planner
from .tuning.planner import assignments, plan_space, proposals
from .tuning.store import Store

ACTIVE = {"running", "awaiting_approval"}
DONE = {"succeeded", "failed", "pruned"}


def receipt(state: Arguments) -> Arguments:
    result = {k: v for k, v in state.items() if not k.startswith("_")}
    result["rounds"] = [
        {
            "round": r["round"],
            "candidates": [
                {
                    k: c[k]
                    for k in ("workspaceId", "status", "params", "metrics", "removed")
                    if k in c
                }
                for c in r["candidates"]
            ],
        }
        for r in state["rounds"]
    ]
    return result


def elapsed(state: Arguments) -> int:
    return max(0, int(time.time() - state["_started"]))


def refresh(project: LocalProject, state: Arguments) -> None:
    if state["status"] not in ACTIVE:
        return
    state["wallSec"] = elapsed(state)
    for c in state["rounds"][-1]["candidates"]:
        if c["status"] in DONE:
            continue
        metrics, steps, revision = evidence(project, c["workspaceId"])
        c["metrics"] = metrics
        if state["plannerMode"] == "step_approval" or c["status"] == "pending":
            if steps.get(state["toStep"]) in {"Success", "Warning"}:
                c.update(status="succeeded", revision=revision)
            elif any(s in {"Invalid", "Incomplete"} for s in steps.values()):
                c.update(status="failed", revision=revision)
    rank_finished(state)


def rank_finished(state: Arguments) -> None:
    candidates = [c for r in state["rounds"] for c in r["candidates"]]
    state["candidatesEvaluated"] = sum(c["status"] in DONE for c in candidates)
    eligible = [c for c in candidates if c["status"] == "succeeded" and c["metrics"]]
    if eligible:
        best = min(eligible, key=lambda c: rank(c["metrics"], state["targets"], state["objective"]))
        check = goal_check(best["metrics"], state["targets"])
        state.update(
            bestCandidateWorkspaceId=best["workspaceId"],
            bestMetrics=best["metrics"],
            effectiveParams=best["params"],
            goalCheck=check,
            bestGoalSatisfied=check["satisfied"],
        )


class LocalTune:
    def __init__(self, writer: LocalMutate):
        self.writer = writer
        self.read = writer.read

    def call(self, args: Arguments) -> object:
        project = self.read.project(args)
        store = Store(project.path)
        action = args["action"]
        if action == "list":
            return store.list_sessions(args.get("workspaceId"))
        if action == "start":
            return self.start(project, store, args)
        with store.locked():
            state = store.load(args["sessionId"])
            if action == "cancel":
                if state["status"] in ACTIVE:
                    state["wallSec"] = elapsed(state)
                    rank_finished(state)
                state.update(status="cancelled", stopReason="user_cancelled")
            else:
                if state["status"] in ACTIVE:
                    try:
                        os.kill(state["_workerPid"], 0)
                    except (ProcessLookupError, KeyError):
                        state.update(status="failed", stopReason="worker_interrupted")
                refresh(self.read.project(args), state)
            store.save(state)
            return receipt(state)

    def start(self, project: LocalProject, store: Store, args: Arguments) -> Arguments:
        started = time.time()
        workspace = args["workspaceId"]
        source = project.workspace(workspace)
        if not source.is_dir() or store.directory.is_relative_to(source):
            raise ToolError("Expected a workspace directory separate from tuning session storage")
        mode = args.get("plannerMode", "auto")
        if mode == "managed_llm" and not managed_planner():
            raise ToolError("Configure ECC_TUNE_PLANNER_BIN or use managed_llm in ECC Cloud")
        metrics, steps, _ = evidence(project, workspace)
        status = self.read.workspace_status(args)
        if isinstance(status, list):
            steps.update(
                {
                    r["step"]: "stale" if r.get("stale") else r["status"]
                    for r in status
                    if "step" in r
                }
            )
        diagnosis = self.read.diagnose(args)
        catalog = self.read.param_list({**args, "all": True})
        choices = plan_space(catalog, steps, args, diagnosis)
        targets = {
            k: v
            for k, v in (project.manifest.get("specTargets") or {}).items()
            if k in TARGETS and _number(v) is not None
        }
        targets.update(args.get("targets", {}))
        targets = targets or {"minSetupWnsNs": 0, "minHoldWnsNs": 0, "maxDrcCount": 0}
        check = goal_check(metrics, targets)
        budget = {
            k: args.get(k, schema.get("default"))
            for k, schema in BUDGET.items()
            if k in args or "default" in schema
        }
        first = args.get("from", "synthesis")
        last = args.get("to", "sta")
        if first == "synthesis" and steps[first].lower() in {"success", "succeeded", "warning"}:
            first = list(steps)[list(steps).index(first) + 1]
        state: Arguments = dict(
            sessionId=uuid.uuid4().hex[:12],
            workspaceId=workspace,
            label=args.get("label"),
            status="awaiting_approval" if mode == "step_approval" else "running",
            plannerMode=mode,
            objective=args.get("objective", "balanced"),
            targets=targets,
            budget=budget,
            fromStep=first,
            toStep=last,
            currentRound=0,
            roundsCount=0,
            baselineMetrics=metrics,
            bestMetrics=metrics,
            effectiveParams={},
            goalCheck=check,
            bestCandidateWorkspaceId=None,
            bestGoalSatisfied=check["satisfied"],
            rounds=[],
            candidatesEvaluated=0,
            wallSec=0,
            stopReason=None,
            adoptRequiresConfirmation=True,
            _choices=choices,
            _started=started,
            _stagnant=0,
            _previousBest=None,
        )
        with store.locked(create=True):
            if store.path(state["sessionId"]).exists():
                raise ToolError("Session ID already exists")
            try:
                self.create_round(project, state, store)
                state["wallSec"] = elapsed(state)
                store.save(state)
                state["_workerPid"] = self.launch(project, state["sessionId"])
                store.save(state)
            except (OSError, ValueError):
                state.update(status="failed", stopReason="start_failed")
                store.save(state)
                raise ToolError(
                    f"Tuning start failed. Inspect session {state['sessionId']}"
                ) from None
            return receipt(state)

    def create_round(self, project: LocalProject, state: Arguments, store: Store) -> None:
        changes = proposals(state)
        if not changes:
            state.update(status="completed", stopReason="space_exhausted")
            return
        number = state["roundsCount"] + 1
        candidates = [
            {
                "workspaceId": f"cand_l2_{state['sessionId']}_r{number}_{i}",
                "status": "planned",
                "params": params,
                "metrics": {},
            }
            for i, params in enumerate(changes, 1)
        ]
        state["rounds"].append({"round": number, "candidates": candidates})
        state.update(currentRound=number, roundsCount=number)
        # Record ownership before any CLI fork, including a fork interrupted before it returns.
        store.save(state)
        for candidate in candidates:
            if elapsed(state) >= state["budget"].get("maxWallSec", float("inf")):
                state.update(status="completed", stopReason="wall_limit")
                break
            self.writer.candidate_create(
                {
                    "projectId": str(project.path),
                    "workspaceId": state["workspaceId"],
                    "candidateId": candidate["workspaceId"],
                    "from": state["fromStep"],
                    "sets": assignments(candidate["params"]),
                },
                pin_revision=True,
            )
            candidate["status"] = "pending"
            store.save(state)

    def launch(self, project: LocalProject, session_id: str) -> int:
        argv = [
            sys.executable,
            *(["mcp"] if getattr(sys, "frozen", False) else ["-m", "ecc_agent"]),
            "--project",
            str(project.path),
            "--tune-worker",
            session_id,
        ]
        if len(self.writer.runner.command) == 1:
            argv.extend(("--ecc-bin", self.writer.runner.command[0]))
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        Thread(target=child.wait, daemon=True).start()
        return child.pid
