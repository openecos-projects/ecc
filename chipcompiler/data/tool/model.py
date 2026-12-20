"""Versioned tool descriptors shared by the registry and adapters."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Self


@dataclass(frozen=True)
class ToolCapabilityProvision:
    capability: str
    major: int
    transport: Literal["exec", "native", "parallel_exec"]
    result_protocol: Literal["tool-result.v1", "native_exception", "adapter_log"]
    mode: str | None = None
    backends: tuple[str, ...] = ()
    extractor: str | None = None
    fallback: str | None = None

    @property
    def versioned_capability(self) -> str:
        return f"{self.capability}@{self.major}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "capability": self.capability,
            "major": self.major,
            "transport": self.transport,
            "result_protocol": self.result_protocol,
        }
        if self.mode is not None:
            out["mode"] = self.mode
        if self.backends:
            out["backends"] = list(self.backends)
        if self.extractor is not None:
            out["extractor"] = self.extractor
        if self.fallback is not None:
            out["fallback"] = self.fallback
        return out


@dataclass(frozen=True)
class ToolManifest:
    """Canonical ToolManifest v1 matching `contracts/tool-manifest.v1.schema.json` (P1-N03)."""

    tool_id: str
    distribution: str
    ownership: Literal["first_party", "third_party"]
    entry: str
    provides: tuple[ToolCapabilityProvision, ...]
    schema_version: int = 1
    adapter_api: int = 1
    deferred: bool = False
    skip_dependency_check: bool = False
    db_lifetime: Literal["shared", "per_step", "none"] = "shared"
    local_rules_path: str | None = None

    @property
    def package(self) -> str:
        return self.distribution

    @property
    def kind(self) -> Literal["first_party", "third_party"]:
        return self.ownership

    @property
    def adapter_entrypoint(self) -> str:
        return self.entry

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(p.versioned_capability for p in self.provides)

    @property
    def extractor_entrypoint(self) -> str | None:
        for p in self.provides:
            if p.extractor:
                return p.extractor
        return None

    @property
    def fallback_entrypoint(self) -> str | None:
        for p in self.provides:
            if p.fallback:
                return p.fallback
        return None

    @property
    def rules_path(self) -> str | None:
        return self.local_rules_path

    @classmethod
    def from_dict(cls, item: Mapping[str, Any]) -> Self:
        provides = tuple(
            ToolCapabilityProvision(
                capability=str(p["capability"]),
                major=int(p["major"]),
                transport=str(p["transport"]),  # type: ignore[arg-type]
                result_protocol=str(p["result_protocol"]),  # type: ignore[arg-type]
                mode=str(p["mode"]) if p.get("mode") is not None else None,
                backends=tuple(str(b) for b in (p.get("backends") or ())),
                extractor=str(p["extractor"]) if p.get("extractor") is not None else None,
                fallback=str(p["fallback"]) if p.get("fallback") is not None else None,
            )
            for p in (item.get("provides") or ())
        )
        return cls(
            schema_version=int(item.get("schema_version", 1)),
            tool_id=str(item["tool_id"]),
            distribution=str(item["distribution"]),
            ownership=str(item["ownership"]),  # type: ignore[arg-type]
            adapter_api=int(item.get("adapter_api", 1)),
            entry=str(item["entry"]),
            deferred=bool(item.get("deferred", False)),
            skip_dependency_check=bool(item.get("skip_dependency_check", False)),
            db_lifetime=str(item.get("db_lifetime", "shared")),  # type: ignore[arg-type]
            local_rules_path=str(item["local_rules_path"])
            if item.get("local_rules_path") is not None
            else None,
            provides=provides,
        )

    @property
    def expects_tool_result_json(self) -> bool:
        return any(p.result_protocol == "tool-result.v1" for p in self.provides)

    @property
    def closes_db_after_step(self) -> bool:
        return self.db_lifetime == "per_step"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "tool_id": self.tool_id,
            "distribution": self.distribution,
            "ownership": self.ownership,
            "adapter_api": self.adapter_api,
            "entry": self.entry,
            "deferred": self.deferred,
            "skip_dependency_check": self.skip_dependency_check,
            "db_lifetime": self.db_lifetime,
            "provides": [p.to_dict() for p in self.provides],
        }
        if self.local_rules_path is not None:
            out["local_rules_path"] = self.local_rules_path
        return out


@dataclass(frozen=True)
class ToolSpec:
    """Engine metadata for one registered tool."""

    module: str
    deferred: bool = False
    skip_dependency_check: bool = False
    closes_db_after_step: bool = False
