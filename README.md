# 泡泡来信 · BubblePost

泡泡来信是一只住在聊天软件里的电子宠物鱼。它能聊天、按会话保存记忆、自己玩游戏、写日记和发送表情包。网页管理面板与 Android App 共用同一实例的数据，支持状态、额度、记忆、指令、人格和表情包管理。

仓库与部署目录使用 `bubblepost-pet`，Python 包使用 `bubblepost_pet`。面板项目名为「泡泡来信」，宠物昵称通过 `PET_NAME` 单独设置。

> **部署或迁移前先核对数据源。** 当前 Compose 使用 `./data:/app/data`；已有数据不会自动迁入新命名卷。面板显示空库时，先核对运行实例、挂载源、工作目录和实际数据库，不能上传本地 `data/` 覆盖服务器，也不能据此初始化或恢复旧库。

## 功能

- 换机器人账号仍是同一只宠物，数值和表情库共用。聊天历史、私密记忆和读过的文章按通道、机器人及具体会话取用。同一群号或联系人在不同机器人下各有自己的记录。
- 链接正文/字幕总结、长文分块、跨历史追问和异步完成通知。
- 内容原文/分块查看、标题/摘要/感想/正文编辑、会话绑定与投递记录管理。
- 本人站点授权、隔离浏览器扫码与人工验证、加密会话和授权后任务恢复。
- 白名单内自主阅读、内容归纳、主人私聊分享与每日汇总。
- 宠物数值、作息、主动行为、日记和自定义人格。
- OpenCode Go 本地与官方额度统计。
- 记忆管理页可按会话和类型筛选长期记忆，打开详情，也可分页查看对话历史和日记。首页和记忆页显示当前存储后端。桌面侧栏和手机页头可直接打开 QQ 通道。
- 在记忆页勾选记录，点「压缩记忆」核对范围与模型。也可选当前筛选的所有页。生成预览后可展开原文、跳过整组，再确认替换。草稿一小时内有效，期间来源被改动时须重新预览。
- Kotlin Android 客户端：安全连接、Keystore 凭据、同源 WebView、系统文件选择与 QQ 登录桥接。
- OneBot/NapCat、Telegram 与终端接入；NapCat 统一启动、面板扫码/快速登录和限频掉线恢复。

## 快速启动

需要 Python 3.10 或更高版本。终端聊天可直接启动。运行完整测试或在裸机使用 QQ 密码凭据时，先安装 `requirements-qq.txt` 中的加密依赖。以下命令在本文件所在目录执行。

```powershell
# Windows
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
python -m bubblepost_pet --selftest
python -m bubblepost_pet
```

Linux 或 macOS：

```sh
[ -e .env ] || cp .env.example .env
python3 -m bubblepost_pet --selftest
python3 -m bubblepost_pet
```

默认使用终端接入；API Key 留空时使用模拟回复。模型、OneBot、管理面板和行为配置均在 `.env` 设置，完整字段见 [.env.example](.env.example)。

`python -m bubblepost_pet --ask "问题"` 使用独立的终端会话。带链接时只处理这次提问的阅读通知。

本地管理面板示例：

```ini
ADMIN_ENABLED=true
ADMIN_HOST=127.0.0.1
ADMIN_PORT=5800
ADMIN_TOKEN=<自行生成的随机令牌>
```

打开 `http://127.0.0.1:5800/?token=<你的令牌>`。公网部署应使用 HTTPS 或 SSH 隧道，不要直接暴露 NapCat WebUI、扫码页面或 OneBot 管理接口。

### PostgreSQL 管理面板

常规服务和独立面板都读取 `BP_STORAGE_BACKEND`。默认值 `sqlite` 使用 `DB_PATH`。已有加密 PG 导入库时，保留上面的面板设置，在 `.env` 填写连接信息和与导入数据匹配的 keyring 路径。

```ini
BP_STORAGE_BACKEND=postgres
BP_PG_DSN_FILE=/path/to/postgres-dsn.txt
BP_PG_KEYRING_FILE=/path/to/keyring.json
```

