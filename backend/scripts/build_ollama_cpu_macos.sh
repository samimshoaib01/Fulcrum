#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
    echo "This build is for Apple Silicon macOS." >&2
    exit 1
fi

backend_dir="$(cd "$(dirname "$0")/.." && pwd)"
output_dir="${1:-$backend_dir/.model-cache/ollama-cpu}"
mkdir -p "$output_dir"
output_dir="$(cd "$output_dir" && pwd)"

version=0.24.0
archive="$output_dir/v$version.tar.gz"
archive_sha=a97e4a545cb08ed0343f97dc964be49f707b8404f1c2e29ec1338ec96b556eb2
scratch="$(mktemp -d "$output_dir/source.XXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT

if [[ ! -f "$archive" ]]; then
    curl -fLsS --retry 2 "https://codeload.github.com/ollama/ollama/tar.gz/refs/tags/v$version" \
        -o "$scratch/archive.tar.gz"
    mv "$scratch/archive.tar.gz" "$archive"
fi
printf '%s  %s\n' "$archive_sha" "$archive" | shasum -a 256 -c

tar -xzf "$archive" -C "$scratch"
cd "$scratch/ollama-$version"
python3 - <<'PY'
from pathlib import Path

source = Path("ml/backend/ggml/ggml/src/ggml_darwin_arm64.go")
contents = source.read_text()
metal_flags = "-DGGML_USE_METAL -DGGML_METAL_EMBED_LIBRARY "
metal_import = '\t_ "github.com/ollama/ollama/ml/backend/ggml/ggml/src/ggml-metal"\n'
if contents.count(metal_flags) != 1 or contents.count(metal_import) != 1:
    raise SystemExit("The pinned Ollama source does not match the Metal patch.")
source.write_text(contents.replace(metal_flags, "").replace(metal_import, ""))
PY

GOCACHE="$output_dir/go-cache" GOMODCACHE="$output_dir/go-modules" CGO_ENABLED=1 \
    go build -o "$scratch/ollama-cpu" .
mv "$scratch/ollama-cpu" "$output_dir/ollama-cpu"
printf 'Built %s\n' "$output_dir/ollama-cpu"
