// Release-safe self-test for ToolResultWriter.hpp and CrashSignalHandler.hpp (P1-23).
// Compiles & passes under BOTH debug and `-O2 -DNDEBUG` (never puts side effects inside assert()).

#include "CrashSignalHandler.hpp"
#include "ToolResultWriter.hpp"

#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <sys/wait.h>
#include <unistd.h>

#define CHECK(cond)                                                                      \
  do {                                                                                   \
    if (!(cond)) {                                                                       \
      std::cerr << "CHECK FAILED at line " << __LINE__ << ": " << #cond << std::endl;    \
      std::exit(1);                                                                      \
    }                                                                                    \
  } while (0)

int main() {
  using namespace ecos::diag;

  // 1. Valid payload publishing + JSON structure verification
  const std::string out_path = "/tmp/ecos_test_tool_result_" + std::to_string(::getpid()) + ".json";
  ToolResultPayload payload;
  payload.attempt_id = "att_01";
  payload.invocation_id = "inv_01";
  payload.tool_id = "sizer";
  payload.tool_version = "0.1.0-alpha";
  payload.pass_id = "hold_fix";
  payload.backend = "cpu";
  payload.phase = "timing_repair";
  payload.solver_started = 1;
  payload.status = "infeasible";

  Observation obs;
  obs.rule_id = "physical.utilization_overflow";
  obs.rule_version = 1;
  obs.severity = "blocker";
  obs.summary = "Line \"quoted\"\nwith\tcontrol\x01" "and invalid UTF8:\xE0\x80\x80\xED\xA0\x80\xF0\x80\x80\x80\xF4\x90\x80\x80";
  obs.facts.push_back({"observed_util_bp", int64_t{10344}});
  obs.facts.push_back({"ratio", 1.0344});
  payload.observations.push_back(obs);
  payload.artifacts.push_back({"def", "out/design.def", ""});

  std::string err;
  ToolResultWriter writer(out_path);
  const bool published = writer.Publish(payload, err);
  CHECK(published);

  std::ifstream ifs(out_path);
  std::stringstream buf;
  buf << ifs.rdbuf();
  const std::string json_str = buf.str();
  CHECK(json_str.find("\"schema_version\":1") != std::string::npos);
  CHECK(json_str.find("\\u0001") != std::string::npos);
  CHECK(json_str.find("\\ufffd") != std::string::npos);
  // Ensure NO raw invalid UTF-8 sequences slipped through
  CHECK(ToolResultWriter::IsValidUtf8(json_str));
  ::unlink(out_path.c_str());

  // 2. Reject NaN, duplicate facts, rule_version < 1, unsafe rel_path, embedded NUL path
  {
    ToolResultPayload bad = payload;
    bad.observations[0].facts.push_back({"bad_num", std::numeric_limits<double>::quiet_NaN()});
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad, out_tmp, err));
  }
  {
    ToolResultPayload dup = payload;
    dup.observations[0].facts.push_back({"observed_util_bp", int64_t{999}});
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(dup, out_tmp, err));
  }
  {
    ToolResultPayload bad_ver = payload;
    bad_ver.observations[0].rule_version = 0;
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad_ver, out_tmp, err));
  }
  {
    ToolResultPayload bad_art = payload;
    bad_art.artifacts.push_back({"def", "../escape.def", ""});
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad_art, out_tmp, err));
  }
  {
    std::string nul_path = "/tmp/ecos_nul";
    nul_path.push_back('\0');
    nul_path.append(".json");
    ToolResultWriter nul_writer(nul_path);
    CHECK(!nul_writer.Publish(payload, err));
  }

  // 3. Forked child crash test via pre-opened local FD (SIGABRT & SIGSEGV)
  for (int target_sig : {SIGABRT, SIGSEGV}) {
    const std::string crash_path =
        "/tmp/ecos_test_crash_" + std::to_string(::getpid()) + "_" + std::to_string(target_sig) + ".raw";
    ::unlink(crash_path.c_str());
    const int crash_fd = ::open(crash_path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0600);
    CHECK(crash_fd >= 0);

    const pid_t pid = ::fork();
    CHECK(pid >= 0);
    if (pid == 0) {
      const bool ok = CrashSignalGuard::InstallWithFd(crash_fd, true);
      if (!ok) ::_exit(99);
      CrashSignalGuard::SetStageId(77);
      if (target_sig == SIGABRT) {
        std::abort();
      } else {
        volatile int* p = nullptr;
        *p = 42;
      }
      ::_exit(98);
    }
    ::close(crash_fd);

    int status = 0;
    const pid_t waited = ::waitpid(pid, &status, 0);
    CHECK(waited == pid);
    CHECK(WIFSIGNALED(status));
    CHECK(WTERMSIG(status) == target_sig);

    RawCrashRecord rec{};
    const int rfd = ::open(crash_path.c_str(), O_RDONLY);
    CHECK(rfd >= 0);
    const ssize_t nread = ::read(rfd, &rec, sizeof(rec));
    ::close(rfd);
    ::unlink(crash_path.c_str());

    CHECK(nread == static_cast<ssize_t>(sizeof(rec)));
    CHECK(rec.magic == 0x45434F53u);
    CHECK(rec.version == 1u);
    CHECK(rec.signal_number == target_sig);
    CHECK(rec.stage_id == 77u);
    CHECK(rec.pid == static_cast<int64_t>(pid));
  }

  std::cout << "OK: native diag SDK passed (Debug & Release-safe)." << std::endl;
  return 0;
}