DSN 文件内是一行 libpq 连接参数，如 `host=127.0.0.1 port=5432 dbname=bubblepost user=应用角色`。也可直接设置 `BP_PG_DSN`。连接远程 PG 时，用目标证书、主机名及 `sslmode=verify-full` 验证数据库身份。已有导入库沿用原 keyring。[初始化 SQL](deploy/01_init.sql) · [配置示例](.env.example)

```sh
python -m pip install -r requirements-pg.txt
python -m bubblepost_pet --panel-only
```

登录后，在「记忆管理」核对 PG 库名和 schema。旧记录标记为「待核对归属」时，管理员可以查看原文。核实机器人账号和原聊天对象后，在记忆详情或历史、日记列表逐条放行。该页面也可撤销放行。含已放行来源的记忆经过压缩后，可在合并记录的详情撤销。要运行聊天适配器和后台任务，使用 `python -m bubblepost_pet`。

已有导入库使用新版复核或语义检索前，请在该库执行一次随版本提供的增量 SQL，再重启应用。脚本会补建复核、索引和向量表，可以重复执行，原有业务数据和导入批次继续使用。以下命令读取当前 `psql` 连接配置，请先核对库名。[初始化与升级 SQL](deploy/01_init.sql)

```sh
psql -d bubblepost -v ON_ERROR_STOP=1 -f deploy/01_init.sql
```

### 从 SQLite 导入空 PG

1. 在旧实例执行 `python -m bubblepost_pet --ingress pause`，记下 `last_accepted`。等在途请求清零，核对消息和阅读回执，停止面板及后台写入。用 SQLite 的备份接口或 `sqlite3 旧库.db ".backup 'snapshot.db'"` 取得含已提交 WAL 的一致快照。持有一份只读副本。
2. 为该实例准备独立空 PG 数据库。首次创建密钥时，在受保护目录执行 `python -m bubblepost_pet.pg_migrate keygen /安全目录/keyring.json`。备份 keyring，在上述配置中指向它和目标 PG。已有密钥的实例使用其原件。迁移角色需能创建表结构并写入数据，应用运行时使用已授予业务表和序列权限的角色。
3. 运行以下命令。导入按批提交，数据和进度在同一事务中写入。中断后用同一快照和 keyring 重跑第一条。导入期间聊天服务暂停，成功后重复导入会返回已有批次。第二条在恢复业务写入前逐表解密对账，包括业务主键、字段值和自增序号。旧归属待核对项可在面板查看。

```sh
python -m bubblepost_pet.pg_migrate import /backup/snapshot.db
python -m bubblepost_pet.pg_migrate verify /backup/snapshot.db
```

切换容器时，在候选包和回退包解包目录各自构建镜像并记录不可变镜像 ID。候选镜像启用模型时构建参数为 `--build-arg WITH_ARTICLE_RAG=true`。两种镜像均从正式实例的同一 Compose 项目目录启动，以保留原有 `./data` 和 NapCat 卷。设置 `BP_PG_IMAGE` 指向已验镜像、`BP_PG_SECRETS_DIR` 指向已有的只读 `dsn` 与 `keyring.json` 所在目录。UID 10001 须能读取这两个文件。启用索引时设置容器内的 `BP_DEPLOY_MODEL_DIR`。[PG 容器配置](deploy/compose.pg.yml)

```sh
docker compose -f docker-compose.yml -f deploy/compose.pg.yml up -d --no-build --no-deps bubblepost
```

需要回退应用时，先停收并核对回执，将 `BP_PG_IMAGE` 改为兼容回退镜像，清空 `BP_DEPLOY_MODEL_DIR`，用同一命令替换应用。PG 已经受理的新消息仍由同一库和同一套密钥承接。确认旧写入端已停、未知回执已和 QQ 核对后再恢复接收。

## NapCat 统一启动与 QQ 登录

