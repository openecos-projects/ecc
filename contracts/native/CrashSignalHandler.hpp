#pragma once
// ECOS First-Party Async-Signal-Safe Crash Fact Capture (Header-Only, Linux/POSIX)
// Hardened per ECOS v3.0 §1.4, SPI §6.6, P0-20, P1-10, P1-11:
//   - Compile-time lock-free guarantees (static_assert is_always_lock_free)
//   - Pre-opened non-blocking local FD API (InstallWithFd) + path open with O_NOFOLLOW
//     and fstatfs() check rejecting NFS (NFS_SUPER_MAGIC = 0x6969)
//   - Process-level one-shot atomic installation (no FD race on reinstall)
//   - Per-thread alternate signal stack (sigaltstack + SA_ONSTACK | SA_SIGINFO)
//   - Per-thread stage ID (no cross-thread stage contamination)
//   - Validated si_addr only for faulting memory/instruction signals (SIGSEGV/SIGBUS/SIGFPE/SIGILL)
//   - pthread_sigmask(SIG_UNBLOCK) for portable multi-thread re-raise -> authentic WIFSIGNALED
//   - Verified RLIMIT_CORE=0 via setrlimit + getrlimit

#include <atomic>
#include <csignal>
#include <cstdint>
#include <fcntl.h>
#include <pthread.h>
#include <sys/resource.h>
#include <sys/stat.h>
#if defined(__linux__)
#include <sys/vfs.h>
#endif
#include <ucontext.h>
#include <unistd.h>

namespace ecos::diag {

static_assert(std::atomic<int>::is_always_lock_free, "atomic<int> must be lock-free for async-signal safety");
static_assert(std::atomic<uint32_t>::is_always_lock_free, "atomic<uint32_t> must be lock-free");
static_assert(std::atomic<bool>::is_always_lock_free, "atomic<bool> must be lock-free");

struct RawCrashRecord {
  uint32_t magic;        // 0x45434F53 ('ECOS')
  uint32_t version;      // 1
  int32_t signal_number;
  int32_t si_code;
  uint32_t stage_id;     // Per-thread numeric stage ID (zero strings in handler)
  uint32_t reserved;
  uint64_t fault_addr;
  uint64_t pc;
  int64_t pid;
};

namespace detail {

constexpr long kNfsSuperMagic = 0x6969L;

inline std::atomic<int>& CrashFd() noexcept {
  static std::atomic<int> fd{-1};
  return fd;
}

inline std::atomic<bool>& ProcessInstalled() noexcept {
  static std::atomic<bool> installed{false};
  return installed;
}

inline std::atomic<int>& ReentryGuard() noexcept {
  static std::atomic<int> guard{0};
  return guard;
}

// Per-thread lock-free stage identifier (initial-exec TLS avoids dynamic allocation in handler).
inline uint32_t& ThreadStageIdStorage() noexcept {
  thread_local uint32_t stage = 0;
  return stage;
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

inline bool HasValidFaultAddr(int sig) noexcept {
  return sig == SIGSEGV || sig == SIGBUS || sig == SIGFPE || sig == SIGILL;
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
      rec.stage_id = ThreadStageIdStorage();
      rec.reserved = 0u;
      rec.fault_addr = (info && HasValidFaultAddr(sig))
                           ? reinterpret_cast<uint64_t>(info->si_addr)
                           : 0u;
      rec.pc = ExtractPc(uctx);
      rec.pid = static_cast<int64_t>(::getpid());
      // Single bounded non-blocking write; drop silently if unavailable/EPIPE/EAGAIN.
      const ssize_t ignored = ::write(fd, &rec, sizeof(rec));
      (void)ignored;
    }
  }
  // Restore default disposition, unblock sig via pthread_sigmask (POSIX multi-thread safe),
  // and re-raise to preserve genuine OS signal termination (WIFSIGNALED).
  struct sigaction dfl {};
  dfl.sa_handler = SIG_DFL;
  sigemptyset(&dfl.sa_mask);
  (void)::sigaction(sig, &dfl, nullptr);
  sigset_t unblock_set;
  sigemptyset(&unblock_set);
  sigaddset(&unblock_set, sig);
  (void)::pthread_sigmask(SIG_UNBLOCK, &unblock_set, nullptr);
  (void)::raise(sig);
  ::_exit(128 + (sig & 0x7f));
}

inline bool VerifyLocalWritableFd(int fd) noexcept {
  if (fd < 0) return false;
  struct stat st {};
  if (::fstat(fd, &st) != 0) return false;
  if (!S_ISREG(st.st_mode) && !S_ISFIFO(st.st_mode)) return false;
#if defined(__linux__)
  struct statfs sfs {};
  if (::fstatfs(fd, &sfs) == 0) {
    if (static_cast<long>(sfs.f_type) == kNfsSuperMagic) {
      return false;  // Refuse NFS crash FD to prevent blocking inside signal handler (P0-20)
    }
  }
#endif
  return true;
}

}  // namespace detail

