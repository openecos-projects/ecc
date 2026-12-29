#!/usr/bin/env bash
# Deterministic foreground pytest shard runner + coverage publisher for CI Test.
# Shards run on separate runners (unit-1, unit-2, integration) so heavy native
# integration tests never contend with unit workers and SIGINT stays default.
set -euo pipefail

cmd="${1:-}"
shift || true

discover_unit_shard_files() {
  local shard_index="$1"
  local shard_count="$2"
  python3 - "$shard_index" "$shard_count" <<'PY'
import pathlib
import sys

shard_index = int(sys.argv[1])
shard_count = int(sys.argv[2])
excluded = {
    "test/formal/test_architecture_guard.py",
    "test/integration/test_rtl2gds_flow.py",
}
root = pathlib.Path("test")
files = sorted(
    str(path.as_posix())
    for path in root.rglob("*.py")
    if ".venv" not in path.parts
    and (path.name.startswith("test_") or path.name.endswith("_test.py"))
    and str(path.as_posix()) not in excluded
)
selected = [path for idx, path in enumerate(files) if idx % shard_count == shard_index]
if not selected:
    sys.exit(f"no test files selected for shard {shard_index}/{shard_count}")
for path in selected:
    print(path)
PY
}

run_tracked_pytest() {
  local shard="$1"
  shift
  local cov_file=".coverage.${shard}"
  local marker="${cov_file}.done"
  rm -f "$cov_file" "$marker"
  local status=0
  COVERAGE_FILE="$cov_file" uv run --no-sync pytest "$@" || status=$?
  if [[ -s "$cov_file" ]]; then
    : > "$marker"
  fi
  return "$status"
}

case "$cmd" in
  list-shard)
    shard="${1:?usage: run-ci-pytest.sh list-shard <unit-1|unit-2>}"
    case "$shard" in
      unit-1) discover_unit_shard_files 0 2 ;;
      unit-2) discover_unit_shard_files 1 2 ;;
      *) echo "unknown unit shard: $shard" >&2; exit 2 ;;
    esac
    ;;

  guard)
    run_tracked_pytest guard -q test/formal/test_architecture_guard.py \
      --cov=chipcompiler --cov-report=
    ;;

  integration)
    run_tracked_pytest integration test/integration/test_rtl2gds_flow.py -v \
      --basetemp=pytest-tmp \
      --cov=chipcompiler --cov-report=
    ;;

  unit-1|unit-2)
    workers="${1:-2}"
    shard_index=0
    if [[ "$cmd" == "unit-2" ]]; then
      shard_index=1
    fi
    mapfile -t shard_files < <(discover_unit_shard_files "$shard_index" 2)
    echo "Running shard ${cmd}: ${#shard_files[@]} test files across ${workers} xdist workers"
    run_tracked_pytest "$cmd" -n "$workers" --dist worksteal -v \
      --basetemp=pytest-tmp \
      --cov=chipcompiler --cov-report= \
      "${shard_files[@]}"
    ;;

  publish-coverage)
    summary="${GITHUB_STEP_SUMMARY:?GITHUB_STEP_SUMMARY must be set}"
    shard_label="${TEST_SHARD:-all}"
    expected=("$shard_label")
    if [[ "$shard_label" == "integration" ]]; then
      expected=(guard integration)
    fi

    shards=()
    missing=()
    for shard in "${expected[@]}"; do
      file=".coverage.${shard}"
      marker="${file}.done"
      if [[ -s "$file" && -f "$marker" ]]; then
        shards+=("$file")
      else
        missing+=("$shard")
      fi
    done

    if (( ${#shards[@]} == 0 )); then
      echo "::warning::No completed coverage shards found for ${shard_label}; skipping coverage report"
      {
        echo "## Coverage Report (${shard_label})"
        echo ''
        echo 'Coverage data was not produced before the job stopped.'
      } >> "$summary"
      exit 0
    fi

    rm -f .coverage
    uv run --no-sync coverage combine "${shards[@]}"
    heading="## Coverage Report (${shard_label})"
    if (( ${#missing[@]} > 0 )); then
      heading="## Coverage Report (${shard_label}, partial — missing: ${missing[*]})"
    fi
    {
      echo "$heading"
      echo '```'
      uv run --no-sync coverage report
      echo '```'
    } >> "$summary"
    ;;

  *)
    echo "usage: run-ci-pytest.sh <list-shard|guard|integration|unit-1|unit-2|publish-coverage> [ARG]" >&2
    exit 2
    ;;
esac