Windows 使用 NapCat.Shell 和官方 QQNT 时，先启动 NapCat，启用 OneBot HTTP 服务，并将事件上报地址指向 BubblePost 的监听端口。在 `.env` 中设置 `ADAPTER=onebot`，核对 `ONEBOT_API`、`ONEBOT_LISTEN_PORT` 和两端的 `ONEBOT_TOKEN`，然后运行 `python -m bubblepost_pet`。如需从面板管理 QQ 登录，再设置 `NAPCAT_MANAGED=true`、`NAPCAT_WEBUI_URL` 和 `NAPCAT_WEBUI_TOKEN_FILE`。字段示例见 [.env.example](.env.example)。

Linux 服务器使用统一 Compose：

```sh
# 首次及每次启动：渲染缺失密钥和内网配置，然后拉起两个服务
bash deploy/start.sh

# 重新渲染配置，并显式输出含管理 token 的本机地址（仅私有终端）
python3 deploy/render_config.py --show-panel-url

# 初始化完成后更新应用源码：重建镜像并启动
docker compose up -d --build bubblepost
```

NapCat WebUI 与 OneBot 不发布主机端口；管理面板默认仅绑定 `127.0.0.1`，公网访问应通过 HTTPS 反向代理。QQ 数据、NapCat 配置与 BubblePost 数据均持久化。`NAPCAT_IMAGE` 可指定 NapCat 镜像，生产环境应在验证后固定版本或 digest，不要盲目追随 `latest`。

应用容器工作目录是 `/app`。SQLite 模式的默认库位于 `/app/data/bubblepost-pet.db`。PG 模式使用容器可达的数据库地址，DSN 文件和 keyring 须挂载到配置指定的容器内路径，并允许应用用户读取。Compose 保留 `./data:/app/data` 用于个人资源和库外凭据。BubblePost 的 UID/GID 为 `10001:10001`。NapCat 的 `qq`、`config`、`plugins` 各自挂载。

源码升级必须构建包含新代码的镜像。仅重启现有镜像可用 `docker compose restart bubblepost`；修改 `.env` 后须用 `docker compose up -d bubblepost` 让环境重新注入。当前面板“重启应用”仍调用 systemd，Compose 部署请使用终端命令。

迁移前使用 SQLite Backup API 或停写后的一致副本，保留尚未 checkpoint 的 WAL；运行中依次复制 `.db/-wal/-shm` 不能保证一致。标准升级保留 `.env` 和运行数据，不包含删卷、`down -v` 或恢复旧数据库。

应用在配置的业务库提交 QQ 消息后确认受理，按机器人、会话和上游消息编号去重。维护时用 `python -m bubblepost_pet --ingress pause` 停收，`--ingress status` 查看最后受理序号和在途数，`--receipts-after 0` 分页核对回执。新消息在停收期间返回 HTTP 503。明确失败的回复可用 `--retry-failed-message 序号` 重新投递，结果未知的先核对 QQ 客户端。恢复接收使用 `--ingress resume`。

升级旧 SQLite 库前可用 `python -m bubblepost_pet --audit-legacy-db /实际路径/旧库.db` 只读清点。旧版 QQ 记录可能缺少机器人编号，阅读摘要也可能留在聊天和共享记忆里。遇到需要复核的库，应用会在改写前停下。`--prepare-legacy-copy 源库 新副本` 生成独立副本。测试实例指向副本后，用 `--legacy-list 0` 列出存档，`--legacy-show 序号` 查原文。`--legacy-classify 序号 --source-article 文章编号` 登记来源，可重复指定文章。核实与任何文章均无关时使用 `--no-article`。核对会话归属后可用 `--legacy-release 序号 --legacy-account onebot:机器人QQ` 恢复聊天、记忆或日记。

在「设置 → QQ 通道」可查看 NapCat/OneBot 状态、展示或刷新二维码、取消本次扫码、选择历史会话快速登录、设置自动登录账号和受控重启。掉线后先等待 NapCat 自身重连，超过宽限期才按冷却时间和每小时上限执行恢复；快速登录失败才转入扫码。原始 WebUI token、签名凭据和二维码内容不进入业务数据库、诊断或日志。设备锁、新设备验证和短信验证仍由本人在官方流程中完成。

