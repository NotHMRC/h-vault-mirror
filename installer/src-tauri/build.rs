// Packs the kit's own source (everything in the repository except this installer) into kit.tar.gz, which the
// installer carries inside it and copies to the target, so it works without downloading anything.
use std::{fs, path::Path};

fn add(tar: &mut tar::Builder<flate2::write::GzEncoder<fs::File>>, root: &Path, rel: &Path) {
    let path = root.join(rel);
    let name = rel.to_string_lossy();
    if ["installer", ".git", "node_modules", "target"].iter().any(|s| name == *s) {
        return;
    }
    let meta = fs::symlink_metadata(&path).unwrap();
    if meta.is_dir() {
        println!("cargo:rerun-if-changed={}", path.display());
        let mut entries: Vec<_> = fs::read_dir(&path).unwrap().map(|e| e.unwrap().file_name()).collect();
        entries.sort();
        for e in entries {
            add(tar, root, &rel.join(e));
        }
    } else if meta.is_file() {
        println!("cargo:rerun-if-changed={}", path.display());
        tar.append_path_with_name(&path, Path::new("src").join(rel)).unwrap();
    }
}

fn main() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").canonicalize().unwrap();
    let out = Path::new(&std::env::var("OUT_DIR").unwrap()).join("kit.tar.gz");
    let gz = flate2::write::GzEncoder::new(fs::File::create(&out).unwrap(), flate2::Compression::best());
    let mut tar = tar::Builder::new(gz);
    tar.mode(tar::HeaderMode::Deterministic);
    let mut entries: Vec<_> = fs::read_dir(&root).unwrap().map(|e| e.unwrap().file_name()).collect();
    entries.sort();
    for e in entries {
        add(&mut tar, &root, Path::new(&e));
    }
    tar.into_inner().unwrap().finish().unwrap();
    tauri_build::build()
}
