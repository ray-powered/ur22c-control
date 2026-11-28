#!/bin/sh
# Switch UR22C analogue input capture mode between stereo and dual mono.
#
# Usage:
#     ./input-mode.sh              # Print current mode: stereo | mono | both | none
#     ./input-mode.sh mono         # Set two jacks as two mono sources
#     ./input-mode.sh stereo       # Set two jacks as one stereo source
#     ./input-mode.sh mono --now   # Switch mode and restart WirePlumber immediately
#
# Swaps between 52-ur22c-inputs-stereo.conf and 52-ur22c-inputs-mono.conf
# in ~/.config/wireplumber/wireplumber.conf.d/.
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WP_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/wireplumber/wireplumber.conf.d
PW_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/pipewire/pipewire.conf.d
IN_STEREO=52-ur22c-inputs-stereo.conf
IN_MONO=52-ur22c-inputs-mono.conf

current() {
    # Check wireplumber.conf.d first, fall back to pipewire.conf.d
    for dir in "$WP_DIR" "$PW_DIR"; do
        if [ -f "$dir/$IN_MONO" ] && [ -f "$dir/$IN_STEREO" ]; then
            echo both
            return
        elif [ -f "$dir/$IN_MONO" ]; then
            echo mono
            return
        elif [ -f "$dir/$IN_STEREO" ]; then
            echo stereo
            return
        fi
    done
    echo none
}

mode= now=
for a in "$@"; do
    case $a in
        stereo|mono) mode=$a ;;
        show)        ;;
        --now)       now=y ;;
        *) echo "usage: $0 [stereo|mono|show] [--now]" >&2; exit 1 ;;
    esac
done

if [ -z "$mode" ]; then
    current
    exit 0
fi

case $mode in
    stereo) want=$IN_STEREO; gone=$IN_MONO ;;
    mono)   want=$IN_MONO;   gone=$IN_STEREO ;;
esac
[ -f "$HERE/$want" ] || { echo "missing $HERE/$want" >&2; exit 1; }

was=$(current)
mkdir -p "$WP_DIR"
if [ ! -f "$WP_DIR/51-ur22c-split.conf" ] && [ -f "$WP_DIR/51-ur22c-split.conf.bak" ]; then
    install -m 644 "$HERE/$want" "$WP_DIR/$want.bak"
    rm -f "$WP_DIR/$want" "$WP_DIR/$gone" "$WP_DIR/$gone.bak"
else
    install -m 644 "$HERE/$want" "$WP_DIR/$want"
    rm -f "$WP_DIR/$want.bak" "$WP_DIR/$gone" "$WP_DIR/$gone.bak"
fi
rm -f "$PW_DIR/$want" "$PW_DIR/$gone" "$PW_DIR/$want.bak" "$PW_DIR/$gone.bak"

if [ "$was" = "$mode" ]; then
    echo "jacks: $mode (unchanged)"
    exit 0
fi
echo "jacks: $was -> $mode"

if [ -n "$now" ]; then
    echo "Restarting WirePlumber..."
    systemctl --user restart wireplumber
else
    echo "Changes written to disk; will take effect on next WirePlumber restart or login."
    echo "To apply now: $0 $mode --now"
fi