Android App 复用同一面板。同机操作时点击「保存二维码」，再点击「打开手机 QQ」，在 QQ 的「扫一扫 → 相册」中选择图片并确认，最后返回 App 等待上线。Android 10 及以上直接写入系统相册，旧版本会请求一次相册写入权限。不同 QQ 版本的相册识别能力可能变化，失败时改用两台设备扫码或历史会话快速登录；该路径仍需真机验收。

### QQ 账号密码登录

QQ 页支持通过 IP + HTTP 或 HTTPS 输入账号密码。确认本次密码登录对应的目标账号上线后，按默认勾选项将凭据加密保存到当前数据库。以后点击「使用已保存凭据登录」即可复用，服务重启后也无需重新输入。优先使用该账号的历史会话；没有可用会话或会话明确失败时才解密并提交一次保存的密码摘要。网络超时只查询状态，后台掉线监测不会使用保存的密码。QQ 在线、OneBot 可用、凭据是否保存分别显示。

新安装默认开启密码入口；旧配置若显式写了 `QQ_PASSWORD_ENABLED=false`，需改为 `true` 后重建应用。接口契约和镜像记录可留空，实际不支持的 NapCat 接口会返回明确错误。部署升级前仍须核验正式数据绑定，真实密码、验证码和设备续登需在目标镜像上验收：

```ini
QQ_PASSWORD_ENABLED=true
QQ_PASSWORD_CONTRACT=          # 可选，当前支持 napcat-ni7-v1
QQ_PASSWORD_IMAGE=             # 可选的已核验运行镜像 digest
ADMIN_PUBLIC_ORIGIN=           # 可留空；填写时须与实际 HTTP/HTTPS 来源一致
ADMIN_TRUSTED_PROXIES=         # 应用实际看到的可信代理 IP，逗号分隔
```

HTTP 不再禁用输入框或验证页，但 HTTP 传输本身未加密，数据库加密不能保护传输中的密码。管理员认证、同源 Origin 和 CSRF 检查仍生效。使用 HTTPS 反代时须保留公开 `Host`、覆盖 `X-Forwarded-Proto`，且只有精确配置的可信代理可以提供该头。旧的 `QQ_PASSWORD_ALLOW_LOOPBACK` 已不再使用。默认镜像安装 `requirements-qq.txt`；裸机先运行 `python -m pip install -r requirements-qq.txt`。

出现「QQ 需要滑块验证」时，点「打开滑块验证」完成人机验证。出现「QQ 需要确认新设备」时，点「查看设备二维码」，用本人手机 QQ 扫描并确认。网页会打开独立验证窗口，Android App 会打开系统浏览器。滑块通过后如果还需确认设备，同一验证窗口会显示二维码。选了「稍后处理」可从 QQ 通道点「继续人工验证」。

验证地址未通过校验时，弹窗会说明受影响的步骤。点「改用扫码登录」即可获取普通登录二维码。手机 QQ 提出了短信或设备锁要求时，请按手机上的提示操作。完成后回到 QQ 通道查看登录结果。「已保存登录凭据」及保存时间可用于确认服务器上已有的凭据。

验证入口只携带一次性令牌。Android 仅将同源 `/qq/verify?entry=…` 交给系统浏览器。验证页使用短期 HttpOnly、SameSite Cookie，HTTPS 下增加 Secure，后续每项验证单独换发入口。目标镜像、官方验证码和 Android 真机仍需本人验收。

掉线后，面板先等待 QQ 重连。历史会话明确失效时可转为扫码，手机已扫码时会等待本人确认。二维码过期后点「刷新二维码」。如果 QQ 明确提示设备锁、短信验证或登录受限，后台暂停自动尝试，面板会提示你在手机 QQ 处理，再手动登录。快速登录响应丢失时，面板继续查询实际在线状态。

每实例保存一个账号，改用另一账号前会要求明确确认。已有账号在线时不能验证新密码或自动切换；请本人在 NapCat/QQ 官方入口退出后再试。清除保存凭据需要确认，同时取消旧任务，但不退出 QQ、不删除 NapCat 历史票据。候选凭据最长保留 10 分钟；初始密码请求至少间隔 30 秒，连续 3 次明确密码拒绝后冷却 15 分钟，冷却跨服务重启保留。

