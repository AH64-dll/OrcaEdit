# Orca Editor for Rune

Launch **Orca Editor** from the Linux application menu or run `./Start-Orca-Rune`. To reopen a project directly, use `./Start-Orca-Rune --project "/absolute/path/to/project"`.

The desktop window, controls, timeline and video player use Rune. The editing engine runs locally through private standard input and output. Launching the desktop app opens no web server, browser tab or webview.

## First edit

1. Choose **+ New** and name a project folder, or use the project selector to open an existing folder containing `.open_edit/edit_graph.db`. Back up older projects before opening a copy. Keep the hidden project metadata and source files together.
2. **Import media** or drop files in an open project. Click an item in the library to append it. Click inside a timeline clip to select it and set the playhead. Press **S** to split. Changes are saved with project history.
3. Press **Space** to play. Unmodified compatible MP4s play directly. Edited single-track and multitrack timelines with effects (`brightness`, `contrast`, `saturation`, `color_grade`, `curves`, `colorbalance`), graphics, transitions, and captions stream live at up to **1080p NV12** (720p at 60 fps, configurable with `ORCA_LIVE_MAX_EDGE`) directly into Rune's GPU surface with synchronized audio. MLT-only effects fall back cleanly to MLT streaming or GPU-accelerated rendered previews. Use the arrow keys to step one frame. **Ctrl+Z** undoes, **Ctrl+Y** redoes, and **Delete** removes a selected clip. **Ctrl+N**, **Ctrl+O** and **Ctrl+I** create, open and import.
4. Open **Graphics** to add captions, text and shapes. **Code** opens project JSX. Apply source edits before switching projects. Text and shapes share the graphics document's time range. Captions start at the playhead.
5. **Export** creates a verified MP4 from a snapshot. Auto mode uses hardware decode/scale/composite/encode (`NVDEC` + `scale_cuda`/`overlay_cuda` + `NVENC`, with automatic fallback to bundled FFmpeg or CPU) and single-process direct audio mixing, with parallelized QC for agent MCP renders. Click the encoder button to force CPU encoding. The status line reports the encoder after verification. Duplicate filenames are preserved by choosing a new output name. Source-frame replacement is opt-in with `OPEN_EDIT_REPAIR=1`. Set `ORCA_LIVE=0` to disable live streaming, `ORCA_DIRECT_VIDEO=0` to use the MLT compositor for all exports, or `ORCA_SYSTEM_FFMPEG=0` to restrict FFmpeg to the bundled copy.

**Aero** is the default, based on the earlier editor's glass title bar, library, monitor and editing drawer. **Minimal** uses a compact dark layout with an inspector. The top bar changes themes without closing the project. The choice is saved for the next launch. The native version uses on-demand previews and a smaller set of graphics and export controls than the earlier editor. It does not include the full graphical keyframe editor.

## Work with an agent

Open **Guide & review** in Aero or **Agent** in Minimal. Choose the access you want the host to have before connecting.

- **Read only** lets the host inspect the project.
- **Review proposals** lets the agent propose changes for your approval. Review the operations and approve or reject them in Orca. A stale proposal needs a new review against the current revision.
- **Live edit** lets the host apply reversible changes immediately. You can inspect recent edits or disconnect from the editor.

Media sharing is a separate permission. A connected host may forward project data and permitted media to a remote model. Keep configurations private. Copying a new configuration revokes the old one. Reconnect when switching projects. You can use **Connect Codex CLI**, the watch folder, Codex TOML, OpenCode JSON or generic MCP JSON.

**Mark for AI** saves a timestamped instruction. In Aero, **Skills & project memory** opens persistent project guidance. Minimal has a **Guide** tab.

### Trusted local agents

`open_edit mcp` without a project access profile is a direct connection for a trusted local agent. It can run scripts, edit the project and write files. A named output can replace an existing export. Use a fresh path to keep previous versions. Orca checks for collisions with the specified inputs and registered project sources, including the actual `-draft` name.

`make_video` builds, exports and checks a video from one description. `look` returns pictures of a page, a file, the timeline or the export. `status` reports progress and the last export. For a background export, pass the returned `job_id` to `get_render_job`. With a named destination, wait for success and use `saved_to` for `trigger_render` or `output` for `make_video`.

After activating the installed virtual environment, run these commands from your project folder.

```bash
open_edit do look source=scene.html
open_edit do make_video spec_path=video.json output=video.mp4
open_edit do status
```

`open_edit do query_project query=describe 'params={"name":"make_video"}'` prints the whole format with examples. An animated scene is an HTML page that defines `window.DURATION` and `window.seek = t => …`; Chrome or Chromium must be installed to draw it. See [CHANGELOG.md](CHANGELOG.md) for what is new.

## Linux x86-64 setup

For a fresh extraction, install `uv`, FFmpeg with libx264, FFprobe, MLT 7 with `melt`, and GStreamer with H.264/AAC playback support. Use a graphical session with a working file chooser. The prebuilt executable requires glibc 2.39 or newer. From the extracted release folder, verify the contents and start the editor.

```sh
sha256sum --check --quiet MANIFEST.sha256
./scripts/build-linux.sh --prebuilt --menu
./Start-Orca-Rune
```

To build from source on a different Linux system, install Rust via rustup and a native linker, then omit `--prebuilt`. Cargo uses the pinned toolchain and Rune commit. The bootstrap installs the locked Python 3.12 environment. Initial setup needs network access. Keep the installation folder in place or rerun setup after moving it. The optional `--menu` flag writes a per-user desktop entry.

Add `--graphics` to setup with Node.js 24 or newer and npm available to enable JSX edits, graphics layers and the optional headless Chromium renderer. The editor window remains native. These worker dependencies live in `.runtime/` and are available to the installed CLI and MCP host as well as the desktop editor.

## Windows x64

Run `Orca-Editor-Setup-<version>.exe` on 64-bit Windows 10 or 11, then open **Orca Editor** from the Start menu. Setup needs an internet connection and about 2 GB of free space. It does not need admin rights, Python or any other program. It downloads pinned, checksum-verified copies of Python, FFmpeg/MLT (from Shotcut), Node.js and the Python libraries into `%LOCALAPPDATA%\OrcaEditor`. New projects go in `Orca Projects` in your user folder.

Text and shape layers are optional and off by default. They add Chromium (about 430 MB installed), which draws them in the background. To add them later, run setup again and tick **Text and shape layers**. Captions work without them.

Remove it from **Settings > Apps > Installed apps**. Projects are kept. If setup fails, run it again to continue. Its log is `%LOCALAPPDATA%\OrcaEditor\setup-log.txt`. Setup is not code-signed, so Windows SmartScreen may warn about an unknown publisher.

**Orca-Editor-Rune-Windows-x64.zip** holds the same files with script launchers. Follow its **START-HERE.md**.

## Development checks

Run `.venv/bin/python -m pytest -q` and `(cd native && cargo test --locked)`. The tests cover real MCP review, revision conflicts, native theme switching, preview, export and selected rendering edge cases.

Package releases from a clean Git checkout. Run `python3 scripts/package_rune_linux.py` after a release build to create the Linux archive. For Windows, build `orca-editor.exe` from `native/` with `cargo build --locked --release --target x86_64-pc-windows-gnu`, then run `python3 scripts/package_rune_windows.py` and `python3 scripts/build_windows_setup.py` from the checkout root. These need the MinGW-w64 compiler (including `windres`), `uv` and NSIS 3. For a new version, update `pyproject.toml`, `uv.lock`, `native/Cargo.toml`, `native/Cargo.lock` and `native/assets/orca.rc`.
