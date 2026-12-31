use std::fs;
use std::io;
use std::path::Path;

/// Copy `from` into `to`, leaving out Python caches and hidden files.
fn copy_tree(from: &Path, to: &Path) -> io::Result<()> {
    fs::create_dir_all(to)?;
    for entry in fs::read_dir(from)? {
        let entry = entry?;
        let name = entry.file_name();
        let text = name.to_string_lossy();
        if text == "__pycache__" || text.starts_with('.') {
            continue;
        }
        let target = to.join(&name);
        if entry.file_type()?.is_dir() {
            copy_tree(&entry.path(), &target)?;
        } else {
            fs::copy(entry.path(), target)?;
        }
    }
    Ok(())
}

/// Stage the Python sidecar and default settings, which Tauri bundles into Alfred.app.
/// The layout matches the repo because config.py finds settings.yaml relative to itself.
fn stage_backend() -> io::Result<()> {
    let repo = Path::new("../../..");
    let staged = Path::new("bundled/backend");
    if staged.exists() {
        fs::remove_dir_all(staged)?;
    }
    copy_tree(&repo.join("sidecar/alfred"), &staged.join("sidecar/alfred"))?;
    fs::create_dir_all(staged.join("config"))?;
    for file in ["sidecar/pyproject.toml", "sidecar/uv.lock", "config/settings.yaml"] {
        fs::copy(repo.join(file), staged.join(file))?;
        println!("cargo:rerun-if-changed=../../../{file}");
    }
    println!("cargo:rerun-if-changed=../../../sidecar/alfred");
    Ok(())
}

fn main() {
    // Tauri codegen expects `frontendDist` (`../dist`) to exist at compile time.
    // Create an empty placeholder only when absent so `cargo test` works cleanly
    // on a fresh checkout without overwriting a real Vite build.
    let dist_dir = Path::new("../dist");
    if !dist_dir.exists() {
        let _ = fs::create_dir_all(dist_dir);
    }
    let index_path = dist_dir.join("index.html");
    if !index_path.exists() {
        let _ = fs::write(index_path, "<!doctype html><title>Alfred</title>");
    }

    stage_backend().expect("could not stage the Python sidecar for bundling");
    tauri_build::build();
}
