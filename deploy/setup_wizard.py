"""Compose 入口的交互与文件操作。仅从控制终端读取选项，不读取口令。"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from datetime import datetime
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bubblepost_pet.config import parse_env_line
from deploy.render_config import TOKEN_FILES, _write_private, render

BACKEND = "BP_STORAGE_BACKEND"
NETWORK = "BP_PG_NETWORK"
SECRETS = "BP_PG_SECRETS_DIR"
DATA = "BP_PG_SERVICE_DATA_DIR"
APP_FILES = ("dsn", "keyring.json", "ca.pem")
PG_FILES = ("server.crt", "server.key", "postgres-superuser-password", "app-password")
GENERATED = ("postgres-superuser-password", "app-password", "dsn")
APP_USER = (10001, 10001)
ENV = ROOT / ".env"


class SetupError(Exception):
    pass


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--start", action="store_true", help=argparse.SUPPRESS)
    for flag, help_text in (
        ("non-interactive", "禁止提问，缺配置时退出"),
        ("reconfigure", "重新选择配置，沿用当前值作为默认值"),
        ("init-pg", "仅对全新 PG 导入空快照，需要 YES 确认"),
        ("dry-run", "预演配置差异、文件操作和 Docker 命令"),
    ):
        env = "BP_SETUP_" + ("NONINTERACTIVE" if flag == "non-interactive" else flag.upper().replace("-", "_"))
        parser.add_argument("--" + flag, action="store_true", default=os.getenv(env) == "1",
                            help=f"{help_text}（{env}=1）")
    args, rest = parser.parse_known_args()
    if any(arg.split("=", 1)[0] == "--yes" for arg in rest):
        raise SetupError("不支持 --yes，首次初始化需要大写 YES")
    if args.init_pg and args.reconfigure:
        raise SetupError("--init-pg 只做首次初始化，请先单独完成配置")
    if rest and (not args.start or args.init_pg):
        raise SetupError("向导参数无效，请使用 --help 查看")
    args.up = rest
    return args


def terminal(args):
    if args.non_interactive:
        return nullcontext(None)
    answers = os.getenv("BP_SETUP_TEST_ANSWERS")
    if os.getenv("BP_SETUP_TEST_MODE") == "1" and answers:
        return open(answers, encoding="utf-8-sig")
    return nullcontext(sys.stdin if os.getenv("BP_WIZARD_TTY") == "1" else None)


def absolute(value, key):
    # 配置按同一字面路径交给 Compose、.env 和文件系统，禁用变量插值和挂载选项。
    path = Path(value)
    if (not path.is_absolute() or path == Path(path.anchor) or ":" in value[len(path.drive):]
            or any(c in value for c in "\0\r\n$'\"=") or not value.isprintable()):
        raise SetupError(f"{key} 需要独立目录的绝对路径，请勿输入连接串或密码")
    return path.resolve()


def present(path):
    return path.is_file() and path.stat().st_size > 0


def check_empty_dir(path):
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise SetupError("service 新集群只接受新目录或空目录。数据目录非空时禁止生成密码或重新配置，"
                         "已有集群请保留原配置和凭据，直接运行 start.sh")


def separate(left, right):
    if left.is_relative_to(right) or right.is_relative_to(left):
        raise SetupError("应用数据、PG 密钥和 PG 数据需要相互独立的目录，请核对挂载路径")


def update_env(original, changes):
    """只替换最后一次有效赋值，保留 BOM、其他行、行尾及原文件备份。"""
    content = original.decode("utf-8-sig")
    lines = content.splitlines(keepends=True)
    indexes = {item[0]: i for i, line in enumerate(lines) if (item := parse_env_line(line))}
    newline = "\r\n" if "\r\n" in content else "\n"
    for key, value in changes.items():
        quoted = "'" + value + "'" if " " in value or "#" in value else value
        raw = key + "=" + quoted
        if key in indexes:
            i = indexes[key]
            lines[i] = raw + lines[i][len(lines[i].rstrip("\r\n")):]
        else:
            if lines and not lines[-1].endswith(("\r", "\n")):
                lines.append(newline)
            lines.append(raw + newline)
    return ("\ufeff" if original.startswith(b"\xef\xbb\xbf") else "") + "".join(lines)


def private_create(path, data, mode):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), mode)
    with os.fdopen(fd, "wb") as stream:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def generate(folder, pg_user):
    def password():
        result = subprocess.run(["openssl", "rand", "-hex", "32"], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=15)
        value = result.stdout.strip()
        if result.returncode or not re.fullmatch(b"[a-fA-F0-9]{64}", value):
            raise SetupError("openssl rand 生成失败，请检查安装或使用 B")
        return value

    admin, app = password(), password()
    if admin == app:
        raise SetupError("openssl rand 两次结果相同，已中止")
    dsn = (b"host=postgres port=5432 dbname=bubblepost user=bubblepost_app password=" + app
           + b" sslmode=verify-full sslrootcert=/run/bubblepost-pg/ca.pem")
    for name, data in zip(GENERATED, (admin, app, dsn)):
        path = folder / name
        private_create(path, data + b"\n", 0o400)
        owner = APP_USER if name == "dsn" else pg_user
        if os.name != "nt" and owner:
            try:
                os.chown(path, *owner)
            except PermissionError:
                pass  # 下方按实际读取者统一报告修复命令。
        if not present(path):
            raise SetupError(f"生成的文件为空，请核对 {path}")
        print(f"已生成 {path}")
    print("请离线备份凭据和 keyring.json。")


def readable(path, user):
    uid, gid = user
    info = path.stat()
    if info.st_uid == uid:
        return bool(info.st_mode & stat.S_IRUSR)
    if shutil.which("getfacl"):
        acl = subprocess.run(["getfacl", "-cn", "--", str(path)], capture_output=True, text=True)
        if not acl.returncode:
            entries = acl.stdout.splitlines()
            match = next((s for s in entries if s.startswith(f"user:{uid}:")), None)
            if match:
                return match.split(":")[2].startswith("r") and bool(info.st_mode & stat.S_IRGRP)
    return bool(info.st_mode & (stat.S_IRGRP if info.st_gid == gid else stat.S_IROTH))


def permissions(folder, files, pg_user, data):
    if os.name == "nt":
        print("Windows 上请在部署服务器核对文件属主、ACL 和权限。")
        return
    fixes = []
    for name in files:
        uid, gid = APP_USER if name in APP_FILES else pg_user
        path = folder / name
        # 服务入口以 root 复制 TLS 文件，然后以 postgres 身份读取容器内的私有副本。
        if name in ("server.crt", "server.key") and path.stat().st_uid == 0 and path.stat().st_mode & stat.S_IRUSR:
            continue
        if not readable(path, (uid, gid)):
            quoted = shlex.quote(str(path))
            fixes.append(f"chown {uid}:{gid} {quoted} && chmod 0400 {quoted}")
    if data and data.is_dir():
        info = data.stat()
        if (info.st_uid, info.st_gid) != pg_user or stat.S_IMODE(info.st_mode) != 0o700:
            quoted = shlex.quote(str(data))
            fixes.append(f"chown {pg_user[0]}:{pg_user[1]} {quoted} && chmod 0700 {quoted}")
    if fixes:
        raise SetupError("请按实际读取者调整属主和权限，文件也可授权只读 ACL，然后重试\n" + "\n".join(fixes))


class Wizard:
    def __init__(self, args, tty):
        self.args = args
        self.tty = tty
        self.docker = shutil.which("docker")
        self.original = ENV.read_bytes() if ENV.exists() else None
        self.settings = dict(item for line in (self.original or b"").decode("utf-8-sig").splitlines()
                             if (item := parse_env_line(line)))
        self.changes = {}
        self.mode = ""
        self.folder = self.data = self.pg_user = None
        self.files = ()
        self.create = False
        self.generate_tokens = False

    def ask(self, text, default=""):
        if not self.tty:
            raise SetupError("需要交互终端，请先完成配置")
        print(text + (f" [{default}]" if default else "") + " ", end="", flush=True)
        line = self.tty.readline()
        if not line:
            raise SetupError("未收到确认，已取消")
        return line.rstrip("\r\n") or default

    def value(self, key):
        return os.environ.get(key, self.settings.get(key, "")).strip()

    def field(self, key, label, default, choices=()):
        value = self.value(key)
        if choices:
            value = value.lower()
            if key == BACKEND and value in ("pg", "postgresql"):
                value = "postgres"
            if value and value not in choices:
                raise SetupError(f"{key} 必须为 " + " / ".join(choices))
        elif value:
            absolute(value, key)
        if not value or self.args.reconfigure:
            result = self.ask(label, value or default).strip()
            if choices:
                result = result.lower()
                if result not in choices:
                    raise SetupError(f"{key} 必须为 " + " / ".join(choices))
            else:
                result = absolute(result, key).as_posix()
            if key in os.environ and result != value:
                raise SetupError(f"环境变量 {key} 会覆盖 .env，请先取消或更新该变量")
            value = self.changes[key] = result
        return value

    def missing(self):
        required = [BACKEND]
        if self.value(BACKEND).lower() in ("postgres", "postgresql", "pg"):
            required.extend((NETWORK, SECRETS))
            if self.value(NETWORK).lower() == "service":
                required.append(DATA)
        missing = [k for k in required if not self.value(k)]
        if missing and SECRETS in required and self.value(SECRETS):
            folder = absolute(self.value(SECRETS), SECRETS)
            files = APP_FILES + PG_FILES if DATA in required else APP_FILES
            missing += [name for name in files if not present(folder / name)]
        return missing

    def missing_tokens(self):
        folder = ROOT / (self.value("BP_DATA_DIR") or "data") / "secrets"
        return [name for key, name in TOKEN_FILES.items()
                if not (self.value(key) or self.value(key + "_FILE") or (folder / name).exists())]

    def configure(self):
        missing = self.missing()
        if missing and (not self.tty or self.args.init_pg):
            raise SetupError("缺少配置项 " + "、".join(missing) + "。请在终端运行 bash deploy/wizard.sh")
        if self.args.reconfigure and not self.tty:
            raise SetupError("--reconfigure 需要交互终端确认")
        backend = self.field(BACKEND, "数据库后端 sqlite（本地文件）或 postgres（需要 TLS 和密钥）",
                             "sqlite", ("sqlite", "postgres"))
        if backend == "postgres":
            self.postgres()
        elif self.args.init_pg:
            raise SetupError("--init-pg 仅适用于 BP_STORAGE_BACKEND=postgres")
        if self.changes or self.create or self.args.dry_run:
            self.summary()
        if self.args.dry_run:
            return
        if self.changes or self.create:
            if self.ask("确认以上配置并执行？[y/N]").strip().lower() not in ("y", "yes"):
                raise SetupError("未确认，已取消")
            self.generate_tokens = True
            self.save()
        if self.folder and self.docker:
            permissions(self.folder, self.files, self.pg_user, self.data)

    def postgres(self):
        self.mode = self.field(NETWORK, "连接方式\n  host 本机 PG，监听 Docker 网桥，DSN 与证书 SAN 使用 "
                               "host.docker.internal\n  service 由 Compose 启动 PG 16，需要空目录、密码文件和"
                               " SAN 含 postgres 的服务器证书\n  external 远端 PG，DSN 主机名必须与证书匹配\n请选择",
                               "host", ("host", "service", "external"))
        self.folder = absolute(self.field(SECRETS, "PG 密钥目录（绝对路径）", "/srv/bubblepost/secrets/pg"), SECRETS)
        app_data = (ROOT / (self.value("BP_DATA_DIR") or "data")).resolve()
        separate(self.folder, app_data)
        self.files = APP_FILES
        if self.mode == "service":
            self.files += PG_FILES
            self.data = absolute(self.field(DATA, "PG 数据目录（新集群必须为空）", "/srv/bubblepost/pgdata"), DATA)
            separate(self.folder, self.data)
            separate(self.data, app_data)
            if self.changes:
                check_empty_dir(self.data)
            if self.docker and not self.args.dry_run:
                result = subprocess.run(["docker", "run", "--rm", "postgres:16", "id", "postgres"],
                                        stdin=subprocess.DEVNULL, capture_output=True)
                match = re.search(rb"uid=(\d+).*?gid=(\d+)", result.stdout)
                if result.returncode or not match:
                    raise SetupError("无法确认 PG 用户，请检查 Docker 和 docker run --rm postgres:16 id postgres")
                self.pg_user = tuple(map(int, match.groups()))
        missing = [name for name in self.files if not present(self.folder / name)]
        if self.data and not self.data.is_dir() and not self.changes:
            missing.append(DATA)
        if not missing:
            return
        if not self.tty or self.args.init_pg:
            raise SetupError("缺少非空文件或目录 " + "、".join(missing))
        print(f"请在 {self.folder} 准备非空文件（建议 0400，或授予只读 ACL）")
        print("应用 UID 10001 读取 " + "、".join(APP_FILES))
        if self.data:
            owner = "%s:%s" % self.pg_user if self.pg_user else "以 docker run --rm postgres:16 id postgres 为准"
            print(f"PG 用户 {owner} 读取 " + "、".join(PG_FILES[2:]))
            print("服务启动时复制 server.crt、server.key，原件可由 root 持有。")
            if DATA in missing:
                raise SetupError("PG 数据目录不存在，请核对原挂载路径。新集群请用 --reconfigure")
            if any(name in missing for name in GENERATED):
                choice = self.ask("A 生成两份密码和配套 dsn（仅空目录） / B 自行放置文件", "B").strip().upper()
                if choice not in ("A", "B"):
                    raise SetupError("请选择 A 或 B")
                if choice == "A":
                    check_empty_dir(self.data)
                    if any(os.path.lexists(self.folder / name) for name in GENERATED):
                        raise SetupError("密码或 dsn 已存在，禁止覆盖，请用 B 补齐匹配的凭据")
                    if not shutil.which("openssl"):
                        raise SetupError("缺少 openssl，无法生成密码，请使用 B 自行放置文件")
                    self.create = True
                    missing = [name for name in missing if name not in GENERATED]
        if missing and not self.args.dry_run:
            self.ask("请放好 " + "、".join(missing) + " 后按回车重新检查")
            absent = [name for name in missing if not present(self.folder / name)]
            if absent:
                raise SetupError("仍缺少非空文件 " + "、".join(absent))

    def summary(self):
        print("预演（不写文件、不调用 Docker）" if self.args.dry_run else "配置摘要")
        if self.changes and self.original is not None:
            print("备份原文件至 .env.bak.<时间戳>")
        if not self.changes:
            print(".env 无改动")
        for key, value in self.changes.items():
            current = self.value(key)
            if current and value != current:
                print(f".env - {key}={current}")
            marker = " " if current == value else "+"
            print(f".env {marker} {key}={value}")
        if self.folder:
            for name in self.files:
                action = "生成" if self.create and name in GENERATED else "检查"
                print(action, self.folder / name)
        if self.data:
            print("检查 PG 数据目录（0700）", self.data)
        if self.args.start and not self.args.init_pg and (self.docker or self.args.dry_run):
            if tokens := self.missing_tokens():
                print("应用启动时由 render_config.py 生成令牌文件 " + "、".join(tokens))

    def save(self):
        if (ENV.read_bytes() if ENV.exists() else None) != self.original:
            raise SetupError(".env 在确认期间已更改，请重新运行")
        for name in self.files:
            path = self.folder / name
            if self.create and name in GENERATED:
                if os.path.lexists(path):
                    raise SetupError("已有同名凭据，禁止覆盖，请重新核对")
            elif not present(path):
                raise SetupError(f"缺少非空文件 {name}")
        if self.data and (self.changes or self.create):
            check_empty_dir(self.data)
            if not self.data.exists():
                self.data.mkdir(mode=0o700, parents=True)
                if self.pg_user and os.name != "nt":
                    try:
                        os.chown(self.data, *self.pg_user)
                    except PermissionError:
                        pass
        if self.create:
            check_empty_dir(self.data)
            generate(self.folder, self.pg_user)
        if self.changes:
            if self.original is not None:
                stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
                private_create(ROOT / (".env.bak." + stamp), self.original, 0o600)
            _write_private(ENV, update_env(self.original or b"", self.changes))
            print("已写入 .env")


class Deployment:
    """所有预演、预检和实际启动共用相同的 Compose 参数。"""
    def __init__(self, wizard):
        self.wizard = wizard
        self.args = wizard.args
        self.env = os.environ.copy()
        self.flags = []
        if wizard.mode:
            self.env[SECRETS] = wizard.folder.as_posix()
            self.flags += ["-f", "deploy/compose.pg.yml"]
            if wizard.mode == "host":
                self.flags += ["-f", "deploy/compose.pg-host.yml"]
            if wizard.mode == "service":
                self.env[DATA] = wizard.data.as_posix()
                self.flags += ["-f", "deploy/compose.pg-service.yml"]

    def compose(self, *args, app=False, check=True):
        base = "docker-compose.yml" if app else "deploy/compose.pg-setup.yml"
        command = ["docker", "compose", "--project-directory", str(ROOT), "-f", base, *self.flags, *args]
        if self.args.dry_run:
            print(shlex.join(command))
            return True
        # 不转发 Compose 警告、数据库异常和构建日志，避免回显 .env 或连接参数。
        initializing = "bubblepost_pet.pg_migrate" in args and "init" in args
        output = subprocess.PIPE if initializing else subprocess.DEVNULL
        result = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, env=self.env,
                                stdout=output, stderr=subprocess.DEVNULL)
        if initializing:
            for line in result.stdout.decode("utf-8", "replace").splitlines():
                if line in ("1/4 生成临时空 SQLite 快照", "2/4 pg_migrate import", "3/4 pg_migrate verify"):
                    print(line)
        if check and result.returncode:
            raise SetupError(f"Docker Compose {args[0]} 失败（退出码 {result.returncode}），已停止部署")
        return result.returncode == 0

    def migrate(self, action, *extra, options=()):
        return self.compose("run", "--rm", "--no-deps", "-T", *options,
                            "bubblepost", "python", "-m", "bubblepost_pet.pg_migrate",
                            action, *extra, check=False)

    def init_pg(self):
        w = self.wizard
        service = w.mode == "service"
        file = w.folder / ("postgres-superuser-password" if service else "dsn-migrate")
        if not self.args.dry_run:
            if w.tty:
                if w.ask("空库尚未登记密钥。执行一次性空快照初始化？请输入大写 YES，回车取消") != "YES":
                    raise SetupError("未确认，未执行首次初始化")
                if not service:
                    answer = w.ask("迁移角色的连接文件路径（仅限密钥目录，勿输入密码）", str(file))
                    file = w.folder / answer
            elif not (self.args.init_pg and os.getenv("BP_SETUP_CONFIRM_INIT") == "YES"):
                raise SetupError("新库需单独执行 bash deploy/start.sh --init-pg 并确认 YES")
            if file.is_symlink() or file.resolve().parent != w.folder or not present(file):
                raise SetupError("请在 PG 密钥目录放置非空迁移凭据文件，默认文件为 " + (
                    "postgres-superuser-password" if service else "dsn-migrate"))
        target = "/run/bubblepost-pg/init-credential"
        options = ("--user", "0:0", "-v", f"{file.as_posix()}:{target}:ro", "-e", "BP_SETUP_CONFIRM_INIT=YES")
        print("在一次性容器内生成临时空快照，使用迁移角色执行 pg_migrate import 和 pg_migrate verify。")
        extra = ("--service",) if service else ()
        if not self.migrate("init", target, *extra, options=options):
            raise SetupError("初始化未完成，请核对迁移凭据、目标数据库及导入状态，勿覆盖原密钥")
        print("4/4 用应用角色重新执行预检")
        if not self.migrate("check"):
            raise SetupError("导入后预检失败，请核对应用角色权限、TLS 和 keyring")
        if not self.args.dry_run:
            print("首次初始化完成。下一步请运行 bash deploy/start.sh 正式启动。")

    def preflight(self):
        if self.wizard.mode == "service":
            print("启动 PostgreSQL 16 并等待就绪")
            self.compose("up", "-d", "--wait", "postgres")
        print("构建应用镜像并检查 PG 连接、密钥和权限")
        self.compose("build", "bubblepost")
        if not self.args.init_pg:
            passed = self.migrate("check")
            if self.args.dry_run:
                print("仅当预检失败时检查空库，只有显式确认 YES 后才执行以下一次性初始化")
            elif passed:
                return True
        if not self.migrate("check-empty"):
            raise SetupError("PG 未通过空库检查，已停止。请核对连接、TLS、权限和表结构，"
                             "已有业务数据或 crypto_key 已登记任何密钥时禁止初始化")
        self.init_pg()
        if self.args.dry_run and not self.args.init_pg:
            print("正常预检通过时直接执行以下启动命令")
            return True
        return False

    def start(self):
        if self.wizard.mode and not self.preflight():
            return
        if not self.args.dry_run:
            w = self.wizard
            if not w.generate_tokens and (tokens := w.missing_tokens()):
                missing = "缺少令牌文件 " + "、".join(tokens)
                if not w.tty or w.ask(missing + "，由向导生成？[y/N]").strip().lower() not in ("y", "yes"):
                    raise SetupError(missing + "。请配置对应的 *_FILE，或在终端确认生成")
                w.generate_tokens = True
            config = render(ROOT, compose_env=self.env, generate=w.generate_tokens)
            data = Path(config["data_dir"])
            self.env["BP_DATA_DIR"] = str(data)
            if os.name != "nt" and shutil.which("chown"):
                subprocess.run(["chown", "10001:10001", data, *data.glob("*.db*")], stderr=subprocess.DEVNULL)
                subprocess.run(["chown", "-R", "10001:10001", data / "content-auth", data / "secrets",
                                data / "stickers"], stderr=subprocess.DEVNULL)
        print("启动 BubblePost 和 NapCat")
        self.compose("up", "-d", "--no-build" if self.wizard.mode else "--build", *self.args.up, app=True)


def run(args, tty):
    wizard = Wizard(args, tty)
    if args.init_pg and not args.dry_run:
        if not wizard.docker:
            raise SetupError("首次初始化需要 Docker")
        if not tty and os.getenv("BP_SETUP_CONFIRM_INIT") != "YES":
            raise SetupError("无人值守首次初始化需要 --init-pg 和 BP_SETUP_CONFIRM_INIT=YES")
    wizard.configure()
    if args.dry_run and wizard.data:
        print("docker run --rm postgres:16 id postgres")
    if not wizard.docker and not args.dry_run:
        print("启动前需要 Docker 和 Compose 插件，请在部署服务器核对权限后运行 bash deploy/start.sh")
        return
    if args.start or args.init_pg:
        Deployment(wizard).start()


def main():
    args = arguments()
    with terminal(args) as tty:
        run(args, tty)


if __name__ == "__main__":
    try:
        main()
    except SetupError as exc:
        sys.exit("配置错误：" + str(exc))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"部署已停止（{type(exc).__name__}），请核对配置文件、密钥路径和目录权限")
    except KeyboardInterrupt:
        sys.exit("已取消")
