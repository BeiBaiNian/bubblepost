"""Build the PG-compatible rollback archive from the pinned Git revision and its receipt backport."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

from build_package import ROOT


BASELINE = "2436e5e004e50a53140484a8442940335b5f52af"
BACKPORT = (
    "bubblepost_pet/article_dependencies.py", "bubblepost_pet/inbox.py",
    "bubblepost_pet/pg_store.py", "bubblepost_pet/pg_tls.py", "bubblepost_pet/pg_migrate.py",
    "bubblepost_pet/store.py", "bubblepost_pet/config.py", "bubblepost_pet/content_auth.py",
    "bubblepost_pet/qq_credentials.py", "bubblepost_pet/qq_password.py",
    ".dockerignore", ".env.example", "docker-compose.yml",
    "deploy/01_init.sql", "deploy/grants.sql", "deploy/compose.pg.yml", "deploy/compose.pg-host.yml",
    "deploy/compose.pg-service.yml", "deploy/pg-init/00-app-role.sh", "deploy/pg-init/02-grants.sh",
    "deploy/Dockerfile", "deploy/start.sh", "deploy/render_config.py", "deploy/restore_wal.py",
    "deploy/wizard.sh", "deploy/setup_wizard.py", "deploy/compose.pg-setup.yml",
    "tools/build_package.py", "tools/smoke_build.py",
)


def build_fallback(out: Path):
    with tempfile.TemporaryDirectory(prefix="bp-pg-fallback-") as tmp:
        stage = Path(tmp).resolve()
        assert stage.parent == Path(tempfile.gettempdir()).resolve() and stage.name.startswith("bp-pg-fallback-")
        baseline = stage / "base.tar"
        with baseline.open("wb") as output:
            subprocess.run(["git", "archive", "--format=tar", BASELINE], cwd=ROOT, stdout=output, check=True)
        project = stage / "source"
        project.mkdir()
        with tarfile.open(baseline, "r") as archive:
            for member in archive:
                if member.isdir():
                    continue
                # 基线的四份依赖保留原版本，按当前 Dockerfile 和发布包的目录放置。
                name = member.name
                manifest = name.startswith("requirements-") and name.endswith(".txt") and "/" not in name
                if manifest:
                    name = "requirements/" + name.removeprefix("requirements-")
                target = (project / name).resolve()
                if not member.isfile() or not target.is_relative_to(project):
                    raise ValueError("回退基线含不支持的归档路径")
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("wb") as output:
                    if manifest:
                        output.write(source.read().replace(b"-r requirements-", b"-r "))
                    elif name in ("README.md", "bubblepost_pet/__main__.py", "bubblepost_pet/article_encoder.py"):
                        output.write(source.read().replace(b"requirements-", b"requirements/"))
                    else:
                        shutil.copyfileobj(source, output)
        for path in BACKPORT:
            (project / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, project / path)
        entry = project / "bubblepost_pet" / "__main__.py"
        code = entry.read_text(encoding="utf-8")
        old = "PgStore(cfg.pg_dsn, cfg.pg_keyring_file, **options)"
        assert code.count(old) == 1
        entry.write_text(code.replace(old, "PgStore(cfg.pg_dsn, cfg.pg_keyring_file, ca_file=cfg.pg_ca_file, **options)"),
                         encoding="utf-8", newline="\n")
        service = project / "bubblepost_pet" / "content_service.py"
        code = service.read_text(encoding="utf-8")
        start = code.index('        if cfg.article_model_dir and "article_index"')
        end = code.index("        self.auth = ContentAuthService", start)
        assert code[:start].endswith("        self.article_index = None\n")
        service.write_text(code[:start] + code[end:], encoding="utf-8", newline="\n")
        readme = project / "README.md"
        label = ("# PostgreSQL 兼容回退包\n\n"
                 "基于 `2436e5e`，包含当前 PG 回执和原文版本校验。使用同一 PG、密钥和业务卷。"
                 "此包始终使用授权标题和原文关键词查询。以下为基线版本使用说明。\n\n")
        readme.write_text(label + readme.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        subprocess.run([sys.executable, "-B", str(project / "tools" / "build_package.py"),
                        str(out.resolve()), "--no-bump"], cwd=project, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    build_fallback(parser.parse_args().out)
