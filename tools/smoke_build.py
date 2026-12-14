"""部署包版本递增的离线测试：在临时副本中构建，绝不修改真实版本。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="bubblepost-build-test-") as tmp:
        return run_checks(Path(tmp))


def run_checks(tmp: Path) -> int:
    project = tmp / "project"
    (project / "tools").mkdir(parents=True)
    (project / "bubblepost_pet").mkdir()
    (project / "docs").mkdir()
    (project / "deploy").mkdir()
    (project / "requirements").mkdir()
    shutil.copy2(ROOT / "tools" / "build_package.py", project / "tools" / "build_package.py")
    for name in (
        ".dockerignore", ".env.example", "README.md", "docs/family.example.md", "LICENSE",
        "requirements/auth.txt", "requirements/qq.txt", "requirements/pg.txt", "requirements/rag.txt",
        "docker-compose.yml", "deploy/01_init.sql", "deploy/grants.sql", "deploy/compose.pg.yml",
        "deploy/compose.pg-host.yml", "deploy/compose.pg-service.yml", "deploy/compose.pg-setup.yml",
        "deploy/start.sh", "deploy/wizard.sh", "deploy/setup_wizard.py", "deploy/render_config.py",
    ):
        shutil.copy2(ROOT / name, project / name)
    (project / "docs" / "local-only.md").write_text("Local test fixture.\n", encoding="utf-8")
    (project / "deploy" / "private-dump.sql").write_text("-- test fixture\n", encoding="utf-8")
    (project / "requirements" / "local.txt").write_text("# Local test fixture\n", encoding="utf-8")
    version_file = project / "bubblepost_pet" / "__init__.py"
    version_file.write_text('__version__ = "0.1.0"\n', encoding="utf-8", newline="\n")
    script = project / "tools" / "build_package.py"
    checks: list[tuple[str, bool, str]] = []

    def run(out: Path, no_bump: bool = False) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, str(script), str(out)]
        if no_bump:
            cmd.append("--no-bump")
        return subprocess.run(
            cmd, cwd=project, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )

    def packaged_version(archive: Path) -> str:
        with tarfile.open(archive, "r:gz") as tar:
            data = tar.extractfile("bubblepost-pet/bubblepost_pet/__init__.py")
            return data.read().decode("utf-8").strip() if data else ""

    first = project / "dist" / "first.tar.gz"
    result = run(first)
    checks.append(("首次正式打包成功", result.returncode == 0, result.stderr[-200:]))
    with tarfile.open(first, "r:gz") as archive:
        checks.append(("部署包保留向导和独立 PG 预检配置", all(
            f"bubblepost-pet/deploy/{name}" in archive.getnames() for name in
            ("start.sh", "wizard.sh", "setup_wizard.py", "compose.pg-setup.yml", "render_config.py"))))
        checks.append(("部署包保留 Docker 构建排除规则",
                       archive.extractfile("bubblepost-pet/.dockerignore").read() == (ROOT / ".dockerignore").read_bytes()))
        markdown = {name for name in archive.getnames() if name.lower().endswith(".md")}
        sql = {name for name in archive.getnames() if name.lower().endswith(".sql")}
        manifests = {name for name in archive.getnames() if name.startswith("bubblepost-pet/requirements")}
        build_info = json.load(archive.extractfile("bubblepost-pet/BUILD-INFO.json"))
    checks.append(("部署包只收录四份功能依赖清单", manifests == {
        f"bubblepost-pet/requirements/{group}.txt" for group in ("auth", "pg", "qq", "rag")
    }))
    checks.append(("部署包只含公开的初始化和授权 SQL", sql == {
        "bubblepost-pet/deploy/01_init.sql", "bubblepost-pet/deploy/grants.sql",
    }))
    checks.append(("部署包只含公开 Markdown", markdown == {
        "bubblepost-pet/README.md", "bubblepost-pet/docs/family.example.md",
    }))
    checks.append(("首包使用0.1.0", packaged_version(first) == '__version__ = "0.1.0"'))
    checks.append(("没有 Git 的源码包不推测提交号或工作区状态", build_info == {
        "version": "0.1.0", "source_commit": None, "dirty": None,
    }))
    checks.append(("成功后源码进入0.1.1", '0.1.1' in version_file.read_text(encoding="utf-8")))

    second = project / "dist" / "second.tar.gz"
    result = run(second)
    checks.append(("第二次正式打包成功", result.returncode == 0, result.stderr[-200:]))
    checks.append(("第二包使用0.1.1", packaged_version(second) == '__version__ = "0.1.1"'))
    checks.append(("第二次后进入0.1.2", '0.1.2' in version_file.read_text(encoding="utf-8")))

    checked = project / "dist" / "checked.tar.gz"
    result = run(checked, no_bump=True)
    checks.append(("CI校验打包成功", result.returncode == 0, result.stderr[-200:]))
    checks.append(("--no-bump不递增", '0.1.2' in version_file.read_text(encoding="utf-8")))
    checks.append(("校验包使用0.1.2", packaged_version(checked) == '__version__ = "0.1.2"'))
    repeat = project / "dist" / "repeat.tar.gz"
    result = run(repeat, no_bump=True)
    checks.append(("相同源码的部署包字节一致", result.returncode == 0 and repeat.read_bytes() == checked.read_bytes()))

    blocked = project / "blocked-target"
    blocked.mkdir()
    result = run(blocked)
    checks.append(("发布替换失败返回错误", result.returncode != 0))
    checks.append(("失败打包不虚增版本", '0.1.2' in version_file.read_text(encoding="utf-8")))

    version_file.write_text("not-a-version\n", encoding="utf-8")
    invalid = project / "dist" / "invalid.tar.gz"
    result = run(invalid)
    checks.append(("非法版本拒绝打包", result.returncode != 0))
    checks.append(("非法版本文件不被改写", version_file.read_text(encoding="utf-8") == "not-a-version\n"))

    ok_all = True
    for entry in checks:
        name, ok = entry[0], entry[1]
        note = entry[2] if len(entry) > 2 else ""
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(checks)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
