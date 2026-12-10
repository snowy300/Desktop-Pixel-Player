# Pixel Player

A desktop music player for Windows and Linux, written in Python with PySide6
and distributed as a single executable (no Python installation needed for end
users).

## This fork

This is [snowy300](https://github.com/snowy300/Desktop-Pixel-Player)'s fork.
It keeps the upstream Windows player and adds:

- **Linux support** — MPRIS2 (`playerctl`, GNOME/KDE "now playing", media
  keys), a PyInstaller build and an install script for `~/.local`, plus a
  `.desktop` entry for launchers such as wofi/rofi.
- **Optional Rust core** (`pixel_core`, PyO3) — SoundCloud search, track
  resolution, HLS/progressive downloads with Range requests, LRU cache and
  cover art. The Python backend stays as an automatic fallback; set
  `PIXEL_SC_BACKEND=python` to force it.
- **Separate search per mode** — a SoundCloud query no longer leaks into the
  library filter when switching tabs.
- Tested on Arch Linux with Hyprland/Wayland; the Windows path is unchanged.

Branch: `linux-rust` (Linux support + Rust core + fixes).

## Features

- **Local library** — add audio files, read tags and embedded cover art,
  keep the library between launches.
- **SoundCloud** — search tracks, play them via HLS or download them to a
  local cache, load cover art.
- **Playback** — play/pause, next/previous, shuffle, repeat, seek with an
  animated wave progress bar.
- **System integration** — media keys and metadata in the system UI.
  Windows: SMTC (volume overlay). Linux: MPRIS2 (GNOME/KDE "now playing"
  widget, `playerctl`, desktop media keys).
- **Settings** — accent color, automatic next track, remembering volume,
  playlist cover size.
- **Single-file build** — PyInstaller spec included.

## Getting started

### Ready-made application

Download the latest `PixelPlayer.exe` from the repository's **Releases**
section and run it. Windows 10/11 is required.

On Linux, run from source or build a native binary — see below.

### Run from source

Windows:

```powershell
python -m venv venv
venv\Scripts\pip install -r requirements.txt
venv\Scripts\python.exe main.py
```

Linux:

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python main.py
```

Python 3.12+ is recommended.

Qt Multimedia on Linux decodes audio through GStreamer. If tracks do not
play, install the codec plugins:

```bash
# Arch
sudo pacman -S gst-plugins-good gst-plugins-bad gst-plugins-ugly gst-libav

# Debian / Ubuntu
sudo apt install gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
    gstreamer1.0-plugins-ugly gstreamer1.0-libav
```

### Build the executable

Windows:

```powershell
venv\Scripts\pip install -r requirements-dev.txt
venv\Scripts\python.exe -m PyInstaller PixelPlayer.spec --noconfirm
```

The exe appears in `dist\PixelPlayer.exe`.

Linux:

```bash
packaging/linux/build.sh      # build into dist/linux
packaging/linux/install.sh    # install into ~/.local
```

Or manually: `venv/bin/python -m PyInstaller PixelPlayer.spec --noconfirm`
produces `dist/pixelplayer`. The install script copies the binary, icon and
`.desktop` entry into `~/.local` (override with `PREFIX=/usr/local`).

## Where data is stored

Settings, the library index, and cover/audio caches live in
`~/.music_player` (`%USERPROFILE%\.music_player` on Windows), outside the
repository.

## Linux notes

The player exposes an MPRIS2 service (`org.mpris.MediaPlayer2.pixelplayer`)
over the session D-Bus. Desktop media keys, the GNOME/KDE "now playing"
widget and `playerctl` all work through it — on Wayland as well as X11.
A second instance does not steal the name from the running one.

```bash
playerctl -l                         # список плееров
playerctl --player=pixelplayer status
playerctl --player=pixelplayer metadata
```

Integration tests for the MPRIS service:

```bash
python3 -m unittest discover -s tests -v
```

## SoundCloud note

The player talks to SoundCloud's public `api-v2` endpoints. The client id is
discovered at runtime and cached locally — no API key or account is required.
SoundCloud may change these endpoints at any time, which can break search or
playback until the client is updated.

## Optional Rust core

The SoundCloud client can offload its heavy part to a Rust extension
(`pixel_core`): client id discovery, track search, transcoding resolution,
HLS and Range-based downloads, cover art. It is optional — without the
extension the pure Python implementation is used and behaviour is identical.

Build it (requires a Rust toolchain, e.g. [rustup](https://rustup.rs)):

```bash
pip install maturin
cd rust
maturin develop --release
```

To force the Python backend (for debugging or comparison):

```bash
PIXEL_SC_BACKEND=python python main.py
```

If you build the executable while `pixel_core` is installed in the same
environment, PyInstaller bundles it automatically. Tests: `cargo test` in
`rust/`, and `python -m unittest discover -s tests -v` at the repository root
(Rust integration tests are skipped when the extension is not built).

## Licensing

The project code is licensed under the MIT License (see `LICENSE`).
PySide6 is distributed under LGPLv3/GPLv3; its license terms apply to the
bundled Qt libraries in the executable.

## Credits

Icons and UI assets are generated by `gen_icon.py` and stored in `assets/`.
