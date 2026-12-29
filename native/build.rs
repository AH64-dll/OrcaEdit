//! Embed the icon and version details that Windows shows for the executable.
use std::{env, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=assets/orca.ico");
    println!("cargo:rerun-if-changed=assets/orca.rc");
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
