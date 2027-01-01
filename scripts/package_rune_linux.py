"""Package a native Linux release with its matching locked Python source."""

import gzip
import hashlib
import io
import json
import subprocess
import tarfile

from package_rune_windows import (
    ROOT,
    clean_commit,
    find_rune_checkout,
    load_pyproject,
    parse_rune_pin,
    sha256_file,
    verify_rune_checkout,
)


def main() -> None:
    commit = clean_commit()
    version = load_pyproject()["project"]["version"]
    revision = parse_rune_pin()
    notices = verify_rune_checkout(find_rune_checkout(revision, None), revision)
    binary = ROOT / "native/target/release/orca-editor"
    with binary.open("rb") as f:
        header = f.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\x3e\x00":
        raise ValueError("Build the Linux x86-64 release before packaging")
    if f"Orca/{version}/{commit}:bridge-2".encode() not in binary.read_bytes():
        raise RuntimeError(
            "Stale or dirty executable. Rebuild from the current clean commit."
        )
    out = ROOT / "dist/Orca-Editor-Rune-Linux-x86_64.tar.gz"
    out.parent.mkdir(exist_ok=True)
    paths = [
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "Start-Orca-Rune",
        "pyproject.toml",
        "uv.lock",
        "scripts/build-linux.sh",
        "scripts/bootstrap_runtime.py",
        "scripts/runtime-downloads.json",
        "scripts/qualify_live_edits.py",
        "scripts/package_rune_linux.py",
        "scripts/package_rune_windows.py",
        "native/build.rs",
        "native/Cargo.toml",
        "native/Cargo.lock",
        "native/rust-toolchain.toml",
        "docs/RUNTIME_LICENSES.md",
        "docs/REMOTION_LICENSE.md",
    ]
    files = {key: ROOT / key for key in paths}
    files[binary.relative_to(ROOT).as_posix()] = binary
    files.update(notices)
    tracked = (
        subprocess.check_output(
            [
                "git",
                "ls-files",
                "-z",
                "--",
                "src/open_edit",
                "native/src",
                "native/assets",
                "tests",
            ],
            cwd=ROOT,
        )
        .decode()
        .split("\0")
    )
    files.update({name: ROOT / name for name in tracked if name})
    if any(path.is_symlink() or not path.is_file() for path in files.values()):
        raise ValueError("Expected regular release files")
    hashes = {name: sha256_file(path) for name, path in files.items()}
    build = (
        json.dumps(
            {
                "version": version,
                "commit": commit,
                "protocol": 2,
                "rune": revision,
                "exeSha256": hashes[binary.relative_to(ROOT).as_posix()],
            },
            indent=2,
        )
        + "\n"
    ).encode()
    hashes["BUILD.json"] = hashlib.sha256(build).hexdigest()
    manifest = "".join(
        f"{digest}  {name}\n" for name, digest in sorted(hashes.items())
    ).encode()
    with (
        out.open("wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        for name, path in sorted(files.items()):
            info = tar.gettarinfo(str(path), arcname=f"Orca-Editor-Rune/{name}")
            info.uid = info.gid = info.mtime = 0
            info.uname = info.gname = ""
            info.mode = (
                0o755
                if path == binary
                or name in ("Start-Orca-Rune", "scripts/build-linux.sh")
                else 0o644
            )
            with path.open("rb") as f:
                tar.addfile(info, f)
        for name, data in [("BUILD.json", build), ("MANIFEST.sha256", manifest)]:
            info = tarfile.TarInfo(f"Orca-Editor-Rune/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    if (
        clean_commit() != commit
        or sha256_file(binary) != hashes[binary.relative_to(ROOT).as_posix()]
    ):
        raise RuntimeError("Source or native build changed during packaging")
    out.with_suffix(".gz.sha256").write_text(f"{sha256_file(out)}  {out.name}\n")
    print(f"{out} ({len(files) + 2} files)")


if __name__ == "__main__":
    main()
