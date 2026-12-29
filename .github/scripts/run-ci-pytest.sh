#!/usr/bin/env bash
# Parallel pytest runner + coverage publisher for the CI Test job.
# Runs the long RTL-to-GDS integration test in its own process group alongside
# xdist workers so there is no straggler tail and EngineFlow's fd 1/2 redirection
# stays isolated from execnet worker pipes.
set -euo pipefail

cmd="${1:-}"
shift || true

stop_process_group() {
  local pid="${1:-}"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    sleep 1
    kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
}

case "$cmd" in
  guard)
    mkdir -p pytest-tmp
    rm -f .coverage.guard .coverage.guard.done
    guard_status=0
    COVERAGE_FILE=.coverage.guard \
      uv run --no-sync pytest -q test/formal/test_architecture_guard.py \
        -o cache_dir=pytest-tmp/cache-guard \
        --cov=chipcompiler --cov-report= \
      || guard_status=$?
    if [[ -s .coverage.guard ]]; then
      : > .coverage.guard.done
    fi
    exit "$guard_status"
    ;;

  run)
    workers="${1:-3}"
    mkdir -p pytest-tmp
    integration_log="${RUNNER_TEMP:-pytest-tmp}/pytest-integration.log"
    rm -f .coverage .coverage.unit .coverage.integration .coverage.unit.done .coverage.integration.done

    integration_pid=""
    unit_pid=""
    cleanup() {
      stop_process_group "$unit_pid"
      stop_process_group "$integration_pid"
    }
    on_signal() {
      local sig="$1"
      trap - EXIT INT TERM
      cleanup
      if [[ "$sig" == INT ]]; then
        exit 130
      fi
      exit 143
    }
    trap cleanup EXIT
    trap 'on_signal INT' INT
    trap 'on_signal TERM' TERM

    setsid env COVERAGE_FILE=.coverage.integration \
      uv run --no-sync pytest test/integration/test_rtl2gds_flow.py -v \
        --basetemp=pytest-tmp/integration \
        -o cache_dir=pytest-tmp/cache-integration \
        --cov=chipcompiler --cov-report= \
      > "$integration_log" 2>&1 &
    integration_pid=$!

    setsid env COVERAGE_FILE=.coverage.unit \
      uv run --no-sync pytest test/ -n "$workers" --dist worksteal -v \
        --basetemp=pytest-tmp/unit \
        -o cache_dir=pytest-tmp/cache-unit \
        --ignore=test/formal/test_architecture_guard.py \
        --ignore=test/integration/test_rtl2gds_flow.py \
        --cov=chipcompiler --cov-report= &
    unit_pid=$!

    unit_status=0
    wait "$unit_pid" || unit_status=$?
    unit_pid=""
    if [[ -s .coverage.unit ]]; then
      : > .coverage.unit.done
    fi

    integration_status=0
    wait "$integration_pid" || integration_status=$?
    integration_pid=""
    trap - EXIT INT TERM
    if [[ -s .coverage.integration ]]; then
      : > .coverage.integration.done
    fi

    echo "::group::Integration test output (test/integration/test_rtl2gds_flow.py)"
    cat "$integration_log"
    echo "::endgroup::"

    if [[ "$unit_status" -ne 0 || "$integration_status" -ne 0 ]]; then
      echo "::error::Pytest failed (unit_exit=$unit_status, integration_exit=$integration_status)" >&2
      exit 1
    fi
    ;;

  publish-coverage)
    summary="${GITHUB_STEP_SUMMARY:?GITHUB_STEP_SUMMARY must be set}"
    shards=()
    missing=()
    for shard in guard unit integration; do
      file=".coverage.${shard}"
      marker="${file}.done"
      if [[ -s "$file" && -f "$marker" ]]; then
        shards+=("$file")
      else
        missing+=("$shard")
      fi
    done

    if (( ${#shards[@]} == 0 )); then
      echo "::warning::No completed coverage shards found; skipping coverage report"
      {
        echo '## Coverage Report'
        echo ''
        echo 'Coverage data was not produced before the job stopped.'
      } >> "$summary"
      exit 0
    fi

    rm -f .coverage
    uv run --no-sync coverage combine "${shards[@]}"
    heading="## Coverage Report"
    if (( ${#missing[@]} > 0 )); then
      heading="## Coverage Report (partial — missing: ${missing[*]})"
    fi
    {
      echo "$heading"
      echo '```'
      uv run --no-sync coverage report
      echo '```'
    } >> "$summary"
    ;;

  *)
    echo "usage: run-ci-pytest.sh <guard|run [WORKERS]|publish-coverage>" >&2
    exit 2
    ;;
esac
