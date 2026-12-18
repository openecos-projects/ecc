#pragma once
// ECOS First-Party Native Tool Result Writer (Header-Only, Zero External ABI Dependencies)
// Implements per-invocation atomic tool-result.v1.json publishing with:
//   - Strict RFC 8259 JSON escaping & UTF-8 validation (no raw control bytes / invalid surrogates)
//   - Rejection of NaN / Infinity floating-point numbers
//   - Bounded payload size and observation/fact counts
//   - Same-directory temporary file + write + fsync + atomic rename + parent dir fsync
//   - Explicit error reporting (never silently succeeds on write/flush failure)

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <limits>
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
  int32_t iteration = -1; // >= 0 when present
  std::string severity = "error"; // "info" | "warning" | "error" | "blocker"
  std::string summary;
  std::vector<std::pair<std::string, FactValue>> facts;
  std::vector<EvidenceItem> evidence;
};

struct ArtifactItem {
  std::string role;
  std::string rel_path;
  std::string sha256; // Optional 64-hex
};

struct ToolResultPayload {
  std::string attempt_id;
  std::string invocation_id;
  std::string tool_id;
  std::string tool_version;
  std::string pass_id;
  std::string backend;
  std::string phase;
  int solver_started = -1; // -1 = null, 0 = false, 1 = true
  std::string status = "failed"; // "ok" | "failed" | "infeasible" | "violated" | "unsupported"
  std::vector<Observation> observations;
  std::vector<ArtifactItem> artifacts;
};

class ToolResultWriter {
 public:
  static constexpr size_t kMaxPayloadBytes = 256 * 1024;
  static constexpr size_t kMaxObservations = 64;
  static constexpr size_t kMaxFactsPerObs = 32;
  static constexpr size_t kMaxEvidencePerObs = 16;

  explicit ToolResultWriter(std::string output_path) : output_path_(std::move(output_path)) {}

  // Serialize payload to strict JSON. Returns false with error_out set on validation failure.
  static bool Serialize(const ToolResultPayload& payload, std::string& json_out, std::string& error_out) {
    if (payload.attempt_id.empty() || payload.invocation_id.empty() || payload.tool_id.empty()) {
      error_out = "attempt_id, invocation_id, and tool_id are required";
      return false;
    }
    if (payload.observations.size() > kMaxObservations) {
      error_out = "observations count exceeds limit";
      return false;
    }

    std::string out;
    out.reserve(1024);
    out.append("{\"schema_version\":1,\"attempt_id\":");
    AppendJsonString(out, payload.attempt_id);
    out.append(",\"invocation_id\":");
    AppendJsonString(out, payload.invocation_id);
    out.append(",\"tool_id\":");
    AppendJsonString(out, payload.tool_id);
    if (!payload.tool_version.empty()) {
      out.append(",\"tool_version\":");
      AppendJsonString(out, payload.tool_version);
    }
    if (!payload.pass_id.empty()) {
      out.append(",\"pass_id\":");
      AppendJsonString(out, payload.pass_id);
    }
    if (!payload.backend.empty()) {
      out.append(",\"backend\":");
      AppendJsonString(out, payload.backend);
    }
    if (!payload.phase.empty()) {
      out.append(",\"phase\":");
      AppendJsonString(out, payload.phase);
    }
    if (payload.solver_started >= 0) {
      out.append(",\"solver_started\":");
      out.append(payload.solver_started ? "true" : "false");
    }
    out.append(",\"status\":");
    AppendJsonString(out, payload.status);

    out.append(",\"observations\":[");
    for (size_t i = 0; i < payload.observations.size(); ++i) {
      if (i > 0) out.push_back(',');
      const auto& obs = payload.observations[i];
      if (obs.facts.size() > kMaxFactsPerObs || obs.evidence.size() > kMaxEvidencePerObs) {
        error_out = "observation facts or evidence exceeds bound";
        return false;
      }
      out.append("{\"rule_id\":");
      AppendJsonString(out, obs.rule_id);
      out.append(",\"rule_version\":");
      out.append(std::to_string(obs.rule_version < 1 ? 1 : obs.rule_version));
      if (!obs.substage.empty()) {
        out.append(",\"substage\":");
        AppendJsonString(out, obs.substage);
      }
      if (obs.iteration >= 0) {
        out.append(",\"iteration\":");
        out.append(std::to_string(obs.iteration));
      }
      out.append(",\"severity\":");
      AppendJsonString(out, obs.severity);
      out.append(",\"summary\":");
      AppendJsonString(out, obs.summary);

      if (!obs.facts.empty()) {
        out.append(",\"facts\":{");
        for (size_t f = 0; f < obs.facts.size(); ++f) {
          if (f > 0) out.push_back(',');
          AppendJsonString(out, obs.facts[f].first);
          out.push_back(':');
          if (!AppendFactValue(out, obs.facts[f].second, error_out)) {
            return false;
          }
        }
        out.push_back('}');
      }

      if (!obs.evidence.empty()) {
        out.append(",\"evidence\":[");
        for (size_t e = 0; e < obs.evidence.size(); ++e) {
          if (e > 0) out.push_back(',');
          const auto& ev = obs.evidence[e];
          out.append("{\"type\":");
          AppendJsonString(out, ev.type);
          if (!ev.output_id.empty()) {
            out.append(",\"output_id\":");
            AppendJsonString(out, ev.output_id);
          }
          if (ev.line >= 1) {
            out.append(",\"line\":");
            out.append(std::to_string(ev.line));
          }
          if (!ev.text.empty()) {
            out.append(",\"text\":");
            AppendJsonString(out, ev.text);
          }
          out.push_back('}');
        }
        out.push_back(']');
      }
      out.push_back('}');
    }
    out.append("],\"artifacts\":[");
    for (size_t i = 0; i < payload.artifacts.size(); ++i) {
      if (i > 0) out.push_back(',');
      const auto& art = payload.artifacts[i];
      out.append("{\"role\":");
      AppendJsonString(out, art.role);
      out.append(",\"rel_path\":");
      AppendJsonString(out, art.rel_path);
      if (!art.sha256.empty()) {
        out.append(",\"sha256\":");
        AppendJsonString(out, art.sha256);
      }
      out.push_back('}');
    }
    out.append("]}\n");

    if (out.size() > kMaxPayloadBytes) {
      error_out = "serialized tool-result.v1.json exceeds kMaxPayloadBytes";
      return false;
    }
    json_out = std::move(out);
    return true;
  }

