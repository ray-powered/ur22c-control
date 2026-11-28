# PipeWire Multi-Bus Setup (6 Playback / 8 Capture)

Under USB Configuration 2, the UR22C exposes 6 playback and 8 capture channels over USB. These WirePlumber configuration and script files split the raw multichannel PCM into the same named virtual devices offered by the Windows Yamaha Steinberg USB Driver:

| Direction | Device Name | USB Channels | DSP Meter Slots | Description |
|---|---|---|---|---|
| Output | `UR22C Music` | playback 0/1 | 54/55 | Music bus input to hardware mixer |
| Output | `UR22C Voice` | playback 2/3 | 56/57 | Voice chat bus input to hardware mixer |
| Output | `UR22C DAW` | playback 4/5 | 6/7 | Main DAW playback bus |
| Input | `UR22C Streaming` | capture 2/3 | — | Full hardware `STREAMING` loopback mix |
| Input | `UR22C Voice` | capture 4/5 | — | Hardware input mix without computer playback |
| Input | `UR22C Input 1/2` | capture 6/7 | — | Raw Input 1 & 2 jacks (stereo or dual mono) |

Virtual endpoints are created when the UR22C is connected and removed when it is unplugged. Internal loopback streams and raw multichannel ALSA nodes are tagged `/Internal` so desktop mixers (`pavucontrol`, GNOME/KDE settings, `pactl`) only list the six endpoints above.

## Prerequisites

1. Patched `snd-usb-audio` kernel module supporting UR22C USB Configuration 2.
2. UR22C switched to USB Configuration 2 (see [`../udev/README.md`](../udev/README.md)).

## Installation

Run as your regular desktop user (do **not** run with `sudo`; files are installed into `~/.config/`):

```sh
./install.sh --now
```

Options:
- `--now`: Restart `pipewire`, `wireplumber`, and `pipewire-pulse` immediately after installing.
- `--inputs=stereo` (default): Expose Input 1/2 as a single stereo capture source.
- `--inputs=mono`: Expose Input 1 and Input 2 as two separate mono capture sources.
- `--remove`: Remove the installed PipeWire/WirePlumber configuration files.

## Switching Input Jacks Between Stereo and Mono

You can toggle Input 1/2 between a single stereo source and two separate mono sources either from the `urmixer.py` Settings screen (`S` -> `Input jacks`) or from the command line:

```sh
./input-mode.sh              # Print current mode: stereo | mono | both | none
./input-mode.sh mono --now   # Switch to two mono sources and restart PipeWire
./input-mode.sh stereo --now # Switch to one stereo source and restart PipeWire
```
