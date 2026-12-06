#!/usr/bin/env bash
# WSLg GPU health check.
# On this machine Mesa defaults to llvmpipe (software) but GALLIUM_DRIVER=d3d12
# reaches the GPU, so the forced d3d12 path is what decides pass/fail.
# Exit 0 = forced d3d12 OpenGL is hardware accelerated. Exit 1 = it is not.

set -u

GREEN=$'\e[32m'; RED=$'\e[31m'; YELLOW=$'\e[33m'; DIM=$'\e[2m'; RESET=$'\e[0m'
ok()   { printf "  %sOK%s   %s\n"   "$GREEN" "$RESET" "$1"; }
bad()  { printf "  %sFAIL%s %s\n"   "$RED"   "$RESET" "$1"; FAILS=$((FAILS+1)); }
warn() { printf "  %sWARN%s %s\n"   "$YELLOW" "$RESET" "$1"; }
info() { printf "%s\n" "$1" | while IFS= read -r l; do printf "  %s%s%s\n" "$DIM" "$l" "$RESET"; done; }
hdr()  { printf "\n== %s ==\n" "$1"; }

FAILS=0

hdr "1. Kernel dxgkrnl ↔ host vGPU handshake"
DXG_FAILS="$( { dmesg 2>/dev/null || journalctl -k -b -q --no-pager 2>/dev/null; } | grep -c 'dxgk.*Ioctl failed')"
if [ "${DXG_FAILS:-0}" -gt 0 ]; then
    info "$DXG_FAILS 'dxgk ... Ioctl failed' kernel lines — these also appear when"
    info "the GPU works (verified 2026-12-03), so they are not a failure on their own"
else
    ok "no dxgkrnl ioctl failures in the kernel log"
fi
[ -e /dev/dxg ] && ok "/dev/dxg present" || bad "/dev/dxg missing — dxgkrnl module not loaded"

hdr "2. DRI device nodes"
if [ -d /dev/dri ]; then
    ok "/dev/dri/ exists"
    for node in card0 renderD128; do
        [ -e "/dev/dri/$node" ] && ok "/dev/dri/$node present" || bad "/dev/dri/$node missing"
    done
    info "$(ls -la /dev/dri/ 2>&1 | tail -n +2)"
else
    bad "/dev/dri/ missing — Mesa has no GPU device to bind to"
fi

hdr "3. WSLg userland"
[ -e /usr/lib/wsl/lib/libd3d12.so ] && ok "libd3d12.so present" || bad "libd3d12.so missing"
[ -e /usr/lib/x86_64-linux-gnu/dri/d3d12_dri.so ] && ok "Mesa d3d12_dri.so present" || bad "Mesa d3d12 driver missing (apt install mesa-utils libgl1-mesa-dri)"
[ -n "${WAYLAND_DISPLAY:-}" ] && ok "WAYLAND_DISPLAY=$WAYLAND_DISPLAY" || warn "WAYLAND_DISPLAY unset"
[ -n "${DISPLAY:-}" ]         && ok "DISPLAY=$DISPLAY"                  || warn "DISPLAY unset"

hdr "4. OpenGL via GLX (X11 / Xwayland)"
# glx_check LABEL [VAR=value ...] — runs glxinfo -B with the given environment
glx_check() {
    local label="$1"; shift
    local out renderer accel
    out="$(env -u GALLIUM_DRIVER "$@" glxinfo -B 2>&1)"
    renderer="$(echo "$out" | awk -F': ' '/OpenGL renderer string/{print $2; exit}')"
    accel="$(echo "$out" | awk -F': ' '/Accelerated:/{print $2; exit}')"
    info "$label: ${renderer:-?} (Accelerated: ${accel:-?})"
    GLX_RENDERER="$renderer"; GLX_ACCEL="$accel"
}
if command -v glxinfo >/dev/null 2>&1; then
    glx_check "Mesa default"
    if echo "$GLX_RENDERER" | grep -qi llvmpipe; then
        warn "Mesa's default is llvmpipe (expected here); use GALLIUM_DRIVER=d3d12 for the GPU"
    elif [ "$GLX_ACCEL" = "yes" ]; then
        ok "Mesa's default is already hardware accelerated"
    fi

    glx_check "GALLIUM_DRIVER=d3d12" GALLIUM_DRIVER=d3d12
    if [ "$GLX_ACCEL" = "yes" ] && echo "$GLX_RENDERER" | grep -qi d3d12; then
        ok "forced d3d12 path is hardware accelerated"
        echo "$GLX_RENDERER" | grep -qi nvidia && \
            warn "active adapter is NVIDIA — to force AMD iGPU set MESA_D3D12_DEFAULT_ADAPTER_NAME=AMD (or Radeon)"
    else
        bad "forced d3d12 path is not accelerated (${GLX_RENDERER:-no renderer})"
    fi
else
    bad "glxinfo not installed (apt install mesa-utils)"
fi

hdr "5. EGL / Wayland-direct path (GALLIUM_DRIVER=d3d12)"
if command -v eglinfo >/dev/null 2>&1; then
    EGL_OUT="$(GALLIUM_DRIVER=d3d12 eglinfo 2>&1 | grep -iE 'renderer' | sort -u | head -4)"
    info "$EGL_OUT"
    if echo "$EGL_OUT" | grep -qi d3d12; then
        ok "EGL reaches the GPU with d3d12 forced"
    else
        warn "EGL did not report d3d12 even when forced"
    fi
else
    warn "eglinfo not installed (apt install mesa-utils-extra) — skipping"
fi

hdr "6. Vulkan (optional)"
if command -v vulkaninfo >/dev/null 2>&1; then
    VK_DEV="$(vulkaninfo --summary 2>/dev/null | grep -A1 'deviceName' | head -4)"
    if [ -n "$VK_DEV" ]; then
        info "$VK_DEV"
        echo "$VK_DEV" | grep -qi llvmpipe && warn "Vulkan also software" || ok "Vulkan device exposed"
    else
        warn "vulkaninfo ran but reported no devices"
    fi
else
    info "vulkaninfo not installed — skipping (optional)"
fi

echo
if [ "$FAILS" -eq 0 ]; then
    printf "%sGPU OK — run GL programs with GALLIUM_DRIVER=d3d12 to use it.%s\n" "$GREEN" "$RESET"
    exit 0
else
    printf "%s%d check(s) failed — the forced d3d12 path is not reaching the GPU.%s\n" "$RED" "$FAILS" "$RESET"
    echo
    echo "Next moves:"
    echo "  • wsl --shutdown from Windows, then retry"
    echo "  • Check winget/Windows Update for WSL and AMD driver updates"
    echo "  • In WSL, try: GALLIUM_DRIVER=d3d12 MESA_D3D12_DEFAULT_ADAPTER_NAME=AMD glxinfo -B"
    echo "    (substring-matches the adapter name; useful on hybrid AMD+NVIDIA boxes)"
    exit 1
fi
