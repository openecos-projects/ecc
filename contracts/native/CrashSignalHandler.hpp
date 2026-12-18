#pragma once
// ECOS First-Party Async-Signal-Safe Crash Fact Capture (Header-Only, Linux/POSIX)
// Hardened per ECOS v3.0 §1.4, SPI §6.6, P0-20, P1-10, P1-11:
//   - Compile-time lock-free guarantees (static_assert is_always_lock_free)
//   - Supervisor-provided pre-opened non-blocking pipe/FIFO FD API (InstallWithPipeFd / InstallWithFd):
//     rejects regular files, fails closed if fstat/fstatfs/fcntl fails, rejects NFS (0x6969)
//   - Path-based API never creates or truncates regular files (opens existing FIFO with O_NOFOLLOW|O_NONBLOCK only)
//   - Process-level one-shot atomic installation (no FD race on reinstall)
//   - Per-thread alternate signal stack (sigaltstack + SA_ONSTACK | SA_SIGINFO)
//   - Per-thread numeric stage ID (zero strings/heap inside signal handler)
//   - Strict si_code-gated si_addr reads (only kernel-generated hardware faults with si_code > 0)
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
#include <sys/prctl.h>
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

// Per-thread lock-free stage identifier (zero dynamic allocation in handler).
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

// Strict si_code gate (P1-10): only read info->si_addr for genuine kernel-delivered hardware faults.
// User-raised signals (SI_USER/SI_TKILL, si_code <= 0) share the siginfo union with si_pid/si_uid!
inline bool HasValidFaultAddr(int sig, int si_code) noexcept {
  if (si_code <= 0) return false;
  switch (sig) {
    case SIGSEGV:
      return si_code == SEGV_MAPERR || si_code == SEGV_ACCERR
#ifdef SEGV_BNDERR
             || si_code == SEGV_BNDERR
#endif
#ifdef SEGV_PKUERR
             || si_code == SEGV_PKUERR
#endif
          ;
    case SIGBUS:
      return si_code == BUS_ADRALN || si_code == BUS_ADRERR || si_code == BUS_OBJERR;
    case SIGILL:
      return si_code == ILL_ILLOPC || si_code == ILL_ILLOPN || si_code == ILL_ILLADR ||
             si_code == ILL_ILLTRP || si_code == ILL_PRVOPC || si_code == ILL_PRVREG ||
             si_code == ILL_COPROC || si_code == ILL_BADSTK;
    case SIGFPE:
      return si_code == FPE_INTDIV || si_code == FPE_INTOVF || si_code == FPE_FLTDIV ||
             si_code == FPE_FLTOVF || si_code == FPE_FLTUND || si_code == FPE_FLTRES ||
             si_code == FPE_FLTINV || si_code == FPE_FLTSUB;
    default:
      return false;
  }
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
      rec.fault_addr = (info && HasValidFaultAddr(sig, info->si_code))
                           ? reinterpret_cast<uint64_t>(info->si_addr)
                           : 0u;
      rec.pc = ExtractPc(uctx);
      rec.pid = static_cast<int64_t>(::getpid());
      // Single bounded non-blocking write to supervisor pipe; drop silently if full/EPIPE/EAGAIN.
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

// Fail-closed verification (P0-20): ONLY local non-blocking pipe/FIFO FDs are permitted.
// Regular files are refused; fstat/fstatfs/fcntl failures fail closed!
inline bool VerifyLocalNonBlockingPipeFd(int fd) noexcept {
  if (fd < 0) return false;
  struct stat st {};
  if (::fstat(fd, &st) != 0) return false;
  if (!S_ISFIFO(st.st_mode)) return false;
#if defined(__linux__)
  struct statfs sfs {};
  if (::fstatfs(fd, &sfs) != 0) {
    return false;  // Fail closed when filesystem type cannot be verified
  }
  if (static_cast<long>(sfs.f_type) == kNfsSuperMagic) {
    return false;  // Refuse NFS FIFO to prevent blocking inside signal handler
  }
#endif
  const int flags = ::fcntl(fd, F_GETFL, 0);
  if (flags < 0) return false;
  if ((flags & O_ACCMODE) != O_WRONLY && (flags & O_ACCMODE) != O_RDWR) return false;
  if ((flags & O_NONBLOCK) == 0) {
    if (::fcntl(fd, F_SETFL, flags | O_NONBLOCK) != 0) {
      return false;  // Fail closed if non-blocking mode cannot be guaranteed
    }
    const int verified_flags = ::fcntl(fd, F_GETFL, 0);
    if (verified_flags < 0 || (verified_flags & O_NONBLOCK) == 0) {
      return false;
    }
  }
  return true;
}

inline bool PathContainsTraversal(const char* path) noexcept {
  if (!path || path[0] == '\0') return true;
  const char* p = path;
  while (*p != '\0') {
    while (*p == '/') ++p;
    if (*p == '\0') break;
    const char* seg_start = p;
    while (*p != '\0' && *p != '/') ++p;
    const size_t seg_len = static_cast<size_t>(p - seg_start);
    if (seg_len == 2 && seg_start[0] == '.' && seg_start[1] == '.') {
      return true;
    }
  }
  return false;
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
    if (verify.rlim_cur != 0 || verify.rlim_max != 0) {
      return false;
    }
#if defined(__linux__)
    // P1-11: Linux resets PR_SET_DUMPABLE across execve(), so native tools enforce
    // PR_SET_DUMPABLE=0 post-exec inside the running process to suppress pipe collectors too!
    if (::prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0) {
      return false;
    }
    if (::prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0) {
      return false;
    }
#endif
    return true;
  }

  static void SetStageId(uint32_t stage_id) noexcept {
    detail::ThreadStageIdStorage() = stage_id;
  }

  // Call once on each managed worker thread to install its alternate signal stack (P1-10).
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

  // Install with a supervisor-provided pre-opened local non-blocking pipe/FIFO FD (P0-20).
  // Passing pipe_fd == -1 installs signal handlers + altstack + RLIMIT_CORE=0 with no crash pipe.
  static bool InstallWithPipeFd(int pipe_fd, bool disable_core = true) noexcept {
    if (disable_core && !DisableCoreDumps()) {
      return false;
    }
    if (!InstallThreadAltStack()) {
      return false;
    }
    if (pipe_fd >= 0 && !detail::VerifyLocalNonBlockingPipeFd(pipe_fd)) {
      return false;
    }
    // Process-level one-shot installation avoids racing FD swaps against active signals.
    if (detail::ProcessInstalled().exchange(true, std::memory_order_acq_rel)) {
      return true;
    }

    // Ignore SIGPIPE so a vanished pipe reader never replaces the fatal crash signal.
    (void)::signal(SIGPIPE, SIG_IGN);

    if (pipe_fd >= 0) {
      detail::CrashFd().store(pipe_fd, std::memory_order_release);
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
      detail::CrashFd().store(-1, std::memory_order_release);
      detail::ProcessInstalled().store(false, std::memory_order_release);
    }
    return ok;
  }

  // Alias preserved for callers using InstallWithFd.
  static bool InstallWithFd(int pre_opened_pipe_fd, bool disable_core = true) noexcept {
    return InstallWithPipeFd(pre_opened_pipe_fd, disable_core);
  }

  // Path-based installer: NEVER creates or truncates regular files (P0-20).
  // When crash_fifo_path is non-empty, validates path before opening an EXISTING local FIFO
  // with O_WRONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC.
  static bool InstallProcessHandlers(const char* crash_fifo_path = nullptr,
                                     bool disable_core = true) noexcept {
    int fd = -1;
    if (crash_fifo_path && crash_fifo_path[0] != '\0') {
      if (detail::PathContainsTraversal(crash_fifo_path)) {
        return false;
      }
      struct stat pre_st {};
      if (::lstat(crash_fifo_path, &pre_st) != 0 || !S_ISFIFO(pre_st.st_mode)) {
        return false;  // Refuse non-existent paths, symlinks, and regular files before open!
      }
      fd = ::open(crash_fifo_path, O_WRONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
      if (fd < 0) {
        return false;
      }
      if (!detail::VerifyLocalNonBlockingPipeFd(fd)) {
        ::close(fd);
        return false;
      }
    }
    const bool ok = InstallWithPipeFd(fd, disable_core);
    if (!ok && fd >= 0) {
      ::close(fd);
    }
    return ok;
  }
};

}  // namespace ecos::diag
