#!/bin/zsh
# verify_usdz.sh — compile (with cache) then run the RealityKit verify gate.
#
# Builds verify_usdz.swift into a cached binary next to it, then
# exec's the binary forwarding all args. Recompiles only when the source is
# newer than the cached binary (or the binary is missing).
#
#   verify_usdz.sh <master.usdz> [--clip <clip.usdz>] [--min-height M --max-height M]
#
# Exit codes are the tool's own: 0 = pass, 2 = fail, 64 = usage error.
# (A compile failure exits non-zero with a clear message on stderr.)

set -e

SCRIPT_DIR="${0:A:h}"
SRC="$SCRIPT_DIR/verify_usdz.swift"
BIN="$SCRIPT_DIR/verify_usdz"

if [[ ! -f "$SRC" ]]; then
    print -u2 "verify_usdz.sh: source not found: $SRC"
    exit 64
fi

# Recompile only if the binary is missing or older than the source.
if [[ ! -x "$BIN" || "$SRC" -nt "$BIN" ]]; then
    if ! swiftc -O "$SRC" -o "$BIN"; then
        print -u2 "verify_usdz.sh: compile failed"
        exit 70
    fi
fi

exec "$BIN" "$@"
