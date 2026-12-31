use std::fs;
use std::path::Path;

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

    tauri_build::build();
}
