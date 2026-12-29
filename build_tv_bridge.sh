#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$SCRIPT_DIR/tv/tv_rc_bridge.c"
OUT="$SCRIPT_DIR/tv/tv_rc_bridge"

echo "[*] Building static armv7l binary: $OUT"

if command -v zig >/dev/null 2>&1; then
    echo "[*] Using zig cc (target: arm-linux-musleabihf)..."
    zig cc -target arm-linux-musleabihf -O2 -static -s -o "$OUT" "$SRC"
elif command -v arm-linux-gnueabihf-gcc >/dev/null 2>&1; then
    echo "[*] Using arm-linux-gnueabihf-gcc..."
    arm-linux-gnueabihf-gcc -O2 -static -s -Wall -Wextra -o "$OUT" "$SRC"
elif command -v arm-linux-musleabihf-gcc >/dev/null 2>&1; then
    echo "[*] Using arm-linux-musleabihf-gcc..."
    arm-linux-musleabihf-gcc -O2 -static -s -Wall -Wextra -o "$OUT" "$SRC"
elif command -v docker >/dev/null 2>&1; then
    echo "[*] Using Docker (arm32v7/alpine)..."
    docker run --rm --platform linux/arm/v7 -v "$SCRIPT_DIR/tv:/src" arm32v7/alpine \
        sh -c "apk add --no-cache gcc musl-dev linux-headers >/dev/null && gcc -O2 -static -s -o /src/tv_rc_bridge /src/tv_rc_bridge.c"
else
    echo "ERROR: No ARMv7 cross-compiler found." >&2
    echo "Install one of:" >&2
    echo "  - Debian/Ubuntu: sudo apt install gcc-arm-linux-gnueabihf" >&2
    echo "  - Arch Linux:    sudo pacman -S arm-linux-gnueabihf-gcc   (or: zig)" >&2
    echo "  - Fedora:        sudo dnf install zig" >&2
    exit 1
fi

chmod +x "$OUT"
file "$OUT" || true
ls -lh "$OUT"
echo "[+] Build succeeded!"
