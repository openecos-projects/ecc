#pragma once
// ECOS First-Party Native Tool Result Writer (Header-Only, Zero External ABI Dependencies)
// Hardened per P0-21, P1-07, P1-08, P1-09:
//   - Strict RFC 3629 UTF-8 scalar validation (rejects overlongs E0/F0, UTF-16 surrogates ED, >U+10FFFF F4)
//   - Full Schema alignment with tool-result.v1.schema.json (regex/length checks on tool_id, rule_id,
//     attempt_id, invocation_id, summary, role, output_id, text; enum validation; duplicate facts check;
//     max 64 observations/artifacts; incremental 256 KiB payload bound)
//   - Trusted Directory-FD + CAS atomic publishing:
//     * Rejects embedded NUL and '..' traversal anywhere in path
//     * Walks path components with O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC (or accepts trusted dir_fd directly)
//     * Unique O_CREAT | O_EXCL | O_NOFOLLOW temp file (pid + atomic counter), EINTR-safe write loop
//     * Atomic CAS publish via linkat() + unlinkat() by default (EEXIST fails closed; no silent terminal overwrite!)
//     * Strict file fsync() + parent directory fsync()

#include <array>
#include <atomic>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <iomanip>
#include <limits>
#include <set>
#include <sstream>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>
#include <variant>
#include <vector>

namespace ecos::diag {

using FactValue = std::variant<std::nullptr_t, bool, int64_t, double, std::string>;

struct EvidenceItem {
  std::string type;       // "log" | "source" | "layout_marker" | "report" | "metric"
  std::string output_id;  // Assigned by ManagedToolRunner (max 64 chars)
  int64_t line = 0;       // >= 1 when present
  std::string text;       // max 1024 chars
};

struct Observation {
  std::string rule_id;             // ^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$
  int32_t rule_version = 1;        // >= 1
  std::string substage;            // max 128 chars
  int32_t iteration = -1;          // >= 0 when present
  std::string severity = "error";  // "info" | "warning" | "error" | "blocker"
  std::string summary;             // 1..512 chars
  std::vector<std::pair<std::string, FactValue>> facts;
  std::vector<EvidenceItem> evidence;
};

struct ArtifactItem {
  std::string role;      // 1..64 chars
  std::string rel_path;  // 1..512 chars, relative, no '..'
  std::string sha256;    // Optional 64 lowercase hex
};

struct ToolResultPayload {
  std::string attempt_id;      // 1..128 chars
  std::string invocation_id;   // 1..128 chars
  std::string tool_id;         // ^[a-z][a-z0-9_-]{1,63}$
  std::string tool_version;    // max 128 chars
  std::string pass_id;         // max 128 chars
  std::string backend;         // max 64 chars
  std::string phase;           // max 64 chars
  int solver_started = -1;     // -1 = null, 0 = false, 1 = true
  std::string status = "failed";  // "ok" | "failed" | "infeasible" | "violated" | "unsupported"
  std::vector<Observation> observations;
  std::vector<ArtifactItem> artifacts;
};

class ToolResultWriter {
 public:
  static constexpr size_t kMaxPayloadBytes = 256 * 1024;
  static constexpr size_t kMaxObservations = 64;
  static constexpr size_t kMaxArtifacts = 64;
  static constexpr size_t kMaxFactsPerObs = 32;
  static constexpr size_t kMaxEvidencePerObs = 16;

  explicit ToolResultWriter(std::string output_path)
      : output_path_(std::move(output_path)), trusted_dir_fd_(-1) {}

  ToolResultWriter(int trusted_dir_fd, std::string filename)
      : output_path_(std::move(filename)), trusted_dir_fd_(trusted_dir_fd) {}

