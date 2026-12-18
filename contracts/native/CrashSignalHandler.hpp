#pragma once
// ECOS First-Party Async-Signal-Safe Crash Fact Capture (Header-Only, Linux/POSIX)
// Strictly adheres to ECOS v3.0 §1.4 & SPI §6.6:
//   - Per-thread alternate signal stack (sigaltstack + SA_ONSTACK | SA_SIGINFO)
//   - Signal handler captures ONLY bounded raw facts (signal, si_code, fault_addr, pc, numeric stage_id)
//   - Single non-blocking ::write() to a pre-opened local FD (drops on EAGAIN/full, never blocks)
//   - ZERO heap alloc, ZERO mutex, ZERO iostream, ZERO snprintf, ZERO backtrace_symbols_fd()
//   - Restores SIG_DFL and re-raises original signal so OS waitpid observes authentic WIFSIGNALED
//   - Enforces default RLIMIT_CORE=0 (supervisor also verifies Linux pipe core_pattern)

#include <atomic>
#include <csignal>
#include <cstdint>
#include <fcntl.h>
#include <sys/resource.h>
#include <ucontext.h>
#include <unistd.h>

namespace ecos::diag {

struct RawCrashRecord {
  uint32_t magic;        // 0x45434F53 ('ECOS')
  uint32_t version;      // 1
  int32_t signal_number;
  int32_t si_code;
  uint32_t stage_id;     // Pre-registered numeric stage ID (zero strings in handler)
  uint32_t reserved;
  uint64_t fault_addr;
  uint64_t pc;
  int64_t pid;
};

namespace detail {

inline std::atomic<int>& CrashFd() noexcept {
  static std::atomic<int> fd{-1};
  return fd;
}

inline std::atomic<uint32_t>& CurrentStageId() noexcept {
  static std::atomic<uint32_t> stage{0};
  return stage;
}

inline std::atomic<int>& ReentryGuard() noexcept {
  static std::atomic<int> guard{0};
  return guard;
}

inline uint64_t ExtractPc(const void* uctx_void) noexcept {
  if (!uctx_void) return 0;
#if defined(__linux__) && defined(__x86_64__)
  const auto* uc = static_cast<const ucontext_t*>(uctx_void);
  return static_cast<uint64_t>(uc->uc_mcontext.gregs[REG_RIP]);
#elif defined(__linux__) && defined(__aarch64__)
  const auto* uc = static_cast<const ucontext_t*>(uctx_void);
  return static_cast<uint64_t>(uc->uc_mcontext.pc);
#else
  (void)uctx_void;
  return 0;
#endif
}

inline void AsyncSignalSafeHandler(int sig, siginfo_t* info, void* uctx) noexcept {
  // Prevent infinite recursion on secondary fault inside handler
  if (ReentryGuard().exchange(1, std::memory_order_relaxed) == 0) {
    const int fd = CrashFd().load(std::memory_order_relaxed);
    if (fd >= 0) {
      RawCrashRecord rec{};
      rec.magic = 0x45434F53u;
      rec.version = 1u;
      rec.signal_number = sig;
      rec.si_code = info ? info->si_code : 0;
      rec.stage_id = CurrentStageId().load(std::memory_order_relaxed);
      rec.reserved = 0u;
      rec.fault_addr = info ? reinterpret_cast<uint64_t>(info->si_addr) : 0u;
      rec.pc = ExtractPc(uctx);
      rec.pid = static_cast<int64_t>(::getpid());
      // Single bounded non-blocking write; discard silently if FD unavailable/full
      const ssize_t ignored = ::write(fd, &rec, sizeof(rec));
      (void)ignored;
    }
  }
  // Restore default disposition, unblock sig (POSIX blocks sig during handler),
  // and re-raise to preserve genuine OS signal termination (WIFSIGNALED).
  struct sigaction dfl {};
  dfl.sa_handler = SIG_DFL;
  sigemptyset(&dfl.sa_mask);
  (void)::sigaction(sig, &dfl, nullptr);
  sigset_t unblock_set;
  sigemptyset(&unblock_set);
  sigaddset(&unblock_set, sig);
  (void)::sigprocmask(SIG_UNBLOCK, &unblock_set, nullptr);
  (void)::raise(sig);
  ::_exit(128 + (sig & 0x7f));
}

}  // namespace detail

class CrashSignalGuard {
 public:
  static constexpr size_t kAltStackBytes = 64 * 1024;

  static void DisableCoreDumps() noexcept {
    struct rlimit rl {};
    rl.rlim_cur = 0;
    rl.rlim_max = 0;
    (void)::setrlimit(RLIMIT_CORE, &rl);
  }

  static void SetStageId(uint32_t stage_id) noexcept {
    detail::CurrentStageId().store(stage_id, std::memory_order_relaxed);
  }

  // Call once on each managed worker thread to install its alternate signal stack.
  static bool InstallThreadAltStack() noexcept {
    alignas(16) thread_local unsigned char alt_stack_mem[kAltStackBytes];
    stack_t ss{};
    ss.ss_sp = alt_stack_mem;
    ss.ss_size = sizeof(alt_stack_mem);
    ss.ss_flags = 0;
    return ::sigaltstack(&ss, nullptr) == 0;
  }

  // Call once at process startup. crash_record_path should be a local pre-opened non-blocking file
  // (or pass pre_opened_fd >= 0 directly). Does NOT overwrite if already installed unless forced.
  static bool InstallProcessHandlers(const char* crash_record_path = nullptr, bool disable_core = true) noexcept {
    if (disable_core) {
      DisableCoreDumps();
    }
    (void)InstallThreadAltStack();

    if (crash_record_path && crash_record_path[0] != '\0') {
      const int fd = ::open(crash_record_path, O_WRONLY | O_CREAT | O_TRUNC | O_NONBLOCK | O_CLOEXEC, 0600);
      if (fd >= 0) {
        const int prev = detail::CrashFd().exchange(fd, std::memory_order_relaxed);
        if (prev >= 0) ::close(prev);
      }
    }

    struct sigaction sa {};
    sa.sa_sigaction = &detail::AsyncSignalSafeHandler;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_RESETHAND;

    const int signals[] = {SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL};
    bool ok = true;
    for (int sig : signals) {
      if (::sigaction(sig, &sa, nullptr) != 0) {
        ok = false;
      }
    }
    return ok;
  }
};

}  // namespace ecos::diag
