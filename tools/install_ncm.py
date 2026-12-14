from __future__ import annotations

import io
import os
import platform
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "v0.1.0"
RELEASE_URL = f"https://github.com/SPlayer-Dev/ncm-api-rs/releases/download/{VERSION}"
EXECUTABLE = "ncm-server.exe" if os.name == "nt" else "ncm-server"


def asset_url(system: str, machine: str) -> str:
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine.lower(), machine.lower())
    targets = {
        "Windows": "pc-windows-msvc.zip",
        "Linux": "unknown-linux-gnu.tar.gz",
        "Darwin": "apple-darwin.tar.gz",
    }
    if system not in targets or arch not in {"x86_64", "aarch64"} or (system == "Windows" and arch != "x86_64"):
        raise ValueError(f"ncm-server 没有适用于 {system} {machine} 的预编译包")
    return f"{RELEASE_URL}/ncm-server-{VERSION}-{arch}-{targets[system]}"


def install(directory: Path) -> Path:
    url = asset_url(platform.system(), platform.machine())
    with urllib.request.urlopen(url, timeout=60) as response:
        archive = io.BytesIO(response.read())
    if url.endswith(".zip"):
        with zipfile.ZipFile(archive) as package:
            binary = package.read(EXECUTABLE)
    else:
        with tarfile.open(fileobj=archive, mode="r:gz") as bundle:
            stream = bundle.extractfile(EXECUTABLE)
            if stream is None:
                raise ValueError(f"安装包缺少 {EXECUTABLE}")
            binary = stream.read()

    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        staged = Path(tmp) / EXECUTABLE
        staged.write_bytes(binary)
        staged.chmod(0o755)
        return staged.replace(directory / EXECUTABLE)


if __name__ == "__main__":
    print(install(Path.cwd() / "bin"))
