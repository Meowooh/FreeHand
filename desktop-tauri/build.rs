use std::fs;

fn main() {
    // The notification card stays owned by upstream. Only adapt its CSP for
    // loading the icon through Tauri's local asset protocol.
    for path in [
        "../desktop/notice.html",
        "../desktop/notice-sound.js",
        "../desktop/build/icon.png",
        "ui/index.html",
    ] {
        println!("cargo:rerun-if-changed={path}");
    }
    fs::create_dir_all("generated/build").unwrap();
    fs::copy("ui/index.html", "generated/index.html").unwrap();
    let notice = fs::read_to_string("../desktop/notice.html")
        .unwrap()
        .replace("img-src file:", "img-src 'self'");
    fs::write("generated/notice.html", notice).unwrap();
    fs::copy("../desktop/notice-sound.js", "generated/notice-sound.js").unwrap();
    fs::copy("../desktop/build/icon.png", "generated/build/icon.png").unwrap();

    let commands = tauri_build::AppManifest::new().commands(&["desktop", "auxiliary"]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(commands)).unwrap();
}
