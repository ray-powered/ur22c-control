# ur22c-control

Terminal mixer, DSP effect editor, and PipeWire multi-bus setup for the Steinberg UR22C on Linux.

Steinberg's `dspMixFx` application is Windows/macOS-only and does not run under Wine because it depends on proprietary Yamaha USB/MIDI driver extensions. `ur22c-control` talks directly to the UR22C's internal DSP over ALSA MIDI SysEx and includes PipeWire/udev configuration for 6-out / 8-in multi-bus routing (`DAW`, `Music`, `Voice`, and `Streaming` loopback).

![urmixer TUI](docs/urmixer.png)

![urfx TUI](docs/urfx.png)

## What's included

- `urmixer.py`: Hardware mixing console for `MAIN` (monitor) and `STREAMING` (loopback) buses with 20 Hz peak meters, faders, pan, mute/solo, stereo link, +48V indicator, phase invert, Hi-Z / line pad, HPF, `FX REC`, FX slot assignment/bypass, and a Settings screen (`S`) for HPF cutoff, USB configuration switching, PipeWire split routing, and stereo/mono input jacks. Keyboard (`hjkl` / arrows) and mouse are both supported.
- `urfx.py`: DSP effect editor with parameter knobs and response curves for all 15 onboard units:
  - Input FX: `Ch.Strip`, `Clean`, `Crunch`, `Lead`, `Drive`, `Pitch Fix`
  - REV-X: `Hall`, `Room`, `Plate`, `Delay`
  - Streaming FX: `Gate`, `Comp`, `Ducker`, `M.B.Comp` (including 1-Knob mode)
  - Sweet Spot Data & Preset Editor: load the 34 factory Morphing presets over bulk SysEx, or open `Other pages -> Sweet Spot Preset Editor` to create custom presets and edit all 9 Morphing snapshots with live response curves and 9-point parameter trajectories (`~/.config/ur22c-control/sweetspot_presets.json`).
- `urproto.py`: CLI and Python API for reading/writing UR22C SysEx parameters.
- `pipewire/` & `udev/`: Multi-bus audio configuration exposing `UR22C Music`, `UR22C Voice`, and `UR22C DAW` outputs alongside `UR22C Streaming`, `UR22C Voice`, and `UR22C Input 1/2` inputs.

## Quick Start

### Arch Linux (AUR)

```sh
paru -S ur22c-control    # or yay -S ur22c-control
```

This installs `urmixer`, `urfx`, `urproto`, `ur22c-pipewire-install`, desktop entries, and the udev rule. Run directly:

```sh
urmixer
urfx
urmixer --offline
```

### From Source

Install dependencies (`python-rtmidi` for runtime; `pyte` for the test suite):

```sh
pip install -r requirements.txt
python3 urmixer.py
python3 urfx.py
```

Query or set parameters from the command line (`urproto` if installed via AUR, or `python3 urproto.py`):

```sh
python3 urproto.py --list-parameters -u mixer -v
python3 urproto.py --get-parameter StreamingDAWVolume
python3 urproto.py --set-parameter StreamingDAWVolume 103
```

## 6-Out / 8-In Multi-Bus Mode (Optional)

By default on Linux, the UR22C boots into USB Configuration 1 (class-compliant 2 playback / 4 capture), where all computer playback lands on `DAW` and `Music` / `Voice` have no separate USB endpoints.

To switch to USB Configuration 2 (6 playback / 8 capture channels):

1. Install the `snd-usb-audio` patch if your distribution kernel does not include the UR22C quirk yet: `paru -S ur22c-dkms` on Arch, or see [`ur22c-dkms`](https://github.com/ray-powered/ur22c-dkms).
2. Enable USB Configuration 2 via udev (see [`udev/README.md`](udev/README.md)):
   - **AUR**: toggle `Card mode` in `urmixer` Settings (`S`), or run `sudo /usr/share/ur22c-control/udev/vendor-config.sh on`
   - **Source**:
     ```sh
     cd udev && sudo ./install.sh --now
     ```
3. Install the PipeWire / WirePlumber multi-bus split as your regular user (see [`pipewire/README.md`](pipewire/README.md)):
   ```sh
   ur22c-pipewire-install --now       # AUR
   cd pipewire && ./install.sh --now  # source
   ```

## Project Layout

| Path | Description |
|---|---|
| `urmixer.py` | Curses mixing console (`MAIN` & `STREAMING` buses, meters, FX slots, settings) |
| `urfx.py` | Curses DSP effect editor (panels, response curves, Sweet Spot Preset Editor) |
| `urproto.py` | SysEx transport, parameter tables, and CLI |
| `urengine.py` | Shared state engine, device/offline backends, and write guards |
| `urpanel.py` | Panel layout engine, widgets, and EQ/dynamics curve plots |
| `urbulk.py` | `F_MorphingTable` bulk SysEx handler and user preset store |
| `pipewire/` | PipeWire & WirePlumber configuration for 6-out / 8-in routing |
| `udev/` | udev rule and `vendor-config.sh` helper for USB Configuration 2 |
| `data/` | Offline hardware seed and parameter manifest |
| `tests/` | PTY screen and protocol test suites |

## Running Tests

```sh
for t in tests/test_*.py; do python3 "$t" || break; done
```

## Disclaimer

This is an unofficial, reverse-engineered tool not affiliated with or endorsed by Steinberg or Yamaha. It sends undocumented MIDI SysEx commands and bulk writes directly to the hardware. Use at your own risk: the author is not responsible for any damage, data loss, or malfunction caused to your hardware.

## License & Acknowledgements

Licensed under **GPL-3.0-or-later** (see [`LICENSE`](LICENSE)).

Thanks to **Oleksandr Skoryi** ([askoriy/urcontrol](https://github.com/askoriy/urcontrol)), whose reverse-engineering of UR-C SysEx framing, keepalive messages, and initial parameter tables `urproto.py` started from. The original MIT license notice is preserved in [`LICENSE.urcontrol`](LICENSE.urcontrol).
