"""Load the installer-owned runtime beside this virtual environment."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _activate_linux(root: Path) -> None:
    """Find build-linux.sh's optional tools when an MCP host starts Python directly."""
    if sys.prefix == sys.base_prefix or Path(sys.prefix).name != ".venv":
        return
    runtime = root / ".runtime"
    for key, folder in (
        ("OPEN_EDIT_DIFFUSION_WORKER_DIR", "worker"),
        ("OPEN_EDIT_DIFFUSION_BROWSER_DIR", "browser"),
        ("PLAYWRIGHT_BROWSERS_PATH", "browsers"),
    ):
        if (runtime / folder).is_dir():
            os.environ.setdefault(key, str(runtime / folder))
    node = runtime / "node-path"
    if node.is_file():
        folder = Path(node.read_text(encoding="utf-8").strip())
        if folder.is_absolute() and (folder / "node").is_file():
            entries = os.environ.get("PATH", "").split(os.pathsep)
            if str(folder) not in entries:
                os.environ["PATH"] = os.pathsep.join([str(folder), *entries])


def activate() -> None:
    path = Path(sys.prefix).parent / '.openedit-runtime.json'
    if not path.is_file():
        if sys.platform == "linux":
            _activate_linux(path.parent)
        return
    config = json.loads(path.read_text(encoding='utf-8'))
    if config.get('version') != 1:
        raise RuntimeError('Unsupported OpenEdit runtime configuration; rerun the installer')
    entries = [str(Path(value)) for value in config['path'] if Path(value).is_dir()]
    existing = os.environ.get('PATH', '').split(os.pathsep)
    os.environ['PATH'] = os.pathsep.join(entries + [value for value in existing if value not in entries])
    for name, value in config['environment'].items():
        os.environ.setdefault(name, value)
