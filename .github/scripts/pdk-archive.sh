#!/usr/bin/env bash
# Shared PDK archive helper for CI: optional lbzip2 acceleration, deterministic
# .tar.bz2 packaging, and fast provenance + SHA-256 verification.
set -euo pipefail

cmd="${1:-}"
shift || true

tar_bz2_extract_args() {
  if command -v lbzip2 >/dev/null 2>&1; then
    printf '%s\n' -I lbzip2 -x
  else
    printf '%s\n' -xj
  fi
}

case "$cmd" in
  install-lbzip2-apt)
    if ! command -v lbzip2 >/dev/null 2>&1; then
      if sudo apt-get update -o Acquire::Retries=3 \
        && sudo apt-get install -y --no-install-recommends -o Acquire::Retries=3 lbzip2; then
        lbzip2 --version | head -n 1
      else
        echo "::warning::lbzip2 install failed; falling back to single-threaded bzip2"
      fi
    fi
    ;;

  install-lbzip2-dnf)
    if ! command -v lbzip2 >/dev/null 2>&1; then
      if dnf install -y lbzip2; then
        lbzip2 --version | head -n 1
      else
        echo "::warning::lbzip2 unavailable in container; falling back to single-threaded bzip2"
      fi
    fi
    ;;

  extract)
    archive="${1:?usage: pdk-archive.sh extract ARCHIVE DEST_DIR}"
    dest="${2:?usage: pdk-archive.sh extract ARCHIVE DEST_DIR}"
    mkdir -p "$dest"
    mapfile -t flags < <(tar_bz2_extract_args)
    tar "${flags[@]}" -f "$archive" -C "$dest"
    ;;

  pack)
    src_dir="${1:?usage: pdk-archive.sh pack SRC_DIR ARCHIVE REPO COMMIT RELEASE}"
    archive="${2:?}"
    repo="${3:?}"
    commit="${4:?}"
    release="${5:?}"
    meta_file="${archive%.tar.bz2}.ci-metadata"
    printf 'repo=%s\nrevision=%s\nrelease=%s\n' "$repo" "$commit" "$release" > "$src_dir/ci-metadata"
    cp "$src_dir/ci-metadata" "$meta_file"
    if command -v lbzip2 >/dev/null 2>&1; then
      tar --sort=name --mtime='@0' --owner=0 --group=0 --numeric-owner \
        --exclude='./.git' -I lbzip2 -cf "$archive" -C "$src_dir" .
    else
      tar --sort=name --mtime='@0' --owner=0 --group=0 --numeric-owner \
        --exclude='./.git' -cjf "$archive" -C "$src_dir" .
    fi
    sha256sum "$archive" > "${archive}.sha256"
    ;;

  verify)
    archive="${1:?usage: pdk-archive.sh verify ARCHIVE REPO COMMIT RELEASE}"
    repo="${2:?}"
    commit="${3:?}"
    release="${4:?}"
    sha_file="${archive}.sha256"
    meta_file="${archive%.tar.bz2}.ci-metadata"

    test -s "$archive"
    test -s "$sha_file"
    test -s "$meta_file"

    awk -v expected="$archive" '
      NR == 1 && NF == 2 && $1 ~ /^[0-9a-f]{64}$/ && $2 == expected { ok = 1 }
      END { exit (NR == 1 && ok) ? 0 : 1 }
    ' "$sha_file"
    sha256sum -c "$sha_file" >&2

    expected_meta="$(printf 'repo=%s\nrevision=%s\nrelease=%s\n' "$repo" "$commit" "$release")"
    actual_meta="$(cat "$meta_file")"
    if [[ "$actual_meta" != "$expected_meta" ]]; then
      echo "::error::PDK archive metadata mismatch (expected repo=$repo revision=$commit release=$release)" >&2
      exit 1
    fi

    archive_sha256="$(awk '{print $1}' "$sha_file")"
    printf 'revision=%s\nrelease=%s\nsha256=%s\n' "$commit" "$release" "$archive_sha256"
    ;;

  *)
    echo "usage: pdk-archive.sh <install-lbzip2-apt|install-lbzip2-dnf|extract|pack|verify> ..." >&2
    exit 2
    ;;
esac
