#!/usr/bin/env bash
# Standalone signoff product CSV collector implemented in shell + jq.
# Usage: export.sh --workspace DIR --out-dir DIR [--checks sta,drc,lec,harden,area,frequency]
set -euo pipefail

usage() {
  echo "usage: $0 --workspace DIR --out-dir DIR [--checks sta,drc,lec,harden,area,frequency]" >&2
  exit 2
}

workspace=
out_dir=
checks=sta,drc,lec,harden,area,frequency

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace)
      workspace="${2:-}"
      shift 2
      ;;
    --out-dir)
      out_dir="${2:-}"
      shift 2
      ;;
    --checks)
      checks="${2:-sta,drc,lec,harden,area,frequency}"
      shift 2
      ;;
    *)
      usage
      ;;
  esac
done

[[ -n "${workspace}" && -n "${out_dir}" ]] || usage
[[ -d "${workspace}" ]] || {
  echo "error: workspace not found: ${workspace}" >&2
  exit 2
}
workspace="$(cd "${workspace}" && pwd)"
mkdir -p "${out_dir}"
out_dir="$(cd "${out_dir}" && pwd)"

trim() {
  local v="$1"
  v="${v#"${v%%[![:space:]]*}"}"
  v="${v%"${v##*[![:space:]]}"}"
  printf '%s' "$v"
}

design_from_params() {
  local params="${workspace}/home/params.toml"
  [[ -f "${params}" ]] || return 0
  sed -n '/^\[design\]/,/^\[/p' "${params}" \
    | sed -n 's/^name[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
    | sed -n '1p'
}

resolve_workspace_path() {
  local p="$1"
  [[ -n "${p}" ]] || return 0
  case "${p}" in
    /*) printf '%s' "${p}" ;;
    *) printf '%s/%s' "${workspace}" "${p}" ;;
  esac
}

file_digest() {
  local file="$1"
  [[ -f "${file}" ]] || return 0
  printf '%s %s' \
    "$(sha256sum "${file}" | awk '{print $1}')" \
    "$(stat -c %s "${file}")"
}

lec_netlist_current() {
  local recorded_path="$1"
  local recorded_sha="$2"
  local recorded_size="$3"
  local resolved digest sha size
  [[ -n "${recorded_path}" && -n "${recorded_sha}" && "${recorded_size}" =~ ^[0-9]+$ ]] || return 1
  resolved="$(resolve_workspace_path "${recorded_path}")"
  [[ -f "${resolved}" ]] || return 1
  digest="$(file_digest "${resolved}")"
  [[ -n "${digest}" ]] || return 1
  sha="${digest%% *}"
  size="${digest#* }"
  [[ "${sha}" == "${recorded_sha}" && "${size}" == "${recorded_size}" ]]
}

IFS=',' read -r -a check_array <<< "${checks}"
for i in "${!check_array[@]}"; do
  check_array[i]="$(trim "${check_array[i]}")"
done
for c in "${check_array[@]}"; do
  case "$c" in
    sta|drc|lec|harden|area|frequency) ;;
    *)
      echo "unknown checks: $c" >&2
      exit 2
      ;;
  esac
done

flow_file="${workspace}/home/flow.json"
design="$(design_from_params)"
if [[ -z "${design}" && -f "${flow_file}" ]]; then
  design="$(jq -r '.design // empty' "${flow_file}" 2>/dev/null || true)"
fi
[[ -n "${design}" ]] || design="$(basename "${workspace}")"

relative_path() {
  local p="$1"
  p="${p#"${workspace}"/}"
  printf '%s' "$p"
}

step_state() {
  local name="$1"
  [[ -f "${flow_file}" ]] || return 0
  jq -r --arg name "${name}" \
    '([.steps[]? | select(.name == $name) | .state // ""] | .[0]) // ""' \
    "${flow_file}" 2>/dev/null || true
}

# The directory the flow ledger records for a step; empty when it records none.
step_directory() {
  local name="$1"
  local recorded
  [[ -f "${flow_file}" ]] || return 0
  recorded="$(jq -r --arg name "${name}" \
    '([.steps[]? | select(.name == $name) | .directory // empty] | .[0]) // ""' \
    "${flow_file}" 2>/dev/null || true)"
  if [[ -n "${recorded}" && "${recorded}" != */* && "${recorded}" != . && "${recorded}" != .. ]]; then
    printf '%s' "${recorded}"
  fi
}

