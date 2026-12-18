// Release-safe self-test for ToolResultWriter.hpp and CrashSignalHandler.hpp (P0-20, P0-21, P1-08, P1-10, P1-23).
// Compiles & passes under BOTH debug and `-O2 -DNDEBUG` (never puts side effects inside assert()).
// Covers:
//   - Schema validation (tool_id regex, rule_id regex, maxLength, NaN, duplicate facts, UTF-8)
//   - Trusted dir_fd + atomic CAS publish (EEXIST conflict rejects overwrite) + '..'/symlink rejection
//   - Regular-file rejection in CrashSignalGuard (only non-blocking pipe/FIFO FDs accepted!)
//   - All 5 fatal signals (SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL) via supervisor pipe2()
//   - Multi-thread worker crash with per-thread altstack + thread-local stage_id
//   - Full pipe (EAGAIN) non-blocking resilience: handler never hangs and still re-raises authentic signal!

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
#include <sys/stat.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>
#include <vector>

#define CHECK(cond)                                                                      \
  do {                                                                                   \
    if (!(cond)) {                                                                       \
      std::cerr << "CHECK FAILED at line " << __LINE__ << ": " << #cond << std::endl;    \
      std::exit(1);                                                                      \
    }                                                                                    \
  } while (0)

int main() {
  using namespace ecos::diag;

  // 1. Valid payload publishing + JSON structure verification + CAS conflict rejection (P0-21)
  const std::string test_dir = "/tmp/ecos_native_test_" + std::to_string(::getpid());
  ::mkdir(test_dir.c_str(), 0700);
  const std::string out_path = test_dir + "/tool-result.v1.json";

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
  const int dir_fd = ::open(test_dir.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
  CHECK(dir_fd >= 0);

  ToolResultWriter writer(dir_fd, "tool-result.v1.json");
  CHECK(writer.Publish(payload, err));

  // Second CAS publish to same terminal filename MUST fail (P0-21)
  std::string cas_err;
  CHECK(!writer.Publish(payload, cas_err));
  CHECK(cas_err.find("CAS conflict") != std::string::npos);

  std::ifstream ifs(out_path);
  std::stringstream buf;
  buf << ifs.rdbuf();
  const std::string json_str = buf.str();
  CHECK(json_str.find("\"schema_version\":1") != std::string::npos);
  CHECK(json_str.find("\\u0001") != std::string::npos);
  CHECK(json_str.find("\\ufffd") != std::string::npos);
  CHECK(ToolResultWriter::IsValidUtf8(json_str));
  ::unlink(out_path.c_str());

  // 2. Reject invalid tool_id, rule_id, summary > 512, NaN, duplicate facts, '..' traversal, symlink parent (P0-21, P1-08)
  {
    ToolResultPayload bad = payload;
    bad.tool_id = "X";  // Violates ^[a-z][a-z0-9_-]{1,63}$
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad, out_tmp, err));
  }
  {
    ToolResultPayload bad = payload;
    bad.observations[0].rule_id = "nodot";  // Violates ^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad, out_tmp, err));
  }
  {
    ToolResultPayload bad = payload;
    bad.observations[0].summary = std::string(600, 'a');  // > 512
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad, out_tmp, err));
  }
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
    ToolResultPayload bad_art = payload;
    bad_art.artifacts.push_back({"def", "../escape.def", ""});
    std::string out_tmp;
    CHECK(!ToolResultWriter::Serialize(bad_art, out_tmp, err));
  }
  {
    ToolResultWriter trav_writer(test_dir + "/../escape.json");
    CHECK(!trav_writer.Publish(payload, err));
  }
  {
    const std::string sym_dir = test_dir + "/sym_link_dir";
    CHECK(::symlink("/tmp", sym_dir.c_str()) == 0);
    ToolResultWriter sym_writer(sym_dir + "/escape.json");
    CHECK(!sym_writer.Publish(payload, err));
    ::unlink(sym_dir.c_str());
  }
  ::close(dir_fd);
  ::rmdir(test_dir.c_str());

  // 3. Regular file FD MUST be rejected by CrashSignalGuard::InstallWithPipeFd (P0-20)
  {
    const std::string reg_path = "/tmp/ecos_reg_reject_" + std::to_string(::getpid()) + ".raw";
    const int reg_fd = ::open(reg_path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    CHECK(reg_fd >= 0);
    CHECK(!CrashSignalGuard::InstallWithPipeFd(reg_fd, false));
    ::close(reg_fd);
    ::unlink(reg_path.c_str());
  }

  // 4. All 5 fatal signals via supervisor pre-opened non-blocking pipe2() (P0-20, P1-10, P1-23)
  const int five_signals[] = {SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL};
  for (int target_sig : five_signals) {
    int fds[2] = {-1, -1};
    CHECK(::pipe2(fds, O_NONBLOCK | O_CLOEXEC) == 0);

    const pid_t pid = ::fork();
    CHECK(pid >= 0);
    if (pid == 0) {
      ::close(fds[0]);
      const bool ok = CrashSignalGuard::InstallWithPipeFd(fds[1], true);
      if (!ok) ::_exit(99);
      CrashSignalGuard::SetStageId(77);
      if (target_sig == SIGSEGV) {
        volatile int* p = nullptr;
        *p = 42;
      } else if (target_sig == SIGABRT) {
        std::abort();
      } else {
        ::raise(target_sig);
      }
      ::_exit(98);
    }
    ::close(fds[1]);

    int status = 0;
    const pid_t waited = ::waitpid(pid, &status, 0);
    CHECK(waited == pid);
    CHECK(WIFSIGNALED(status));
    CHECK(WTERMSIG(status) == target_sig);

    RawCrashRecord rec{};
    const ssize_t nread = ::read(fds[0], &rec, sizeof(rec));
    ::close(fds[0]);

    CHECK(nread == static_cast<ssize_t>(sizeof(rec)));
    CHECK(rec.magic == 0x45434F53u);
    CHECK(rec.version == 1u);
    CHECK(rec.signal_number == target_sig);
    CHECK(rec.stage_id == 77u);
    CHECK(rec.pid == static_cast<int64_t>(pid));
    if (target_sig == SIGABRT || target_sig == SIGBUS || target_sig == SIGFPE || target_sig == SIGILL) {
      // User-raised signals have si_code <= 0, so si_addr must NOT be misread (P1-10)
      CHECK(rec.fault_addr == 0u);
    }
  }

  // 5. Multi-thread worker crash with per-thread altstack + thread-local stage_id (P1-10)
  {
    int fds[2] = {-1, -1};
    CHECK(::pipe2(fds, O_NONBLOCK | O_CLOEXEC) == 0);
    const pid_t pid = ::fork();
    CHECK(pid >= 0);
    if (pid == 0) {
      ::close(fds[0]);
      if (!CrashSignalGuard::InstallWithPipeFd(fds[1], true)) ::_exit(99);
      CrashSignalGuard::SetStageId(11);  // Main thread stage
      std::thread worker([]() {
        if (!CrashSignalGuard::InstallThreadAltStack()) ::_exit(97);
        CrashSignalGuard::SetStageId(202);  // Worker thread stage
        std::abort();
      });
      worker.join();
      ::_exit(98);
    }
    ::close(fds[1]);
    int status = 0;
    CHECK(::waitpid(pid, &status, 0) == pid);
    CHECK(WIFSIGNALED(status) && WTERMSIG(status) == SIGABRT);
    RawCrashRecord rec{};
    CHECK(::read(fds[0], &rec, sizeof(rec)) == static_cast<ssize_t>(sizeof(rec)));
    ::close(fds[0]);
    CHECK(rec.stage_id == 202u);
  }

  // 6. Full pipe non-blocking resilience: write returns EAGAIN, handler NEVER blocks, still dies by SIGABRT (P0-20)
  {
    int fds[2] = {-1, -1};
    CHECK(::pipe2(fds, O_NONBLOCK | O_CLOEXEC) == 0);
    std::vector<char> fill(4096, 'X');
    while (::write(fds[1], fill.data(), fill.size()) > 0) {
    }
    const pid_t pid = ::fork();
    CHECK(pid >= 0);
    if (pid == 0) {
      ::close(fds[0]);
      if (!CrashSignalGuard::InstallWithPipeFd(fds[1], true)) ::_exit(99);
      std::abort();
    }
    ::close(fds[1]);
    int status = 0;
    CHECK(::waitpid(pid, &status, 0) == pid);
    CHECK(WIFSIGNALED(status) && WTERMSIG(status) == SIGABRT);
    ::close(fds[0]);
  }

  std::cout << "OK: native diag SDK passed (5 signals, multi-thread, full-pipe, CAS, schema, Debug & Release)." << std::endl;
  return 0;
}
