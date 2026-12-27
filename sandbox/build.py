"""Build the macOS helper against immutable Codex sources, outside the working tree."""
import hashlib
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


def main():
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


if __name__ == "__main__":
    main()
