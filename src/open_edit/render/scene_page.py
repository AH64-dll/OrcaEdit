"""Open an animated HTML scene and look at any moment of it.

A small client for Chrome's own control protocol: no extra package and no
Node.js. A scene is an HTML page that can show any moment on request:

    window.DURATION = 12.5                    seconds
    window.seek = t => timeline.time(t)       draw moment t

Optional: ``window.SCENES = [{name, start, dur}]`` and
``window.CUES = [[seconds, "sound name", gain_db]]``. Pages that register GSAP
timelines in ``window.__timelines`` or use plain CSS animations work as they are.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

HELPER = Path(__file__).with_name("scene_page.js")
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


_GUARD = ('exec 3<&0; "$@" </dev/null & browser=$!; { read -r _ <&3; kill "$browser"; } 2>/dev/null & '
          'wait "$browser"; kill $! 2>/dev/null')


class SceneError(RuntimeError):
    """The scene cannot be opened or drawn. The text says what to change."""


def find_chrome() -> str | None:
    """A Chrome or Chromium that is already on this computer."""
    chosen = os.environ.get("OPEN_EDIT_CHROMIUM") or os.environ.get("OPEN_EDIT_REMOTION_CHROME_BIN")
    if chosen and Path(chosen).is_file():
        return chosen
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), Path.home() / ".cache/ms-playwright",
             Path.home() / "Library/Caches/ms-playwright", Path(os.environ.get("LOCALAPPDATA", "~")).expanduser() / "ms-playwright"]
    names = ("chrome-headless-shell", "headless_shell", "chrome-headless-shell.exe", "chrome", "chrome.exe", "Chromium")
    for name in names:
        for root in roots:
            if root and Path(root).is_dir():
                found = sorted(p for p in Path(root).glob(f"chromium*/**/{name}") if p.is_file() and os.access(p, os.X_OK))
                if found:
                    return str(found[-1])
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "chrome", "msedge"):
        if shutil.which(name):
            return shutil.which(name)
    fixed = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
             *(f"{os.environ.get(v, '')}/{p}" for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
               for p in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"))]
    return next((p for p in fixed if Path(p).is_file()), None)


class ScenePage:
    """One browser with one scene. Use from one thread at a time."""

    def __init__(self, scene: str | Path, size: tuple[int, int] = (1920, 1080), *, timeout: float = 45.0):
        self.scene = Path(scene).resolve()
        self.size = size
        self.timeout = timeout
        self._id = 0
        self._errors: list[str] = []
        self._socket = None
        self._process: subprocess.Popen | None = None
        if not self.scene.is_file():
            raise SceneError(f"scene not found: {self.scene}")
        chrome = find_chrome()
        if chrome is None:
            raise SceneError("Animated scenes need Chrome or Chromium. Install either one, or set OPEN_EDIT_CHROMIUM to its program file.")
        self._home = Path(tempfile.mkdtemp(prefix="orca-scene-"))
        try:
            self._start(chrome)
            self._open()
        except BaseException:
            self.close()
            raise

    def _start(self, chrome: str) -> None:
        command = [chrome, "--headless", "--remote-debugging-port=0", f"--user-data-dir={self._home}", "--no-first-run",
                   "--no-default-browser-check", "--allow-file-access-from-files", "--hide-scrollbars", "--mute-audio",
                   "--disable-extensions", "--disable-sync", "--disable-component-update", "--disable-background-networking",
                   "--force-color-profile=srgb", "--disable-gpu-vsync", "--disable-frame-rate-limit", "--font-render-hinting=none", "--disable-dev-shm-usage"]
        if sys.platform == "linux" and os.geteuid() == 0:
            command.append("--no-sandbox")  # Chrome refuses to start as root otherwise
        command.append("about:blank")
        if os.name == "posix":
            # The shell holds one end of a pipe from this process. When this process
            # ends for any reason, even a crash, the pipe closes and the browser goes too.
            command = ["/bin/sh", "-c", _GUARD, "orca-scene", *command]
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file, deadline = self._home / "DevToolsActivePort", time.monotonic() + 30
        while not (port_file.is_file() and port_file.read_text().count("\n")):
            if self._process.poll() is not None:
                raise SceneError(f"The browser stopped while starting ({chrome}).")
            if time.monotonic() > deadline:
                raise SceneError("The browser did not start within 30 s.")
            time.sleep(0.02)
        port = port_file.read_text().splitlines()[0]
        with _DIRECT.open(f"http://127.0.0.1:{port}/json/list", timeout=10) as reply:
            page = next(t for t in json.load(reply) if t["type"] == "page")
        from websockets.sync.client import connect

        self._link = connect(page["webSocketDebuggerUrl"], max_size=None, proxy=None, open_timeout=10, compression=None)
        self._socket = self._link.__enter__()

    def call(self, method: str, _timeout: float | None = None, **params: Any) -> dict[str, Any]:
        self._id += 1
        number = self._id
        self._socket.send(json.dumps({"id": number, "method": method, "params": params}))
        deadline = time.monotonic() + (_timeout or self.timeout)
        while True:
            try:
                reply = json.loads(self._socket.recv(timeout=max(0.01, deadline - time.monotonic())))
            except TimeoutError:
                raise SceneError(f"{self.scene.name} stopped answering for {_timeout or self.timeout:.0f} s; "
                                 "check it for an endless loop.") from None
            if reply.get("id") == number:
                if "error" in reply:
                    raise SceneError(f"{method}: {reply['error'].get('message')}")
                return reply.get("result", {})
            self._note(reply)

    def _note(self, event: dict[str, Any]) -> None:
        params = event.get("params", {})
        if event.get("method") == "Runtime.exceptionThrown":
            detail = params["exceptionDetails"]
            words = detail.get("exception", {}).get("description") or detail.get("text", "error")
            self._errors.append(f"{words.splitlines()[0]} (line {detail.get('lineNumber', 0) + 1} of {Path(detail.get('url') or self.scene).name})")
        elif event.get("method") == "Network.requestWillBeSent":
            self._asked[params["requestId"]] = params["request"]["url"]
        elif event.get("method") == "Network.loadingFailed" and not params.get("canceled"):
            self._errors.append(f"file not found: {unquote(self._asked.get(params['requestId'], '?'))}")

    def evaluate(self, code: str, timeout: float | None = None) -> Any:
        reply = self.call("Runtime.evaluate", timeout, expression=code, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in reply:
            detail = reply["exceptionDetails"]
            raise SceneError(f"{self.scene.name}: {detail.get('exception', {}).get('description') or detail.get('text')}"[:600])
        return reply.get("result", {}).get("value")

    def _open(self) -> None:
        self._asked: dict[str, str] = {}
        for domain in ("Page", "Runtime", "Network"):
            self.call(f"{domain}.enable")
        self.call("Emulation.setDeviceMetricsOverride", width=self.size[0], height=self.size[1], deviceScaleFactor=1, mobile=False)
        # Random numbers repeat, so a page looks the same in every browser and on every build.
        self.call("Page.addScriptToEvaluateOnNewDocument", source="{let s=1;Math.random=()=>{s=s+0x6D2B79F5|0;let t=Math.imul(s^s>>>15,1|s);"
                  "t=t+Math.imul(t^t>>>7,61|t)^t;return((t^t>>>14)>>>0)/4294967296}}")
        self.call("Page.navigate", url=self.scene.as_uri())
        ready = ("document.readyState!=='complete'?0:((window.seek&&window.DURATION)||window.__timelines"
                 "||(!window.seek&&document.getAnimations().length))?2:1")
        opened, loaded = time.monotonic(), None
        while (state := self.evaluate(ready)) != 2:
            now = time.monotonic()
            if state == 1 and loaded is None:
                loaded = now
            # A loaded page may still be setting itself up, but not for long.
            if now - opened > 30 or (loaded is not None and now - loaded > (0.5 if self._errors else 5)):
                break
            time.sleep(0.03)
        self.evaluate(HELPER.read_text(encoding="utf-8"))
        info = self.evaluate("__orca.prepare()")
        if self._errors:
            raise SceneError(f"{self.scene.name}: " + "; ".join(self._errors[:5]))
        if not info or info.get("error"):
            raise SceneError(f"{self.scene.name} does not say how to show a moment in time. Set window.DURATION (seconds) and "
                             "window.seek = t => { ... } to draw moment t, for example a paused GSAP timeline: seek = t => tl.time(t).")
        self.info: dict[str, Any] = info

    def files(self) -> dict[str, Path]:
        """Every local file the page has loaded, by address."""
        found: dict[str, Path] = {}

        def add(tree: dict[str, Any]) -> None:
            for item in [tree["frame"], *tree.get("resources", [])]:
                if item["url"].startswith("file:"):
                    raw = unquote(urlparse(item["url"]).path)
                    path = Path(raw.lstrip("/") if os.name == "nt" else raw)
                    if path.is_file():
                        found[item["url"].split("#")[0]] = path
            for child in tree.get("childFrames", []):
                add(child)

        add(self.call("Page.getResourceTree")["frameTree"])
        return found

    def learn(self, hashes: dict[str, str]) -> None:
        """Give the page the content hashes of its files, so a changed image or font is noticed."""
        together = hashlib.sha256(json.dumps(sorted(hashes.values())).encode()).hexdigest()[:16]
        self.evaluate(f"__orca.learn({json.dumps({k: v[:16] for k, v in hashes.items()})}, {json.dumps(together)})")

    def prints(self, first: int, last: int, fps: float) -> list[str]:
        return self.evaluate(f"__orca.prints({first},{last},{fps!r})", 120)

    def fresh(self) -> None:
        """Forget how earlier frames were painted.

        A browser keeps the text it painted before and moves it along, which can sit
        half a pixel off. Starting every scene fresh gives the same pixels each time.
        """
        self.evaluate("(()=>{const e=document.documentElement,d=e.style.display;e.style.display='none';e.offsetHeight;"
                      "e.style.display=d;return e.offsetHeight})()")

    def draw(self, seconds: float, *, quality: int = 95, scale: float = 1.0, kind: str = "jpeg",
             region: tuple[int, int, int, int] | None = None) -> bytes:
        """The picture at one moment, as compressed image bytes."""
        self.evaluate(f"seek({seconds!r})")
        options: dict[str, Any] = {"format": kind, "optimizeForSpeed": True}
        if kind == "jpeg":
            options["quality"] = quality
        if scale != 1.0 or region:
            x, y, width, height = region or (0, 0, *self.size)
            options["clip"] = {"x": x, "y": y, "width": width, "height": height, "scale": scale}
        return base64.b64decode(self.call("Page.captureScreenshot", **options)["data"])

    def close(self) -> None:
        with suppress(Exception):
            if self._socket is not None:
                self._link.__exit__(None, None, None)
        if self._process is not None:
            if os.name == "posix":
                with suppress(OSError):
                    self._process.stdin.close()
            else:
                self._process.terminate()
            try:
                self._process.wait(5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(5)
        shutil.rmtree(self._home, ignore_errors=True)

    def __enter__(self) -> ScenePage:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class WarmPages:
    """Keep the last opened scene ready, so the next look is immediate.

    The page is reopened by itself when any file it uses has changed.
    """

    def __init__(self, keep_sec: float = 300.0):
        self._lock = threading.Lock()
        self._page: ScenePage | None = None
        self._key: Any = None
        self._stamps: dict[Path, tuple[int, int]] = {}
        self._keep = keep_sec
        self._timer: threading.Timer | None = None

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int]:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns

    def _fresh(self, key: Any) -> bool:
        if self._page is None or self._key != key:
            return False
        try:
            return all(self._stamp(p) == s for p, s in self._stamps.items())
        except OSError:
            return False

    def use(self, scene: str | Path, size: tuple[int, int], work):
        """Run ``work(page)`` with a page that shows the scene as it is on disk now."""
        key = (str(Path(scene).resolve()), size)
        with self._lock:
            for attempt in (1, 2):
                if not self._fresh(key):
                    self._drop()
                    self._page, self._key = ScenePage(scene, size), key
                    self._stamps = {p: self._stamp(p) for p in self._page.files().values()}
                try:
                    result = work(self._page)
                    break
                except Exception:
                    self._drop()  # a browser that crashed is replaced once
                    if attempt == 2:
                        raise
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self._keep, self.close)
            self._timer.daemon = True
            self._timer.start()
            return result

    def _drop(self) -> None:
        if self._page is not None:
            self._page.close()
        self._page = None

    def close(self) -> None:
        with self._lock:
            self._drop()


WARM = WarmPages()
