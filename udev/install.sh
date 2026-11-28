#!/bin/sh
# Install udev rule for Steinberg UR22C USB Configuration 2.
#
# Usage:
#     sudo ./install.sh            # Install /etc/udev/rules.d/99-ur22c.rules
#     sudo ./install.sh --now      # Install and trigger rule on connected device
#     sudo ./install.sh --remove   # Remove the udev rule
#
# Requires the patched snd-usb-audio kernel module (ur22c-snd-usb-audio).
# See https://github.com/xinyuwei-david/ur22c-alsa-patches
set -eu

RULE=99-ur22c.rules
DEST=/etc/udev/rules.d/$RULE
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DKMS_NAME=ur22c-snd-usb-audio

# Flags in any order and any combination: --now --force --remove.
now= force= remove=
for a in "$@"; do
    case $a in
        --now)    now=y ;;
        --force)  force=y ;;
        --remove) remove=y ;;
        *) echo "unknown option: $a" >&2; exit 1 ;;
    esac
done

[ "$(id -u)" = 0 ] || { echo "needs root" >&2; exit 1; }

if [ -n "$remove" ]; then
    rm -f "$DEST" /etc/ur22c/vendor-mode
    udevadm control --reload
    echo "removed $DEST and /etc/ur22c/vendor-mode"
    exit 0
fi

# Selecting Configuration 2 without the kernel patch leaves a device without PCMs.
if ! dkms status -m "$DKMS_NAME" 2>/dev/null | grep -q installed; then
    echo "Warning: Patched snd-usb-audio DKMS module ($DKMS_NAME) is not detected." >&2
    echo >&2
    echo "Without the kernel patch, USB Configuration 2 vendor interfaces cannot be recognized." >&2
    echo "Install the module from: https://github.com/xinyuwei-david/ur22c-alsa-patches" >&2
    echo "If your kernel was patched directly via custom build, pass --force to bypass this check." >&2
    [ -n "$force" ] || exit 1
    echo "Continuing anyway (--force)" >&2
fi

[ -f "$HERE/$RULE" ] || { echo "missing $RULE" >&2; exit 1; }
mkdir -p /etc/ur22c
touch /etc/ur22c/vendor-mode
install -m 644 "$HERE/$RULE" "$DEST"
udevadm control --reload
echo "installed $DEST (vendor mode enabled in /etc/ur22c/vendor-mode)"

if [ -n "$now" ]; then
    echo
    echo "Applying udev rule to UR22C on the bus..."
    udevadm trigger --action=add --subsystem-match=usb \
        --attr-match=idVendor=0499 --attr-match=idProduct=172f
    udevadm settle
    for d in /sys/bus/usb/devices/*; do
        [ -f "$d/idVendor" ] || continue
        [ "$(cat "$d/idVendor")" = 0499 ] || continue
        [ "$(cat "$d/idProduct")" = 172f ] || continue
        echo "$(basename "$d"): bConfigurationValue = $(cat "$d/bConfigurationValue")"
    done
else
    echo "it takes effect at the next plug.  To apply it now: --now"
fi