  // Strict RFC 3629 UTF-8 scalar validation (rejects overlong encodings, UTF-16 surrogates, >U+10FFFF).
  static bool IsValidUtf8(const std::string& s) noexcept {
    const size_t n = s.size();
    for (size_t i = 0; i < n;) {
      const unsigned char c0 = static_cast<unsigned char>(s[i]);
      if (c0 < 0x80) {
        ++i;
      } else if (c0 >= 0xC2 && c0 <= 0xDF) {
        if (i + 1 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        if ((c1 & 0xC0) != 0x80) return false;
        i += 2;
      } else if (c0 == 0xE0) {
        if (i + 2 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        const unsigned char c2 = static_cast<unsigned char>(s[i + 2]);
        if (c1 < 0xA0 || c1 > 0xBF || (c2 & 0xC0) != 0x80) return false;
        i += 3;
      } else if ((c0 >= 0xE1 && c0 <= 0xEC) || (c0 >= 0xEE && c0 <= 0xEF)) {
        if (i + 2 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        const unsigned char c2 = static_cast<unsigned char>(s[i + 2]);
        if ((c1 & 0xC0) != 0x80 || (c2 & 0xC0) != 0x80) return false;
        i += 3;
      } else if (c0 == 0xED) {
        if (i + 2 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        const unsigned char c2 = static_cast<unsigned char>(s[i + 2]);
        if (c1 < 0x80 || c1 > 0x9F || (c2 & 0xC0) != 0x80) return false;
        i += 3;
      } else if (c0 == 0xF0) {
        if (i + 3 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        const unsigned char c2 = static_cast<unsigned char>(s[i + 2]);
        const unsigned char c3 = static_cast<unsigned char>(s[i + 3]);
        if (c1 < 0x90 || c1 > 0xBF || (c2 & 0xC0) != 0x80 || (c3 & 0xC0) != 0x80) return false;
        i += 4;
      } else if (c0 >= 0xF1 && c0 <= 0xF3) {
        if (i + 3 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        const unsigned char c2 = static_cast<unsigned char>(s[i + 2]);
        const unsigned char c3 = static_cast<unsigned char>(s[i + 3]);
        if ((c1 & 0xC0) != 0x80 || (c2 & 0xC0) != 0x80 || (c3 & 0xC0) != 0x80) return false;
        i += 4;
      } else if (c0 == 0xF4) {
        if (i + 3 >= n) return false;
        const unsigned char c1 = static_cast<unsigned char>(s[i + 1]);
        const unsigned char c2 = static_cast<unsigned char>(s[i + 2]);
        const unsigned char c3 = static_cast<unsigned char>(s[i + 3]);
        if (c1 < 0x80 || c1 > 0x8F || (c2 & 0xC0) != 0x80 || (c3 & 0xC0) != 0x80) return false;
        i += 4;
      } else {
        return false;
      }
    }
    return true;
  }

  // Matches tool-result.v1.schema.json: "^[a-z][a-z0-9_-]{1,63}$" (P1-08)
  static bool IsValidToolId(const std::string& s) noexcept {
    if (s.size() < 2 || s.size() > 64) return false;
    if (s[0] < 'a' || s[0] > 'z') return false;
    for (size_t i = 1; i < s.size(); ++i) {
      const char c = s[i];
      const bool ok = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-';
      if (!ok) return false;
    }
    return true;
  }

  // Matches tool-result.v1.schema.json: "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$" (P1-08)
  static bool IsValidRuleId(const std::string& s) noexcept {
    if (s.size() < 3 || s.size() > 128) return false;
    size_t seg_count = 0;
    size_t pos = 0;
    while (pos < s.size()) {
      const size_t dot = s.find('.', pos);
      const size_t end = (dot == std::string::npos) ? s.size() : dot;
      if (end == pos) return false;  // Empty segment or leading/trailing/consecutive dot
      if (s[pos] < 'a' || s[pos] > 'z') return false;
      for (size_t i = pos + 1; i < end; ++i) {
        const char c = s[i];
        const bool ok = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_';
        if (!ok) return false;
      }
      ++seg_count;
      if (dot == std::string::npos) break;
      if (dot + 1 == s.size()) return false;  // Trailing dot
      pos = dot + 1;
    }
    return seg_count >= 2;
  }

  static bool IsSafeRelPath(const std::string& p) noexcept {
    if (p.empty() || p.size() > 512 || p[0] == '/' || p.find('\0') != std::string::npos) {
      return false;
    }
    if (p == ".." || p.rfind("../", 0) == 0 || p.find("/../") != std::string::npos ||
        (p.size() >= 3 && p.compare(p.size() - 3, 3, "/..") == 0)) {
      return false;
    }
    return true;
  }

  static bool IsHex64(const std::string& s) noexcept {
    if (s.size() != 64) return false;
    for (char c : s) {
      const bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
      if (!ok) return false;
    }
    return true;
  }

  static bool IsValidStatus(const std::string& s) noexcept {
    return s == "ok" || s == "failed" || s == "infeasible" || s == "violated" || s == "unsupported";
  }

  static bool IsValidSeverity(const std::string& s) noexcept {
    return s == "info" || s == "warning" || s == "error" || s == "blocker";
  }

  static bool IsValidEvidenceType(const std::string& s) noexcept {
    return s == "log" || s == "source" || s == "layout_marker" || s == "report" || s == "metric";
  }

  // Serialize payload to strict Schema-compliant JSON. Returns false with error_out on validation failure.
  static bool Serialize(const ToolResultPayload& payload, std::string& json_out, std::string& error_out) {
    if (payload.attempt_id.empty() || payload.attempt_id.size() > 128) {
      error_out = "attempt_id must be 1..128 bytes";
      return false;
    }
    if (payload.invocation_id.empty() || payload.invocation_id.size() > 128) {
      error_out = "invocation_id must be 1..128 bytes";
      return false;
    }
    if (!IsValidToolId(payload.tool_id)) {
      error_out = "tool_id must match ^[a-z][a-z0-9_-]{1,63}$";
      return false;
    }
    if (!IsValidUtf8(payload.attempt_id) || !IsValidUtf8(payload.invocation_id)) {
      error_out = "invalid UTF-8 in identity fields";
      return false;
    }
    if (payload.tool_version.size() > 128 || payload.pass_id.size() > 128 ||
        payload.backend.size() > 64 || payload.phase.size() > 64) {
      error_out = "metadata field exceeds schema maxLength";
      return false;
    }
    if (!IsValidStatus(payload.status)) {
      error_out = "invalid status enum";
      return false;
    }
    if (payload.observations.size() > kMaxObservations) {
      error_out = "observations count exceeds limit";
      return false;
    }
    if (payload.artifacts.size() > kMaxArtifacts) {
      error_out = "artifacts count exceeds limit";
      return false;
    }

    std::string out;
    out.reserve(1024);
    auto check_budget = [&]() -> bool {
      if (out.size() > kMaxPayloadBytes) {
        error_out = "serialized payload exceeds 256 KiB bound";
        return false;
      }
      return true;
    };

    out.append("{\"schema_version\":1,\"attempt_id\":");
    AppendJsonStringStrict(out, payload.attempt_id);
    out.append(",\"invocation_id\":");
    AppendJsonStringStrict(out, payload.invocation_id);
    out.append(",\"tool_id\":");
    AppendJsonStringStrict(out, payload.tool_id);
    if (!payload.tool_version.empty()) {
      out.append(",\"tool_version\":");
      AppendJsonStringSanitized(out, payload.tool_version);
    }
    if (!payload.pass_id.empty()) {
      out.append(",\"pass_id\":");
      AppendJsonStringSanitized(out, payload.pass_id);
    }
    if (!payload.backend.empty()) {
      out.append(",\"backend\":");
      AppendJsonStringSanitized(out, payload.backend);
    }
    if (!payload.phase.empty()) {
      out.append(",\"phase\":");
      AppendJsonStringSanitized(out, payload.phase);
    }
    if (payload.solver_started >= 0) {
      out.append(",\"solver_started\":");
      out.append(payload.solver_started ? "true" : "false");
    }
    out.append(",\"status\":");
    AppendJsonStringStrict(out, payload.status);

    out.append(",\"observations\":[");
    for (size_t i = 0; i < payload.observations.size(); ++i) {
      if (i > 0) out.push_back(',');
      const auto& obs = payload.observations[i];
      if (!IsValidRuleId(obs.rule_id)) {
        error_out = "observation rule_id must match ^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$";
        return false;
      }
      if (obs.rule_version < 1) {
        error_out = "observation rule_version must be >= 1";
        return false;
      }
      if (obs.substage.size() > 128) {
        error_out = "observation substage exceeds 128 bytes";
        return false;
      }
      if (!IsValidSeverity(obs.severity)) {
        error_out = "invalid observation severity enum";
        return false;
      }
      if (obs.summary.empty() || obs.summary.size() > 512) {
        error_out = "observation summary must be 1..512 bytes";
        return false;
      }
      if (obs.facts.size() > kMaxFactsPerObs || obs.evidence.size() > kMaxEvidencePerObs) {
        error_out = "observation facts or evidence exceeds bound";
        return false;
      }
      out.append("{\"rule_id\":");
      AppendJsonStringStrict(out, obs.rule_id);
      out.append(",\"rule_version\":");
      out.append(std::to_string(obs.rule_version));
      if (!obs.substage.empty()) {
        out.append(",\"substage\":");
        AppendJsonStringSanitized(out, obs.substage);
      }
      if (obs.iteration >= 0) {
        out.append(",\"iteration\":");
        out.append(std::to_string(obs.iteration));
      }
      out.append(",\"severity\":");
      AppendJsonStringStrict(out, obs.severity);
      out.append(",\"summary\":");
      AppendJsonStringSanitized(out, obs.summary);

      if (!obs.facts.empty()) {
        std::set<std::string> seen_keys;
        out.append(",\"facts\":{");
        for (size_t j = 0; j < obs.facts.size(); ++j) {
          if (j > 0) out.push_back(',');
          const auto& key = obs.facts[j].first;
          if (key.empty() || key.size() > 128 || !IsValidUtf8(key)) {
            error_out = "invalid UTF-8 or invalid length fact key";
            return false;
          }
          if (!seen_keys.insert(key).second) {
            error_out = "duplicate fact key in observation";
            return false;
          }
          AppendJsonStringStrict(out, key);
          out.push_back(':');
          if (!AppendFactValue(out, obs.facts[j].second, error_out)) {
            return false;
          }
          if (!check_budget()) return false;
        }
        out.push_back('}');
      }

      if (!obs.evidence.empty()) {
        out.append(",\"evidence\":[");
        for (size_t j = 0; j < obs.evidence.size(); ++j) {
          if (j > 0) out.push_back(',');
          const auto& ev = obs.evidence[j];
          if (!IsValidEvidenceType(ev.type)) {
            error_out = "invalid evidence type enum";
            return false;
          }
          if (ev.output_id.size() > 64 || ev.text.size() > 1024) {
            error_out = "evidence field exceeds schema maxLength";
            return false;
          }
          out.append("{\"type\":");
          AppendJsonStringStrict(out, ev.type);
          if (!ev.output_id.empty()) {
            out.append(",\"output_id\":");
            AppendJsonStringSanitized(out, ev.output_id);
          }
          if (ev.line >= 1) {
            out.append(",\"line\":");
            out.append(std::to_string(ev.line));
          }
          if (!ev.text.empty()) {
            out.append(",\"text\":");
            AppendJsonStringSanitized(out, ev.text);
          }
          out.push_back('}');
          if (!check_budget()) return false;
        }
        out.push_back(']');
      }
      out.push_back('}');
      if (!check_budget()) return false;
    }
    out.push_back(']');

    out.append(",\"artifacts\":[");
    for (size_t i = 0; i < payload.artifacts.size(); ++i) {
      if (i > 0) out.push_back(',');
      const auto& art = payload.artifacts[i];
      if (art.role.empty() || art.role.size() > 64 || !IsValidUtf8(art.role)) {
        error_out = "artifact role must be 1..64 valid UTF-8 bytes";
        return false;
      }
      if (!IsSafeRelPath(art.rel_path) || !IsValidUtf8(art.rel_path)) {
        error_out = "artifact rel_path is invalid or unsafe";
        return false;
      }
      if (!art.sha256.empty() && !IsHex64(art.sha256)) {
        error_out = "artifact sha256 must be 64 lowercase hex characters";
        return false;
      }
      out.append("{\"role\":");
      AppendJsonStringStrict(out, art.role);
      out.append(",\"rel_path\":");
      AppendJsonStringStrict(out, art.rel_path);
      if (!art.sha256.empty()) {
        out.append(",\"sha256\":");
        AppendJsonStringStrict(out, art.sha256);
      }
      out.push_back('}');
      if (!check_budget()) return false;
    }
    out.append("]}\n");

    if (!check_budget()) return false;
    json_out = std::move(out);
    return true;
  }

  // Publish directly inside an already-validated trusted directory FD with CAS semantics (P0-21).
  // When allow_overwrite == false (default), uses atomic linkat() so an already-published terminal
  // tool-result.v1.json can NEVER be silently overwritten by a racing publisher!
  static bool PublishToDirFd(int dir_fd,
                             const std::string& base,
                             const ToolResultPayload& payload,
                             std::string& error_out,
                             bool allow_overwrite = false) {
    if (dir_fd < 0) {
      error_out = "invalid trusted directory FD";
      return false;
    }
    if (base.empty() || base == "." || base == ".." || base.find('/') != std::string::npos ||
        base.find('\0') != std::string::npos) {
      error_out = "invalid output filename";
      return false;
    }
    struct stat dir_st {};
    if (::fstat(dir_fd, &dir_st) != 0 || !S_ISDIR(dir_st.st_mode)) {
      error_out = "dir_fd is not an open directory";
      return false;
    }

    std::string serialized;
    if (!Serialize(payload, serialized, error_out)) {
      return false;
    }

    static std::atomic<uint64_t> counter{0};
    const uint64_t seq = counter.fetch_add(1, std::memory_order_relaxed);
    const std::string tmp_name =
        "." + base + ".tmp." + std::to_string(static_cast<long>(::getpid())) + "." + std::to_string(seq);

    const int fd = ::openat(dir_fd, tmp_name.c_str(),
                            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
      error_out = "failed to create unique temporary result file";
      return false;
    }

    size_t written = 0;
    int eintr_retries = 0;
    while (written < serialized.size()) {
      const ssize_t n = ::write(fd, serialized.data() + written, serialized.size() - written);
      if (n < 0) {
        if (errno == EINTR && ++eintr_retries <= 16) {
          continue;
        }
        ::close(fd);
        ::unlinkat(dir_fd, tmp_name.c_str(), 0);
        error_out = "failed while writing tool-result.v1.json";
        return false;
      }
      if (n == 0) {
        ::close(fd);
        ::unlinkat(dir_fd, tmp_name.c_str(), 0);
        error_out = "zero-byte write on tool-result.v1.json";
        return false;
      }
      written += static_cast<size_t>(n);
    }

    if (::fsync(fd) != 0) {
      ::close(fd);
      ::unlinkat(dir_fd, tmp_name.c_str(), 0);
      error_out = "fsync failed for tool-result.v1.json";
      return false;
    }
    if (::close(fd) != 0) {
      ::unlinkat(dir_fd, tmp_name.c_str(), 0);
      error_out = "close failed for tool-result.v1.json";
      return false;
    }

    if (!allow_overwrite) {
      // Atomic CAS publish: linkat fails with EEXIST if terminal result already exists!
      if (::linkat(dir_fd, tmp_name.c_str(), dir_fd, base.c_str(), 0) != 0) {
        const int saved_errno = errno;
        ::unlinkat(dir_fd, tmp_name.c_str(), 0);
        if (saved_errno == EEXIST) {
          error_out = "terminal tool-result.v1.json already published (CAS conflict)";
        } else {
          error_out = "atomic linkat CAS publish failed for tool-result.v1.json";
        }
        return false;
      }
      (void)::unlinkat(dir_fd, tmp_name.c_str(), 0);
    } else {
      if (::renameat(dir_fd, tmp_name.c_str(), dir_fd, base.c_str()) != 0) {
        ::unlinkat(dir_fd, tmp_name.c_str(), 0);
        error_out = "atomic renameat failed for tool-result.v1.json";
        return false;
      }
    }

    if (::fsync(dir_fd) != 0) {
      error_out = "parent directory fsync failed (commit durability uncertain)";
      return false;
    }
    return true;
  }

  // Compute lowercase hex SHA-256 of a regular file without external library dependencies (P0-16).
  static bool ComputeFileSha256Hex(const std::string& path, std::string& sha256_out) {
    static constexpr uint32_t kRound[64] = {
        0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
        0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
        0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu, 0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
        0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
        0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
        0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
        0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
        0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u, 0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u,
    };
    auto rotr = [](uint32_t x, unsigned n) -> uint32_t { return (x >> n) | (x << (32u - n)); };
    uint32_t state[8] = {
        0x6a09e667u, 0xbb67ae85u, 0x3c6ef372u, 0xa54ff53au,
        0x510e527fu, 0x9b05688cu, 0x1f83d9abu, 0x5be0cd19u,
    };
    auto transform = [&](const uint8_t block[64]) {
      uint32_t w[64];
      for (int i = 0; i < 16; ++i) {
        w[i] = (static_cast<uint32_t>(block[i * 4]) << 24) |
               (static_cast<uint32_t>(block[i * 4 + 1]) << 16) |
               (static_cast<uint32_t>(block[i * 4 + 2]) << 8) |
               static_cast<uint32_t>(block[i * 4 + 3]);
      }
      for (int i = 16; i < 64; ++i) {
        const uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
        const uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
      }
      uint32_t a = state[0], b = state[1], c = state[2], d = state[3];
      uint32_t e = state[4], f = state[5], g = state[6], h = state[7];
      for (int i = 0; i < 64; ++i) {
        const uint32_t s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        const uint32_t ch = (e & f) ^ ((~e) & g);
        const uint32_t t1 = h + s1 + ch + kRound[i] + w[i];
        const uint32_t s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        const uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        const uint32_t t2 = s0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
      }
      state[0] += a; state[1] += b; state[2] += c; state[3] += d;
      state[4] += e; state[5] += f; state[6] += g; state[7] += h;
    };

    const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
    if (fd < 0) return false;
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
      ::close(fd);
      return false;
    }
    uint8_t buf[16384];
    uint8_t block[64];
    size_t block_len = 0;
    uint64_t total_bits = 0;
    for (;;) {
      const ssize_t n = ::read(fd, buf, sizeof(buf));
      if (n < 0) {
        if (errno == EINTR) continue;
        ::close(fd);
        return false;
      }
      if (n == 0) break;
      total_bits += static_cast<uint64_t>(n) * 8u;
      size_t off = 0;
      const size_t count = static_cast<size_t>(n);
      while (off < count) {
        const size_t take = std::min<size_t>(64 - block_len, count - off);
        std::memcpy(block + block_len, buf + off, take);
        block_len += take;
        off += take;
        if (block_len == 64) {
          transform(block);
          block_len = 0;
        }
      }
    }
    ::close(fd);
    block[block_len++] = 0x80u;
    if (block_len > 56) {
      std::memset(block + block_len, 0, 64 - block_len);
      transform(block);
      block_len = 0;
    }
    std::memset(block + block_len, 0, 56 - block_len);
    for (int i = 0; i < 8; ++i) {
      block[56 + i] = static_cast<uint8_t>((total_bits >> ((7 - i) * 8)) & 0xffu);
    }
    transform(block);
    static constexpr char kHex[] = "0123456789abcdef";
    sha256_out.clear();
    sha256_out.reserve(64);
    for (int i = 0; i < 8; ++i) {
      for (int shift = 28; shift >= 0; shift -= 4) {
        sha256_out.push_back(kHex[(state[i] >> shift) & 0xfu]);
      }
    }
    return true;
  }

  // Publish using supervisor-provided trusted directory FD (`ECOS_TOOL_RESULT_DIR_FD` + FIXED filename)
  // whenever present (P0-21): NEVER accepts filename overrides from untrusted environment variables!
  // Managed invocations (`ECOS_ATTEMPT_ID` set) MUST provide `ECOS_TOOL_RESULT_DIR_FD` (fail closed;
  // never fall back to `ECOS_TOOL_RESULT_PATH` in managed runs).
  static bool PublishFromEnv(const ToolResultPayload& payload,
                             std::string& error_out,
                             bool allow_overwrite = false) {
    // F10 / R6-10: Reject empty ECOS_ATTEMPT_ID even when ECOS_TOOL_RESULT_DIR_FD is open and valid!
    const char* attempt_env = std::getenv("ECOS_ATTEMPT_ID");
    if (attempt_env != nullptr && attempt_env[0] == '\0') {
      error_out = "ECOS_ATTEMPT_ID is set but empty";
      return false;
    }
    const char* dir_fd_env = std::getenv("ECOS_TOOL_RESULT_DIR_FD");
    if (dir_fd_env != nullptr) {
      if (dir_fd_env[0] == '\0') {
        error_out = "invalid ECOS_TOOL_RESULT_DIR_FD";
        return false;
      }
      char* endptr = nullptr;
      const long parsed_fd = std::strtol(dir_fd_env, &endptr, 10);
      if (endptr == dir_fd_env || *endptr != '\0' || parsed_fd < 0 || parsed_fd > 65535) {
        error_out = "invalid ECOS_TOOL_RESULT_DIR_FD";
        return false;
      }
      return PublishToDirFd(
          static_cast<int>(parsed_fd), "tool-result.v1.json", payload, error_out, allow_overwrite);
    }
    if (attempt_env != nullptr) {
      error_out = "ECOS_TOOL_RESULT_DIR_FD is required for managed invocations (ECOS_ATTEMPT_ID set)";
      return false;
    }
    const char* path_env = std::getenv("ECOS_TOOL_RESULT_PATH");
    if (path_env == nullptr) {
      return true;
    }
    if (path_env[0] == '\0') {
      error_out = "ECOS_TOOL_RESULT_PATH is empty";
      return false;
    }
    ToolResultWriter writer(path_env);
    return writer.Publish(payload, error_out, allow_overwrite);
  }

  // Publish using trusted_dir_fd_ (if provided) or component-by-component O_NOFOLLOW traversal (P0-21).
  bool Publish(const ToolResultPayload& payload,
               std::string& error_out,
               bool allow_overwrite = false) const {
    if (trusted_dir_fd_ >= 0) {
      return PublishToDirFd(trusted_dir_fd_, output_path_, payload, error_out, allow_overwrite);
    }
    if (output_path_.empty() || output_path_.find('\0') != std::string::npos) {
      error_out = "output_path is empty or contains embedded NUL";
      return false;
    }

    const auto slash = output_path_.find_last_of('/');
    const std::string parent =
        (slash == std::string::npos) ? "." : output_path_.substr(0, slash == 0 ? 1 : slash);
    const std::string base =
        (slash == std::string::npos) ? output_path_ : output_path_.substr(slash + 1);
    if (base.empty() || base == "." || base == ".." || base.find('/') != std::string::npos) {
      error_out = "invalid output filename";
      return false;
    }

    const int dir_fd = OpenParentNoFollow(parent, error_out);
    if (dir_fd < 0) {
      return false;
    }
    const bool ok = PublishToDirFd(dir_fd, base, payload, error_out, allow_overwrite);
    ::close(dir_fd);
    return ok;
  }

 private:
  // Component-by-component O_DIRECTORY | O_NOFOLLOW traversal rejecting '..' anywhere in path (P0-21).
  static int OpenParentNoFollow(const std::string& parent, std::string& error_out) {
    if (parent.empty() || parent.find('\0') != std::string::npos) {
      error_out = "invalid parent directory path";
      return -1;
    }
    const bool is_abs = (parent[0] == '/');
    int cur_fd = ::open(is_abs ? "/" : ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (cur_fd < 0) {
      error_out = "failed to open root/cwd directory";
      return -1;
    }

    size_t pos = is_abs ? 1 : 0;
    while (pos < parent.size()) {
      while (pos < parent.size() && parent[pos] == '/') ++pos;
      if (pos >= parent.size()) break;
      const size_t next_slash = parent.find('/', pos);
      const size_t len = (next_slash == std::string::npos) ? (parent.size() - pos) : (next_slash - pos);
      const std::string seg = parent.substr(pos, len);
      pos = (next_slash == std::string::npos) ? parent.size() : (next_slash + 1);

      if (seg == ".") continue;
      if (seg == "..") {
        ::close(cur_fd);
        error_out = "parent directory path contains forbidden '..' traversal";
        return -1;
      }
      const int next_fd = ::openat(cur_fd, seg.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
      ::close(cur_fd);
      if (next_fd < 0) {
        error_out = "failed to traverse parent staging directory without following symlinks";
        return -1;
      }
      cur_fd = next_fd;
    }
    return cur_fd;
  }

  static bool AppendFactValue(std::string& out, const FactValue& val, std::string& error_out) {
    if (std::holds_alternative<std::nullptr_t>(val)) {
      out.append("null");
      return true;
    }
    if (std::holds_alternative<bool>(val)) {
      out.append(std::get<bool>(val) ? "true" : "false");
      return true;
    }
    if (std::holds_alternative<int64_t>(val)) {
      out.append(std::to_string(std::get<int64_t>(val)));
      return true;
    }
    if (std::holds_alternative<double>(val)) {
      const double d = std::get<double>(val);
      if (!std::isfinite(d)) {
        error_out = "NaN or Infinity is forbidden in tool-result.v1.json";
        return false;
      }
      std::ostringstream oss;
      oss << std::setprecision(std::numeric_limits<double>::max_digits10) << (d == 0.0 ? 0.0 : d);
      out.append(oss.str());
      return true;
    }
    AppendJsonStringSanitized(out, std::get<std::string>(val));
    return true;
  }

  static void AppendJsonStringStrict(std::string& out, const std::string& s) {
    AppendJsonStringSanitized(out, s);
  }

  // Strictly validates RFC 3629 multi-byte UTF-8 sequences; replaces any invalid byte with U+FFFD (\uFFFD).
  static void AppendJsonStringSanitized(std::string& out, const std::string& s) {
    static constexpr char kHex[] = "0123456789abcdef";
    out.push_back('"');
    const size_t n = s.size();
    for (size_t i = 0; i < n;) {
      const unsigned char c0 = static_cast<unsigned char>(s[i]);
      if (c0 == '"') { out.append("\\\""); ++i; }
      else if (c0 == '\\') { out.append("\\\\"); ++i; }
      else if (c0 == '\b') { out.append("\\b"); ++i; }
      else if (c0 == '\f') { out.append("\\f"); ++i; }
      else if (c0 == '\n') { out.append("\\n"); ++i; }
      else if (c0 == '\r') { out.append("\\r"); ++i; }
      else if (c0 == '\t') { out.append("\\t"); ++i; }
      else if (c0 < 0x20) {
        out.append("\\u00");
        out.push_back(kHex[(c0 >> 4) & 0x0f]);
        out.push_back(kHex[c0 & 0x0f]);
        ++i;
      } else if (c0 < 0x80) {
        out.push_back(static_cast<char>(c0));
        ++i;
      } else {
        size_t len = 0;
        if (c0 >= 0xC2 && c0 <= 0xDF && i + 1 < n &&
            (static_cast<unsigned char>(s[i + 1]) & 0xC0) == 0x80) {
          len = 2;
        } else if (c0 == 0xE0 && i + 2 < n &&
                   static_cast<unsigned char>(s[i + 1]) >= 0xA0 &&
                   static_cast<unsigned char>(s[i + 1]) <= 0xBF &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80) {
          len = 3;
        } else if (((c0 >= 0xE1 && c0 <= 0xEC) || (c0 >= 0xEE && c0 <= 0xEF)) && i + 2 < n &&
                   (static_cast<unsigned char>(s[i + 1]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80) {
          len = 3;
        } else if (c0 == 0xED && i + 2 < n &&
                   static_cast<unsigned char>(s[i + 1]) >= 0x80 &&
                   static_cast<unsigned char>(s[i + 1]) <= 0x9F &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80) {
          len = 3;
        } else if (c0 == 0xF0 && i + 3 < n &&
                   static_cast<unsigned char>(s[i + 1]) >= 0x90 &&
                   static_cast<unsigned char>(s[i + 1]) <= 0xBF &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 3]) & 0xC0) == 0x80) {
          len = 4;
        } else if (c0 >= 0xF1 && c0 <= 0xF3 && i + 3 < n &&
                   (static_cast<unsigned char>(s[i + 1]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 3]) & 0xC0) == 0x80) {
          len = 4;
        } else if (c0 == 0xF4 && i + 3 < n &&
                   static_cast<unsigned char>(s[i + 1]) >= 0x80 &&
                   static_cast<unsigned char>(s[i + 1]) <= 0x8F &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 3]) & 0xC0) == 0x80) {
          len = 4;
        }

        if (len > 0) {
          out.append(s, i, len);
          i += len;
        } else {
          out.append("\\ufffd");
          ++i;
        }
      }
    }
    out.push_back('"');
  }

  std::string output_path_;
  int trusted_dir_fd_;
};

}  // namespace ecos::diag
