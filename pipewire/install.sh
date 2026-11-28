#!/bin/sh
# Install PipeWire and WirePlumber split configuration for the Steinberg UR22C.
#
# Usage:
#     ./install.sh                   # Copy config files to ~/.config/ and scripts to ~/.local/share/
#     ./install.sh --now             # Copy files and restart WirePlumber services
#     ./install.sh --inputs=mono     # Expose Input 1 & 2 as two separate mono sources
#     ./install.sh --inputs=stereo   # Expose Input 1 & 2 as one stereo source (default)
#     ./install.sh --remove          # Remove installed config files
#
# Prerequisites:
#     1. Patched snd-usb-audio kernel module (see ur22c-alsa-patches)
#     2. UR22C USB Configuration 2 enabled (see ../udev/README.md)
#
# Do not run as root. Configuration is per-user.
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WP_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/wireplumber/wireplumber.conf.d
WP_SCRIPTS_DIR=${XDG_DATA_HOME:-$HOME/.local/share}/wireplumber/scripts
PW_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/pipewire/pipewire.conf.d

WP_RAW=51-ur22c-raw.conf
WP_SPLIT=51-ur22c-split.conf
WP_LUA=51-ur22c-loopbacks.lua
IN_STEREO=52-ur22c-inputs-stereo.conf
IN_MONO=52-ur22c-inputs-mono.conf

now= force= remove= inputs=
for a in "$@"; do
    case $a in
        --now)           now=y ;;
        --force)         force=y ;;
        --remove)        remove=y ;;
        --inputs=stereo) inputs=stereo ;;
        --inputs=mono)   inputs=mono ;;
        --inputs=*) echo "--inputs takes stereo or mono, not ${a#--inputs=}" >&2; exit 1 ;;
        *) echo "unknown option: $a" >&2; exit 1 ;;
    esac
done

# No --inputs: keep the installed choice. Nothing installed yet: stereo.
if [ -z "$inputs" ]; then
    if [ -f "$WP_DIR/$IN_MONO" ] || [ -f "$WP_DIR/$IN_MONO.bak" ] || [ -f "$PW_DIR/$IN_MONO" ]; then
        inputs=mono
    else
        inputs=stereo
    fi
fi
case $inputs in
    stereo) in_file=$IN_STEREO; in_gone=$IN_MONO ;;
    mono)   in_file=$IN_MONO;   in_gone=$IN_STEREO ;;
esac

[ "$(id -u)" != 0 ] || { echo "do not run this as root - it writes to \$HOME" >&2; exit 1; }

restart() {
    echo "Restarting wireplumber and pipewire (active audio streams will be interrupted)..."
    systemctl --user restart wireplumber pipewire
    systemctl --user restart pipewire-pulse 2>/dev/null || true
}

if [ -n "$remove" ]; then
    rm -f "$WP_DIR/$WP_RAW" "$WP_DIR/$WP_SPLIT" "$WP_DIR/$IN_STEREO" "$WP_DIR/$IN_MONO" \
          "$WP_DIR/$WP_RAW.bak" "$WP_DIR/$WP_SPLIT.bak" "$WP_DIR/$IN_STEREO.bak" "$WP_DIR/$IN_MONO.bak" \
          "$WP_SCRIPTS_DIR/$WP_LUA" \
          "$PW_DIR/$WP_SPLIT" "$PW_DIR/$IN_STEREO" "$PW_DIR/$IN_MONO" \
          "$PW_DIR/$WP_SPLIT.bak" "$PW_DIR/$IN_STEREO.bak" "$PW_DIR/$IN_MONO.bak"
    echo "removed UR22C configuration files from $WP_DIR"
    echo "removed $WP_SCRIPTS_DIR/$WP_LUA"
    if [ -n "$now" ]; then restart; else
        echo "Changes will take effect next time WirePlumber restarts (or pass --now)."
    fi
    exit 0
fi

# Check USB configuration
cfg=
for d in /sys/bus/usb/devices/*; do
    [ -f "$d/idVendor" ] || continue
    [ "$(cat "$d/idVendor")" = 0499 ] || continue
    [ "$(cat "$d/idProduct")" = 172f ] || continue
    cfg=$(cat "$d/bConfigurationValue" 2>/dev/null || true)
    break
done
case $cfg in
    2)  echo "device is on configuration 2 (vendor multi-bus mode)" ;;
    "") echo "no UR22C on the bus - dynamic watcher will activate when connected" ;;
    *)  echo "UR22C is currently on configuration $cfg (2-in / 2-out)."
        echo "PipeWire split will activate automatically when switched to configuration 2." ;;
esac

for f in "$WP_RAW" "$WP_SPLIT" "$WP_LUA" "$in_file"; do
    [ -f "$HERE/$f" ] || { echo "missing $f" >&2; exit 1; }
done

mkdir -p "$WP_DIR" "$WP_SCRIPTS_DIR"
install -m 644 "$HERE/$WP_RAW" "$WP_DIR/$WP_RAW"
install -m 644 "$HERE/$WP_SPLIT" "$WP_DIR/$WP_SPLIT"
install -m 644 "$HERE/$WP_LUA" "$WP_SCRIPTS_DIR/$WP_LUA"
install -m 644 "$HERE/$in_file" "$WP_DIR/$in_file"
rm -f "$WP_DIR/$in_gone" \
      "$WP_DIR/$WP_RAW.bak" "$WP_DIR/$WP_SPLIT.bak" \
      "$WP_DIR/$IN_STEREO.bak" "$WP_DIR/$IN_MONO.bak"

# Clean up legacy static loopbacks from pipewire.conf.d if present
rm -f "$PW_DIR/$WP_SPLIT" "$PW_DIR/$IN_STEREO" "$PW_DIR/$IN_MONO" \
      "$PW_DIR/$WP_SPLIT.bak" "$PW_DIR/$IN_STEREO.bak" "$PW_DIR/$IN_MONO.bak"

echo "installed $WP_DIR/$WP_RAW"
echo "installed $WP_DIR/$WP_SPLIT"
echo "installed $WP_DIR/$in_file"
echo "installed $WP_SCRIPTS_DIR/$WP_LUA"

if [ -n "$now" ]; then
    restart
else
    echo
    echo "Files installed. Changes will take effect on next login or WirePlumber restart."
    echo "To apply immediately: ./install.sh --now"
fi
