"""How loud the finished sound is, in the numbers video sites use (ITU-R BS.1770)."""
from __future__ import annotations

import math
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

RATE = 48000
_BLOCK = RATE // 10  # loudness windows are 400 ms long and start every 100 ms


def _k_weight_power(size: int):
    """|H(f)|^2-ready response of the two standard hearing filters at 48 kHz."""
    import numpy as np

    z = np.exp(-2j * np.pi * np.fft.rfftfreq(size))
    shelf = (1.53512485958697 - 2.69169618940638 * z + 1.19839281085285 * z**2) / (1 - 1.69065929318241 * z + 0.73248077421585 * z**2)
    high_pass = (1 - 2 * z + z**2) / (1 - 1.99004745483398 * z + 0.99007225036621 * z**2)
    return shelf * high_pass


def measure_pcm(pcm) -> dict[str, float]:
    """Integrated loudness and peak of ``(samples, 2)`` float audio at 48 kHz."""
    import numpy as np

    peak = float(np.abs(pcm).max()) if pcm.size else 0.0
    peak_db = 20 * math.log10(peak) if peak > 0 else -120.0
    # Filter in overlapping pieces: the filters forget within half a second.
    size, lead = 2 ** 18, RATE // 2
    step = size - lead
    response = _k_weight_power(size).astype(np.complex64)

    def heard_power(start: int):
        first = max(0, start - lead)
        piece = pcm[first:start + step]
        padded = np.zeros((2, size), dtype=np.float32)
        padded[:, :len(piece)] = piece.T
        heard = np.fft.irfft(np.fft.rfft(padded) * response, n=size)
        return np.square(heard[:, start - first:len(piece)]).sum(axis=0)

    with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        power = list(pool.map(heard_power, range(0, len(pcm), step)))
    energy = np.concatenate(power) if power else np.zeros(0)
    usable = len(energy) // _BLOCK * _BLOCK
    tenths = energy[:usable].reshape(-1, _BLOCK).mean(axis=1)
    if len(tenths) < 4:
        return {"lufs": -70.0, "peak_db": round(peak_db, 1)}
    windows = np.convolve(tenths, np.ones(4) / 4, "valid")
    loud = windows[windows > 10 ** ((-70 + 0.691) / 10)]
    if not len(loud):
        return {"lufs": -70.0, "peak_db": round(peak_db, 1)}
    loud = loud[loud > loud.mean() / 10]
    return {"lufs": round(-0.691 + 10 * math.log10(loud.mean()), 1), "peak_db": round(peak_db, 1)}


def read_pcm(path: str | Path, start: float = 0.0, length: float | None = None, timeout: float = 120.0):
    """Decode sound to stereo float samples at 48 kHz, or None without a sound track."""
    import numpy as np

    command = ["ffmpeg", "-nostdin", "-v", "error"]
    if start > 0:
        command += ["-ss", f"{start:.6f}"]
    if length:
        command += ["-t", f"{length:.6f}"]
    done = subprocess.run([*command, "-i", str(path), "-vn", "-map", "0:a:0", "-ac", "2", "-ar", str(RATE), "-f", "f32le", "-"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if done.returncode != 0:
        return None
    return np.frombuffer(done.stdout, dtype="<f4").reshape(-1, 2)


def measure_loudness(path: str | Path, timeout: float = 120.0) -> dict[str, Any] | None:
    """``{"lufs": integrated loudness, "peak_db": highest sample}`` or None without sound."""
    try:
        pcm = read_pcm(path, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if pcm is None else measure_pcm(pcm)


def advice(level: dict[str, Any] | None) -> list[str]:
    if not level:
        return []
    if level["lufs"] <= -65:
        return ["The sound track is silent."]
    out = []
    if level["peak_db"] > -1.0:
        out.append(f"The loudest moment reaches {level['peak_db']:.1f} dB and may crackle on phones; "
                   "lower the loudest clip by a few dB (aim below -1 dB).")
    if level["lufs"] < -24:
        out.append(f"Overall loudness is {level['lufs']:.0f} LUFS, quieter than most online video (about -14). "
                   "Normal while the narration is missing.")
    return out
