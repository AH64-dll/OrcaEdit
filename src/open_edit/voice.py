"""User-initiated, local Windows voice notes. Never opened on project load."""

from __future__ import annotations

import ctypes
import os
import subprocess
import tempfile
import threading
from pathlib import Path

from open_edit.kernel.review_threads import check_voice


def _command(command):
    if os.name != "nt":
        raise ValueError("Voice recording requires Windows")
    multimedia = ctypes.windll.winmm
    result = multimedia.mciSendStringW(command, None, 0, None)
    if result:
        message = ctypes.create_unicode_buffer(512)
        multimedia.mciGetErrorStringW(result, message, len(message))
        raise ValueError(message.value or "Recording device unavailable")


class Voice:
    def __init__(self):
        self.recording = False
        self.data = None
        self.timer = None
        self.lock = threading.Lock()

    def start(self):
        with self.lock:
            if self.recording:
                raise ValueError("Recording in progress")
            _command("open new type waveaudio alias orcavoice")
            try:
                _command("set orcavoice time format milliseconds")
                _command(
                    "set orcavoice format tag pcm channels 1 samplespersec 16000 bytespersec 32000 alignment 2 bitspersample 16"
                )
                _command("record orcavoice to 60000")
            except Exception:
                _command("close orcavoice")
                raise
            self.recording = True
            self.data = None
            self.timer = threading.Timer(60, self.finish)
            self.timer.daemon = True
            self.timer.start()

    def finish(self, discard=False):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if self.recording:
                try:
                    _command("stop orcavoice")
                    if not discard:
                        with tempfile.TemporaryDirectory(prefix="orca-note-") as tmp:
                            wav = Path(tmp) / "note.wav"
                            _command(f'save orcavoice "{wav}"')
                            data = wav.read_bytes()
                            check_voice(data)
                            self.data = data
                finally:
                    self.recording = False
                    _command("close orcavoice")
            if discard:
                self.data = None
            return self.data

    def attach(self, path):
        if self.recording:
            raise ValueError("Stop recording first")
        with Path(path).open("rb") as handle:
            data = handle.read(6 * 1024**2 + 1)
        check_voice(data)
        self.data = data

    def transcript(self):
        if not self.data:
            raise ValueError("Record or attach a WAV first")
        # Use the installed local Windows recognizer only. No download or upload.
        with tempfile.TemporaryDirectory(prefix="orca-dictate-") as tmp:
            wav = Path(tmp) / "note.wav"
            wav.write_bytes(self.data)
            script = """$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$r=New-Object System.Speech.Recognition.SpeechRecognitionEngine
try {
  $r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $r.SetInputToWaveFile($env:ORCA_DICTATION)
  while ($null -ne ($item=$r.Recognize())) { [Console]::WriteLine($item.Text) }
} finally { $r.Dispose() }"""
            result = subprocess.run(
                [
                    str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    script,
                ],
                stdin=subprocess.DEVNULL, env={**os.environ, "ORCA_DICTATION": str(wav)},
                capture_output=True,
                timeout=25,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            text = result.stdout.decode("utf-8-sig").strip()
            if result.returncode or not text:
                raise ValueError("No local speech result. Enter a transcript or save the recording.")
            return text[:4000]

    @staticmethod
    def play(data):
        import winsound

        check_voice(data)
        threading.Thread(target=winsound.PlaySound, args=(data, winsound.SND_MEMORY), daemon=True).start()
