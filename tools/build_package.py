"""Build the UTF-8 deployment archive from distribution files only."""
from __future__ import annotations

import argparse
import os
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_ROOT = "bubblepost-pet"
ROOT_FILES = (".env.example", "README.md", "LICENSE")
PATTERNS = (
    "bubblepost_pet/*.py", "bubblepost_pet/web/*.html", "bubblepost_pet/web/*.css", "bubblepost_pet/web/*.js",
    "tools/*.py", "docs/*.md", "deploy/*.sh",
)


def build(out: Path) -> int:
    files = {ROOT / filename for filename in ROOT_FILES}
    for pattern in PATTERNS:
        files.update(ROOT.glob(pattern))
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=".bubblepost-pet-", suffix=".tar.gz", dir=out.parent, delete=False) as tmp:
        archive = Path(tmp.name)
    names = set()
    try:
        with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT, encoding="utf-8") as tar:
            for path in sorted(files):
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"预期发布文件为普通文件：{path}")
                name = ARCHIVE_ROOT + "/" + path.relative_to(ROOT).as_posix()
                tar.add(path, arcname=name, recursive=False, filter=release_owner)
                names.add(name)
        with tarfile.open(archive, "r:gz", encoding="utf-8") as release:
            if set(release.getnames()) != names:
                raise ValueError("部署包文件清单校验失败")
        os.replace(archive, out)
    finally:
        archive.unlink(missing_ok=True)
    return len(names)


def release_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", nargs="?", type=Path, default=ROOT.parent / f"{ARCHIVE_ROOT}-deploy.tar.gz")
    args = parser.parse_args()
    count = build(args.out)
    print(f"打包完成：{args.out}（{count} 个文件）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