`qq_login_credential` 在配置的业务库保存 QQ 凭据信封和冷却状态。PG 模式通过同一加密存储读写，SQLite 模式使用 `DB_PATH`。QQ 号和可用于 NapCat 登录的密码摘要均在密文中，原始密码不落盘。QQ 凭据的独立主密钥位于 `DB_PATH` 的父目录，文件名为 `qq-login-master.key`，不存入数据库；锁文件位于 `qq-login/`。Linux 密钥为 0600、锁目录为 0700，Windows 新文件使用当前用户专用 ACL。密钥缺失、损坏或写入失败不会生成替代密钥或明文降级。

上一版 `qq-login/account.enc` 与 `state.json` 会在首次登录操作时校验并事务导入当前数据库，原件保留；已有数据库记录后不会重新导入旧文件。清除凭据会同时移除这两份旧原件，保留密钥和冷却状态。升级先核验数据源并保存单次一致快照，恢复时数据库与密钥须配套；不改 `DB_PATH`、不替换数据卷、不新增定时备份。关闭功能保留密文，并仍允许管理员清除。

## 内容阅读与自主访问

在 QQ 发送公开网页、哔哩哔哩或抖音链接，宠物会先确认接收，再把摘要或问题的答案发回原会话。同一链接的两次提问分别处理。可说“刚才这篇”续问，也可点名本会话读过的旧标题。回复附原文分块编号，有字幕时间时一并显示。同名文章可按回复里的编号选取。

**可选的本地语义检索。** 已升级的 PG 可以按问题查找本会话有权读取的公开文章和字幕。启用时安装 `requirements-rag.txt`，将下列同一模型修订的两个文件放在 `data/models/bge-small-zh-v1.5/` 下，保留文件名 `tokenizer.json` 和 `model_quantized.onnx`。加载时自动核验 SHA-256，编码在本机 CPU 完成。[分词器](https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/tokenizer.json) · [量化模型](https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/onnx/model_quantized.onnx)

```ini
BP_ARTICLE_MODEL_DIR=data/models/bge-small-zh-v1.5
```

```sh
python -m pip install -r requirements-rag.txt
python -m bubblepost_pet --index-articles
```

正常服务会在阅读队列空闲时建索引。独立面板可用上述命令处理队列。Compose 用户在 `.env` 另设 `WITH_ARTICLE_RAG=true` 并重建候选镜像。

在「设置 → 内容 → 启用语义检索的会话」中，每行填写一个完整会话，如 `private:onebot:机器人QQ:对方QQ` 或 `group:onebot:机器人QQ:群号`。保存后即生效。初始留空，仅使用标题和关键词。单独填写 `*` 开启所有会话，各会话仍只能读取原本有权访问的文章。清空并保存可立即退出灰度。面板预览与聊天共用此设置。单次语义查询的授权片段上限由 `BP_ARTICLE_CANDIDATE_LIMIT` 指定，允许 1–1000，默认 1000。超过上限时跳过向量解密。

管理面板的“设置 → 内容”提供以下能力：

- 添加精确链接、链接前缀或域名白名单，控制自主发现和访问。
- 设置发现间隔、每日内容数、主动分享上限和日报时间。
- 查看标题、读取范围、摘要、失败原因，并重试或删除内容。
- 输入完整会话标识和问题，预览可用原文及出处。例如 `group:onebot:机器人QQ:群号`。预览使用本地检索，不更改当前文章。

自主访问默认关闭，空白名单不会抓取任何网站。用户明确发送的链接不要求白名单，但两种路径都会拦截私网地址、非法重定向、超限响应和不支持的文件。域名写成 `example.com` 只允许该主机，写成 `.example.com` 才同时允许其子域名。不会绕过登录、验证码、付费或平台风控；只有标题和简介时会明确说明，不冒充看完了完整视频。

汇报明确失败时会限次退避重试；如果连接异常导致“可能已发出但结果未知”，则标记为 `unknown` 并停止自动重发，可在管理面板“汇报记录”里人工确认后重试，避免重复打扰。

