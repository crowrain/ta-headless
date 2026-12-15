#!/usr/bin/env bash
set -euo pipefail

# Nanolathe's aikit packages are internal. Build our brain inside an isolated
# checkout of the exact engine revision used by the experiments.
revision=0f22115deb96959d4493921455ac80167c6c2a93
project_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
output=${1:-"$HOME/.local/bin/nanolathe-llm-arena"}
[[ "$output" = /* ]] || output="$PWD/$output"
if [[ -e "$output" ]]; then
  printf 'Output already exists: %s\nChoose a different output path.\n' "$output" >&2
  exit 1
fi
build_dir=$(mktemp -d "${TMPDIR:-/tmp}/ta-headless-build.XXXXXXXX")
trap 'rm -rf -- "$build_dir"' EXIT
git init -q "$build_dir/nanolathe"
git -C "$build_dir/nanolathe" remote add origin https://github.com/nanolathe-gg/nanolathe.git
git -C "$build_dir/nanolathe" fetch -q --depth 1 origin "$revision"
git -C "$build_dir/nanolathe" checkout -q --detach FETCH_HEAD
git -C "$build_dir/nanolathe" apply "$project_root/engine/economy-report.patch"
cp "$project_root/engine/brain_llm.go" "$build_dir/nanolathe/cmd/ai-arena/brain_llm.go"
mkdir -p "$(dirname -- "$output")"
(cd "$build_dir/nanolathe" && go build -o "$output" ./cmd/ai-arena)
printf 'Built %s using Nanolathe %s\n' "$output" "$revision"
