"""由 smoke_deploy 调用。所有配置、凭据、命令和终端回答均与部署环境隔离。"""
from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from unittest.mock import patch

from deploy import setup_wizard as setup


class Commands:
    """记录命令参数，模拟全新、已登记、有数据三种 PG。"""
    def __init__(self):
        self.calls = []
        self.status = "ready"
        self.passwords = ("a1" * 32, "b2" * 32)
        self.uid = getattr(os, "getuid", lambda: 999)()
        self.gid = getattr(os, "getgid", lambda: 999)()
        self.uid = self.uid or 999
        self.gid = self.gid or 999

    def __call__(self, args, **kwargs):
        self.calls.append(" ".join(map(str, args)))
        result, output = 0, b"fixture-private-output"
        if args[0] == "openssl":
            assert args == ["openssl", "rand", "-hex", "32"] and kwargs["capture_output"]
            output = self.passwords[sum(c.startswith("openssl") for c in self.calls) - 1].encode()
        elif args[:2] == ["docker", "run"]:
            output = f"uid={self.uid}(postgres) gid={self.gid}(postgres)".encode()
        elif args[:2] == ["docker", "compose"]:
            if "check-empty" in args:
                result = int(self.status != "empty")
            elif "check" in args:
                result = int(self.status != "ready")
            elif "init" in args:
                assert self.status == "empty" and "BP_SETUP_CONFIRM_INIT=YES" in args
                assert any(str(p).endswith(":/run/bubblepost-pg/init-credential:ro") for p in args)
                self.status = "ready"
                output = b"2/4 pg_migrate import\n3/4 pg_migrate verify\n"
        else:
            raise AssertionError("意外的外部命令")
        return subprocess.CompletedProcess(args, result, output, b"fixture-private-error")


