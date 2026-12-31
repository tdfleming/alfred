#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${ALFRED_DATA_DIR:-$HOME/.alfred}"
TARGET_DIR="${DATA_DIR}/models/kokoro"
BASE_URL="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"

mkdir -p "${TARGET_DIR}"

download_if_missing() {
  local filename="$1"
  local dest="${TARGET_DIR}/${filename}"
  if [[ -s "${dest}" ]]; then
    echo "Already exists: ${dest}"
    return 0
  fi
  local part="${dest}.part"
  echo "Downloading ${filename} to ${TARGET_DIR}..."
  curl -fL --progress-bar "${BASE_URL}/${filename}" -o "${part}"
  mv "${part}" "${dest}"
  echo "Saved: ${dest}"
}

download_if_missing "kokoro-v1.0.onnx"
download_if_missing "voices-v1.0.bin"

ls -lh "${TARGET_DIR}"