无字幕媒体可在独立虚拟环境中安装 `faster-whisper`，并准备 `ffmpeg` 后开启 `CONTENT_ASR_ENABLED=true`。虚拟环境位于项目内时，用该环境的 Python 启动主程序；未启用或缺少依赖不影响网页、字幕和聊天功能。

### 内容与汇报管理

内容详情展示完整原文、摘要、感想和带时间的分块。已读完的内容可编辑标题、作者、主题、摘要、感想与正文。修改正文后会重新计算指纹和分块，新的分块从零计时。只改其他字段时保留原字幕或转写时间戳。

“汇报记录”保存投递、重试和审计所用的独立副本。可查看目标、状态、关联内容及完整文案，也可编辑或删除。编辑保留投递状态，`sending` 期间禁止并发修改，已发送记录只供核对。

### 删除文章与恢复备份

在“内容记录”按日期或阅读状态勾选文章。确认删除后，应用一次清除该版本的正文、分块、绑定、相关问答、记忆、日记、压缩草稿和汇报。含该文的混合日报会整条删除，待发回复取消，自主阅读跳过已删除的网址。已送达的消息由 QQ 等客户端保存。页面会列出因正在处理、正在投递、版本已变或旧存档来源未核清而跳过的记录。

从先前的 SQLite 备份恢复时，先用 `python -m bubblepost_pet --export-deletions 当前库 新清单` 导出删除记录，在备份之外妥善保存最新清单。`--restore-reading-copy 备份 最新清单 新副本` 把删除记录应用到同库备份，校验后生成可启用的新副本。清单只有库标识、文章随机编号和用于防止自动重收的来源标记。只有来源可核实的最新清单才适合恢复。

PG 使用物理基础备份和连续 WAL 归档恢复删除、撤权及待发回执。待发的文章回复在取得发送权时再次核对会话授权和原文版本。来源已变、更早版本留下的引用缺少版本号，均会取消这条待发回复。

