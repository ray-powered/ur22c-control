# ur22c-control

Terminal mixer and DSP effect editor for the Steinberg UR22C on Linux.

Steinberg's `dspMixFx` application is Windows/macOS-only and does not run under Wine because it depends on proprietary Yamaha USB/MIDI driver extensions. `ur22c-control` talks directly to the UR22C's internal DSP over ALSA MIDI SysEx and includes an optional `udev` helper for USB Configuration 2 (6-out / 8-in multi-bus routing via [`ur22c-ucm`](https://github.com/ray-powered/ur22c-ucm)).

![urmixer TUI](docs/urmixer.png)

![urfx TUI](docs/urfx.png)

## What's included

- `urmixer.py`: Hardware mixing console for `MAIN` (monitor) and `STREAMING` (loopback) buses with 20 Hz peak meters, faders, pan, mute/solo, stereo link, +48V indicator, phase invert, Hi-Z / line pad, HPF, `FX REC`, FX slot assignment/bypass, and a Settings screen (`S`) for HPF cutoff and USB configuration switching. Keyboard (`hjkl` / arrows) and mouse are both supported.
- `urfx.py`: DSP effect editor with parameter knobs and response curves for all 15 onboard units:
  - Input FX: `Ch.Strip`, `Clean`, `Crunch`, `Lead`, `Drive`, `Pitch Fix`
  - REV-X: `Hall`, `Room`, `Plate`, `Delay`
  - Streaming FX: `Gate`, `Comp`, `Ducker`, `M.B.Comp` (including 1-Knob mode)
  - Sweet Spot Data & Preset Editor: load the 34 factory Morphing presets over bulk SysEx, or open `Other pages -> Sweet Spot Preset Editor` to create custom presets and edit all 9 Morphing snapshots with live response curves and 9-point parameter trajectories (`~/.config/ur22c-control/sweetspot_presets.json`).
- `urproto.py`: CLI and Python API for reading/writing UR22C SysEx parameters.
- `udev/`: udev rule and `vendor-config.sh` helper for switching to USB Configuration 2 (6-out / 8-in).

## Quick Start

### Arch Linux (AUR)

```sh
paru -S ur22c-control    # or yay -S ur22c-control
```

This installs `urmixer`, `urfx`, `urproto`, desktop entries, and the udev rule. Run directly:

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
3. Install [`ur22c-ucm`](https://github.com/ray-powered/ur22c-ucm) for native ALSA UCM2 multi-bus routing (`HiFi` profile: `DAW`, `Music`, `Voice`, `Input 1 & 2`, `Input 1`, `Input 2`, `Streaming`; `Direct` profile: raw 6-out / 8-in PCM):
   ```sh
   paru -S ur22c-ucm                 # AUR
   sudo ./install.sh --now           # source (from ur22c-ucm repo)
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
| `udev/` | udev rule and `vendor-config.sh` helper for USB Configuration 2 |
| `data/` | Offline hardware seed and parameter manifest |
| `tests/` | PTY screen and protocol test suites |

## Running Tests

```sh
for t in tests/test_*.py; do python3 "$t" || break; done
```

## Upstream Status

- **Linux kernel**: `snd-usb-audio` quirks are queued in `sound.git` as [`42b56b71b92c`](https://git.kernel.org/pub/scm/linux/kernel/git/tiwai/sound.git/commit/?id=42b56b71b92c0483ef19d936880d2e9fac0be369) and [`b606b54b2752`](https://git.kernel.org/pub/scm/linux/kernel/git/tiwai/sound.git/commit/?id=b606b54b2752beb94a62902430287ec8dec4a048). Once your kernel includes them, `ur22c-dkms` is no longer needed.
- **ALSA UCM2**: Merged in [`alsa-ucm-conf@3f2ef4b`](https://github.com/alsa-project/alsa-ucm-conf/commit/3f2ef4b1c1247c6dfa5fd6017754c5b67070ff8b). Once your distribution ships the next release, `ur22c-ucm` can be uninstalled.

## Disclaimer

This is an unofficial, reverse-engineered tool not affiliated with or endorsed by Steinberg or Yamaha. It sends undocumented MIDI SysEx commands and bulk writes directly to the hardware. Use at your own risk: the author is not responsible for any damage, data loss, or malfunction caused to your hardware.

## License & Acknowledgements

Licensed under **GPL-3.0-or-later** (see [`LICENSE`](LICENSE)).

Thanks to **Oleksandr Skoryi** ([askoriy/urcontrol](https://github.com/askoriy/urcontrol)), whose reverse-engineering of UR-C SysEx framing, keepalive messages, and initial parameter tables `urproto.py` started from. The original MIT license notice is preserved in [`LICENSE.urcontrol`](LICENSE.urcontrol).
