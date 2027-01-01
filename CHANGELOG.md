# Changelog

## 1.6.3+orca.rune.8

### Exports and timeline edits

- Drafts check the generated filename before writing. Agent exports reject paths belonging to imported or linked originals and check again before replacing the destination.
- Named background exports report success only after delivery. Project status notices a missing export even if the render cache survives.
- A queued render rejects a changed revision instead of exporting a different edit. Desktop exports still use their captured snapshot.
- MOV and Matroska outputs now use the requested container. A failed conversion leaves the previous file in place.
- Drafts use the source frame rate when no rate was specified, round dimensions to even pixels and report their actual output size and frame rate.
- Updating clip names, gain or fades on a matching picture keeps its identity. Completed background workers are collected even if the client disconnects.

### Playback and installation

- Playback keeps feeding high-latency audio devices, including Bluetooth, while keeping the app's own queue bounded.
- Linux CLI and agent sessions discover the native monitor and optional graphics workers beside the installed environment.
- Linux releases include the Rust build script, runtime bootstrap, test helpers, build identity and a file checksum manifest. Packaging checks that the executable matches the clean release commit.

## 1.6.2+orca.rune.7

Ready-made packages for Windows and Linux with everything from 1.6.0 and 1.6.1, checked with the
FFmpeg 9 that the Windows setup installs.

### Fixed

- **Windows:** exports could fail because stored file names were too long for a Windows path.
- **Windows:** a build could stop when two programs used the same small status file at the same moment.
- **Windows:** a build that was interrupted by a crash or restart was shown as running forever.
- Exports with progress failed in project folders with spaces or non-English letters in the name.
- If the finished video is open in a player on Windows, the message now says to close it.

## 1.6.1+orca.rune.6

The live preview is quick everywhere in a cut video. Only Python files changed, so the desktop
program from an earlier version works with them.

### Faster

- The live preview opens only the clips that are needed from the playhead on, and prepares the next
  ones while it plays. Before, it decoded everything in front of the playhead first, and gave up
  after six seconds. This covers cuts, gaps, stills, mixed frame rates, upper video tracks, captions and sound.
- The live preview is no longer limited to 48 cuts.
- A cut that falls between two frames no longer switches the preview and the export to the slow engine.

### Fixed

- An upper video clip with an effect was missing from many frames, in the export and in the preview.
- An upper video could start one frame early or late, or stay one frame too long.
- A cut in the middle of a frame moved everything after it by one frame in some exports.

## 1.6.0+orca.rune.5

This version is about working with Orca through an agent (MCP). The desktop
editor, project format and review-first connections work as before.

### New

- **`make_video`**: describe a whole video once (picture, voice, music, sounds). Orca draws the
  animated scenes that changed, updates the timeline as one undo step, exports, checks and writes
  the file. Calling it again repeats only the work that is needed. `draft=true` makes a quick
  half-size copy.
- **`look`**: pictures inside the tool answer, from an animated page, a media file, the timeline
  or the last export. With `sound=true` it adds the sound level.
- **`status`**: what the project holds, what is running with percent and time left, and the next step.
- **Animated HTML scenes** are a normal picture source. Only scenes that look different are drawn again.
- **`open_edit do <tool> name=value …`** calls any tool from a terminal or a script.
- `trigger_render` accepts `output_path` and `wait_sec`; `get_render_job` accepts `wait_sec`.
- `add_clip` accepts a file `path`, `gain_db` and `label`, fills in the length, and finds a free sound track.

### Faster

- A picture that is not changed on the timeline is copied instead of encoded again. Only the sound is mixed.
- The picture check reads the film in parallel, and the loudness check uses one pass.
- Files that were already imported are not read again.
- Direct connections no longer start preview copies of every import in the background.
  Set `OPEN_EDIT_SOURCE_PROXY_AUTO=1` to bring them back.

### Fixed

- Child programs could read the MCP connection's input, so a session stopped answering while a
  preview copy was made.
- BT.601 pictures were labelled BT.709 without converting them, which shifted reds and greens on export.
- Exports, scene drawing and `make_video` run in their own process and finish if the connection closes.
  Work that a restart interrupts is reported as interrupted, and finished parts are kept.
- Checks now say where a problem is and how to fix it, and do not blame the edit for a still moment
  that is already in the source film.
- `describe` gives real parameters and examples for every operation, and suggests the right name for a typo.
- Error messages say what was wrong with which argument.

### Known limits

- BT.601 films and still pictures that need the MLT compositor (for example with an MLT-only effect)
  still show a small colour shift.
- Fingerprints cannot see inside `<canvas>` or `<video>`; scenes that use them are drawn again when any
  file of the page changes.
- When only part of one scene changes, text at the join can sit half a pixel off.
