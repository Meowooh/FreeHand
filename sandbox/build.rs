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

    // The TUI keeps its live status model private. Reuse the two data types
    // and the exact aggregation logic without linking a terminal renderer.
    let path = "../upstream/codex-rs/tui/src/chatwidget/status_state.rs";
    println!("cargo:rerun-if-changed={path}");
    let source = fs::read_to_string(path).unwrap();
    let status = &source[source
        .find("pub(super) struct StatusIndicatorState")
        .unwrap()..source.find("impl StatusIndicatorState").unwrap()];
    let start = source
        .find("pub(super) struct PendingGuardianReviewStatus")
        .unwrap();
    let end = source[start..]
        .find("pub(super) struct StatusState")
        .unwrap()
        + start;
    let end = source[..end].rfind("#[derive(").unwrap();
    let start = source[..start].rfind("#[derive(").unwrap();
    fs::write(
        out.join("review_status.rs"),
        format!("{status}{}", &source[start..end]),
    )
    .unwrap();
}