class CrashSignalGuard {
 public:
  static constexpr size_t kAltStackBytes = 64 * 1024;

  static bool DisableCoreDumps() noexcept {
    struct rlimit rl {};
    rl.rlim_cur = 0;
    rl.rlim_max = 0;
    if (::setrlimit(RLIMIT_CORE, &rl) != 0) {
      return false;
    }
    struct rlimit verify {};
    if (::getrlimit(RLIMIT_CORE, &verify) != 0) {
      return false;
    }
    return verify.rlim_cur == 0 && verify.rlim_max == 0;
  }

  static void SetStageId(uint32_t stage_id) noexcept {
    detail::ThreadStageIdStorage() = stage_id;
  }

  // Call once on each managed worker thread to install its alternate signal stack.
  static bool InstallThreadAltStack() noexcept {
    alignas(16) thread_local unsigned char alt_stack_mem[kAltStackBytes];
    stack_t current{};
    if (::sigaltstack(nullptr, &current) == 0 && !(current.ss_flags & SS_DISABLE) &&
        current.ss_size >= kAltStackBytes) {
      return true;  // Preserve an existing adequately-sized host altstack
    }
    stack_t ss{};
    ss.ss_sp = alt_stack_mem;
    ss.ss_size = sizeof(alt_stack_mem);
    ss.ss_flags = 0;
    return ::sigaltstack(&ss, nullptr) == 0;
  }

  // Install with a supervisor-provided pre-opened local non-blocking FD (P0-20).
  static bool InstallWithFd(int pre_opened_fd, bool disable_core = true) noexcept {
    if (disable_core && !DisableCoreDumps()) {
      return false;
    }
    if (!InstallThreadAltStack()) {
      return false;
    }
    // Process-level one-shot installation avoids racing FD swaps against active signals.
    if (detail::ProcessInstalled().exchange(true, std::memory_order_acq_rel)) {
      return true;
    }

    // Ignore SIGPIPE so a vanished FIFO reader never replaces the fatal crash signal.
    (void)::signal(SIGPIPE, SIG_IGN);

    if (pre_opened_fd >= 0) {
      if (!detail::VerifyLocalWritableFd(pre_opened_fd)) {
        detail::ProcessInstalled().store(false, std::memory_order_release);
        return false;
      }
      const int flags = ::fcntl(pre_opened_fd, F_GETFL, 0);
      if (flags >= 0) {
        (void)::fcntl(pre_opened_fd, F_SETFL, flags | O_NONBLOCK);
      }
      detail::CrashFd().store(pre_opened_fd, std::memory_order_release);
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
    if (!ok) {
      detail::ProcessInstalled().store(false, std::memory_order_release);
    }
    return ok;
  }

  // Convenience path-based installer with O_NOFOLLOW + local FS verification.
  static bool InstallProcessHandlers(const char* crash_record_path = nullptr,
                                     bool disable_core = true) noexcept {
    int fd = -1;
    if (crash_record_path && crash_record_path[0] != '\0') {
      fd = ::open(crash_record_path,
                  O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0600);
      if (fd < 0) {
        return false;
      }
      if (!detail::VerifyLocalWritableFd(fd)) {
        ::close(fd);
        return false;
      }
    }
    const bool ok = InstallWithFd(fd, disable_core);
    if (!ok && fd >= 0) {
      ::close(fd);
    }
    return ok;
  }
};

}  // namespace ecos::diag
