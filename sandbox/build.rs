use std::{env, fs, path::PathBuf};

fn main() {
    let path = "../upstream/codex-rs/core/src/exec_policy.rs";
    println!("cargo:rerun-if-changed={path}");
    let source = fs::read_to_string(path).unwrap();
    let start = source
        .find("pub(crate) static BANNED_PREFIX_SUGGESTIONS:")
        .unwrap();
    let end = start + source[start..].find("\n];").unwrap() + 3;
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    fs::write(out.join("prefixes.rs"), &source[start..end]).unwrap();
}
