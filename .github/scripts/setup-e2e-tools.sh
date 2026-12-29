#!/usr/bin/env bash
# Prepare lightweight host tools for e2e-packaged-flow without installing Nix:
# - LLVM FileCheck (mandatory)
# - lbzip2 (optional accelerator with bzip2 fallback)
# - Python 3.11 venv with signoff CSV + lit dependencies
set -euo pipefail

runner_temp="${RUNNER_TEMP:?RUNNER_TEMP must be set}"

sudo apt-get update -o Acquire::Retries=3

llvm_tools_pkg=""
if apt-cache show llvm-21-tools >/dev/null 2>&1; then
  llvm_tools_pkg="llvm-21-tools"
else
  llvm_tools_pkg="$(apt-cache pkgnames llvm- | grep -E '^llvm-[0-9]+-tools$' | sort -V | tail -n 1 || true)"
fi
if [[ -z "$llvm_tools_pkg" ]]; then
  echo "::error::Could not find any llvm-*-tools package providing FileCheck" >&2
  exit 1
fi
sudo apt-get install -y --no-install-recommends -o Acquire::Retries=3 "$llvm_tools_pkg"

# lbzip2 is an optional speed optimization; failure must not abort E2E.
if ! command -v lbzip2 >/dev/null 2>&1; then
  if sudo apt-get install -y --no-install-recommends -o Acquire::Retries=3 lbzip2; then
    lbzip2 --version | head -n 1
  else
    echo "::warning::lbzip2 install failed; PDK extraction will fall back to bzip2"
  fi
fi

llvm_ver="${llvm_tools_pkg#llvm-}"
llvm_ver="${llvm_ver%-tools}"
filecheck_bin=""
for candidate in \
  "/usr/lib/llvm-${llvm_ver}/bin/FileCheck" \
  "/usr/bin/FileCheck-${llvm_ver}" \
  "$(command -v FileCheck 2>/dev/null || true)"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    filecheck_bin="$(readlink -f "$candidate")"
    break
  fi
done
if [[ -z "$filecheck_bin" ]]; then
  filecheck_bin="$(
    find /usr/lib/llvm-*/bin /usr/bin -maxdepth 1 \
      \( -name 'FileCheck' -o -name 'FileCheck-*' \) \
      -executable 2>/dev/null \
      | sort -V | tail -n 1 || true
  )"
  if [[ -n "$filecheck_bin" ]]; then
    filecheck_bin="$(readlink -f "$filecheck_bin")"
  fi
fi
if [[ -z "$filecheck_bin" || ! -x "$filecheck_bin" ]]; then
  echo "::error::FileCheck binary not found after installing $llvm_tools_pkg" >&2
  exit 1
fi

bin_dir="$runner_temp/e2e-bin"
mkdir -p "$bin_dir"
ln -sf "$filecheck_bin" "$bin_dir/FileCheck"
ln -sf "$filecheck_bin" "$bin_dir/filecheck"

venv="$runner_temp/e2e-python"
uv venv --python 3.11 "$venv"
uv pip install --python "$venv/bin/python" \
  'packaging>=25.0' \
  'pydantic>=2.5' \
  'pyyaml>=6' \
  'typing-extensions>=4.0' \
  'tomli-w>=1.0' \
  'lit>=18,<23'

if [[ -n "${GITHUB_PATH:-}" ]]; then
  printf '%s\n%s\n' "$bin_dir" "$venv/bin" >> "$GITHUB_PATH"
fi
if [[ -n "${GITHUB_ENV:-}" ]]; then
  {
    echo "E2E_SIGNOFF_PYTHON=$venv/bin/python"
    echo "E2E_SIGNOFF_LIT=$venv/bin/lit"
    echo "E2E_FILECHECK=$bin_dir/FileCheck"
  } >> "$GITHUB_ENV"
fi

"$bin_dir/FileCheck" --version
jq --version
"$venv/bin/python" --version
"$venv/bin/lit" --version
