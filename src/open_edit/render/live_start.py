"""Start the live preview at any moment, opening only what is needed from there.

The monitor asks for "everything from frame N". One FFmpeg command for the whole
timeline has to open every clip and decode everything before N first, so a jump
near the end of a cut video took many seconds. This small program cuts the
timeline into short windows, starts FFmpeg for the window at N, and prepares the
next one while the current one plays. The output is one unbroken stream.

It runs as its own process for every jump, so it uses the standard library only.

    python -I -S live_start.py <recipe.json> <start frame or second> [ffmpeg options] <output>
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from fractions import Fraction
from math import floor

RATE = 48000
PREROLL = RATE // 5  # sound decoders need a little run-up before their output is right
MAX_INPUTS = 12      # clips and layers one FFmpeg opens at once
MIN_FRAMES = 90      # a window plays at least this long, so the next one can be ready


def _seconds(value) -> str:
    return f"{float(value):.9f}"


def picture_args(recipe: dict, a: int, b: int) -> list[str]:
    """FFmpeg arguments that draw exactly the timeline frames ``a`` to ``b``."""
    fps = Fraction(*recipe["fps"])
    rate = f"{fps.numerator}/{fps.denominator}" if fps.denominator != 1 else str(fps.numerator)
    second = round(fps)  # one second in frames: other frame rates repeat their pattern in it
    w, h = recipe["size"]
    inputs: list[str] = []
    filters: list[str] = []
    parts: list[str] = []
    index = at = 0

    for number, seg in enumerate(recipe["segments"]):
        begin, at = at, at + seg["frames"]
        first, last = max(a, begin), min(b, at)
        if first >= last:
            continue
        skip, count = first - begin, last - first
        label = f"[part{number}]"
        parts.append(label)
        if seg["kind"] == "gap":
            filters.append(f"color=c=black:s={w}x{h}:r={rate}:d={_seconds(count / fps)},"
                           f"trim=end_frame={count},setpts=PTS-STARTPTS,format=yuv420p{label}")
            continue
        chain = [] if seg["exact"] else [f"fps={rate}"]
        hold = "tpad=stop=-1:stop_mode=clone,"  # a source that ends early must not shift what follows
        if seg["still"]:
            inputs += ["-loop", "1", "-framerate", rate, "-t", _seconds(count / fps), "-i", seg["path"]]
            chain.append(f"{hold}trim=end_frame={count},setpts=PTS-STARTPTS")
        else:
            whole = skip if seg["exact"] else skip // second * second
            seek = Fraction(seg["first"] + whole) / fps if seg["exact"] else Fraction(seg["in_sec"]) + whole / fps
            inputs += ["-hwaccel", "cuda"] if seg["cuda"] else ["-threads", "0"]
            if seek > 0:
                inputs += ["-ss", _seconds(seek)]
            inputs += ["-i", seg["path"]]
            rest = skip - whole
            chain.append(f"{hold}trim=start_frame={rest}:end_frame={rest + count},setpts=PTS-STARTPTS")
        filters.append(f"[{index}:v:0]{','.join([*chain, *seg['chain']])}{label}")
        index += 1

    join = f"concat=n={len(parts)}:v=1:a=0," if len(parts) > 1 else ""
    filters.append(",".join([f"{''.join(parts)}{join}settb=expr={fps.denominator}/{fps.numerator}", f"setpts=N+{a}", *recipe["after"]]) + "[base]")

    last_label = "[base]"
    for number, layer in enumerate(recipe["layers"]):
        if layer["stop"] <= a or layer["first"] >= b:
            continue
        sub, out = f"[sub{number}]", f"[with{number}]"
        shown = layer["shown"].replace("(n,", f"(n+{a},")  # n counts from the start of this window
        x, y = layer["at"]
        if layer["still"]:
            inputs += ["-i", layer["path"]]
            filters.append(f"[{index}:v]{layer['chain']}{sub}")
            end = "repeat"
        else:
            if layer["frames"]:  # a layer drawn for this timeline: its frames are timeline frames
                first, last = layer["frames"]
                begin = max(a, first)
                near = begin // second * second
                seek, position = Fraction(near) / fps, Fraction(begin) / fps
                trim = f"trim=start_frame={begin - near}:end_frame={last - near},"
            else:
                source, position = Fraction(layer["in_sec"]), Fraction(layer["position_sec"])
                whole = max(0, floor(Fraction(a) / fps - position))
                seek, rest = Fraction(floor(source) + whole), source - floor(source)
                position += whole
                trim = f"trim=start={_seconds(rest)}:duration={_seconds(Fraction(layer['duration_sec']) - whole)}," if source or whole else ""
            if seek:
                inputs += ["-ss", _seconds(seek)]
            inputs += ["-i", layer["path"]]
            filters.append(f"[{index}:v]{trim}{layer['chain']},setpts=PTS-STARTPTS+round({_seconds(position)}/TB){sub}")
            end = "pass"
        filters.append(f"{last_label}{sub}overlay={x}:{y}:format=yuv420:eof_action={end}:enable='{shown}'{out}")
        last_label = out
        index += 1
    filters.append(f"{last_label}setpts=PTS-STARTPTS,trim=end_frame={b - a},format=nv12[out]")
    return [*inputs, "-filter_complex", ";".join(filters), "-map", "[out]", "-an", "-r", rate, "-f", "rawvideo", "-pix_fmt", "nv12"]


def sound_args(recipe: dict, a: int, b: int) -> list[str]:
    """FFmpeg arguments that mix exactly the 48 kHz samples ``a`` to ``b``."""
    inputs: list[str] = []
    filters: list[str] = []
    names: list[str] = []
    for piece in recipe["pieces"]:
        begin, end = piece["first"], piece["first"] + piece["samples"]
        first, last = max(a, begin), min(b, end)
        if first >= last:
            continue
        skip, count = first - begin, last - first
        source = Fraction(piece["in_sec"]) + Fraction(skip, RATE)
        run_up = min(PREROLL, int(source * RATE)) if skip else 0
        seek = source - Fraction(run_up, RATE)
        if seek > 0:
            inputs += ["-ss", _seconds(seek)]
        inputs += ["-i", piece["path"]]
        ready = ["aresample=48000:async=1:first_pts=0", "aformat=sample_rates=48000:channel_layouts=stereo"]
        if skip:
            chain = [*ready, f"atrim=start_sample={run_up}:end_sample={run_up + count}", "asetpts=PTS-STARTPTS"]
            if piece["filters"]:  # fades count from the start of the clip
                chain += [f"asetpts=PTS+{skip}/{RATE}/TB", *piece["filters"], "asetpts=PTS-STARTPTS"]
        else:
            chain = [f"atrim=duration={_seconds(Fraction(count, RATE))}", "asetpts=PTS-STARTPTS", *ready, *piece["filters"]]
        if first > a:
            chain.append(f"adelay=delays={first - a}S:all=1")
        name = f"[a{len(names)}]"
        filters.append(f"[{len(names)}:a:0]{','.join(chain)}{name}")
        names.append(name)
    if not names:
        filters.append(f"anullsrc=r={RATE}:cl=stereo[mix]")
    else:
        mix = f"amix=inputs={len(names)}:duration=longest:normalize=0" if len(names) > 1 else "anull"
        filters.append(f"{''.join(names)}{mix}[mix]")
    filters.append(f"[mix]apad=whole_len={b - a},atrim=end_sample={b - a}[out]")
    return [*inputs, "-filter_complex", ";".join(filters), "-map", "[out]", "-vn", "-ar", str(RATE), "-ac", "2", "-f", "s16le", "-acodec", "pcm_s16le"]


def window_end(recipe: dict, a: int) -> int:
    """Where the window that starts at ``a`` should stop."""
    total = recipe["total"]
    if recipe["kind"] == "sound":
        spans = [(p["first"], p["first"] + p["samples"]) for p in recipe["pieces"]]
        shortest = RATE
    else:
        spans, at = [], 0
        for seg in recipe["segments"]:
            spans.append((at, at + seg["frames"]))
            at += seg["frames"]
        layers = [(layer["first"], layer["stop"]) for layer in recipe["layers"]]
        # End on a cut once the window is long enough: no clip is opened twice.
        inside = [end for begin, end in spans if end > a]
        cut = next((end for end in inside if end - a >= MIN_FRAMES), total)
        total = min(total, cut)
        spans, shortest = [*spans, *layers], MIN_FRAMES // 3
    open_now = sum(begin <= a < end for begin, end in spans)
    for begin in sorted(begin for begin, _end in spans if a < begin < total):
        open_now += 1
        if open_now > MAX_INPUTS and begin - a >= shortest:
            return begin
    return total


def windows(recipe: dict, start: int):
    while start < recipe["total"]:
        end = window_end(recipe, start)
        yield start, end
        start = end


class Part:
    """One running FFmpeg and how much of its window has been passed on."""

    def __init__(self, recipe: dict, a: int, b: int):
        size = 4 if recipe["kind"] == "sound" else recipe["size"][0] * recipe["size"][1] * 3 // 2
        self.expected, self.passed = (b - a) * size, 0
        build = sound_args if recipe["kind"] == "sound" else picture_args
        options = {"creationflags": 0x08000000} if os.name == "nt" else {}
        self.process = subprocess.Popen([recipe["bin"], "-nostdin", "-loglevel", "error", *build(recipe, a, b), "pipe:1"],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, bufsize=0, **options)
        if sys.platform == "linux":
            try:
                import fcntl

                fcntl.fcntl(self.process.stdout.fileno(), 1031, 1 << 20)  # F_SETPIPE_SZ: fewer, larger reads
            except OSError:
                pass

    def stop(self) -> None:
        self.process.kill()
        self.process.stdout.close()
        self.process.wait()


def play(recipe: dict, start: int, out) -> int:
    """Send the whole timeline from ``start`` as one stream."""
    sound = recipe["kind"] == "sound"
    unit = 4 if sound else recipe["size"][0] * recipe["size"][1] * 3 // 2
    # A paused monitor takes a few frames and then waits. Only real playback goes
    # beyond ``settled``, so moving through the timeline never prepares extra windows.
    settled, ahead = (RATE, 4 * RATE) if sound else (12, MIN_FRAMES)
    plan = windows(recipe, start)
    current, following = Part(recipe, *next(plan)), None
    buffer = memoryview(bytearray(1 << 20))
    sent = 0

    def send(data) -> None:
        while data:
            data = data[out.write(data):]

    try:
        while current:
            got = current.process.stdout.readinto(buffer)
            if got:
                got = min(got, current.expected - current.passed)
                send(buffer[:got])
                current.passed += got
                sent += got
                if following is None and sent >= settled * unit and current.expected - current.passed <= ahead * unit:
                    following = next(plan, False) or False
                    if following:
                        following = Part(recipe, *following)
                continue
            if current.process.wait() and not current.passed:
                return 1
            missing = current.expected - current.passed
            if missing and sound:
                send(memoryview(bytes(missing)))
            elif missing:
                luma = unit * 2 // 3
                black = memoryview(b"\x10" * luma + b"\x80" * (unit - luma))
                for _ in range(missing // unit):
                    send(black)
            if following is None:
                following = next(plan, False)
                if following:
                    following = Part(recipe, *following)
            current, following = following, None
        return 0
    except (BrokenPipeError, OSError):
        return 0  # the monitor moved on
    finally:
        for part in (current, following):
            if isinstance(part, Part):
                part.stop()


def main(arguments: list[str]) -> int:
    path, start, *extra, output = arguments
    with open(path, encoding="utf-8") as file:
        recipe = json.load(file)
    sound = recipe["kind"] == "sound"
    first = min(max(0, round(float(start) * (RATE if sound else 1))), recipe["total"] - 1)
    if output == "pipe:1" and not extra:
        with open(1, "wb", buffering=0, closefd=False) as out:
            return play(recipe, first, out)
    last = recipe["total"]
    if "-t" in extra:
        length = float(extra[extra.index("-t") + 1])
        last = min(last, first + max(1, round(length * (RATE if sound else Fraction(*recipe["fps"])))))
    build = sound_args if sound else picture_args
    options = {"creationflags": 0x08000000} if os.name == "nt" else {}
    return subprocess.run([recipe["bin"], "-nostdin", "-loglevel", "error", *build(recipe, first, last), *extra, output],
                          stdin=subprocess.DEVNULL, **options).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