def wizard_checks(root, check):
    scripts = ("deploy/start.sh", "deploy/wizard.sh", "deploy/pg-init/00-app-role.sh")
    bash = shutil.which("bash")
    check("向导、统一启动与建库脚本通过 bash -n", bool(bash) and all(
        subprocess.run([bash, "-n", name], cwd=setup.ROOT, capture_output=True).returncode == 0 for name in scripts))
    flags = ("--dry-run", "--reconfigure", "--init-pg", "--non-interactive")
    if bash:
        help_text = subprocess.run([bash, "deploy/start.sh", "--help"], cwd=setup.ROOT,
                                   capture_output=True, timeout=15, check=True).stdout.decode("utf-8")
        check("Bash 入口公开全部向导参数", all(flag in help_text for flag in flags))
        # 实际启动脚本只在临时项目中执行，预演不得创建 .env、__pycache__ 或数据目录。
        shell_root = root / "bash-entry"
        for name in ("deploy/start.sh", "deploy/wizard.sh", "deploy/setup_wizard.py",
                     "deploy/render_config.py", "bubblepost_pet/__init__.py", "bubblepost_pet/config.py"):
            target = shell_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(setup.ROOT / name, target)
        inputs = root / "answers"
        inputs.write_text("\n")
        before = set(shell_root.rglob("*"))
        shell_env = dict(os.environ, BP_SETUP_DRY_RUN="1", BP_SETUP_TEST_MODE="1",
                         BP_SETUP_TEST_ANSWERS=str(inputs))
        preview = subprocess.run([bash, "deploy/start.sh"], cwd=shell_root, env=shell_env,
                                 input=b"postgres\n", capture_output=True, timeout=15)
        blocked = subprocess.run([bash, "deploy/start.sh", "--non-interactive"], cwd=shell_root, env=shell_env,
                                 input=b"sqlite\ny\n", capture_output=True, timeout=15)
        check("真实启动入口不使用管道答案，预演不创建任何文件", preview.returncode == 0
              and b"BP_STORAGE_BACKEND=sqlite" in preview.stdout and b"docker compose" in preview.stdout
              and blocked.returncode != 0 and b"BP_STORAGE_BACKEND" in blocked.stderr
              and before == set(shell_root.rglob("*")))
    docs = [(setup.ROOT / name).read_text(encoding="utf-8") for name in ("README.md", ".env.example")]
    check("README 和 .env.example 与向导参数及配置键同步", all(
        all(word in doc for word in (*flags, "BP_SETUP_NONINTERACTIVE", "BP_SETUP_CONFIRM_INIT=YES",
                                    "deploy/start.sh", "deploy/wizard.sh", setup.BACKEND, setup.NETWORK,
                                    setup.SECRETS, setup.DATA)) for doc in docs))

    project = root / "wizard"
    project.mkdir()
    env_path = project / ".env"
    answers_path = root / "wizard-answers"
    folder = root / "pg secrets"
    folder.mkdir()
    data = root / "pgdata"
    fake = Commands()
    pair = {"BP_SETUP_TEST_ANSWERS": str(answers_path), "BP_SETUP_TEST_MODE": "1"}
    fixture = "fixture-private"
    tokens = b"ADMIN_TOKEN=fixture-private-admin\r\nONEBOT_TOKEN=fixture-private-ob\r\nNAPCAT_WEBUI_TOKEN=fixture-private-ui\r\n"

    def run(*flags, answers=None, docker=True, openssl=True, success=True, **env):
        fake.calls.clear()
        if answers is not None:
            answers_path.write_text(answers, encoding="utf-8")
            env.update(pair)
        tools = {"docker": docker, "openssl": openssl}
        output = StringIO()
        owner = setup.APP_USER
        if getattr(os, "getuid", lambda: 0)() != 0:
            owner = (os.getuid(), os.getgid())
        with patch.object(setup, "ROOT", project), patch.object(setup, "ENV", env_path), \
                patch.object(setup, "APP_USER", owner), patch.object(sys, "argv", ["wizard", *flags]), \
                patch.object(sys, "stdin", StringIO("YES\n")), patch.dict(os.environ, env, clear=True), \
                patch.object(shutil, "which", side_effect=lambda name: name if tools.get(name) else None), \
                patch.object(subprocess, "run", side_effect=fake), redirect_stdout(output):
            try:
                setup.main()
                ok = True
            except setup.SetupError as error:
                print(str(error))
                ok = False
        result = output.getvalue()
        assert not any(secret in result + str(fake.calls) for secret in (*fake.passwords, fixture)), "凭据泄露"
        if ok != success:
            raise AssertionError((flags, result[-500:]))
        return result

    # 非交互与测试开关。即使 stdin 中有 YES，也不能成为答案。
    env_path.write_bytes(b"BP_STORAGE_BACKEND=postgres\n")
    for partial in ({"BP_SETUP_TEST_MODE": "1"}, {"BP_SETUP_TEST_ANSWERS": str(answers_path)},
                    {**pair, "BP_SETUP_NONINTERACTIVE": "1"}):
        message = run("--start", success=False, **partial)
        assert all(key in message for key in (setup.NETWORK, setup.SECRETS)) and not fake.calls
    check("缺项一次列出，测试变量单独使用及管道输入均不能开启问答", True)

    for name in (*setup.APP_FILES, "dsn-migrate"):
        (folder / name).write_text(fixture, encoding="utf-8")
        (folder / name).chmod(0o444)
    original = b"\xef\xbb\xbf# existing\r\n\r\n" + tokens + b"export CUSTOM='unchanged' # keep"
    env_path.write_bytes(original)
    run(answers=f"postgres\nhost\n{folder}\nn\n", success=False)
    assert env_path.read_bytes() == original and not list(project.glob(".env.bak.*"))
    run(answers=f"postgres\nhost\n{folder}\ny\n")
    host = env_path.read_bytes()
    backups = list(project.glob(".env.bak.*"))
    check("取消不写入，host 确认后只增管理键并逐字节备份", host.startswith(original)
          and len(backups) == 1 and backups[0].read_bytes() == original
          and len(host[len(original):].strip().splitlines()) == 3 and b"BP_PG_NETWORK=host" in host
          and (os.name == "nt" or stat.S_IMODE(backups[0].stat().st_mode) == 0o600))
    run("--start", "--non-interactive", "bubblepost")
    check("完整 host 配置不提问，先预检、后启动并保留 Compose 参数", len(fake.calls) == 3
          and "compose.pg-host.yml" in fake.calls[0] and fake.calls[1].endswith("pg_migrate check")
          and "docker-compose.yml" in fake.calls[2] and fake.calls[2].endswith("up -d --no-build bubblepost")
          and env_path.read_bytes() == host)
    run(answers="\nexternal\n\ny\n", BP_SETUP_RECONFIGURE="1")
    run("--start", answers="")
    check("external 复用现有路径，不叠加 host 或 service", all("compose.pg-" not in c.replace(
        "compose.pg-setup.yml", "") for c in fake.calls) and b"BP_PG_NETWORK=external" in env_path.read_bytes())

    fake.status = "empty"
    for answer in ("\n", "y\n", "yes\n", " YES\n", "YES \n"):
        run("--init-pg", answers=answer, success=False, BP_SETUP_CONFIRM_INIT="YES")
        assert fake.status == "empty" and not any("pg_migrate init" in call for call in fake.calls)
    run("--init-pg", "--yes", success=False)
    run("--start", "--non-interactive", BP_SETUP_CONFIRM_INIT="YES", success=False)
    assert fake.status == "empty"
    run("--init-pg", "--non-interactive", success=False)
    run("--init-pg", answers="YES\n../outside\n", success=False)
    check("只接受精确 YES，禁止 --yes、非显式 CI 初始化和越界凭据文件", fake.status == "empty")
    message = run("--init-pg", answers="YES\n\n")
    check("首次初始化只读挂载迁移凭据，导入、验证后重跑预检，不启动应用",
          fake.status == "ready" and "pg_migrate import" in message and "pg_migrate verify" in message
          and "dsn-migrate" in fake.calls[-2] and fake.calls[-1].endswith("pg_migrate check")
          and not any(" up " in c for c in fake.calls))
    for fake.status in ("ready", "busy"):
        run("--init-pg", answers="", success=False)
        assert fake.calls[-1].endswith("check-empty")
    check("已登记和非空库均在确认和导入之前退出", True)
    fake.status = "empty"
    run("--start", answers="YES\n\n")
    check("日常预检发现空库时可引导登记，完成后等待单独启动",
          fake.calls[1].endswith("pg_migrate check") and fake.calls[2].endswith("pg_migrate check-empty")
          and fake.status == "ready" and fake.calls[-1].endswith("pg_migrate check"))

    server = root / "service"
    server.mkdir()
    for name in ("keyring.json", "ca.pem", "server.crt", "server.key"):
        (server / name).write_text(fixture, encoding="utf-8")
        (server / name).chmod(0o444)
    choices = f"postgres\nservice\n{server}\n{data}\nA\n"
    env_path.write_bytes(original)
    data.mkdir(mode=0o700)
    old = data / "PG_VERSION"
    old.write_text("16")
    refused = run(answers=choices, success=False)
    check("已有数据目录禁止 A，原凭据与 .env 不变", "非空" in refused and env_path.read_bytes() == original
          and not (server / "dsn").exists() and old.read_text() == "16")
    old.unlink()
    before = set(root.rglob("*"))
    message = run("--start", "--dry-run", answers=choices)
    check("dry-run 预演文件、配置和命令，不调用 Docker 或 openssl，不写文件",
          not fake.calls and before == set(root.rglob("*")) and env_path.read_bytes() == original
          and all(s in message for s in (*setup.GENERATED, "BP_PG_NETWORK=service", "docker compose",
                                         "deploy/compose.pg-service.yml", "pg_migrate check")))
    check("没有 openssl 时提示改用 B", "使用 B" in run(answers=choices, openssl=False, success=False))
    partial = server / "app-password"
    partial.write_text(fixture)
    blocked = run(answers=choices, success=False)
    check("已有部分凭据时拒绝 A，不生成、不改原密钥", "禁止覆盖" in blocked
          and partial.read_text() == fixture and not (server / "dsn").exists()
          and env_path.read_bytes() == original)
    partial.unlink()
    data.rmdir()
    run(answers=choices + "y\n")
    dsn = (server / "dsn").read_text()
    check("service A 密码和配套 dsn 保密、权限和 TLS 匹配",
          f"password={fake.passwords[1]} " in dsn and "user=bubblepost_app" in dsn
          and "sslmode=verify-full sslrootcert=/run/bubblepost-pg/ca.pem" in dsn
          and all((server / name).read_text().strip() == secret for name, secret in zip(setup.GENERATED, fake.passwords))
          and all(secret.encode() not in env_path.read_bytes() for secret in fake.passwords)
          and (os.name == "nt" or all(stat.S_IMODE((server / name).stat().st_mode) == 0o400
                                      for name in setup.GENERATED)))
    old.write_text("16")
    fake.status = "empty"
    run("--non-interactive", BP_SETUP_INIT_PG="1", BP_SETUP_CONFIRM_INIT="YES")
    check("service 首次登记只在临时容器使用超级用户密码文件", fake.status == "ready"
          and "postgres-superuser-password" in fake.calls[-2] and fake.calls[-2].endswith("--service"))
    run("--start", "--non-interactive")
    check("已有 service 集群沿用原目录、凭据和镜像预检", any("up -d --wait postgres" in c for c in fake.calls)
          and fake.calls[-1].endswith("up -d --no-build") and (server / "dsn").read_text() == dsn)

    manual = root / "manual"
    manual.mkdir()
    env_path.write_bytes(original)
    manual_answers = f"postgres\nservice\n{manual}\n{root / 'manual-data'}\nB\n\ny\n"
    original_ask = setup.Wizard.ask

    def supply(wizard, text, default=""):
        if "重新检查" in text:
            for name in setup.APP_FILES + setup.PG_FILES:
                (manual / name).write_text(fixture)
                (manual / name).chmod(0o444)
        return original_ask(wizard, text, default)

    with patch.object(setup.Wizard, "ask", supply):
        message = run(answers=manual_answers)
    check("service B 显示清单，回车重新检查用户放置的文件", "0400" in message and "10001" in message
          and all(name in message for name in setup.PG_FILES) and not any("openssl" in call for call in fake.calls))

    env_path.unlink()
    message = run("--start", answers="\ny\n", docker=False)
    before = set(root.rglob("*"))
    refused = run("--init-pg", docker=False, success=False)
    check("没有 Docker 可配置 SQLite，--init-pg 拒绝且不写入",
          env_path.read_text().strip() == "BP_STORAGE_BACKEND=sqlite" and "启动前需要 Docker" in message
          and "需要 Docker" in refused and before == set(root.rglob("*")) and not fake.calls)
    run("--start", answers="y\n")
    run("--start", "--non-interactive")
    check("SQLite 令牌只生成一次，日常启动不提问", len(fake.calls) == 1
          and fake.calls[0].endswith("up -d --build") and "TOKEN" not in env_path.read_text()
          and (project / "data/secrets/admin-token").is_file())
