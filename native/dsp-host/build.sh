#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GCC_INCLUDE_DIR="$(gcc -print-file-name=include 2>/dev/null || true)"

if [ -n "${GCC_INCLUDE_DIR}" ] && [ -d "${GCC_INCLUDE_DIR}" ]; then
    export BINDGEN_EXTRA_CLANG_ARGS="${BINDGEN_EXTRA_CLANG_ARGS:-} -isystem ${GCC_INCLUDE_DIR}"
fi

cd "${SCRIPT_DIR}"
MODE="${1:-release}"
case "${MODE}" in
    debug)
        exec cargo build
        ;;
    test)
        exec cargo test
        ;;
    check)
        exec cargo check
        ;;
    release|*)
        exec cargo build --release
        ;;
esac
