import json
import subprocess

import pytest

from scripts.ci_queue.controller import Gate, GitHub, Run, State, admissions, tick


def run(number, *, attempt=1, status="waiting"):
    return Run(number, attempt, f"2026-12-01T00:00:{number:02}Z", status)


class FakeGitHub(GitHub):
    def __init__(self, runs, *, limit=3, pending=None):
        super().__init__("test/repo")
        self.current = {item.key: item for item in runs}
        self.pending = (
            {item.id: Gate(10, can_approve=True) for item in runs if item.status == "waiting"}
            if pending is None
            else pending
        )
        self.maximum = limit
        self.approved = []
        self.fail_approval = False
        self.omitted = set()

    def limit(self):
        return self.maximum

    def active_runs(self):
        return {
            key: item
            for key, item in self.current.items()
            if item.status != "completed" and key not in self.omitted
        }

    def run(self, run_id):
        return max(
            (item for item in self.current.values() if item.id == run_id),
            key=lambda item: item.attempt,
        )

    def gate(self, run_id):
        return self.pending.get(run_id)

    def approve(self, run_id, gate):
        self.approved.append(run_id)
        if self.fail_approval:
            raise subprocess.TimeoutExpired("gh", 45)


@pytest.fixture
def state(tmp_path):
    return State(tmp_path, "test/repo")


def test_fifo_fills_three_slots_even_with_shuffled_api_order(state):
    github = FakeGitHub([run(5), run(3), run(1), run(4), run(2)])
    tick(github, state)
    assert github.approved == [1, 2, 3]
    assert state.load() == {(1, 1), (2, 1), (3, 1)}


def test_old_ungated_workflows_count_without_being_cancelled(state):
    github = FakeGitHub([run(1, status="in_progress"), run(2, status="queued"), run(4), run(3)])
    tick(github, state)
    assert github.approved == [3]


def test_finishing_any_one_workflow_refills_without_waiting_for_the_batch(state):
    state.save({(1, 1), (2, 1), (3, 1)})
    github = FakeGitHub(
        [run(1, status="in_progress"), run(2, status="completed"), run(3), run(5), run(4)]
    )
    tick(github, state)
    assert github.approved == [3, 4]
    assert state.load() == {(1, 1), (3, 1), (4, 1)}


def test_later_jobs_of_an_admitted_workflow_keep_the_existing_slot(state):
    state.save({(1, 1), (2, 1), (3, 1)})
    github = FakeGitHub([run(1), run(2), run(3), run(4)])
    tick(github, state)
    assert github.approved == [1, 2, 3]
    assert state.load() == {(1, 1), (2, 1), (3, 1)}


def test_restart_during_approval_lag_does_not_release_slots(state):
    github = FakeGitHub([run(1), run(2), run(3), run(4)])
    tick(github, state)
    restarted = State(state.path.parent, "test/repo")
    github.approved.clear()
    tick(github, restarted)
    assert github.approved == [1, 2, 3]
    assert restarted.load() == {(1, 1), (2, 1), (3, 1)}


def test_reservation_survives_an_uncertain_approval_timeout(state):
    github = FakeGitHub([run(1), run(2)], limit=1)
    github.fail_approval = True
    with pytest.raises(subprocess.TimeoutExpired):
        tick(github, state)
    assert state.load() == {(1, 1)}
    github.fail_approval = False
    github.approved.clear()
    tick(github, state)
    assert github.approved == [1]


def test_missing_run_in_list_is_reconciled_before_using_capacity(state):
    state.save({(1, 1)})
    github = FakeGitHub([run(1, status="in_progress"), run(2)], limit=1)
    github.omitted.add((1, 1))
    tick(github, state)
    assert github.approved == []
    assert state.load() == {(1, 1)}


def test_failed_job_rerun_does_not_reuse_previous_attempt_reservation(state):
    state.save({(1, 1)})
    newer_attempt = Run(1, 2, "2026-12-01T00:01:00Z", "waiting")
    github = FakeGitHub([newer_attempt, run(2)], limit=1)
    tick(github, state)
    assert github.approved == [2]
    assert state.load() == {(2, 1)}


def test_lower_limit_does_not_stop_active_runs_and_raise_limit_refills(state):
    state.save({(1, 1), (2, 1)})
    github = FakeGitHub([run(1), run(2), run(3)], limit=1)
    tick(github, state)
    assert github.approved == [1, 2]
    github.maximum = 3
    github.approved.clear()
    tick(github, state)
    assert github.approved == [1, 2, 3]


def test_missing_review_permission_blocks_newer_candidates(state):
    github = FakeGitHub(
        [run(1), run(2)], pending={1: Gate(10, can_approve=False), 2: Gate(10, can_approve=True)}
    )
    with pytest.raises(RuntimeError, match="cannot be approved"):
        tick(github, state)
    assert github.approved == []
    assert not state.path.exists()


def test_dry_run_does_not_write_state_or_approve(state):
    github = FakeGitHub([run(2), run(1)])
    summary = tick(github, state, dry_run=True)
    assert summary == {
        "limit": 3,
        "occupied": 0,
        "waiting": 2,
        "selected": [[1, 1], [2, 1]],
        "dry_run": True,
    }
    assert github.approved == []
    assert not state.path.exists()


def test_state_is_repository_scoped_and_corruption_fails_closed(state):
    state.path.write_text(json.dumps({"repository": "another/repo", "admitted": []}))
    with pytest.raises(ValueError, match="another repository"):
        tick(FakeGitHub([run(1)]), state)
    state.path.write_text("broken")
    with pytest.raises(json.JSONDecodeError):
        tick(FakeGitHub([run(1)]), state)


def test_api_search_is_paginated_and_never_truncated(monkeypatch):
    github = GitHub("test/repo")
    calls = []

    def api(path, body=None):
        calls.append(path)
        if "status=waiting" not in path:
            return {"total_count": 0, "workflow_runs": []}
        items = range(1, 101) if path.endswith("page=1") else [101]
        return {
            "total_count": 101,
            "workflow_runs": [
                {
                    "id": number,
                    "run_attempt": 1,
                    "event": "pull_request",
                    "created_at": "2026-12-01T00:00:00Z",
                    "run_started_at": None,
                    "status": "waiting",
                }
                for number in items
            ],
        }

    monkeypatch.setattr(github, "api", api)
    assert len(github.active_runs()) == 101
    assert any("page=2" in path for path in calls)


def test_api_search_limit_fails_closed(monkeypatch):
    github = GitHub("test/repo")
    monkeypatch.setattr(github, "api", lambda *args: {"total_count": 1000, "workflow_runs": []})
    with pytest.raises(RuntimeError, match="1000-result"):
        github.active_runs()


def test_only_dedicated_environment_can_be_approved(monkeypatch):
    github = GitHub("test/repo")
    monkeypatch.setattr(
        github,
        "api",
        lambda *args: [
            {"environment": {"id": 9, "name": "production"}, "current_user_can_approve": True},
            {"environment": {"id": 10, "name": "ci-pr-queue"}, "current_user_can_approve": True},
        ],
    )
    assert github.gate(1) == Gate(10, can_approve=True)


def test_fifo_order_is_admission_order_not_completion_order():
    items = [run(5), run(3), run(1), run(4), run(2)]
    by_key = {item.key: item for item in items}
    gates = {item.key: Gate(10, can_approve=True) for item in items}
    assert admissions(by_key, gates, {(1, 1), (2, 1)}, 3) == [run(1), run(2), run(3)]
