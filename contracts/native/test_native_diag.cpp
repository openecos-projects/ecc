#include "CrashSignalHandler.hpp"
#include "ToolResultWriter.hpp"

#include <cassert>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <limits>
#include <sstream>
#include <string>
#include <sys/wait.h>
#include <unistd.h>

static void TestToolResultWriter() {
  using namespace ecos::diag;

  // 1. Valid payload + UTF-8 sanitization + control-char escaping + atomic publish
  ToolResultPayload payload;
  payload.attempt_id = "att_01";
  payload.invocation_id = "inv_02";
  payload.tool_id = "sizer";
  payload.tool_version = "0.1.0-alpha";
  payload.pass_id = "hold_fix";
  payload.status = "failed";

  Observation obs;
  obs.rule_id = "hold.no_legal_buffer";
  obs.rule_version = 1;
  obs.substage = "hold_repair";
  obs.iteration = 2;
  obs.severity = "blocker";
  obs.summary = "Hold fix aborted: \"quotes\"\nline2";
  obs.facts.push_back({"candidate_count", int64_t{0}});
  obs.facts.push_back({"hold_slack_fs", int64_t{-18000}});
  obs.facts.push_back({"converged", false});
  obs.evidence.push_back({"log", "stderr", 82, "no candidate buffer"});
  payload.observations.push_back(obs);

  const std::string path = "/tmp/ecos_test_tool_result_" + std::to_string(::getpid()) + ".json";
  ToolResultWriter writer(path);
  std::string err;
  assert(writer.Publish(payload, err));

  std::ifstream ifs(path);
  std::stringstream buf;
  buf << ifs.rdbuf();
  const std::string content = buf.str();
  assert(content.find("\"schema_version\":1") != std::string::npos);
  assert(content.find("\"rule_id\":\"hold.no_legal_buffer\"") != std::string::npos);
  assert(content.find("\\\"quotes\\\"\\nline2") != std::string::npos);
  ::unlink(path.c_str());

  // 2. Reject NaN / Infinity
  ToolResultPayload bad = payload;
  bad.observations[0].facts.push_back({"bad_nan", std::numeric_limits<double>::quiet_NaN()});
  std::string out_json;
  assert(!ToolResultWriter::Serialize(bad, out_json, err));
  assert(err.find("NaN") != std::string::npos);
}

static void TestCrashSignalHandler() {
  using namespace ecos::diag;
  const std::string crash_path = "/tmp/ecos_test_crash_" + std::to_string(::getpid()) + ".bin";
  ::unlink(crash_path.c_str());

  const pid_t pid = ::fork();
  assert(pid >= 0);
  if (pid == 0) {
    assert(CrashSignalGuard::InstallProcessHandlers(crash_path.c_str(), true));
    CrashSignalGuard::SetStageId(42u);
    // Verify RLIMIT_CORE == 0
    struct rlimit rl {};
    assert(::getrlimit(RLIMIT_CORE, &rl) == 0);
    assert(rl.rlim_cur == 0 && rl.rlim_max == 0);
    ::raise(SIGABRT);
    ::_exit(99);
  }

  int status = 0;
  assert(::waitpid(pid, &status, 0) == pid);
  assert(WIFSIGNALED(status));
  assert(WTERMSIG(status) == SIGABRT);

  int fd = ::open(crash_path.c_str(), O_RDONLY);
  assert(fd >= 0);
  RawCrashRecord rec{};
  assert(::read(fd, &rec, sizeof(rec)) == static_cast<ssize_t>(sizeof(rec)));
  ::close(fd);
  ::unlink(crash_path.c_str());

  assert(rec.magic == 0x45434F53u);
  assert(rec.version == 1u);
  assert(rec.signal_number == SIGABRT);
  assert(rec.stage_id == 42u);
  assert(rec.pid == static_cast<int64_t>(pid));
}

int main() {
  TestToolResultWriter();
  TestCrashSignalHandler();
  std::cout << "OK: native ToolResultWriter + CrashSignalHandler tests passed." << std::endl;
  return 0;
}
