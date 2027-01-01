"""Advisory update check against static channels or legacy release arrays.

Only ecosup verifies and activates snapshots. The advisory never installs anything.
"""

import json
import os
import re
import urllib.request
from dataclasses import dataclass

from packaging.version import InvalidVersion, Version

DEFAULT_CHANNEL_URLS = (
    "https://openecos-projects.github.io/ecos-installer/v1/channels/nightly.json",
    "https://release.openecos.com/v1/channels/nightly.json",
)
CHANNEL_URL_ENV = "ECC_UPDATE_CHANNEL_URL"
RELEASES_URL_ENV = "ECC_UPDATE_RELEASES_URL"
INSTALLER_URLS = (
    "https://github.com/openecos-projects/ecos-installer/releases",
    "https://cnb.cool/ecoslab/ecos-installer/-/releases",
)
REQUEST_TIMEOUT_SECONDS = 5.0

STATUS_UP_TO_DATE = "up_to_date"
STATUS_UPDATE_AVAILABLE = "update_available"
STATUS_UNKNOWN = "unknown"

_BODY_FIELDS = ("ecc-version", "ecc-commit")
_NIGHTLY_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+-nightly\.(\d{8})(?:\.(\d+))?$")
_ALPHA_TAG_RE = re.compile(
    r"v[0-9]+\.[0-9]+\.[0-9]+-alpha\.[0-9]+(?:\.post[1-9][0-9]*)?",
    re.ASCII,
)


@dataclass(frozen=True)
class Release:
    tag: str
    date: int | None  # yyyymmdd for nightly builds
    rerun: int  # same-day rerun suffix, 1 when the tag carries none
    ecc_version: str | None
    ecc_commit: str | None


NightlyRelease = Release  # Existing callers construct the dated form directly.


@dataclass(frozen=True)
class UpdateCheckResult:
    status: str
    current_version: str
    current_commit: str | None
    current_build_date: str | None
    latest: Release | None


def _urls() -> tuple[str, ...]:
    configured = os.environ.get(CHANNEL_URL_ENV) or os.environ.get(RELEASES_URL_ENV)
    if configured:
        return tuple(url.strip() for url in configured.split(",") if url.strip())
    return DEFAULT_CHANNEL_URLS


def fetch_releases(url: str | None = None, timeout: float = REQUEST_TIMEOUT_SECONDS) -> list | dict:
    if os.environ.get("ECC_OFFLINE") == "1":
        return []
    request = urllib.request.Request(
        url or _urls()[0],
        headers={"Accept": "application/json", "User-Agent": "ecc-check-update"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _body_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in body.splitlines():
        name, sep, value = line.partition(":")
        if sep and name in _BODY_FIELDS and name not in fields and value.strip():
            fields[name] = value.strip()
    return fields


def _parse_nightly(release: dict) -> Release | None:
    if not isinstance(release, dict):
        return None
    if not release.get("prerelease") or release.get("draft"):
        return None
    tag = release.get("tag_name")
    if not isinstance(tag, str):
        return None
    match = _NIGHTLY_TAG_RE.match(tag)
    if match is None:
        return None
    body = release.get("body")
    fields = _body_fields(body if isinstance(body, str) else "")
    return Release(
        tag=tag,
        date=int(match.group(1)),
        rerun=int(match.group(2) or 1),
        ecc_version=fields.get("ecc-version"),
        ecc_commit=fields.get("ecc-commit"),
    )


def latest_nightly(releases: list[dict]) -> Release | None:
    parsed = [nightly for nightly in map(_parse_nightly, releases) if nightly is not None]
    return max(parsed, key=lambda nightly: (nightly.date or 0, nightly.rerun), default=None)


def _latest(data: object) -> Release | None:
    if isinstance(data, list):
        return latest_nightly(data)
    if not isinstance(data, dict) or data.get("kind", "channel") != "channel":
        return None
    payload = data.get("payload", data)
    if not isinstance(payload, dict) or not isinstance(payload.get("latest"), dict):
        return None
    latest = payload["latest"]
    tag = latest.get("tag")
    version = latest.get("ecc_version")
    commit = latest.get("ecc_commit")
    if not isinstance(tag, str) or not isinstance(version, str) or not version:
        return None
    if commit is not None and not isinstance(commit, str):
        return None
    match = _NIGHTLY_TAG_RE.fullmatch(tag)
    if match and payload.get("channel", "nightly") == "nightly":
        return Release(tag, int(match[1]), int(match[2] or 1), version, commit)
    if payload.get("channel", "alpha") in ("alpha", "stable") and _ALPHA_TAG_RE.fullmatch(tag):
        return Release(tag, None, 1, version, commit)
    return None


def _nightly_base(version: str) -> str:
    return re.split(r"[-+]nightly\.", version, maxsplit=1)[0]


def decide(
    current_version: str,
    current_commit: str | None,
    current_build_date: str | None,
    latest: Release | None,
) -> str:
    if latest is None:
        return STATUS_UNKNOWN

    # Semantic ordering first: a lower base version is outdated no matter how
    # fresh its build date is, and a higher one never needs a "downgrade".
    if latest.ecc_version:
        try:
            current = Version(_nightly_base(current_version))
            base = Version(_nightly_base(latest.ecc_version))
        except InvalidVersion:
            pass
        else:
            if current < base:
                return STATUS_UPDATE_AVAILABLE
            if current > base or latest.date is None:
                return STATUS_UP_TO_DATE

    # Same base (or unparseable versions): the build identity decides.
    if latest.date is not None and current_build_date and current_build_date.isdigit():
        if current_commit and latest.ecc_commit and current_commit == latest.ecc_commit:
            return STATUS_UP_TO_DATE
        current_date = int(current_build_date)
        if current_date < latest.date:
            return STATUS_UPDATE_AVAILABLE
        if current_date > latest.date:
            return STATUS_UP_TO_DATE
        if current_commit and latest.ecc_commit:
            return STATUS_UPDATE_AVAILABLE  # same day, different commits
    return STATUS_UNKNOWN


def check_for_update(
    current_version: str,
    build_commit: str | None,
    build_date: str | None,
    *,
    url: str | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> UpdateCheckResult:
    latest = None
    if os.environ.get("ECC_OFFLINE") != "1":
        for target in (url,) if url else _urls():
            try:
                latest = _latest(fetch_releases(target, timeout))
            except (OSError, ValueError):
                continue
            if latest:
                break
    status = decide(current_version, build_commit, build_date, latest)
    return UpdateCheckResult(
        status=status,
        current_version=current_version,
        current_commit=build_commit,
        current_build_date=build_date,
        latest=latest,
    )
