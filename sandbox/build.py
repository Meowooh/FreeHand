"""Build the Codex plugin independently. Only an explicit --install changes the selected provider."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
REV = "cc8ab2ea5654c15673ca3095fee461c88429a0c3"  # rust-v0.180.0
SHA256 = "d99c99c008e5d5614a81bc0495a4c80a97d1c1dc6ab884bf44245ea526756245"
BINARY = "freehand-codex-sandbox"


def prepare(work):
    archive = work / "codex.tar.gz"
    if not archive.exists() or hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            download = Path(tmp) / "codex.tar.gz"
            subprocess.run(["curl", "--fail", "--silent", "--show-error", "--retry", "3", "--output", download,
                            f"https://codeload.github.com/openai/codex/tar.gz/{REV}"], check=True)
            if hashlib.sha256(download.read_bytes()).hexdigest() != SHA256:
                raise RuntimeError("Unexpected Codex source archive")
            download.replace(archive)
    upstream = work / "upstream"
    marker = upstream / ".freehand-revision"
    if upstream.is_symlink() or (upstream.exists() and not marker.is_file()):
        raise ValueError("Refusing to replace unrelated sources. Use a private FH_WORK directory.")
    if not marker.exists() or marker.read_text() != REV:
        with tempfile.TemporaryDirectory(dir=work) as tmp, tarfile.open(archive) as source:
            source.extractall(tmp, filter="data")
            directory = Path(tmp) / ("codex-" + REV)
            (directory / ".freehand-revision").write_text(REV)
            if upstream.exists():
                upstream.rename(Path(tmp) / "previous")
            directory.rename(upstream)
    # Build as a separate, locked Cargo project. The upstream workspace is read-only.
    adapter = work / "adapter"
    adapter.mkdir(exist_ok=True)
    for name in ("Cargo.toml", "Cargo.lock", "build.rs"):
        shutil.copy2(ROOT / name, adapter / name)
    shutil.copytree(ROOT / "src", adapter / "src", dirs_exist_ok=True)
    return adapter


def build():
    base = Path(os.environ["FH_WORK"])
    work = base.resolve()
    if not base.is_absolute() or work == Path("/") or work == ROOT or work == ROOT.parent:
        raise ValueError("Set FH_WORK to a private build directory")
    work.mkdir(parents=True, exist_ok=True)
    adapter = prepare(work)
    target = work / "rust-target"
    env = dict(os.environ, CARGO_TARGET_DIR=str(target))
    env.setdefault("RUSTUP_TOOLCHAIN", "1.99.1")
    # Source archives, workspace paths and credentials are never packaged.
    flags = [f"--remap-path-prefix={Path.home()}=/build/home", f"--remap-path-prefix={work}=/build/guard"]
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)
    # Clang expands __FILE__ separately from rustc, including in AWS-LC.
    cargo_home = Path(env.get("CARGO_HOME", Path.home() / ".cargo")).resolve()
    env["CC_SHELL_ESCAPED_FLAGS"] = "1"
    remap = shlex.join([f"-ffile-prefix-map={cargo_home}=/build/cargo", f"-ffile-prefix-map={work}=/build/guard"])
    env["CFLAGS"] = (env.get("CFLAGS", "") + " " + remap).strip()
    subprocess.run(["cargo", "build", "--locked", "--release"], cwd=adapter, env=env, check=True)
    binary = target / "release" / BINARY
    if os.fsencode(str(Path.home()) + "/") in binary.read_bytes():
        raise RuntimeError("Codex helper contains a development path")
    subprocess.run([binary, "--catalog"], check=True, stdout=subprocess.DEVNULL)
    print(f"Codex {REV[:12]}  {binary.stat().st_size:,} bytes")
    return binary


def select(component, binary):
    # Keep running hosts on their original files. Both roles can share one
    # immutable executable and either role can return to the bundled provider.
    home = Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand").resolve()
    folder = home / "plugins"
    config = folder / "codex.json"
    if folder.is_symlink() or config.is_symlink():
        raise ValueError("Plugin directory and selection must not be symbolic links")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    active = json.loads(config.read_bytes()) if config.exists() else {}
    if not isinstance(active, dict) or set(active) - {"sandbox", "guardian"}:
        raise ValueError("Invalid plugin selection")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        if binary is not None:
            staged = Path(tmp) / BINARY
            shutil.copyfile(binary, staged)
            staged.chmod(0o500)
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", staged], check=True)
            digest = hashlib.sha256(staged.read_bytes()).hexdigest()
            target = folder / digest / BINARY
            if target.parent.is_symlink() or target.is_symlink():
                raise ValueError("Refusing to install through a symbolic link")
            target.parent.mkdir(mode=0o700, exist_ok=True)
            if target.exists():
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise ValueError("Plugin file does not match its content address")
            else:
                staged.rename(target)
        for key in (("sandbox", "guardian") if component == "both" else (component,)):
            if binary is None:
                active.pop(key, None)
            else:
                active[key] = digest
        selection = Path(tmp) / "codex.json"
        selection.write_text(json.dumps(active, sort_keys=True) + "\n")
        selection.replace(config)
    print(f"{component}: {'locally built' if binary else 'bundled'} plugin selected for the next backend start")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group()
    roles = ("sandbox", "guardian", "both")
    choice.add_argument("--install", choices=roles, help="build and select the local plugin")
    choice.add_argument("--bundled", choices=roles, help="use the provider shipped with Freehand again")
    args = parser.parse_args()
    if args.bundled:
        select(args.bundled, None)
        return
    binary = build()
    if args.install:
        select(args.install, binary)


if __name__ == "__main__":
    main()