json_metric_value() {
  local file="$1"
  local id="$2"
  [[ -f "${file}" ]] || return 0
  jq -r --arg id "$id" \
    '(.metrics[]? // empty | select(.id == $id) | .value) // ""' \
    "${file}" 2>/dev/null || true
}

json_metric_present() {
  local file="$1"
  local id="$2"
  if [[ -f "${file}" ]] &&
    jq -e --arg id "$id" '.metrics[]? | select(.id == $id)' "${file}" >/dev/null 2>&1; then
    printf 'true'
  else
    printf 'false'
  fi
}

gate_state() {
  local file="$1"
  local id="$2"
  [[ -f "${file}" ]] || {
    printf 'unavailable'
    return 0
  }
  jq -r --arg id "$id" \
    '([.gates[]? | select(.id == $id) | .state] | .[0]) // "unavailable"' \
    "${file}" 2>/dev/null || true
}

csv_quote() {
  local v="${1-}"
  case "$v" in
    *','*|*'"'*|*$'\n'*) printf '"%s"' "${v//\"/\"\"}" ;;
    *) printf '%s' "$v" ;;
  esac
}

csv_row() {
  local out=""
  local first=1
  local f
  for f in "$@"; do
    if (( first )); then
      first=0
    else
      out+=','
    fi
    out+="$(csv_quote "$f")"
  done
  printf '%s\n' "$out"
}

