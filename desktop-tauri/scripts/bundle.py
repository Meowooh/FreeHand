"""Build a local Apple Silicon zip, or run the disposable WebKit integration build."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "tauri.conf.json").read_text())
VERSION = CONFIG["version"]


def run(*args, **kwargs):
    subprocess.run(args, check=True, cwd=ROOT, **kwargs)


def cargo(command, target, smoke):
    # Rust's panic locations can otherwise expose the builder's home directory
    # even in stripped binaries. Preserve any other flags and paths with spaces.
    env = os.environ.copy()
    encoded = env.get("CARGO_ENCODED_RUSTFLAGS")
    flags = encoded.split("\x1f") if encoded else env.get("RUSTFLAGS", "").split()
    home = Path.home()
    for directory, label in [(home, "home"), (Path(env.get("CARGO_HOME", home / ".cargo")), "cargo"),
                             (ROOT.parent, "FreeHand"), (target, "target")]:
        flags.append(f"--remap-path-prefix={directory.resolve()}=/build/{label}")
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)
    run("cargo", command, "--release", "--locked", "--target-dir", target,
        *(["--features", "smoke"] if smoke else []), env=env)


def omit(path, entries):
    return {"direct_url.json", "__pycache__", ".DS_Store"}


def assemble(directory, cli, executable, smoke):
    app = directory / "Freehand.app"
    contents = app / "Contents"
    resources = contents / "Resources"
    binary = contents / "MacOS" / "Freehand"
    binary.parent.mkdir(parents=True)
    resources.mkdir()
    shutil.copy2(executable, binary)
    shutil.copytree(cli, resources / "freehand", symlinks=True, ignore=omit)
    for document in ("LICENSE", "THIRD_PARTY_NOTICES.md", "PERMISSIONS.md"):
        shutil.copy2(ROOT.parent / document, resources / document)
    # ic10 is the 1024px PNG representation of the upstream macOS icon.
    png = (ROOT.parent / "desktop/build/icon-mac.png").read_bytes()
    icon = struct.pack(">4sI4sI", b"icns", len(png) + 16, b"ic10", len(png) + 8) + png
    (resources / "Freehand.icns").write_bytes(icon)
    info = dict(CFBundleName="Freehand", CFBundleDisplayName="Freehand", CFBundleExecutable=binary.name,
                CFBundleIconFile="Freehand.icns", CFBundlePackageType="APPL", CFBundleInfoDictionaryVersion="6.0",
                CFBundleShortVersionString=VERSION, CFBundleVersion=VERSION, NSHighResolutionCapable=True,
                CFBundleIdentifier=CONFIG["identifier"] + (".integration" if smoke else ""),
                LSMinimumSystemVersion=CONFIG["bundle"]["macOS"]["minimumSystemVersion"],
                NSPrincipalClass="NSApplication", LSApplicationCategoryType="public.app-category.developer-tools")
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    helper = resources / "freehand/sandbox/freehand-codex-sandbox"
    run("/usr/bin/codesign", "--force", "--timestamp=none", "--sign", "-", helper)
    run("/usr/bin/codesign", "--force", "--deep", "--timestamp=none", "--sign", "-", app)
    run("/usr/bin/codesign", "--verify", "--strict", "--deep", app)
    return app, binary


def verify_release(app, directory):
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", app)
    binary = (app / "Contents/MacOS/Freehand").read_bytes()
    if (str(Path.home()).encode() + b"/" in binary or b"FREEHAND_TEST_PROJECT" in binary
            or b"local test fixture" in binary):
        raise RuntimeError("Desktop executable contains a development path or test harness")
    for item in app.rglob("*"):
        if item.is_symlink() and not item.resolve(strict=True).is_relative_to(app):
            raise RuntimeError("Archive contains an external symlink")
        if item.name in {"auth.json", "web.guard.json", "direct_url.json", ".env", "Electron Framework.framework"}:
            raise RuntimeError("Archive contains unexpected state or development files")
    home = directory / "check-home"
    home.mkdir(mode=0o700)
    env = dict(HOME=str(home), FREEHAND_HOME=str(home / ".freehand"), CFFIXED_USER_HOME=str(home),
               TMPDIR=str(home), LANG="en_US.UTF-8", PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    cli = app / "Contents/Resources/freehand/freehand"
    helper = cli.parent / "sandbox/freehand-codex-sandbox"
    run("/usr/bin/codesign", "--verify", "--strict", helper)
    run(helper, "--catalog", env=env, stdout=subprocess.DEVNULL)
    if str(Path.home()).encode() + b"/" in helper.read_bytes() or (helper.parent / "node_modules").exists():
        raise RuntimeError("Unexpected sandbox build path or dependencies")
    if subprocess.check_output([cli, "--version"], env=env, text=True).strip() != f"freehand {VERSION}":
        raise RuntimeError("Freehand version mismatch")
    # Probe writes outside /tmp and TMPDIR, both writable under workspace-write.
    with tempfile.TemporaryDirectory(dir=os.environ["FH_WORK"], prefix="check-") as tmp:
        env.update(HOME=tmp, FREEHAND_HOME=tmp + "/.freehand", CFFIXED_USER_HOME=tmp)
        run(cli, "--check-permissions", env=env, timeout=150)


def integration(binary, directory):
    # No inherited provider, proxy, API or account environment is passed in.
    home, temp, project = directory / "home", directory / "tmp", directory / "project"
    for path in [home, temp, project]:
        path.mkdir(mode=0o700)
    (project / "sample.txt").write_text("Freehand attachment")
    shutil.copyfile(ROOT.parent / "desktop/build/icon.png", project / "附件.png")
    (directory / "outside").write_text("not in this project")
    (project / "path only.go").write_text("must never be attached")
    (project / "test.html").write_text(
        '<!doctype html><script>parent.postMessage({preview:true,bridge:!!window.freehandDesktop,'
        'auth:!!window.freehandAuthHeaders},"*")</script>')
    env = dict(HOME=str(home), FREEHAND_HOME=str(home / ".freehand"), CFFIXED_USER_HOME=str(home),
               TMPDIR=str(temp), FREEHAND_WEB_IDLE_S="10", LANG="en_US.UTF-8",
               PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin", FREEHAND_TEST_PROJECT=str(project))
    # The validation binary additionally checks the disposable layout itself.
    subprocess.run([binary], cwd=directory, env=env, check=True, timeout=125)
    if not (home / "smoke-passed").is_file():
        raise RuntimeError("WebKit validation did not finish")
    if (project / "echo.txt").read_text() != "local":
        raise RuntimeError("Sandbox write did not reach the isolated project")


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--test", action="store_true")
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--output", type=Path)
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("Build on an Apple Silicon Mac")
    work = Path(os.environ["FH_WORK"]).resolve()
    target = Path(os.environ.get("CARGO_TARGET_DIR", work / "target")).resolve()
    if args.test:
        cargo("test", target, False)
        return
    cli = work / "dist" / "freehand"
    if not (cli / "freehand").is_file() or not (cli / "sandbox/freehand-codex-sandbox").is_file():
        parser.error("Build the CLI with scripts/cli.sh first")
    cargo("build", target, args.smoke)
    with tempfile.TemporaryDirectory(prefix="fh-build-", suffix=".noindex", dir="/private/tmp") as tmp:
        directory = Path(tmp)
        app, binary = assemble(directory, cli, target / "release/freehand-desktop", args.smoke)
        if args.smoke:
            integration(binary, directory)
            return
        name = f"Freehand-Tauri-{VERSION}-macOS-arm64.zip"
        archive = directory / name
        run("/usr/bin/ditto", "-c", "-k", "--keepParent", "--norsrc", app, archive)
        unpacked = directory / "verify"
        run("/usr/bin/ditto", "-x", "-k", archive, unpacked)
        verify_release(unpacked / app.name, directory)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        args.output.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive, args.output / name)
        (args.output / (name + ".sha256")).write_text(f"{digest}  {name}\n")
        print(f"{name}  {archive.stat().st_size:,} bytes  {digest}")


if __name__ == "__main__":
    main()
