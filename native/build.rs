//! Embed the icon and version details that Windows shows for the executable.
use std::{env, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=assets/orca.ico");
    println!("cargo:rerun-if-changed=assets/orca.rc");
    let git = |args: &[&str]| {
        Command::new("git")
            .args(args)
            .output()
            .ok()
            .filter(|r| r.status.success())
            .map(|r| String::from_utf8_lossy(&r.stdout).trim().to_string())
    };
    for path in ["HEAD", "index"] {
        if let Some(file) = git(&["rev-parse", "--git-path", path]) {
            println!("cargo:rerun-if-changed={file}");
        }
    }
    if let Some(branch) = git(&["symbolic-ref", "-q", "HEAD"])
        && let Some(file) = git(&["rev-parse", "--git-path", &branch])
    {
        println!("cargo:rerun-if-changed={file}");
    }
    println!("cargo:rerun-if-changed=src");
    println!("cargo:rerun-if-changed=../pyproject.toml");
    let rev = git(&["rev-parse", "HEAD"]).unwrap_or_else(|| "development".to_string());
    let dirty = git(&[
        "status",
        "--porcelain",
        "--untracked-files=normal",
        "--",
        "..",
    ])
    .is_some_and(|s| !s.is_empty());
    let manifest = std::fs::read_to_string("../pyproject.toml").unwrap();
    let version = manifest
        .lines()
        .find_map(|s| s.strip_prefix("version = "))
        .unwrap()
        .trim_matches('"');
    println!(
        "cargo:rustc-env=ORCA_BUILD=Orca/{version}/{}{}:bridge-2",
        if dirty { "dirty-" } else { "" },
        rev
    );
    let target = env::var("TARGET").unwrap_or_default();
    if target != "x86_64-pc-windows-gnu" && target != "x86_64-pc-windows-gnullvm" {
        return;
    }
    if target == "x86_64-pc-windows-gnullvm" {
        println!("cargo:rustc-link-arg=-static");
        let result = Command::new("x86_64-w64-mingw32-clang")
            .arg("--print-file-name=libunwind.a")
            .output()
            .expect("LLVM MinGW clang");
        let archive = PathBuf::from(String::from_utf8_lossy(&result.stdout).trim());
        let dir = PathBuf::from(env::var_os("OUT_DIR").unwrap());
        std::fs::copy(archive, dir.join("libunwind.a")).expect("static LLVM unwind library");
        println!("cargo:rustc-link-search=native={}", dir.display());
        println!("cargo:rustc-link-lib=static=unwind");
    }
    let object = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("orca-resource.o");
    let built = ["x86_64-w64-mingw32-windres", "windres"]
        .iter()
        .any(|tool| {
            Command::new(tool)
                .args(["-O", "coff", "-I", "assets", "assets/orca.rc", "-o"])
                .arg(&object)
                .status()
                .is_ok_and(|status| status.success())
        });
    if built {
        println!("cargo:rustc-link-arg-bins={}", object.display());
    } else {
        println!("cargo:warning=windres is missing or failed. OrcaEditor.exe will have no icon.");
    }
}