sta_summary_paths() {
  local feature="$1" published="$1/sta_published_corners.json" link
  [[ ! -L "${published}" ]] || return 0
  if [[ ! -e "${published}" ]]; then
    {
      find "${feature}" -mindepth 3 -maxdepth 3 -name qor_summary.json -print0
      # find never descends through links. Keep a missing row even when the RC name is unknown.
      find "${feature}" -mindepth 1 -maxdepth 2 -type l -printf '%P\0' |
        while IFS= read -r -d '' link; do
          [[ "${link}" == */* ]] || link+=/
          printf '%s/%s/qor_summary.json\0' "${feature}" "${link}"
        done
    } | sort -z
    return
  fi

  # Validate the entire publication before emitting any paths. Invalid metadata owns no corners.
  [[ -f "${published}" ]] || return 0
  jq -sj --arg feature "${feature}" '
    def safe_segment:
      . != "" and . != "." and . != ".." and (test("[[:cntrl:]\\\\]") | not);
    def valid_corner:
      type == "string" and (split("/") | length == 2 and all(.[]; safe_segment));
    select(length == 1) | .[0]
    | select(.schema_version == 1 and (.corners | type == "array" and all(.[]; valid_corner)))
    | .corners | unique[] | "\($feature)/\(.)/qor_summary.json\u0000"
  ' "${published}" 2>/dev/null || true
}

sta_qor_metrics=(
  sta_setup_wns:ns sta_setup_tns:ns sta_setup_violation_count:count
  sta_hold_wns:ns sta_hold_tns:ns sta_hold_violation_count:count
  sta_frequency_mhz:MHz
  sta_corner_count:count sta_expected_corner_count:count sta_missing_corner_count:count
)
sta_corner_metrics=(
  setup_wns:ns setup_tns:ns setup_nvp:count
  hold_wns:ns hold_tns:ns hold_nvp:count setup_frequency_mhz:MHz
)

collect_sta() {
  csv_row kind corner rc_corner metric value unit source present

  local sta_dir
  sta_dir="$(step_directory sta)"
  local metrics="${workspace}/${sta_dir}/analysis/qor_metrics.json"
  local source
  source="$(relative_path "${metrics}")"

  local item id unit value present
  for item in "${sta_qor_metrics[@]}"; do
    id="${item%%:*}"
    unit="${item#*:}"
    value="$(json_metric_value "${metrics}" "${id}")"
    present=false
    [[ -n "$value" ]] && present=true
    csv_row qor_metrics "" "" "$id" "$value" "$unit" "$source" "$present"
  done

  local feature="${workspace}/${sta_dir}/feature"
  [[ ! -L "${feature}" && -d "${feature}" ]] || return 0

  local summary_path corner_dir rc_dir corner rc_corner valid_summary
  while IFS= read -r -d '' summary_path; do
    rc_dir="${summary_path%/*}"
    corner_dir="${rc_dir%/*}"
    valid_summary=false
    [[ ! -L "${corner_dir}" && ! -L "${rc_dir}" && ! -L "${summary_path}" && -f "${summary_path}" ]] && valid_summary=true
    corner="${corner_dir##*/}"
    rc_corner="${rc_dir##*/}"
    source="$(relative_path "${summary_path}")"
    for item in "${sta_corner_metrics[@]}"; do
      id="${item%%:*}"
      unit="${item#*:}"
      value=""
      if [[ "${valid_summary}" == true ]]; then
        value="$(jq -r --arg group "${id%%_*}" --arg field "${id#*_}" \
          '.summary[$group][$field] // ""' "${summary_path}" 2>/dev/null || true)"
      fi
      present=false
      [[ -n "$value" ]] && present=true
      csv_row corner_summary "$corner" "$rc_corner" "$id" "$value" "$unit" "$source" "$present"
    done
  done < <(sta_summary_paths "${feature}")
}

collect_drc() {
  csv_row kind metric value unit gate gate_state source present

  local drc_dir
  drc_dir="$(step_directory drc)"
  local metrics="${workspace}/${drc_dir}/analysis/qor_metrics.json"
  local summary="${workspace}/${drc_dir}/analysis/qor_summary.json"
  local source
  source="$(relative_path "${metrics}")"
  local value present state
  value="$(json_metric_value "${metrics}" drc_count)"
  present="$(json_metric_present "${metrics}" drc_count)"
  state="$(gate_state "${summary}" qor.drc.clean)"
  csv_row metric drc_count "$value" count qor.drc.clean "$state" "$source" "$present"
}

collect_lec() {
  csv_row status golden_verilog golden_sha256 golden_size_bytes gate_verilog gate_sha256 gate_size_bytes source present

  local ledger_state
  ledger_state="$(step_state post_route_lec)"
  if [[ -z "${ledger_state}" ]]; then
    csv_row skipped "" "" "" "" "" "" "" false
    return 0
  fi
  if [[ "${ledger_state}" != Success ]]; then
    csv_row incomplete "" "" "" "" "" "" "" false
    return 0
  fi

  local preferred
  preferred="$(step_directory post_route_lec)"
  local result=""
  local p
  if [[ -d "${workspace}/${preferred}/output" ]]; then
    while IFS= read -r p; do
      result="$p"
      break
    done < <(find "${workspace}/${preferred}/output" -maxdepth 1 -type f -name '*_post_route_lec_result.json' -print 2>/dev/null | sort || true)
  fi

  if [[ -z "${result}" ]]; then
    csv_row missing "" "" "" "" "" "" "" false
    return 0
  fi

  local raw_status status golden_verilog golden_sha256 golden_size_bytes gate_verilog gate_sha256 gate_size_bytes
  raw_status="$(jq -r '.status // ""' "${result}" 2>/dev/null || true)"
  golden_verilog="$(jq -r '.golden_verilog // ""' "${result}" 2>/dev/null || true)"
  golden_sha256="$(jq -r '.golden_sha256 // ""' "${result}" 2>/dev/null || true)"
  golden_size_bytes="$(jq -r '.golden_size_bytes // ""' "${result}" 2>/dev/null || true)"
  gate_verilog="$(jq -r '.gate_verilog // ""' "${result}" 2>/dev/null || true)"
  gate_sha256="$(jq -r '.gate_sha256 // ""' "${result}" 2>/dev/null || true)"
  gate_size_bytes="$(jq -r '.gate_size_bytes // ""' "${result}" 2>/dev/null || true)"

  if [[ "${raw_status}" == proven ]]; then
    if lec_netlist_current "${golden_verilog}" "${golden_sha256}" "${golden_size_bytes}" &&
      lec_netlist_current "${gate_verilog}" "${gate_sha256}" "${gate_size_bytes}"; then
      status=proven
    else
      status=stale
    fi
  else
    status="${raw_status:-incomplete}"
  fi

  csv_row "$status" "$golden_verilog" "$golden_sha256" "$golden_size_bytes" "$gate_verilog" "$gate_sha256" "$gate_size_bytes" "$(relative_path "${result}")" true
}

collect_harden() {
  csv_row kind metric value unit source present sha256 bytes

  local harden_dir
  harden_dir="$(step_directory harden)"
  local metrics="${workspace}/${harden_dir}/analysis/qor_metrics.json"
  local source
  source="$(relative_path "${metrics}")"
  local item id unit value present
  for item in \
    harden_artifact_missing_count:count \
    die_area:um^2 \
    core_area:um^2 \
    core_utilization:ratio; do
    id="${item%%:*}"
    unit="${item#*:}"
    value="$(json_metric_value "${metrics}" "${id}")"
    present="$(json_metric_present "${metrics}" "${id}")"
    csv_row metric "$id" "$value" "$unit" "$source" "$present" "" ""
  done

  local artifact path present sha bytes
  for artifact in gds lef lib; do
    path="$(find "${workspace}/${harden_dir}/output" -maxdepth 1 -type f -name "*_harden.${artifact}" -print 2>/dev/null | sort | sed -n '1p' || true)"
    path="${path:-}"
    source="$(relative_path "${path}")"
    if [[ -n "${path}" && -f "${path}" ]]; then
      present=true
      sha="$(sha256sum "${path}" | awk '{print $1}')"
      bytes="$(stat -c %s "${path}")"
    else
      present=false
      sha=""
      bytes=""
    fi
    csv_row artifact "$artifact" "" "" "$source" "$present" "$sha" "$bytes"
  done
}

collect_area() {
  csv_row step metric value unit source present

  local step dir source metrics value present
  local metric unit
  for spec in \
    "synthesis synthesis_cell_area um^2" \
    "post_floorplan die_area um^2" \
    "post_floorplan core_area um^2" \
    "post_floorplan core_utilization ratio" \
    "harden die_area um^2" \
    "harden core_area um^2" \
    "harden core_utilization ratio"; do
    read -r step metric unit <<< "${spec}"
    dir="$(step_directory "${step}")"
    metrics="${workspace}/${dir}/analysis/qor_metrics.json"
    source="$(relative_path "${metrics}")"
    value="$(json_metric_value "${metrics}" "${metric}")"
    present="$(json_metric_present "${metrics}" "${metric}")"
    csv_row "$step" "$metric" "$value" "$unit" "$source" "$present"
  done
}

collect_frequency() {
  csv_row kind metric value unit status detail source present

  local sta_dir
  sta_dir="$(step_directory sta)"
  local metrics="${workspace}/${sta_dir}/analysis/qor_metrics.json"
  local source
  source="$(relative_path "${metrics}")"
  local value present metric_count status detail
  value="$(json_metric_value "${metrics}" sta_target_frequency_mhz)"
  present="$(json_metric_present "${metrics}" sta_target_frequency_mhz)"
  metric_count="$(jq -r --arg id sta_target_frequency_mhz \
    '([.metrics[]? | select(.id == $id)] | length)' "${metrics}" 2>/dev/null || printf '0')"
  if [[ "${present}" == true && "${metric_count}" == 1 && -n "${value}" ]]; then
    status=pass
    detail=""
  else
    status=unavailable
    detail=native_target_unavailable
  fi
  csv_row frequency target_frequency_mhz "$value" MHz "$status" "$detail" "$source" "$present"
}

sta_selected=0
drc_selected=0
lec_selected=0
harden_selected=0
area_selected=0
frequency_selected=0
sta_status=pass
drc_status=pass
lec_status=pass
harden_status=pass
area_status=pass
frequency_status=unavailable
sta_rows=0
drc_rows=0
lec_rows=0
harden_rows=0
area_rows=0
frequency_rows=0

for check in "${check_array[@]}"; do
  case "$check" in
    sta)
      sta_selected=1
      collect_sta > "${out_dir}/sta.csv"
      sta_rows=$(($(wc -l < "${out_dir}/sta.csv") - 1))
      ;;
    drc)
      drc_selected=1
      collect_drc > "${out_dir}/drc.csv"
      drc_rows=$(($(wc -l < "${out_dir}/drc.csv") - 1))
      ;;
    lec)
      lec_selected=1
      collect_lec > "${out_dir}/lec.csv"
      lec_rows=$(($(wc -l < "${out_dir}/lec.csv") - 1))
      ;;
    harden)
      harden_selected=1
      collect_harden > "${out_dir}/harden.csv"
      harden_rows=$(($(wc -l < "${out_dir}/harden.csv") - 1))
      ;;
    area)
      area_selected=1
      collect_area > "${out_dir}/area.csv"
      area_rows=$(($(wc -l < "${out_dir}/area.csv") - 1))
      ;;
    frequency)
      frequency_selected=1
      collect_frequency > "${out_dir}/frequency.csv"
      frequency_rows=$(($(wc -l < "${out_dir}/frequency.csv") - 1))
      frequency_status="$(awk -F, 'NR > 1 && $2 == "target_frequency_mhz" {print $5; exit}' "${out_dir}/frequency.csv")"
      frequency_status="${frequency_status:-unavailable}"
      ;;
  esac
