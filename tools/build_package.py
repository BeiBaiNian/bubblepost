"""Build the UTF-8 deployment archive from distribution files only."""
from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_ROOT = "bubblepost-pet"
REQUIRED_FILES = (
    ".dockerignore", ".env.example", "README.md", "docs/family.example.md", "LICENSE",
    "requirements/auth.txt", "requirements/qq.txt", "requirements/pg.txt", "requirements/rag.txt",
    "docker-compose.yml", "deploy/01_init.sql", "deploy/grants.sql", "deploy/compose.pg.yml",
    "deploy/compose.pg-host.yml", "deploy/compose.pg-service.yml", "deploy/compose.pg-setup.yml",
)
PATTERNS = (
    "bubblepost_pet/*.py", "bubblepost_pet/web/*.html", "bubblepost_pet/web/*.css", "bubblepost_pet/web/*.js",
    "tools/*.py", "deploy/*.sh", "deploy/*.py", "deploy/Dockerfile", "deploy/pg-init/*.sh",
)
VERSION_FILE = ROOT / "bubblepost_pet" / "__init__.py"
_VERSION_RE = re.compile(r'^__version__ = "(\d+)\.(\d+)\.(\d+)"$', re.M)


def current_version() -> str:
    text = VERSION_FILE.read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if not match:
        raise ValueError("bubblepost_pet/__init__.py 中找不到唯一的 X.Y.Z 版本")
    return ".".join(match.groups())


def bump_patch() -> str:
    """成功后推进到下一开发修订号；原子替换，失败不留半份文件。"""
    text = VERSION_FILE.read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if not match:
        raise ValueError("版本格式无效，未递增")
    major, minor, patch = (int(v) for v in match.groups())
    next_version = f"{major}.{minor}.{patch + 1}"
    updated, count = _VERSION_RE.subn(f'__version__ = "{next_version}"', text, count=1)
    if count != 1:
        raise ValueError("版本定义不唯一，未递增")
    with tempfile.NamedTemporaryFile(
        prefix=".bubblepost-version-", dir=VERSION_FILE.parent, mode="w",
        encoding="utf-8", newline="\n", delete=False,
    ) as tmp:
        temp_path = Path(tmp.name)
        tmp.write(updated)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(temp_path, VERSION_FILE)
    finally:
        temp_path.unlink(missing_ok=True)
    return next_version


def build(out: Path, bump: bool = True) -> int:
    build_info = package_build_info()
    files = {ROOT / filename for filename in REQUIRED_FILES}
    for pattern in PATTERNS:
        files.update(ROOT.glob(pattern))
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=".bubblepost-pet-", suffix=".tar.gz", dir=out.parent, delete=False) as tmp:
        archive = Path(tmp.name)
    names = set()
    try:
        with archive.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as output:
            with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT, encoding="utf-8") as tar:
                info = tarfile.TarInfo(ARCHIVE_ROOT + "/BUILD-INFO.json")
                info.size = len(build_info)
                tar.addfile(release_owner(info), io.BytesIO(build_info))
                names.add(info.name)
                for path in sorted(files, key=lambda p: p.relative_to(ROOT).as_posix()):
                    if path.is_symlink() or not path.is_file():
                        raise ValueError(f"预期发布文件为普通文件：{path}")
                    name = ARCHIVE_ROOT + "/" + path.relative_to(ROOT).as_posix()
                    tar.add(path, arcname=name, recursive=False, filter=release_owner)
                    names.add(name)
        with tarfile.open(archive, "r:gz", encoding="utf-8") as release:
            if set(release.getnames()) != names:
                raise ValueError("部署包文件清单校验失败")
        os.replace(archive, out)
        if bump:
            bump_patch()
    finally:
        archive.unlink(missing_ok=True)
    return len(names)


def package_build_info() -> bytes:
    metadata = {"version": current_version(), "source_commit": None, "dirty": None}
    if (ROOT / ".git").exists():
        git = ["git", "--no-optional-locks", "-C", str(ROOT)]
        try:
            head = subprocess.check_output([*git, "rev-parse", "--verify", "HEAD"], stderr=subprocess.DEVNULL)
            status = subprocess.check_output([*git, "status", "--porcelain=v1", "--untracked-files=normal"],
                                             stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            pass
        else:
            metadata["source_commit"] = head.decode("ascii").strip()
            metadata["dirty"] = bool(status)
    return (json.dumps(metadata, sort_keys=True, indent=2) + "\n").encode("utf-8")


def release_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mtime = 0
    info.mode = 0o755 if info.name.endswith(".sh") else 0o644
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", nargs="?", type=Path, default=ROOT.parent / f"{ARCHIVE_ROOT}-deploy.tar.gz")
    parser.add_argument("--no-bump", action="store_true", help="只验证打包，不递增下一开发版本")
    args = parser.parse_args()
    package_version = current_version()
    count = build(args.out, bump=not args.no_bump)
    message = f"打包完成：{args.out}（{count} 个文件，包版本 {package_version}）"
    if not args.no_bump:
        message += f"；下一开发版本 {current_version()}"
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
