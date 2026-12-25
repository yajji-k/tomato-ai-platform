#!/usr/bin/env bash
# Downloads all-MiniLM-L6-v2 (ONNX, 83 MB) from Chroma's public bucket and checks its hash.
set -euo pipefail
dir="${1:-models}"
sha=913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3
[ -f "$dir/all-MiniLM-L6-v2/model.onnx" ] && exit 0
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
curl -fsSL https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz -o "$tmp/m.tgz"
echo "$sha  $tmp/m.tgz" | sha256sum -c - >/dev/null 2>&1 || echo "$sha  $tmp/m.tgz" | shasum -a 256 -c -
tar -xzf "$tmp/m.tgz" -C "$tmp" --no-same-owner
mkdir -p "$dir/all-MiniLM-L6-v2"
cp "$tmp/onnx/model.onnx" "$tmp/onnx/tokenizer.json" "$dir/all-MiniLM-L6-v2/"
