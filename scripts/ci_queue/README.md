# FIFO PR CI queue

The server-side controller admits at most `CI_MAX_ACTIVE_PRS` PR CI workflow
attempts (initially **3**). Jobs within admitted PRs remain parallel and share
the available runners. When any attempt finishes, the oldest waiting attempt
gets its slot on the next poll, normally within about one minute.

This is admission control, **not** automatic merging or approval of code.
`Merge Gate`, lint, native CI results and branch protection remain unchanged.

## How it works

Every job in `.github/workflows/ci.yml` references the protected `ci-pr-queue`
environment for `pull_request` events. GitHub waits for approval **before
allocating a runner**. The controller approves only that environment, never
other environments. Applying the gate to every job also covers partial reruns;
later jobs of an already-admitted attempt reuse its existing slot.

The controller holds a slot for the **whole workflow**, including lint and
report collection, not just the first approved job. A reservation is atomically
persisted before the approval API call. It is kept until GitHub confirms that
the attempt completed or was superseded by a rerun. A single-process file lock
prevents two local controller instances from admitting independently.

FIFO uses the workflow attempt's `run_started_at` (or `created_at` before it
has started), then run ID. It is not PR creation-date order. A new commit or a
rerun gets its own attempt; existing same-PR workflow cancellation remains in
GitHub's concurrency configuration. The controller never cancels a run.

The `ci-unrestricted` environment has no protections or secrets. Push, manual,
nightly and merge-group runs use it and are **outside** the PR concurrency
limit. Other workflows, such as the short commit-message check, are unchanged.
Drafts retain the repository's existing CI trigger behavior.

## One-time GitHub setup

Run as the account that will own the service. Authenticate with `gh auth login`
on the server; do not copy a token into a workflow, repository file or service
unit. The service needs Actions read and permission to approve deployments;
setting up the environment additionally requires repository administration.

1. In repository **Settings → Environments**, create `ci-pr-queue`:
   - Require the server's authenticated GitHub account as reviewer.
   - Allow that account to review its own runs (`prevent_self_review=false`).
   - Disable administrator bypass. Add no secrets, wait timer or branch filter.
2. Create `ci-unrestricted` without reviewers, protections or secrets.
3. Set the concurrency limit:

   ```bash
   gh variable set CI_MAX_ACTIVE_PRS --repo openecos-projects/ecc --body 3
   ```

Create the protected environment **before** a workflow references it; otherwise
GitHub can create an unprotected environment automatically. Do not manually
approve queue deployments: doing so bypasses the scheduler's admission limit.

## Install on the persistent server

From the reviewed ECC checkout, with Python 3.11+ and `gh` on PATH:

```bash
mkdir -p "$HOME/.local/share/ecc-ci-queue/ci_queue" "$HOME/.config/systemd/user"
cp -a scripts/ci_queue/. "$HOME/.local/share/ecc-ci-queue/ci_queue/"
cp scripts/ci_queue/ecc-ci-queue.service "$HOME/.config/systemd/user/"

# Inspect without approving anything; this also verifies API access.
cd "$HOME/.local/share/ecc-ci-queue"
python3 -m ci_queue --repo openecos-projects/ecc \
  --state-dir "$HOME/.local/state/ecc-ci-queue" --once --dry-run

systemctl --user daemon-reload
systemctl --user enable --now ecc-ci-queue.service
```

Enable user lingering with `loginctl enable-linger "$USER"` if permitted, so the
user service survives logout and starts after reboot. Otherwise ask the server
administrator to enable it. The service does not require an active Codex or
tmux session. It runs the installed reviewed code, never PR checkout contents.

## Operations

```bash
systemctl --user status ecc-ci-queue.service
tail -n 50 "$HOME/.local/state/ecc-ci-queue/controller.log"
gh variable set CI_MAX_ACTIVE_PRS --repo openecos-projects/ecc --body 3
```

Changing the variable takes effect at the next poll; no code change or restart
is necessary. Lowering the limit does not stop active runs: the controller
waits for them to drain. API, authentication, invalid-limit and corrupt-state
errors stop new admissions and are logged. They do not turn CI green.
The log is written to the user's state directory so reading it does not require
system-journal permissions. Rotate it periodically with the service stopped.

Keep `~/.local/state/ecc-ci-queue/admitted.json` when upgrading or restarting.
Do not delete it while workflows are active. Stop the service before replacing
its installed package, then restart it. Do not run another host against the
same queue with a separate state directory.

## Rollout and rollback

Existing runs keep their original workflow. Non-gated legacy PR runs count as
occupied slots and are allowed to finish; they are not retroactively reordered
or cancelled. New runs use the gate after their workflow incorporates this
change. The bound applies to the managed PR workflow, not to all repository or
organization jobs. GitHub runner capacity still limits actual job parallelism.

If the server is down, executing jobs finish, but new jobs awaiting the gate
remain blocked, including later jobs of an admitted PR. Restart the service
with its existing state to resume approvals.

To undo the queue intentionally, remove the environment references from CI via
a reviewed PR and deal with existing pending gates explicitly. Stopping only
the service leaves gated jobs waiting; deleting protection alone removes the
limit. Neither action changes main's mandatory CI checks.
