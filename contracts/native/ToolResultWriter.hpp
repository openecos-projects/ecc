#pragma once
// ECOS First-Party Native Tool Result Writer (Header-Only, Zero External ABI Dependencies)
// Hardened per P0-21, P1-07, P1-08, P1-09:
//   - Strict RFC 3629 UTF-8 scalar validation (rejects overlongs E0/F0, UTF-16 surrogates ED, >U+10FFFF F4)
//   - Strict Schema alignment (enum validation, rule_version >= 1, duplicate facts rejection,
//     max 64 artifacts, incremental kMaxPayloadBytes cap, max_digits10 float formatting)
//   - Safe directory-FD atomic publishing: rejects embedded NUL & '..' traversal,
//     unique O_CREAT | O_EXCL | O_NOFOLLOW temp filename (pid + atomic counter),
//     EINTR retry on write(), strict file + parent directory fsync, renameat().

#include <atomic>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdio>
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
  std::string output_id;  // Assigned by ManagedToolRunner (never arbitrary path)
  int64_t line = 0;       // >= 1 when present
  std::string text;
};

struct Observation {
  std::string rule_id;
  int32_t rule_version = 1;
  std::string substage;
  int32_t iteration = -1;  // >= 0 when present
  std::string severity = "error";  // "info" | "warning" | "error" | "blocker"
  std::string summary;
  std::vector<std::pair<std::string, FactValue>> facts;
  std::vector<EvidenceItem> evidence;
};

struct ArtifactItem {
  std::string role;
  std::string rel_path;
  std::string sha256;  // Optional 64-hex
};

struct ToolResultPayload {
  std::string attempt_id;
  std::string invocation_id;
  std::string tool_id;
  std::string tool_version;
  std::string pass_id;
  std::string backend;
  std::string phase;
  int solver_started = -1;  // -1 = null, 0 = false, 1 = true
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

  explicit ToolResultWriter(std::string output_path) : output_path_(std::move(output_path)) {}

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
        // Reject UTF-16 surrogates (U+D800..U+DFFF -> ED A0..BF)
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
        // Reject codepoints > U+10FFFF (F4 90..BF)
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
    if (payload.attempt_id.empty() || payload.invocation_id.empty() || payload.tool_id.empty()) {
      error_out = "attempt_id, invocation_id, and tool_id are required";
      return false;
    }
    if (!IsValidUtf8(payload.attempt_id) || !IsValidUtf8(payload.invocation_id) ||
        !IsValidUtf8(payload.tool_id)) {
      error_out = "invalid UTF-8 in identity fields";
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
      if (obs.rule_id.empty() || !IsValidUtf8(obs.rule_id)) {
        error_out = "observation rule_id must be non-empty valid UTF-8";
        return false;
      }
      if (obs.rule_version < 1) {
        error_out = "observation rule_version must be >= 1";
        return false;
      }
      if (!IsValidSeverity(obs.severity)) {
        error_out = "invalid observation severity enum";
        return false;
      }
      if (obs.summary.empty()) {
        error_out = "observation summary must be non-empty";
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
          if (key.empty() || !IsValidUtf8(key)) {
            error_out = "invalid UTF-8 or empty fact key";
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
      if (art.role.empty() || !IsValidUtf8(art.role)) {
        error_out = "artifact role must be non-empty valid UTF-8";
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

  // Atomically publish via directory FD + openat(O_EXCL|O_NOFOLLOW) + fsync + renameat + dir fsync.
  bool Publish(const ToolResultPayload& payload, std::string& error_out) const {
    if (output_path_.empty() || output_path_.find('\0') != std::string::npos) {
      error_out = "output_path is empty or contains embedded NUL";
      return false;
    }
    std::string serialized;
    if (!Serialize(payload, serialized, error_out)) {
      return false;
    }

    const auto slash = output_path_.find_last_of('/');
    const std::string parent = (slash == std::string::npos) ? "." : output_path_.substr(0, slash == 0 ? 1 : slash);
    const std::string base = (slash == std::string::npos) ? output_path_ : output_path_.substr(slash + 1);
    if (base.empty() || base == "." || base == ".." || base.find('/') != std::string::npos) {
      error_out = "invalid output filename";
      return false;
    }

    const int dir_fd = ::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (dir_fd < 0) {
      error_out = "failed to open parent staging directory";
      return false;
    }

    static std::atomic<uint64_t> counter{0};
    const uint64_t seq = counter.fetch_add(1, std::memory_order_relaxed);
    const std::string tmp_name =
        "." + base + ".tmp." + std::to_string(static_cast<long>(::getpid())) + "." + std::to_string(seq);

    const int fd = ::openat(dir_fd, tmp_name.c_str(),
                            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
      ::close(dir_fd);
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
        ::close(dir_fd);
        error_out = "failed while writing tool-result.v1.json";
        return false;
      }
      if (n == 0) {
        ::close(fd);
        ::unlinkat(dir_fd, tmp_name.c_str(), 0);
        ::close(dir_fd);
        error_out = "zero-byte write on tool-result.v1.json";
        return false;
      }
      written += static_cast<size_t>(n);
    }

    if (::fsync(fd) != 0) {
      ::close(fd);
      ::unlinkat(dir_fd, tmp_name.c_str(), 0);
      ::close(dir_fd);
      error_out = "fsync failed for tool-result.v1.json";
      return false;
    }
    if (::close(fd) != 0) {
      ::unlinkat(dir_fd, tmp_name.c_str(), 0);
      ::close(dir_fd);
      error_out = "close failed for tool-result.v1.json";
      return false;
    }
    if (::renameat(dir_fd, tmp_name.c_str(), dir_fd, base.c_str()) != 0) {
      ::unlinkat(dir_fd, tmp_name.c_str(), 0);
      ::close(dir_fd);
      error_out = "atomic renameat failed for tool-result.v1.json";
      return false;
    }
    if (::fsync(dir_fd) != 0) {
      ::close(dir_fd);
      error_out = "parent directory fsync failed (commit durability uncertain)";
      return false;
    }
    ::close(dir_fd);
    return true;
  }

 private:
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
};

}  // namespace ecos::diag