1. 在 PG 16 配置持久的连续 WAL 归档，基础备份和 WAL 保留异机副本。用 `pg_basebackup -D /backup/新目录 -X stream` 备份，再用 `pg_verifybackup /backup/新目录` 验证。分别备存匹配的业务 keyring、QQ 与站点密钥、站点凭据文件、媒体和 NapCat 卷。[PostgreSQL 连续归档说明](https://www.postgresql.org/docs/16/continuous-archiving.html)
2. 停收并冻结写入后，记录最后的删除、撤权和消息回执。在 PG 执行 `SELECT pg_walfile_name(pg_create_restore_point('本次唯一恢复点名'))` 与 `SELECT pg_switch_wal()`。核实归档中已有返回的 WAL 段及其前序完整链。
3. 将基础备份复制到隔离实例的空数据目录，创建 `recovery.signal`。配置 `recovery_target_name` 为上述名称，隔离演练使用 `archive_mode=off` 和 `recovery_target_action=promote`。归档在目录中时可设置 `restore_command = '/usr/bin/python3 /opt/bubblepost/deploy/restore_wal.py /backup/wal "%f" "%p"'`。[取回 WAL 的脚本](deploy/restore_wal.py)
4. 确认恢复到指定点，核对已删文章、已撤权限、待发和已发回执，以及库外凭据状态。归档不足或发送结果未知时保持停收，先补齐 WAL 或核对 QQ 客户端。旧写入端停止后，才由核实过的 PG 和配套业务卷接收新消息。

### 本人站点授权（可选）

首版提供哔哩哔哩官方登录页的授权入口，不接入未核实的私有登录 API，也不表示所有登录网站都能自动读取。遇到登录墙时，内容任务进入 `auth_required`，遇到安全验证时进入 `manual_verification_required`；这两种状态都不会消耗抓取失败次数或被后台反复抓取。管理面板和原聊天会话会提示主人前往“设置 → 内容 → 站点授权”。`429` 使用独立的 `rate_limited` 状态和退避时间；明确的动态空壳页进入 `browser_required`，不会误报为登录授权问题，也不会自动反复请求。

在独立虚拟环境中，用该环境的 Python 安装可选组件和 Chromium：

```sh
python -m pip install -r requirements-auth.txt
python -m playwright install chromium
```

Compose 的基础 Dockerfile 已安装 QQ 凭据所需 cryptography，但未安装 Playwright/Chromium。容器启用站点授权前，需要构建包含浏览器依赖的镜像，并验证 UID 10001 的浏览器缓存和密钥权限；宿主机安装成功不代表容器已安装。ASR 的 ffmpeg、faster-whisper 和模型也需按实际镜像单独准备。

使用安装了依赖的运行环境启动主程序，并在 `.env` 设置：

```ini
CONTENT_AUTH_ENABLED=true
CONTENT_AUTH_SESSION_SECONDS=600
CONTENT_AUTH_KEY_FILE=           # 默认与数据库同目录：content-auth-master.key
CONTENT_AUTH_HEADLESS=true
```

在面板点击“开始授权”后，页面显示平台官方登录页的实时画面、本次授权有效期和剩余时间。本人可以扫码、点击、滚动和输入；验证码或设备验证也只能由本人完成。内容记录中的“去授权”可直接进入同一面板。Android App 复用同源管理面板，不放开第三方 WebView 跨域；外部 HTTP/HTTPS 登录或 OAuth 页面交给系统浏览器，返回 App 后仍可查询原面板状态。同一部手机无法直接扫描自己屏幕里的二维码时，可改用官方页面提供的其他登录方式，或在电脑/另一设备上打开面板扫码。授权浏览器每次使用新的隐身上下文，只导航到白名单公网地址并禁止下载；成功后只导出有效站点 Cookie，用 AES-GCM 加密保存。主密钥和密文分离，二维码、登录画面和键盘输入不写入业务数据库或日志。凭据不会进入模型、记忆、QQ 消息或前端状态接口。

公开阅读全程使用匿名请求。遇到需要登录的页面时，只有已配置的 QQ 主人私聊可按当前站点授权另存一份阅读摘录。摘录只回到该私聊，公共检索、远程摘要和普通聊天记忆均排除这份登录稿。授权过期、取消、撤销和浏览器进程重启均有明确状态，可重新授权；过期状态会在面板查询时及时更新，取消或撤销后，旧浏览器回调不能重新写回授权成功。撤销会删除加密凭据。`data/` 不进入 Git 或部署包，备份时应分别保护数据库、`content-auth-master.key` 与 `data/content-auth/`，不要把主密钥公开或随开源包分发。功能默认关闭，设置 `CONTENT_AUTH_ENABLED=false` 即可退回公开阅读；缺少可选依赖时不会以明文保存凭据。

站点授权不绕过验证码、付费或平台风控，扫码成功也不代表可以不受限制地自动抓取。未适配的网站会提示改为提供允许阅读的正文或字幕，不会要求用户在 QQ 里发送密码或 Cookie。

## 目录

| 位置 | 内容 |
| --- | --- |
| `bubblepost_pet/` | Python 包；入口为 `__main__.py` |
| `bubblepost_pet/admin.py`、`bubblepost_pet/web/` | 管理面板路由、模板、CSS 和浏览器脚本 |
| `android/` | Kotlin Android 客户端、Gradle 工程和 JVM 测试 |
| `deploy/` | Compose 构建、配置渲染、启动入口和 PG 初始化表结构 |
| `docker-compose.yml` | NapCat+QQNT 与 BubblePost 单入口部署；不公开 NapCat/OneBot 端口 |
| `tools/` | 冒烟测试和发布打包工具 |
| [家庭背景模板](docs/family.example.md) | 可自行填写的家庭背景字段 |
| `data/` | 本机数据库、个人设定、会话目标和图库；不进入 Git 或标准部署包 |

## 测试

```sh
python -m pip install -r requirements-qq.txt
python -m bubblepost_pet --selftest
python tools/smoke_isolation.py
python tools/smoke_memory_admin.py
python tools/smoke_memory_compression.py
python tools/smoke_memory_compression_admin.py
python tools/smoke_onebot.py
python tools/smoke_chunked.py
python tools/smoke_group.py
python tools/smoke_content.py
python tools/smoke_content_edge.py
python tools/smoke_rag_transition.py
python tools/smoke_auth.py
python tools/smoke_content_admin.py
python tools/smoke_napcat_client.py
python tools/smoke_qq_channel.py
python tools/smoke_qq_admin.py
python tools/smoke_qq_password.py
python tools/smoke_deploy.py
python tools/smoke_build.py
```

**加密 PG 业务回归。** 安装 `requirements-pg.txt`，将 `BP_TEST_PG_ADMIN_DSN` 指向允许创建测试数据库的开发实例，运行 `python tools/smoke_pg_panel.py`。脚本创建独立临时库，加载仓库内的初始化 SQL，使用合成密钥验证面板增改删、重连、事务回滚与会话隔离，并在结束时清理该库。

**PG 迁移与业务恢复。** 安装 PostgreSQL 16 工具后，运行 `python tools/check_pg_business_recovery.py`，在本机回环地址创建独立实例，演练中断续迁、基础备份校验、WAL 定点恢复和回执投递。可加 `--sqlite-snapshot 路径` 对账自己的只读快照，或加 `--fallback-root 已解包的回退项目目录` 用回退代码接管恢复库。装好 `requirements-rag.txt` 及本地模型后，加 `--smokes --model-dir 模型目录 --capacity` 可测检索质量、其他会话资料对耗时的影响、并发和进程峰值内存。全部收发使用测试会话。

**TLS / Transit 恢复演练。** 开发机具备 PostgreSQL 服务端工具时，运行 `python tools/check_pg_recovery.py` 可复验临时 TLS 数据库、模拟 Transit 服务、空库恢复和密钥轮换。已有专用测试 PG 与 Vault 时，使用 `python -m bubblepost_pet --check-pg` 检查临时表链路。业务面板的启动与 keyring 配置见[PostgreSQL 管理面板](#postgresql-管理面板)。

安装可选的 Playwright 和 Chromium 后，可以离线验证两条浏览器流程。站点授权用例覆盖截图、点击和 Cookie 导出，QQ 登录用例覆盖人工验证弹窗、滑块和后续设备确认。两组测试均使用本地模拟页面。

```sh
python tools/smoke_auth.py --worker-probe
python tools/smoke_qq_password.py --browser
```

`python tools/smoke_auth.py --browser-probe` 会打开真实哔哩哔哩官方登录页，但不登录、不保存凭据，仅用于确认部署网络能显示授权页面。

离线测试不能代替真实验收。发布前仍需由本人账号完成一次哔哩哔哩授权和原链接恢复，确认人工验证、过期/撤销、群与私聊通知，并在 Android 真机检查点击、键盘输入和外部浏览器返回。QQ 通道还需有限次验证真实扫码、重启快速登录、掉线恢复、恢复后消息不重复投递，以及 Android 同机保存二维码并由手机 QQ 相册识别。真实验收只使用正常官方流程，不通过反复登录测试平台风控。

Android 测试与调试构建：

```sh
cd android
./gradlew testDebugUnitTest assembleDebug
```

发布部署包：

```sh
# 正式打包：包使用当前版本，成功后源码进入下一 patch 开发版本
python tools/build_package.py dist/bubblepost-pet-deploy.tar.gz

# 只验证打包：不修改版本，CI 和日常检查使用这个命令
python tools/build_package.py dist/bubblepost-pet-deploy.tar.gz --no-bump

# 在含有基线提交的 Git 源码目录构建 PG 兼容回退包
python tools/build_pg_fallback.py dist/bubblepost-pet-pg-fallback-2436e5e.tar.gz
```

例如源码为 `0.1.0` 时，正式包版本为 `0.1.0`，成功后源码变为 `0.1.1`；下一次正式包版本即为 `0.1.1`。只有部署包完整写入并校验成功后才递增，打包失败不会虚增版本。次版本（如 `0.2.0`）由人工明确调整，不由脚本自动提升。

`.env`、`data/`、本机启动脚本、构建产物、ASR 模型缓存、签名密钥和本地运维笔记均不进入公开仓库。

## 许可证

[MIT](LICENSE)
