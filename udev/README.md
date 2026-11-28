# USB Configuration 2 (`udev` Rule & Helper)

The UR22C powers up in USB Configuration 1 (class-compliant 2 playback / 4 capture channels). To expose all 6 playback and 8 capture channels (`DAW`, `Music`, `Voice`, and `Streaming`), the device must be switched to USB Configuration 2 via `bConfigurationValue` in sysfs.

## Prerequisites

**Do not install this rule without the patched `snd-usb-audio` kernel module.**
On an unpatched kernel, USB Configuration 2 uses vendor-specific descriptors (`0xff`) that stock `snd-usb-audio` ignores, leaving the card without any ALSA PCM devices. `install.sh` checks `dkms status` for `ur22c-snd-usb-audio` before installing (pass `--force` if your kernel already includes the upstream patches or you built a custom kernel).

## Installation

```sh
sudo ./install.sh          # Install /etc/udev/rules.d/99-ur22c.rules (applies on next plug)
sudo ./install.sh --now    # Install and switch the connected UR22C immediately
sudo ./install.sh --remove # Remove the udev rule
```

> Note: `--now` re-enumerates the USB device and interrupts any active audio streams on the card.

## Manual Switching (`vendor-config.sh`)

`vendor-config.sh` switches the connected UR22C between Configuration 1 and Configuration 2 persistently across reboots by managing `/etc/ur22c/vendor-mode` (also used by `urmixer.py`'s Settings screen):

```sh
sudo ./vendor-config.sh status
sudo ./vendor-config.sh on     # Switch to Configuration 2 persistently
sudo ./vendor-config.sh off    # Switch back to Configuration 1 persistently
```