done

status_for() {
  local check="$1"
  local file="$2"
  local present_field="${3:-}"
  local row_count
  row_count=$(($(wc -l < "${file}") - 1))
  if (( row_count <= 0 )); then
    printf 'fail'
    return 0
  fi
  case "$check" in
    lec)
      local lec_state
      lec_state="$(awk -F, 'NR==2 {print $1; exit}' "${file}")"
      if [[ "${lec_state}" == proven || "${lec_state}" == skipped ]]; then
        printf 'pass'
      else
        printf 'fail'
      fi
      ;;
    drc)
      local drc_gate drc_present
      drc_gate="$(awk -F, 'NR==2 {print $6; exit}' "${file}")"
      drc_present="$(awk -F, 'NR==2 {print $8; exit}' "${file}")"
      if [[ "${drc_gate}" == pass && "${drc_present}" == true ]]; then
        printf 'pass'
      else
        printf 'fail'
      fi
      ;;
    sta)
      awk -F, -v p="$present_field" -v qor_ids="${sta_qor_metrics[*]%%:*}" \
          -v corner_ids="${sta_corner_metrics[*]%%:*}" '
        BEGIN {
          split(qor_ids, qor, " ")
          split(corner_ids, corner, " ")
        }
        $1 == "qor_metrics" && $4 == "sta_frequency_mhz" { next }
        $1 == "qor_metrics" { metrics[$4] = $5 }
        $1 == "corner_summary" {
          pair = $2 SUBSEP $3
          if (!pairs[pair]++) collected++
          if ($4 == "setup_frequency_mhz") next
          seen[pair, $4] = 1
        }
        NR > 1 && $p != "true" { failed = 1 }
        END {
          for (i in qor)
            if (qor[i] != "sta_frequency_mhz" && !(qor[i] in metrics)) failed = 1
          for (pair in pairs)
            for (i in corner)
              if (corner[i] != "setup_frequency_mhz" && !seen[pair, corner[i]]) failed = 1
          expected = metrics["sta_expected_corner_count"]
          actual = metrics["sta_corner_count"]
          missing = metrics["sta_missing_corner_count"]
          complete = expected ~ /^[0-9]+([.]0+)?$/ && expected > 0 &&
                     actual == expected && missing == 0 && collected == expected
          print !failed && complete ? "pass" : "fail"
        }
      ' "${file}"
      ;;
    harden)
      # Area metrics are report-only; only final artifact evidence is mandatory.
      if awk -F, '
        NR > 1 && ($1 == "artifact" || $2 == "harden_artifact_missing_count") && $6 != "true" { f = 1 }
        END { exit f ? 0 : 1 }
      ' "${file}" >/dev/null; then
        printf 'fail'
      else
        printf 'pass'
      fi
      ;;
    *)
      if awk -F, -v p="$present_field" 'NR>1 && $p != "true" {f=1} END {exit f ? 0 : 1}' "${file}" >/dev/null; then
        printf 'fail'
      else
        printf 'pass'
      fi
      ;;
  esac
}

