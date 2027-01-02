# Optional logical snapshots. JSON export sorts the active design, so isolate it
# on the Yosys design stack and restore even when writing fails.
set replay_sequence 0
set replay_start_us [clock microseconds]
proc replay_commit_file {temporary path} {
  if {[file isdirectory $path]} { error "Replay output is a directory: $path" }
  file rename -force $temporary $path
}

proc replay_write_json {path payload} {
  set temporary "${path}.tmp"
  try {
    set stream [open $temporary w]
    try {
      puts $stream $payload
    } finally {
      close $stream
    }
    replay_commit_file $temporary $path
  } finally {
    file delete -force $temporary
  }
}

proc replay_logical {phase} {
  global replay_sequence replay_start_us
  if {[info exists ::env(ECC_DISABLE_REPLAY)]
      && [string tolower [string trim $::env(ECC_DISABLE_REPLAY)]] in {1 true yes on}} {
    return
  }
  if {![info exists ::env(ECC_REPLAY_CAPTURE_DIR)] || $::env(ECC_REPLAY_CAPTURE_DIR) eq ""} { return }
  if {[catch {
    set directory [file join $::env(ECC_REPLAY_CAPTURE_DIR) logical]
    file mkdir $directory
    set stem [file join $directory [format %06d $replay_sequence]]
    yosys design -push-copy
    try {
      yosys write_json "${stem}.json.tmp"
      replay_commit_file "${stem}.json.tmp" "${stem}.json"
    } finally {
      yosys design -pop
      file delete -force "${stem}.json.tmp"
    }
    set elapsed [expr {([clock microseconds] - $replay_start_us) * 1000}]
    if {[info exists ::env(ECC_REPLAY_OFFSET_NS)]
        && [string is wideinteger -strict $::env(ECC_REPLAY_OFFSET_NS)]} {
      incr elapsed $::env(ECC_REPLAY_OFFSET_NS)
    }
    set elapsed [expr {max(0, $elapsed)}]
    set safe_phase [regsub -all {[^0-9A-Za-z_.-]} $phase _]
    replay_write_json "${stem}.event" [format {{"phase":"%s","elapsed_ns":%d}} $safe_phase $elapsed]
    incr replay_sequence
  } message]} {
    puts stderr "Replay capture failed: $message"
    catch {
      replay_write_json [file join $::env(ECC_REPLAY_CAPTURE_DIR) error.json] {{"error":"logical capture failed"}}
    }
  }
}
