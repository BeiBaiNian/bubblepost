"""PostgreSQL restore_command helper for an archive directory on Windows or Linux."""
import os
from pathlib import Path
import shutil
import sys
import tempfile


def restore(directory, name, destination):
    if Path(name).name != name:
        raise ValueError("WAL 文件名无效")
    source = Path(directory) / name
    if not source.is_file():
        return 1  # PostgreSQL also requests timeline history files that may not exist.
    target = Path(destination)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        with source.open("rb") as src, temporary.open("wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(restore(*sys.argv[1:]))
