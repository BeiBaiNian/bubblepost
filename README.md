# 泡泡来信 · BubblePost

泡泡来信是一只可以养在 QQ 私聊或群聊里的电子宠物鱼。给它发「吃大白饭」可以喂食，发一篇文章可以让它读完再回你。过几天想起文章里的细节，还能在原会话按标题追问。你可以在网页或 Android App 里看它的日记、整理记忆、调整作息。

[快速启动](#快速启动) · [接入 QQ](#napcat-统一启动与-qq-登录) · [阅读与检索](#内容阅读与自主访问) · [部署与维护](#部署与维护) · [反馈与贡献](#反馈与贡献) · [MIT 许可证](LICENSE)

## 快速启动

终端试玩需要 **Python 3.10 或更高版本**，默认使用 SQLite。没有 API Key 或 QQ 账号也能喂食、查状态。用 Git 获取源码可以执行以下命令。

```sh
git clone https://github.com/BeiBaiNian/bubblepost.git bubblepost-pet
cd bubblepost-pet
```

已有源码或部署包时，直接在包含 `.env.example` 的目录运行下面两条命令。Linux 或 macOS 上若命令名为 `python3`，可用它替换 `python`。

```sh
python -m bubblepost_pet --selftest
python -m bubblepost_pet
```

看到「自检通过」后，第二条命令会打开聊天提示符。输入「显示饥饿度」查询数值，输入 `/quit` 退出。想单独和它聊一句，可以执行 `python -m bubblepost_pet --ask "今天过得怎么样？"`。

需要模型回复时，将 `.env.example` 复制为 `.env`，填写 `OPENCODE_API_KEY` 或 `DEEPSEEK_API_KEY` 后重新启动。已有实例直接编辑原文件。两个渠道都配置时，首次默认使用 OpenCode Go。未配置 Key 时仍可喂食和查状态。[完整配置示例](.env.example)

如果泡泡说「咕噜……我的小脑袋这回没接上，只吐出了个泡泡。🐟」，说明这次聊天没有收到可用的模型回答。它会换着说几句，这些提示不会写进聊天记忆或增加经验。初次使用请先配置 Key，已经配好可以到管理面板「概览 → 聊天模型」查看最近一次聊天调用的结果。

## 功能

| 想做的事 | 用法 |
| --- | --- |
| 养宠物 | 聊天、喂食、看成长数值。宠物会玩游戏、写日记，面板可调整人格、作息、自定义指令和表情库。 |
| 管理记忆 | 可调整每页条数、全选本页或跨页勾选同一会话的 2 至 100 条记忆。浓缩时自动推荐字数，支持手动调整、核对原文和编辑摘要。私聊与各个群的记忆独立。 |
| 家庭与社交 | 在面板热配置家庭成员角色设定、群聊回复策略（仅 `@`／免 `@`／仅旁听）、多目标主动搭话权重比例与屏蔽名单；支持连发消息合并、智能 `@` 与引用回复。 |
| 阅读与追问 | 发网页或视频链接后，摘要回到原会话。可按标题、文章编号或「刚才这篇」追问，回复附原文分块和可用的字幕时间。 |
| 管理实例 | Web 与 Android 共用同一面板，可切换模型渠道、查看 QQ 通道、内容投递、Go 额度和 DeepSeek 余额与花费。 |

## 网页面板与 Android

本机运行时，在 `.env` 填入以下面板设置，将 `ADMIN_TOKEN` 的示例值换成长随机串。

```ini
ADMIN_ENABLED=true
ADMIN_HOST=127.0.0.1
ADMIN_PORT=5800
ADMIN_TOKEN=<你的长随机令牌>
```

运行 `python -m bubblepost_pet --panel-only`，用浏览器打开 `http://127.0.0.1:5800/?token=<你的令牌>`。运行完整服务 `python -m bubblepost_pet` 会同时启动面板、消息通道和后台任务。

Android App 使用手机可达的面板协议、主机、端口和同一个令牌。远程连接可用 HTTPS 反向代理，本机端口也可通过 SSH 隧道访问。Android 使用 Keystore 保存连接凭据，验证页面交给系统浏览器。[Android 构建方法](#测试)

## NapCat 统一启动与 QQ 登录

在 Linux 用 Python 3、Bash、Docker 和 Compose 插件部署。已有实例升级前，先核对原 Compose 项目目录、存储后端和实际数据挂载源。PG 与 SQLite 均使用下方启动脚本。[PG 接管与回退](#从-sqlite-导入空-pg)

新建实例时，在项目目录运行 `bash deploy/start.sh`。向导只问缺项，默认使用 SQLite。选择 PostgreSQL 时，先按[PG 首次初始化](#pg-首次初始化)准备证书和密钥。确认后，渲染器会把缺少的面板、NapCat 和 OneBot 令牌保存到数据目录的 `secrets/` 下。第二条命令会显示含管理令牌的本机面板地址，请只在私人终端执行。

```sh
bash deploy/start.sh
python3 deploy/render_config.py --show-panel-url
```

在「设置 → QQ 通道」扫码或选择历史会话快速登录。等面板同时显示 QQ 在线和 OneBot 可用后，给机器人发一句「显示饥饿度」核对收发。面板默认绑定 `127.0.0.1`，NapCat WebUI 和 OneBot 只在内部网络通信。

<details>
<summary>Windows 接入、容器数据和升级</summary>

Windows 使用 NapCat.Shell 和官方 QQNT 时，先在 NapCat 启用 OneBot HTTP 服务，将事件上报地址指向 BubblePost 的监听端口。在 `.env` 设置 `ADAPTER=onebot`，核对 `ONEBOT_API`、`ONEBOT_LISTEN_PORT` 和两端的 `ONEBOT_TOKEN`，然后运行 `python -m bubblepost_pet`。从面板管理登录还需配置 `NAPCAT_MANAGED=true`、`NAPCAT_WEBUI_URL` 和 `NAPCAT_WEBUI_TOKEN_FILE`。Telegram 可设置 `ADAPTER=telegram` 和 `TELEGRAM_BOT_TOKEN`。[通道配置](.env.example)

Compose 将宿主机的 `BP_DATA_DIR`（默认 `./data`）挂到 `/app/data`，其下的 `napcat/qq`、`napcat/config`、`napcat/plugins` 分别挂到 NapCat。SQLite 默认库是 `/app/data/bubblepost-pet.db`。已有实例迁目录时，先停收、停止写入并备份，保留权限复制整个数据目录，再修改 `BP_DATA_DIR`。

BubblePost 的 UID/GID 为 `10001:10001`。挂载数据目录时，请确认应用容器内的用户和组对该目录有读写权限。若启动时报权限错误，先核对实际挂载路径和目录属主，再检查数据库及密钥文件的访问权限。

可在 `.env` 设置 `BP_APP_SECRETS_DIR` 为仓库外的私有目录，应用以只读方式挂载到 `/run/bubblepost-secrets`。例如把现有 OneBot 令牌保存在该目录的 `onebot-token`，清空 `ONEBOT_TOKEN` 并设置 `ONEBOT_TOKEN_FILE=/run/bubblepost-secrets/onebot-token`。`ADMIN_TOKEN_FILE`、`OPENCODE_API_KEY_FILE`、`DEEPSEEK_API_KEY_FILE` 用法相同，使用模型密钥文件时也要清空 `LLM_API_KEY`。文件需可由部署者和应用 UID 读取。NapCat 的收发配置由启动脚本同步。QQ 登录主密钥可用 `QQ_LOGIN_KEY_FILE` 指定，切换已有实例时应先停写并复制匹配的原密钥。裸机运行时这些文件变量直接填写本机路径。

更新时保留服务器原有 `.env` 和数据目录，再运行 `bash deploy/start.sh`。看到空面板时先检查后端与实际挂载源。生产使用经过验证并固定版本或 digest 的 `NAPCAT_IMAGE`。面板的「重启应用」调用 systemd。

</details>

### 切换模型与查看用量

在「额度 → 模型渠道」切换已配置的 Key。在「概览 → 聊天模型」点击「获取可用模型」，选中模型后再次确认。保存时会向当前渠道重新核对模型列表。下一次调用直接使用新的选择，正在处理的请求沿用原配置。两个渠道的模型和当前选择保存在数据库中，重启后仍生效。面板不会改写 `.env` 或保存 Key。

| 渠道 | 网关与默认模型配置 | 额度页 |
| --- | --- | --- |
| OpenCode Go | `OPENCODE_BASE_URL`、`OPENCODE_MODEL` | 5 小时、本周、本月额度。优先查询官方数据，不可用时累计本实例的 allowance。 |
| DeepSeek | `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL` | 官方账户余额和本实例的人民币花费。可按日期查看每日用量、模型和用途明细。 |

新配置使用 [OpenCode Go 的模型接口](https://opencode.ai/docs/console/api/models) 和 [DeepSeek 的模型接口](https://api-docs.deepseek.com/zh-cn/api/list-models/)。旧配置中，`LLM_API_KEY` 仍优先于 `DEEPSEEK_API_KEY`。如果 `DEEPSEEK_BASE_URL` 指向 `opencode.ai`，原来的整套凭据会归入 OpenCode。要启用双渠道，请先将原值移到 `OPENCODE_*`，再将 `DEEPSEEK_BASE_URL` 恢复为 `https://api.deepseek.com`，配置独立的 DeepSeek Key 并清空旧别名。

DeepSeek [官方余额](https://api-docs.deepseek.com/zh-cn/api/get-user-balance/) 按币种显示，缓存两分钟。区间花费根据本实例记录的缓存命中输入、未命中输入和输出，按[官方单价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)估算。内置 Flash 和 V4 Pro 费率按北京时间及 2026、2027 年节假日区分时段。新模型没有单价时只统计用量，可在「核对与调整单价」设置固定费率，仅影响后续调用。历史未标记渠道的记录不会被补算成人民币花费。

QQ 管理员可发送「查额度」或 `/quota`。命令行运行 `python -m bubblepost_pet --quota --refresh` 强制刷新，`--stats` 查看当前渠道统计。开启 `QUOTA_GUARD` 后，DeepSeek 最近一次查询显示账户不可用或人民币余额低于 `DEEPSEEK_MIN_BALANCE`（默认 1 元）时，会暂停自主思考。充值后可点击「刷新余额」更新保护状态。

### QQ 账号密码登录

<details>
<summary>保存凭据、完成人工验证或处理掉线</summary>

在「设置 → QQ 通道」输入账号密码，保留默认勾选的「保存凭据」后，应用会在确认目标账号上线时加密保存凭据。下次优先复用该账号的历史会话，会话不可用时才提交一次保存的密码摘要。网络超时会继续查询实际在线状态。裸机启用密码登录需先运行 `python -m pip install -r requirements/qq.txt`。新安装默认启用密码入口，旧实例可用 `QQ_PASSWORD_ENABLED` 调整。[配置字段](.env.example)

通过网络输入密码时使用 HTTPS。HTTP 会明文传输密码和管理令牌。HTTPS 反代需保留公开 `Host` 并覆盖 `X-Forwarded-Proto`。`ADMIN_PUBLIC_ORIGIN` 可固定面板来源，`ADMIN_TRUSTED_PROXIES` 填写应用实际看到的可信代理 IP，多个地址以逗号分隔。`QQ_PASSWORD_CONTRACT` 可记录已核验的 `napcat-ni7-v1` 接口，`QQ_PASSWORD_IMAGE` 可记录对应的镜像 digest。

遇到滑块或新设备确认时，从面板打开验证窗口，按官方页面完成验证。选了「稍后处理」可回到 QQ 通道点「继续人工验证」。Android 会打开系统浏览器，返回 App 后可继续查看状态。在同一部手机上扫码，可先「保存二维码」，再在手机 QQ 的「扫一扫 → 相册」中选取。遇到设备锁或短信验证时按手机 QQ 的提示处理。二维码过期可手动刷新。

掉线后先等待重连，恢复尝试受冷却时间和每小时上限约束。后台监测只用历史会话。每个实例保存一个账号，切换账号前须在官方入口退出已在线账号。候选凭据有效期为 10 分钟，初始密码请求至少间隔 30 秒，连续 3 次明确密码拒绝后冷却 15 分钟。

业务库的 `qq_login_credential` 表保存加密凭据及冷却状态。QQ 凭据密钥 `qq-login-master.key` 位于 `DB_PATH` 的父目录。上一版的 `qq-login/account.enc` 和 `state.json` 会在首次操作时校验导入。备份时保留配套数据库、密钥和 NapCat 登录卷。面板清除保存凭据会同时移除旧凭据文件，当前 QQ 在线会话仍由 NapCat 管理。

</details>

### QQ 家庭与社交

从桌面侧栏或手机「设置 → 家庭与社交」进入。第一次打开时，面板会读取 `FAMILY_ROLES`、`OWNER_IDS`、群聊配置和 `FAMILY_FILE`。保存后，成员、群、屏蔽名单和公共背景由数据库管理，修改立即生效，原文件保持不变。要重新导入文件，可以在页面底部恢复初始配置。

- 保存后，只有勾选「允许私聊互动」的家人可以私聊。管理员可以在群里查额度和记忆，并接收专属通知。屏蔽账号不会触发回复，也不会被选为主动私聊对象。
- 想按 40%／30%／30% 分配聊天机会，可以给爸爸、妈妈和家庭群分别开启主动搭话，权重填 4、3、3。等待回复的会话会暂时退出抽样，群里点名后由被叫到的家人回应，也可以等 `IGNORE_COOLDOWN_MINUTES` 到期。没有可选目标时不会向最近联系人补发。
- 连发默认等 2 秒，半句话或纯图等 6 秒。将 `REPLY_DEBOUNCE_SHORT` 和 `REPLY_DEBOUNCE_LONG` 都设为 0 可关闭缓冲。模型还可以选择安静收尾或再等一次后文，默认最多额外等 18 秒。`REPLY_WAIT_SECONDS=0` 关闭额外等待，`REPLY_CONTROL=false` 关闭模型的静默和等待选择，`REPLY_QUOTE=false` 关闭自动引用。

## 内容阅读与自主访问

在 QQ 发一个公开网页、哔哩哔哩或抖音链接，泡泡会先确认接收，再把摘要送回原会话。只有标题或简介时，回复会说明实际读到了什么。

你发来的公开链接可以直接阅读。后台自主访问默认关闭，开启时可在「设置 → 内容」添加允许的链接、前缀或域名，设置阅读间隔、每日条数、主动分享上限和日报时间。域名 `example.com` 只匹配该主机，`.example.com` 同时匹配子域。两种阅读方式都会检查目标地址、重定向和响应大小。

### 按问题找原文

<details>
<summary>在 PostgreSQL 启用可选的本地语义检索</summary>

默认可以按标题、当前文章和原文关键词追问。已升级的 PostgreSQL 实例还可用本地 BGE 按问题查找本会话有权读取的公开正文、字幕或转写。将同一修订的分词器和量化权重放在 `data/models/bge-small-zh-v1.5/`，文件名分别为 `tokenizer.json` 和 `model_quantized.onnx`。程序加载时核验 SHA-256，在本机 CPU 上编码。[分词器](https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/tokenizer.json) · [量化模型](https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/onnx/model_quantized.onnx)

在 `.env` 设置 `BP_ARTICLE_MODEL_DIR=data/models/bge-small-zh-v1.5`，然后运行以下命令。常驻服务也会在阅读队列空闲时处理索引。Compose 构建应用时启用 `WITH_ARTICLE_RAG=true`，PG 覆盖配置另用 `BP_DEPLOY_MODEL_DIR` 指向容器内的模型目录。

```sh
python -m pip install -r requirements/rag.txt
python -m bubblepost_pet --index-articles
```

在「设置 → 内容 → 启用语义检索的会话」每行填写一个会话。已确认机器人账号时可用 `private:对方QQ` 或 `group:群号`，也支持完整标识 `private:onebot:机器人QQ:对方QQ`。保存后可在同页输入问题预览出处。初始名单为空，清空即关闭。单独填写 `*` 可对所有会话启用，各会话仍按自己的绑定取文。`BP_ARTICLE_CANDIDATE_LIMIT` 范围为 1–1000，默认 1000，超过上限的查询跳过向量解密。

</details>

### 内容与汇报管理

在「内容记录」中可查原文、分块、摘要及失败原因，编辑已读文章或重试任务。编辑正文会重建分块及指纹，单独修改标题、作者、摘要等字段会保留原字幕时间。「汇报记录」保存投递时的文案和目标，可追踪失败和重试。无字幕媒体可另外安装 `faster-whisper`、`ffmpeg` 和模型，启用 `CONTENT_ASR_ENABLED=true`。

### 本人站点授权（可选）

<details>
<summary>授权哔哩哔哩账号阅读，并管理登录摘录</summary>

公开阅读使用匿名请求。需要登录时，已配置的 QQ 主人可以在自己的私聊发起阅读，从「设置 → 内容 → 站点授权」打开官方页面并亲自完成扫码或验证。登录摘录仅回该私聊，公共检索、远程摘要和普通聊天记忆都排除这份摘录。

```sh
python -m pip install -r requirements/auth.txt
python -m playwright install chromium
```

用安装了依赖的 Python 启动服务，在 `.env` 设置 `CONTENT_AUTH_ENABLED=true`。会话默认有效 600 秒，可用 `CONTENT_AUTH_SESSION_SECONDS` 调整。容器启用此功能需另外安装 Playwright／Chromium，并确认 UID 10001 可读取浏览器缓存和访问密钥。基础镜像已包含 QQ 凭据加密所需的依赖。

遇到登录墙或安全验证时，任务分别进入 `auth_required` 或 `manual_verification_required`，等本人操作。站点限频会按 `rate_limited` 退避，动态空壳页会标为 `browser_required`。授权仅收集有效站点 Cookie，加密存放在 `data/content-auth/`（默认配置）。密钥 `content-auth-master.key` 默认与数据库同目录，也可用 `CONTENT_AUTH_KEY_FILE` 指定。撤销授权会删除凭据，过期后可重新授权。

</details>

## 部署与维护

### 旧会话、指令与记忆浓缩

每个部署实例服务一个机器人。升级前备份数据库和密钥。OneBot 启动时会从已配置的账号、历史会话、投递记录或目标缓存识别机器人，也会在首次确认登录账号后尝试归并。能确定唯一账号时，旧的 `private:QQ号`、`group:群号`、`self`、`journal` 及公开文章绑定会在一个事务中归入该账号。PG 会重封装加密记录并自动排队更新索引。账号冲突、已撤销归属、登录摘录和来源未知的记录不会自动放行。

- 在「记忆管理」按会话筛选「老数据」，勾选确知归属的记录，选择目标私聊或群聊，再核对并确认指派。日记和阅读资料需要单独核对。
- 网页和 Android App 的记忆列表默认每页 30 条，可选 10、20、30、50 或 100 条。设备会记住你的选择。同一筛选条件下，翻页和调整每页条数都会保留勾选。「全选本页」只切换当前页，「清空勾选」清除所有页的选择。「删除本页选中」只删除本页勾选项。
- 勾选同一会话的 2 至 100 条记忆后点击「浓缩为一条」。筛选单个会话后，也可以不勾选，点击「浓缩全部筛选结果」处理所有页。两种方式都限制在 100 条以内，原文和时间等信息合计最多 48,000 字符。
- 面板根据去重后的正文长度和条数推荐目标上限。可选「精简」「智能推荐」「详细保留」，也可以手填 1 至 2,000 字。生成时会将选中的全部原文按时间交给模型。模型略超目标仍可预览，正文最多 2,000 字。编辑时可查看实际字数和缩减比例，核对原文后再确认替换。新记忆沿用最后一条的时间，并继承全部文章来源。删除其中任一来源会一并删除关联摘要。
- 浓缩请求的网络超时由 `MEMORY_COMPRESSION_TIMEOUT` 单独设置，默认 180 秒，不改变日常聊天的 `LLM_TIMEOUT`。模型输出达到上限、正文为空或 JSON 明显中断时，后台会增加输出预算重新生成一次，可能额外消耗模型额度。超时或重试失败时保留原记忆，可调整目标后再生成。
- 喂食、休息、查询、自定义互动和斜杠指令不写聊天历史、长期记忆、事件或消息回执。数值变化照常保存，涉及模型调用时仍计入用量。OneBot 在内存中保留最近 512 条指令的消息编号用于防重。重启后不会重放未发送的指令回复，也无法识别重启前的指令重投。要清理存量指令记忆，可按「会话范围 → 旧指令记忆」筛选并核对后删除。此操作仅清理 `feed`、`rest` 和 `custom` 类型的记忆。

### 长期聊天记忆检索

聊天会优先参考同一会话的近聊。近期已经出现在上下文的聊天记忆不会重复召回。猜数反馈、单独数字等短接话仅保留在近聊。当前会话仍能查看的公开文章问答会保留在近聊，已撤权或删除的资料不会再提供给模型。明确提到标题、编号或「这篇文章」时可以继续追问原文。

普通聊天默认从当前会话最近的 400 条可见记忆中按关键词取用。PG 实例可用本地 BGE 检索更早的记忆。升级时依次执行下节的 `deploy/01_init.sql` 和 `deploy/grants.sql`，把 `BP_ARTICLE_MODEL_DIR` 指向上文的本地模型目录。裸机安装 `requirements/rag.txt`，容器构建时启用 `WITH_ARTICLE_RAG=true`。回填命令可重复执行，中断后再次运行会继续处理队列。崩溃的 worker 租约在五分钟后可重新领取。

```sh
python -m bubblepost_pet --index-memories
```

先在 `.env` 的 `BP_MEMORY_SHADOW_SESSIONS` 填写会话，例如 `group:onebot:700:42`。已确定唯一账号时也可以使用 `group:42`。多个会话用逗号或空格分隔。重启应用后，影子会话沿用关键词结果，并在 `[memory-shadow]` 日志记录命中数、候选数、解密数、记忆段估算 token 和两条路径的耗时。确认质量和延迟后，把该会话移到 `BP_MEMORY_SEMANTIC_SESSIONS` 并重启。同一会话同时出现在两处时使用语义结果。清空两个名单并重启即可回到关键词召回。Compose 中更改环境变量后需重建应用容器以载入设置。

启用名单后，常驻服务异步编码新增或变更的记忆。索引沿用业务 keyring，按原行版本存储加密向量及用于精确匹配的规范化文本。召回先筛当前会话与允许共享的宠物记忆，排除待复核、日记和关联阅读资料的行，再读取候选向量。进程缓存按估算大小限制为 64 MiB。编辑、改归属、撤销、压缩和删除通过 PG 事务更新索引资格，选中的原文在组成模型输入前再次复核。需要重新编码全部可索引记忆时运行 `python -m bubblepost_pet --rebuild-memory-index`。

`MEMORY_RECALL` 控制最多取几条，默认 6。`BP_MEMORY_TOKEN_BUDGET` 控制记忆段大小，默认按本地 BGE 分词器估算 512 token，包含标题和时间戳。生成模型的实际输入 token 可从用量记录核对。低相关问题可返回零条。模型暂不可用或本会话尚无就绪索引时使用原关键词路径；部分就绪时全部就绪行仍参与检索，并检查最近 400 条待编码记忆中的精确命中。

运行 `python tools/check_pg_business_recovery.py --smokes --model-dir 模型目录` 可在独立 TLS PG 复测会话隔离、压缩与撤权，以及四种方法的 Recall@6。加 `--capacity` 可复测 1 万条授权记忆的冷查、热查询 P95、回填和写入开销。[记忆回归](tools/smoke_pg_memories.py) · [记忆容量测试](tools/bench_pg_memories.py)

### PostgreSQL 管理面板

<details>
<summary>配置加密 PG、TLS、应用角色和旧记录复核</summary>

服务和独立面板共用 `BP_STORAGE_BACKEND`。已有 PG 导入库的实例沿用匹配的 keyring。在 `.env` 填写以下配置，并启用前文的管理面板设置。

```ini
BP_STORAGE_BACKEND=postgres
BP_PG_DSN_FILE=/path/to/postgres-dsn.txt
BP_PG_KEYRING_FILE=/path/to/keyring.json
BP_PG_CA_FILE=/path/to/pg-ca.pem
```

DSN 文件含一行 libpq 参数，例如 `host=pg.example.net port=5432 dbname=bubblepost user=bubblepost_app sslmode=verify-full`。也可直接设置 `BP_PG_DSN`。应用、索引和迁移都使用 `verify-full`，包括回环连接。`host` 须与证书中的 DNS 名称或 IP 一致。可以用 `BP_PG_CA_FILE` 或 DSN 的 `sslrootcert` 提供 CA。

升级已有库时，以拥有 `bubblepost_v1` 的迁移角色运行以下两份可重复执行的脚本。`app_role` 填写已创建的独立应用登录角色。授权包括表读写、序列的 `SELECT` 和 `UPDATE`，以及同一迁移角色以后创建的表和序列。数据库若限制 `CONNECT`，由数据库所有者另行授权。[初始化与升级 SQL](deploy/01_init.sql) · [应用授权](deploy/grants.sql)

```sh
psql -d bubblepost -v ON_ERROR_STOP=1 -f deploy/01_init.sql
psql -d bubblepost -v app_role=bubblepost_app -f deploy/grants.sql
python -m pip install -r requirements/pg.txt
python -m bubblepost_pet --panel-only
```

面板以应用角色连接。在「记忆管理」核对后端、库名及 schema。「待核对归属」的旧记录供管理员查看。核实机器人账号和原聊天对象后，可在记忆详情或历史、日记列表逐条放行或撤销。含已放行来源的压缩记忆可在合并记录详情整体撤销。

</details>

### 消息受理与回执

<details>
<summary>停收新消息、核对在途任务和处理未知投递</summary>

在原实例的应用运行环境执行 `python -m bubblepost_pet --ingress pause` 停收新消息。已受理的工作继续处理。用 `--ingress status` 查看最后受理序号 `last_accepted`、聊天在途 `in_flight`、阅读在途 `reading_requests_in_flight` 和阅读待核对数 `reading_requests_to_reconcile`。聊天与阅读回执可分别用 `--receipts-after 0`、`--reading-receipts-after 0` 分页查看，下一页从上页最后的序号开始。

明确失败的聊天回复可用 `--retry-failed-message 序号` 重试。`unknown` 表示发送结果待核实。先到原 QQ 会话核对，再按对应类型、实际序号和结果结案，并填写 1 至 150 字说明。下面的数字为示例。

```sh
python -m bubblepost_pet --reconcile-delivery message 42 sent --reason "原 QQ 会话已显示对应回复"
python -m bubblepost_pet --reconcile-delivery reading 17 not_sent --reason "核对原 QQ 会话未收到这条通知"
```

确认已发会结束回执，确认未发会由现有流程重试。发送时复核原文版本及会话权限，已清除回复内容的回执可结为 `ignored`。结案及说明写入同一事务的 `delivery_reconciled` 事件。维护完毕后用 `--ingress resume` 恢复接收。

</details>

### PG 首次初始化

已有实例保留原来的 `.env`、数据卷和密钥，更新代码后直接运行 `bash deploy/start.sh`。如果要搬迁已有 SQLite 数据，请使用[一致快照导入流程](#从-sqlite-导入空-pg)。以下步骤仅适用于新建空库。

```sh
bash deploy/start.sh --dry-run     # 预览配置差异、文件和 Docker 命令，不写文件、不调用 Docker
bash deploy/wizard.sh              # 可选，只准备配置，适合还没安装 Docker 的机器
bash deploy/start.sh --init-pg     # 单独初始化，成功后退出
bash deploy/start.sh               # 正式启动，配置完整时直接走预检
```

也可直接运行 `bash deploy/start.sh`，缺少配置时按提示填写。预检发现未登记密钥的空库会提示初始化。向导从 `/dev/tty` 读取选项，不能通过管道传入答案。确认前会列出文件和配置，写入前将原文件备份为 `.env.bak.<时间戳>`。向导只管理 `BP_STORAGE_BACKEND`、`BP_PG_NETWORK`、`BP_PG_SECRETS_DIR`、`BP_PG_SERVICE_DATA_DIR`。部署环境变量优先于 `.env`。

选择 `postgres` 后，准备一个独立的密钥目录，默认 `/srv/bubblepost/secrets/pg`。三种方式都需要 `dsn`、`keyring.json` 和 `ca.pem`，允许应用 UID 10001 只读。首次创建密钥可运行 `python -m bubblepost_pet.pg_migrate keygen /srv/bubblepost/secrets/pg/keyring.json`，请离线保存副本。已有实例必须使用原密钥。证书由部署者提供。

| 连接方式 | 部署前准备 |
| --- | --- |
| `host` | PG 监听 Docker 网桥可达的地址，应用和迁移 DSN 的主机名及证书 SAN 均使用 `host.docker.internal`。 |
| `external` | 两份 DSN 使用同一远程主机、端口和数据库，主机名须匹配证书。 |
| `service` | Compose 启动 PG 16，首次自动建角色、建表和授权。准备 SAN 含 `postgres` 的 `server.crt` 和 `server.key`。数据目录默认 `/srv/bubblepost/pgdata`，新建时必须为空，权限 `0700`。 |

**host 和 external** 需要先在空库创建应用登录角色，再由迁移角色执行下列命令。将应用连接写到 `dsn`，迁移连接另存为同目录的 `dsn-migrate`，只在初始化时挂载。两份连接都显式指定主机、数据库、用户和 `sslmode=verify-full`，容器中的 CA 路径为 `/run/bubblepost-pg/ca.pem`。向导只接受文件路径。

```sh
psql -v ON_ERROR_STOP=1 -d bubblepost -f deploy/01_init.sql
psql -v ON_ERROR_STOP=1 -v app_role=bubblepost_app -d bubblepost -f deploy/grants.sql
```

**service** 缺少密码时可选 A，用 `openssl rand` 生成 `postgres-superuser-password`、`app-password` 和匹配的 `dsn`，权限 `0400`。已有任一凭据时不会覆盖。选 B 可自行放好文件后回车复检。用 `docker run --rm postgres:16 id postgres` 确认数据库用户的 UID/GID，并按提示为数据目录、服务器证书和两份密码文件设置属主或读取权限。向导不会运行 sudo。没有 Docker 时可先保存配置，正式启动前仍要在目标服务器核对权限。

**确认初始化** 时只接受大写 `YES`，回车即取消。已有任何业务行或 `crypto_key` 登记都会阻止导入，建表默认的未暂停控制行除外。向导在一次性容器中用应用建表逻辑生成临时空快照，使用迁移角色导入并验证，最后用应用角色重新预检。此容器不挂载应用数据目录。成功后再运行 `bash deploy/start.sh`。失败时请先核对目标、密钥与导入状态。

| 参数 | 等效环境变量 | 用途 |
| --- | --- | --- |
| `--reconfigure` | `BP_SETUP_RECONFIGURE=1` | 用当前值作为默认值重新选择配置。已有 service 数据目录请直接走日常启动。 |
| `--dry-run` | `BP_SETUP_DRY_RUN=1` | 只预演。 |
| `--non-interactive` | `BP_SETUP_NONINTERACTIVE=1` | 缺项时退出。请预先放好数据库凭据和应用令牌文件。 |
| `--init-pg` | `BP_SETUP_INIT_PG=1` | 只初始化，需要 Docker。无人值守时还须显式设置 `BP_SETUP_CONFIRM_INIT=YES`，仅对本次初始化有效。 |

<details>
<summary>已完成建表和授权时手动导入空快照</summary>

```sh
# 1) 生成空快照（SQLite 结构，无业务数据）
python -c "from bubblepost_pet.store import Store; Store('/安全目录/empty.db').db.close()"
# 2) 用迁移角色（拥有 bubblepost_v1）导入并校验；需要 BP_PG_DSN_FILE、BP_PG_KEYRING_FILE、BP_PG_CA_FILE
python -m bubblepost_pet.pg_migrate import /安全目录/empty.db
python -m bubblepost_pet.pg_migrate verify /安全目录/empty.db
```

切换回应用角色后运行 `python -m bubblepost_pet.pg_migrate check`。

</details>

### 从 SQLite 导入空 PG

<details>
<summary>创建一致快照、续迁对账、接管与回退</summary>

1. 在旧实例停收，记下 `last_accepted`。等聊天和阅读在途数清零，核对回执，冻结面板及后台写入。用 SQLite 备份接口或 `sqlite3 旧库.db ".backup 'snapshot.db'"` 取得包含已提交 WAL 的一致快照，保留只读副本。
2. 为该实例准备独立空 PG 数据库。首次生成密钥可执行 `python -m bubblepost_pet.pg_migrate keygen /安全目录/keyring.json`，分开备份密钥与数据。安装 `requirements/pg.txt`，按上节配置 TLS、目标 PG 和 keyring。导入、对账使用迁移角色。
3. 依次运行下面两条命令。导入进度和业务行在同一事务按批提交，中断后用同一快照及 keyring 续跑第一条。恢复业务写入前，用第二条逐表核对主键、业务值和自增序号。按上节执行应用授权脚本，再将应用 DSN 切换到应用角色。

```sh
python -m bubblepost_pet.pg_migrate import /backup/snapshot.db
python -m bubblepost_pet.pg_migrate verify /backup/snapshot.db
```

旧阅读存档可先用 `--audit-legacy-db 源库` 只读清点。需要隔离时，`--prepare-legacy-copy 源库 新副本` 生成独立副本。用测试实例指向副本，用 `--legacy-list 0`、`--legacy-show 序号` 查存档，`--legacy-classify 序号 --source-article 文章编号` 标注来源。已核实与文章无关时可用 `--no-article`，确认会话归属后用 `--legacy-release 序号 --legacy-account onebot:机器人QQ` 放行。以上均为 `python -m bubblepost_pet` 的参数。

在原 Compose 项目目录的 `.env` 中设置 `BP_STORAGE_BACKEND=postgres`、`BP_PG_SECRETS_DIR` 和 `BP_PG_NETWORK`（`host`、`service` 或 `external`）。应用只读挂载 `dsn`、`keyring.json` 和 `ca.pem`，这三个文件须允许 UID 10001 读取。`service` 还需配置原 PG 数据目录及数据库服务器的证书和密码文件。启动脚本从当前源码构建一次应用镜像，用该镜像校验连接和密钥，校验通过后启动。使用本地文章模型时设置 `WITH_ARTICLE_RAG=true` 和容器内的 `BP_DEPLOY_MODEL_DIR`。[PG 容器配置](deploy/compose.pg.yml)

```sh
bash deploy/start.sh
```

确认旧写入端停止后才让 PG 接收新业务。需要回退时，先停收、核对回执，换回已验证兼容当前库结构及挂载配置的应用版本，继续使用同一 PG、密钥和业务卷。回退版关闭文章索引时清空 `BP_DEPLOY_MODEL_DIR`，再从原项目目录启动。

</details>

### 删除文章与恢复备份

<details>
<summary>删除传播范围、SQLite 删除清单和 PG 定点恢复</summary>

在「内容记录」勾选文章并确认后，应用清除正文及分块、绑定、关联问答、记忆、日记、压缩草稿和汇报。含该文的混合日报整条删除，待发回复取消。客户端已收到的消息由客户端保存。正在处理或投递、版本已变或来源待核对的项目会列出跳过原因。

恢复 SQLite 历史备份前，先从当前库导出最新删除清单，保存在备份之外。用同库备份和最新清单生成新副本，核对后再启用。

```sh
python -m bubblepost_pet --export-deletions 当前库 新清单
python -m bubblepost_pet --restore-reading-copy 备份 最新清单 新副本
```

PG 使用物理基础备份和连续 WAL 归档。待发文章回复在取得发送权时复核原文版本和授权，旧版缺失版本号的引用会被取消。

1. 为 PG 16 配置持久 WAL 归档并保留异机副本。用 `pg_basebackup -D /backup/新目录 -X stream` 备份，`pg_verifybackup /backup/新目录` 校验。另存匹配的业务 keyring、QQ 与站点密钥、授权文件、媒体和 NapCat 卷。[PostgreSQL 连续归档文档](https://www.postgresql.org/docs/16/continuous-archiving.html)
2. 停收并冻结写入，记录最后的删除、撤权及回执。执行 `SELECT pg_walfile_name(pg_create_restore_point('本次唯一恢复点名'))`，再执行 `SELECT pg_switch_wal()`。确认该段及其前序 WAL 已连续归档。
3. 将基础备份复制到隔离实例的空数据目录，创建 `recovery.signal`，配置 `recovery_target_name`。隔离演练使用 `archive_mode=off`、`recovery_target_action=promote`。归档在目录中时，可设 `restore_command = '/usr/bin/python3 /opt/bubblepost/deploy/restore_wal.py /backup/wal "%f" "%p"'`。[WAL 取回脚本](deploy/restore_wal.py)
4. 确认恢复已到指定点，核对已删文章、已撤权限、待发及已发回执和库外凭据。归档不足或发送结果不明时保持停收，补齐 WAL 或核对原 QQ 会话后再开放写入。

</details>

## 目录

| 位置 | 内容 |
| --- | --- |
| `bubblepost_pet/` | Python 服务、消息适配器和业务存储。`web/` 存放面板页面和脚本。 |
| `android/` | Git 源码仓库中的 Kotlin 客户端、Gradle 工程及单元测试。 |
| `deploy/`、`docker-compose.yml` | 镜像构建、启动脚本、PG 表结构和应用授权。 |
| `requirements/` | 按功能安装的 Python 依赖，分为 QQ、PostgreSQL、语义检索和站点授权。 |
| `tools/` | 按功能划分的冒烟测试、恢复演练和打包工具。 |
| `docs/family.example.md` | 可复制到本机 `data/family.md` 的[家庭背景模板](docs/family.example.md)。 |
| `data/` | 本机运行时生成的数据库、个人设定、授权和媒体目录。 |

## 测试

在 Python 环境中可先运行应用自检，再按改动范围选择 `tools/smoke_*.py`。CI 涵盖 Python 3.10／3.12、PG 恢复及 Android 构建。[仓库 CI 配置](https://github.com/BeiBaiNian/bubblepost/blob/master/.github/workflows/check.yml)

```sh
python -m pip install -r requirements/qq.txt
python -m bubblepost_pet --selftest
python tools/smoke_isolation.py
```

<details>
<summary>PG、浏览器、Android 和发布打包</summary>

- **业务存储。** 安装 PostgreSQL 16 工具及 `requirements/pg.txt`，运行 `python tools/check_pg_business_recovery.py --smokes`。脚本在随机回环端口启动独立 TLS 实例，用合成数据验证证书、应用权限、面板、索引、中断续迁、WAL 恢复及回执。可加 `--sqlite-snapshot 路径` 对账自己的只读副本，或用 `--fallback-root 已解包的回退目录` 验证接管。装好 `requirements/rag.txt` 和本地模型后，加 `--model-dir 模型目录 --capacity` 可复测质量及容量。
- **单独的 PG 检查。** `tools/smoke_pg_panel.py` 使用 `BP_TEST_PG_ADMIN_DSN` 指向允许创建临时库的开发实例，DSN 写入 `sslmode=verify-full` 和 `sslrootcert`。`python tools/check_pg_recovery.py` 演练 TLS／Transit、空库恢复与密钥轮换。已有专用测试 PG 和 Vault 时，可运行 `python -m bubblepost_pet --check-pg`。
- **浏览器。** 安装 `requirements/auth.txt` 和 Chromium 后，`python tools/smoke_auth.py --worker-probe` 与 `python tools/smoke_qq_password.py --browser` 使用本地模拟页面验证站点授权和 QQ 人工确认。`python tools/smoke_auth.py --browser-probe` 会访问真实哔哩哔哩登录页，只检查页面能否显示。
- **Android。** 在 Git 源码的 `android/` 下用 JDK 17、Android SDK 35 运行 `./gradlew testDebugUnitTest assembleDebug`，Windows 使用 `.\gradlew.bat testDebugUnitTest assembleDebug`。真实扫码、设备确认、站点撤权及签名升级需要在对应账号和真机上验收。

检查部署包可运行以下命令。它保留源码版本号。正式打包时去掉 `--no-bump`，脚本在包写入并校验后将源码版本递增一个 patch。新包内的 `BUILD-INFO.json` 记录包版本、Git 提交与 `dirty` 状态，无法识别 Git 来源时后两项为 `null`。

```sh
python tools/build_package.py dist/bubblepost-pet-deploy.tar.gz --no-bump
```

基于 `2436e5e` 的兼容回退包需在含基线提交的 Git 源码仓库中构建。当前工作树的回退暂存目录缺少 `deploy/grants.sql`，重新打包会在文件检查阶段中止。部署前须验证实际选用的回退产物能够接管同一 PG。[回退构建脚本](tools/build_pg_fallback.py)

</details>

## 反馈与贡献

遇到问题或有功能建议，可以在项目的 Issues 中说明操作系统、Python 版本、接入方式、存储后端、复现步骤和预期结果。日志请先隐去 QQ 号、令牌和私人聊天内容。提交代码时，在 Pull Request 里说明用户可见的变化与已运行的检查。本机 `.env`、`data/` 和签名密钥请保留在本地。[Issues](https://github.com/BeiBaiNian/bubblepost/issues) · [Pull requests](https://github.com/BeiBaiNian/bubblepost/pulls)

## 许可证

泡泡来信的项目代码采用 [MIT 许可证](LICENSE)。
