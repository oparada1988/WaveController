#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Auto-inject GCC's builtin include dir for bindgen when libclang lacks clang resource headers
if [[ -z "${BINDGEN_EXTRA_CLANG_ARGS:-}" ]] && command -v gcc >/dev/null 2>&1; then
    GCC_INC="$(gcc -print-file-name=include 2>/dev/null || true)"
    if [[ -n "$GCC_INC" && -d "$GCC_INC" ]]; then
        export BINDGEN_EXTRA_CLANG_ARGS="-isystem ${GCC_INC}"
    fi
fi

MODE="${1:-release}"
if [[ "$MODE" == "test" ]]; then
    cargo test
elif [[ "$MODE" == "debug" ]]; then
    cargo build
else
    cargo build --release
fi