  // Atomically write temp file in same directory, fsync file, rename, fsync parent dir.
  bool Publish(const ToolResultPayload& payload, std::string& error_out) const {
    if (output_path_.empty()) {
      error_out = "output_path is empty";
      return false;
    }
    std::string serialized;
    if (!Serialize(payload, serialized, error_out)) {
      return false;
    }

    const std::string tmp_path = output_path_ + ".tmp." + std::to_string(static_cast<long>(::getpid()));
    const int fd = ::open(tmp_path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) {
      error_out = "failed to open temporary result file";
      return false;
    }

    size_t written = 0;
    while (written < serialized.size()) {
      const ssize_t n = ::write(fd, serialized.data() + written, serialized.size() - written);
      if (n <= 0) {
        ::close(fd);
        ::unlink(tmp_path.c_str());
        error_out = "failed while writing tool-result.v1.json";
        return false;
      }
      written += static_cast<size_t>(n);
    }

    if (::fsync(fd) != 0) {
      ::close(fd);
      ::unlink(tmp_path.c_str());
      error_out = "fsync failed for tool-result.v1.json";
      return false;
    }
    if (::close(fd) != 0) {
      ::unlink(tmp_path.c_str());
      error_out = "close failed for tool-result.v1.json";
      return false;
    }
    if (::rename(tmp_path.c_str(), output_path_.c_str()) != 0) {
      ::unlink(tmp_path.c_str());
      error_out = "atomic rename failed for tool-result.v1.json";
      return false;
    }

    // Best-effort parent directory fsync for durability
    const auto slash = output_path_.find_last_of('/');
    const std::string parent = (slash == std::string::npos) ? "." : output_path_.substr(0, slash == 0 ? 1 : slash);
    const int dir_fd = ::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir_fd >= 0) {
      (void)::fsync(dir_fd);
      ::close(dir_fd);
    }
    return true;
  }

 private:
  static bool AppendFactValue(std::string& out, const FactValue& value, std::string& error_out) {
    if (std::holds_alternative<std::nullptr_t>(value)) {
      out.append("null");
      return true;
    }
    if (std::holds_alternative<bool>(value)) {
      out.append(std::get<bool>(value) ? "true" : "false");
      return true;
    }
    if (std::holds_alternative<int64_t>(value)) {
      out.append(std::to_string(std::get<int64_t>(value)));
      return true;
    }
    if (std::holds_alternative<double>(value)) {
      const double d = std::get<double>(value);
      if (!std::isfinite(d)) {
        error_out = "non-finite floating point fact (NaN/Infinity) rejected";
        return false;
      }
      std::ostringstream oss;
      oss.imbue(std::locale::classic());
      oss.precision(12);
      oss << d;
      out.append(oss.str());
      return true;
    }
    AppendJsonString(out, std::get<std::string>(value));
    return true;
  }

  // Sanitizes invalid UTF-8 bytes to '?' and strictly escapes JSON control characters.
  static void AppendJsonString(std::string& out, const std::string& s) {
    static constexpr char kHex[] = "0123456789abcdef";
    out.push_back('"');
    const size_t n = s.size();
    for (size_t i = 0; i < n;) {
      const unsigned char c = static_cast<unsigned char>(s[i]);
      if (c == '"') { out.append("\\\""); ++i; }
      else if (c == '\\') { out.append("\\\\"); ++i; }
      else if (c == '\b') { out.append("\\b"); ++i; }
      else if (c == '\f') { out.append("\\f"); ++i; }
      else if (c == '\n') { out.append("\\n"); ++i; }
      else if (c == '\r') { out.append("\\r"); ++i; }
      else if (c == '\t') { out.append("\\t"); ++i; }
      else if (c < 0x20) {
        out.append("\\u00");
        out.push_back(kHex[(c >> 4) & 0x0f]);
        out.push_back(kHex[c & 0x0f]);
        ++i;
      } else if (c < 0x80) {
        out.push_back(static_cast<char>(c));
        ++i;
      } else {
        // Validate multi-byte UTF-8 sequence; replace invalid byte with '?'
        size_t len = 0;
        if ((c & 0xE0) == 0xC0 && i + 1 < n && (static_cast<unsigned char>(s[i + 1]) & 0xC0) == 0x80 && c >= 0xC2) {
          len = 2;
        } else if ((c & 0xF0) == 0xE0 && i + 2 < n &&
                   (static_cast<unsigned char>(s[i + 1]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80) {
          len = 3;
        } else if ((c & 0xF8) == 0xF0 && i + 3 < n && c <= 0xF4 &&
                   (static_cast<unsigned char>(s[i + 1]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 2]) & 0xC0) == 0x80 &&
                   (static_cast<unsigned char>(s[i + 3]) & 0xC0) == 0x80) {
          len = 4;
        }
        if (len > 0) {
          out.append(s, i, len);
          i += len;
        } else {
          out.push_back('?');
          ++i;
        }
      }
    }
    out.push_back('"');
  }

  std::string output_path_;
};

}  // namespace ecos::diag
