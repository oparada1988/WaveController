#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Auto-inject GCC's builtin include dir for bindgen when libclang lacks clang resource headers
if command -v gcc >/dev/null 2>&1; then
    GCC_INC="$(gcc -print-file-name=include 2>/dev/null || true)"
    if [[ -n "$GCC_INC" && -d "$GCC_INC" ]]; then
        case " ${BINDGEN_EXTRA_CLANG_ARGS:-} " in
            *"-isystem ${GCC_INC}"*) ;;
            *) export BINDGEN_EXTRA_CLANG_ARGS="${BINDGEN_EXTRA_CLANG_ARGS:+${BINDGEN_EXTRA_CLANG_ARGS} }-isystem ${GCC_INC}" ;;
        esac
    fi
fi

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