if [[ "${sta_selected}" == 1 ]]; then sta_status="$(status_for sta "${out_dir}/sta.csv" 8)"; fi
if [[ "${drc_selected}" == 1 ]]; then drc_status="$(status_for drc "${out_dir}/drc.csv")"; fi
if [[ "${lec_selected}" == 1 ]]; then lec_status="$(status_for lec "${out_dir}/lec.csv")"; fi
if [[ "${harden_selected}" == 1 ]]; then harden_status="$(status_for harden "${out_dir}/harden.csv" 6)"; fi
if [[ "${area_selected}" == 1 ]]; then area_status="$(status_for area "${out_dir}/area.csv" 6)"; fi

gate=PASS
for check in "${check_array[@]}"; do
  case "$check" in
    sta) [[ "$sta_status" == pass ]] || gate=FAIL ;;
    drc) [[ "$drc_status" == pass ]] || gate=FAIL ;;
    lec) [[ "$lec_status" == pass ]] || gate=FAIL ;;
    harden) [[ "$harden_status" == pass ]] || gate=FAIL ;;
  esac
done

manifest="$(
  jq -n \
    --arg workspace "${workspace}" \
    --arg design "${design}" \
    --arg sta_selected "${sta_selected}" \
    --arg drc_selected "${drc_selected}" \
    --arg lec_selected "${lec_selected}" \
    --arg harden_selected "${harden_selected}" \
    --arg area_selected "${area_selected}" \
    --arg frequency_selected "${frequency_selected}" \
    --arg sta_status "${sta_status}" \
    --arg drc_status "${drc_status}" \
    --arg lec_status "${lec_status}" \
    --arg harden_status "${harden_status}" \
    --arg area_status "${area_status}" \
    --arg frequency_status "${frequency_status}" \
    --argjson sta_rows "${sta_rows}" \
    --argjson drc_rows "${drc_rows}" \
    --argjson lec_rows "${lec_rows}" \
    --argjson harden_rows "${harden_rows}" \
    --argjson area_rows "${area_rows}" \
    --argjson frequency_rows "${frequency_rows}" \
    --arg sta_file "sta.csv" \
    --arg drc_file "drc.csv" \
    --arg lec_file "lec.csv" \
    --arg harden_file "harden.csv" \
    --arg area_file "area.csv" \
    --arg frequency_file "frequency.csv" \
    --arg sta_path "${out_dir}/sta.csv" \
    --arg drc_path "${out_dir}/drc.csv" \
    --arg lec_path "${out_dir}/lec.csv" \
    --arg harden_path "${out_dir}/harden.csv" \
    --arg area_path "${out_dir}/area.csv" \
    --arg frequency_path "${out_dir}/frequency.csv" \
    --arg gate "${gate}" \
    '{
       schema_version: 1,
       kind: "signoff_csv_manifest",
       workspace: $workspace,
       design: $design,
       checks: (
         (if $sta_selected == "1" then {"sta": {"status": $sta_status, "rows": $sta_rows, "file": $sta_file}} else {} end)
         + (if $drc_selected == "1" then {"drc": {"status": $drc_status, "rows": $drc_rows, "file": $drc_file}} else {} end)
         + (if $lec_selected == "1" then {"lec": {"status": $lec_status, "rows": $lec_rows, "file": $lec_file}} else {} end)
         + (if $harden_selected == "1" then {"harden": {"status": $harden_status, "rows": $harden_rows, "file": $harden_file}} else {} end)
         + (if $area_selected == "1" then {"area": {"status": $area_status, "rows": $area_rows, "file": $area_file}} else {} end)
         + (if $frequency_selected == "1" then {"frequency": {"status": $frequency_status, "rows": $frequency_rows, "file": $frequency_file}} else {} end)
       ),
       files: (
         (if $sta_selected == "1" then {"sta": $sta_path} else {} end)
         + (if $drc_selected == "1" then {"drc": $drc_path} else {} end)
         + (if $lec_selected == "1" then {"lec": $lec_path} else {} end)
         + (if $harden_selected == "1" then {"harden": $harden_path} else {} end)
         + (if $area_selected == "1" then {"area": $area_path} else {} end)
         + (if $frequency_selected == "1" then {"frequency": $frequency_path} else {} end)
       ),
       gate: $gate
     }'
)"

printf '%s\n' "${manifest}" > "${out_dir}/signoff_csv_manifest.json"

[[ "${gate}" == PASS ]]
