#!/bin/sh
# Switch the UR22C between its two USB configurations. Must run as root.
#
# Usage:
#   vendor-config.sh status
#   vendor-config.sh on     -> Enable USB Configuration 2 (vendor multi-bus) persistently
#   vendor-config.sh off    -> Enable USB Configuration 1 (class-compliant) persistently
#   vendor-config.sh probe  -> Temporarily switch to Configuration 2 and dump device state
#
# Persistent mode is recorded in /etc/ur22c/vendor-mode and enforced by udev on reconnect/reboot.
set -eu

DEV=$(for d in /sys/bus/usb/devices/*/; do
        [ "$(cat "$d/idVendor" 2>/dev/null)" = 0499 ] &&
        [ "$(cat "$d/idProduct" 2>/dev/null)" = 172f ] && echo "$d" && break
      done)
[ -n "${DEV:-}" ] || { echo "no UR22C found on USB bus"; exit 1; }
CFGFILE=$DEV/bConfigurationValue
MODE_FILE=/etc/ur22c/vendor-mode

state() {
    echo "device        $DEV"
    echo "active config $(cat "$CFGFILE")"
    if [ -f "$MODE_FILE" ]; then
        echo "boot config   2 (vendor multi-bus, /etc/ur22c/vendor-mode enabled)"
    else
        echo "boot config   1 (class-compliant, /etc/ur22c/vendor-mode disabled)"
    fi
    echo "interfaces"
    for i in "$DEV"$(basename "$DEV")":"*; do
        [ -e "$i/bInterfaceClass" ] || continue
        printf '  %-16s class=%s sub=%s proto=%s driver=%s\n' \
            "$(basename "$i")" "$(cat "$i/bInterfaceClass")" \
            "$(cat "$i/bInterfaceSubClass")" "$(cat "$i/bInterfaceProtocol")" \
            "$(basename "$(readlink "$i/driver" 2>/dev/null)" 2>/dev/null || echo none)"
    done
    echo "alsa"
    grep -i ur22c /proc/asound/cards || echo "  no UR22C card registered"
    for p in /proc/asound/card*/pcm*p /proc/asound/card*/pcm*c; do
        case $p in *card*) ;; *) continue ;; esac
        case $(readlink -f "$(dirname "$p")") in
            *) [ -e "$p/info" ] && grep -q -i ur22c "$p/../id" 2>/dev/null &&
               printf '  %s\n' "$(sed -n 's/^name: /  pcm /p' "$p/info")" ;;
        esac
    done
    true
}

case ${1:-status} in
status) state ;;
off)
    rm -f "$MODE_FILE" /run/ur22c-vendor-hold
    if [ "$(cat "$CFGFILE")" != 1 ]; then
        echo 1 > "$CFGFILE"
        sleep 2
    fi
    echo "persistent configuration set to 1 (class-compliant)"
    state
    ;;
on)
    mkdir -p /etc/ur22c
    touch "$MODE_FILE"
    rm -f /run/ur22c-vendor-hold
    if [ "$(cat "$CFGFILE")" != 2 ]; then
        users=$(fuser /dev/snd/* 2>/dev/null || true)
        [ -n "$users" ] && echo "warning: something is holding /dev/snd ($users)"
        echo 2 > "$CFGFILE"
        sleep 2
    fi
    echo "persistent configuration set to 2 (vendor multi-bus)"
    state
    ;;
probe)
    OUT=${2:-/tmp/ur22c-vendor-probe.txt}
    secs=${3:-10}
    was_mode=off
    [ -f "$MODE_FILE" ] && was_mode=on
    {
        echo "=== before probe ==="
        state
        echo
        echo "=== switching temporarily to configuration 2 ==="
    } > "$OUT" 2>&1
    echo 2 > "$CFGFILE"
    sleep 2
    {
        echo
        echo "=== pcm devices seen on configuration 2 ==="
        aplay -l 2>&1 || true
        arecord -l 2>&1 || true
        echo
        echo "=== restoring configuration $was_mode ==="
    } >> "$OUT" 2>&1
    if [ "$was_mode" = on ]; then
        echo 2 > "$CFGFILE"
    else
        echo 1 > "$CFGFILE"
    fi
    sleep 2
    echo "report written to $OUT"
    ;;
*) echo "usage: $0 {status|on|off|probe [outfile] [seconds]}"; exit 1 ;;
esac
