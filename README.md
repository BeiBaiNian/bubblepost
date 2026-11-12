# 泡泡来信 · BubblePost

泡泡来信是一只住在聊天软件里的电子宠物鱼。它能聊天、按会话保存记忆、自己玩游戏、写日记和发送表情包。网页管理面板与 Android App 共用同一实例的数据，支持状态、额度、记忆、指令、人格和表情包管理。

仓库与部署目录使用 `bubblepost-pet`，Python 包使用 `bubblepost_pet`。面板项目名为「泡泡来信」，宠物昵称通过 `PET_NAME` 单独设置。

## 功能

- 私聊、群聊、引用图片、会话隔离和长期记忆。
- 链接正文/字幕总结、长文分块、跨历史追问和异步完成通知。
- 内容原文/分块查看、标题/摘要/感想/正文编辑、会话绑定与投递记录管理。
- 本人站点授权、隔离浏览器扫码与人工验证、加密会话和授权后任务恢复。
- 白名单内自主阅读、内容归纳、主人私聊分享与每日汇总。
- 宠物数值、作息、主动行为、日记和自定义人格。
- OpenCode Go 本地与官方额度统计。
- 响应式管理面板：移动端四项导航、设置中心和记忆卡片详情。
- Kotlin Android 客户端：安全连接、Keystore 凭据、同源 WebView、系统文件选择与 QQ 登录桥接。
- OneBot/NapCat、Telegram 与终端接入；NapCat 统一启动、面板扫码/快速登录和限频掉线恢复。

## 快速启动

需要 Python 3.10 或更高版本。应用与测试只使用 Python 标准库，请在本文件所在目录运行命令。

```powershell
# Windows
Copy-Item .env.example .env
python -m bubblepost_pet --selftest
python -m bubblepost_pet
```

Linux 或 macOS：

```sh
cp .env.example .env
python3 -m bubblepost_pet --selftest
python3 -m bubblepost_pet
```

默认使用终端接入；API Key 留空时使用模拟回复。模型、OneBot、管理面板和行为配置均在 `.env` 设置，完整字段见 [.env.example](.env.example)。

本地管理面板示例：

```ini
ADMIN_ENABLED=true
ADMIN_HOST=127.0.0.1
ADMIN_PORT=5800
ADMIN_TOKEN=<自行生成的随机令牌>
```

打开 `http://127.0.0.1:5800/?token=<你的令牌>`。公网部署应使用 HTTPS 或 SSH 隧道，不要直接暴露 NapCat WebUI、扫码页面或 OneBot 管理接口。

## NapCat 统一启动与 QQ 登录

Windows 安装 NapCat.Shell 与官方 QQNT 后，在 `.env` 设置 `ADAPTER=onebot`、`NAPCAT_MANAGED=true`，再运行 `.\run.ps1` 或 `启动管理面板.bat`。自动搜索不到 NapCat 时，只需在 `NAPCAT_WINDOWS_EXE` 填写 `NapCat.Shell.exe` 的完整路径。启动器会在 `data/napcat-windows/` 生成内网配置、启动 NapCat+QQNT 和 BubblePost；检测到其他 NapCat 实例时会先要求正常关闭，避免混用配置目录。

Linux 服务器使用统一 Compose：

```sh
# 首次及每次启动：渲染缺失密钥和内网配置，然后拉起两个服务
bash deploy/start.sh

# 显式查看含管理 token 的本机面板地址
python3 deploy/render_config.py --show-panel-url

# 已完成初始化后，也可直接执行
docker compose up -d
```

NapCat WebUI 与 OneBot 不发布主机端口；管理面板默认仅绑定 `127.0.0.1`，公网访问应通过 HTTPS 反向代理。QQ 数据、NapCat 配置与 BubblePost 数据均持久化。`NAPCAT_IMAGE` 可指定 NapCat 镜像，生产环境应在验证后固定版本或 digest，不要盲目追随 `latest`。

在「设置 → QQ 通道」可查看 NapCat/OneBot 状态、展示或刷新二维码、取消本次扫码、选择历史会话快速登录、设置自动登录账号和受控重启。掉线后先等待 NapCat 自身重连，超过宽限期才按冷却时间和每小时上限执行恢复；快速登录失败才转入扫码。原始 WebUI token、签名凭据和二维码内容不进入业务数据库、诊断或日志。设备锁、新设备验证和短信验证仍由本人在官方流程中完成。

Android App 复用同一面板。同机操作时点击「保存二维码」，再点击「打开手机 QQ」，在 QQ 的「扫一扫 → 相册」中选择图片并确认，最后返回 App 等待上线。Android 10 及以上直接写入系统相册，旧版本会请求一次相册写入权限。不同 QQ 版本的相册识别能力可能变化，失败时改用两台设备扫码或历史会话快速登录；该路径仍需真机验收。

## 内容阅读与自主访问

在 QQ 里直接发送公开网页、哔哩哔哩或抖音链接。宠物会先确认接收，读取成功后把总结发回原会话；消息里同时写问题时，会在读完后回答该问题。之后可继续说“这个链接”“刚才那篇”“视频里为什么……”追问，正文和分块不依赖普通聊天历史保存。

管理面板的“设置 → 内容”提供以下能力：

- 添加精确链接、链接前缀或域名白名单，控制自主发现和访问。
- 设置发现间隔、每日内容数、主动分享上限和日报时间。
- 查看标题、读取范围、摘要、失败原因，并重试或删除内容。

自主访问默认关闭，空白名单不会抓取任何网站。用户明确发送的链接不要求白名单，但两种路径都会拦截私网地址、非法重定向、超限响应和不支持的文件。域名写成 `example.com` 只允许该主机，写成 `.example.com` 才同时允许其子域名。不会绕过登录、验证码、付费或平台风控；只有标题和简介时会明确说明，不冒充看完了完整视频。

汇报明确失败时会限次退避重试；如果连接异常导致“可能已发出但结果未知”，则标记为 `unknown` 并停止自动重发，可在管理面板“汇报记录”里人工确认后重试，避免重复打扰。

无字幕媒体可在独立虚拟环境中安装 `faster-whisper`，并准备 `ffmpeg` 后开启 `CONTENT_ASR_ENABLED=true`。虚拟环境位于项目内时，用该环境的 Python 启动主程序；未启用或缺少依赖不影响网页、字幕和聊天功能。

### 内容与汇报管理

管理面板的“内容记录”支持查看完整原文、摘要、感想和带时间的分块，并可编辑标题、作者、主题、摘要、感想与正文。只有 `ready` 内容允许编辑，避免后台任务覆盖人工修改。正文变化后会重新计算指纹和分块，后续追问使用修正后的正文；原字幕/转写时间戳会归零，只改其他字段则保留分块。删除内容会清理原文、分块、会话绑定和单项分享记录，但不会撤回已发送消息，也不会自动改写已生成的记忆或日记。

“汇报记录”是用于投递、重试和审计的独立副本，不是 Agent 的阅读资料。可查看目标、状态、关联内容和完整文案，也可编辑或删除记录；编辑不改变投递状态，`sending` 中禁止并发修改。已发送记录不会重发，`unknown` 仍需人工确认后才能重试。

### 本人站点授权（可选）

首版提供哔哩哔哩官方登录页的授权入口，不接入未核实的私有登录 API，也不表示所有登录网站都能自动读取。遇到登录墙时，内容任务进入 `auth_required`，遇到安全验证时进入 `manual_verification_required`；这两种状态都不会消耗抓取失败次数或被后台反复抓取。管理面板和原聊天会话会提示主人前往“设置 → 内容 → 站点授权”。`429` 使用独立的 `rate_limited` 状态和退避时间；明确的动态空壳页进入 `browser_required`，不会误报为登录授权问题，也不会自动反复请求。

在独立虚拟环境中，用该环境的 Python 安装可选组件和 Chromium：

```sh
python -m pip install -r requirements-auth.txt
python -m playwright install chromium
```

然后用同一个虚拟环境启动主程序，并在 `.env` 设置：

```ini
CONTENT_AUTH_ENABLED=true
CONTENT_AUTH_SESSION_SECONDS=600
CONTENT_AUTH_KEY_FILE=           # 默认与数据库同目录：content-auth-master.key
CONTENT_AUTH_HEADLESS=true
```

在面板点击“开始授权”后，页面显示平台官方登录页的实时画面、本次授权有效期和剩余时间。本人可以扫码、点击、滚动和输入；验证码或设备验证也只能由本人完成。内容记录中的“去授权”可直接进入同一面板。Android App 复用同源管理面板，不放开第三方 WebView 跨域；外部 HTTP/HTTPS 登录或 OAuth 页面交给系统浏览器，返回 App 后仍可查询原面板状态。同一部手机无法直接扫描自己屏幕里的二维码时，可改用官方页面提供的其他登录方式，或在电脑/另一设备上打开面板扫码。授权浏览器每次使用新的隐身上下文，只导航到白名单公网地址并禁止下载；成功后只导出有效站点 Cookie，用 AES-GCM 加密保存。主密钥和密文分离，二维码、登录画面和键盘输入不写入业务数据库或日志。凭据不会进入模型、记忆、QQ 消息或前端状态接口。

授权成功后，等待任务自动恢复，完成通知仍发回原会话。授权过期、取消、撤销和浏览器进程重启均有明确状态，可重新授权；过期状态会在面板查询时及时更新，取消或撤销后，旧浏览器回调不能重新写回授权成功。撤销会删除加密凭据。`data/` 不进入 Git 或部署包，备份时应分别保护数据库、`content-auth-master.key` 与 `data/content-auth/`，不要把主密钥公开或随开源包分发。功能默认关闭，设置 `CONTENT_AUTH_ENABLED=false` 即可退回公开阅读；缺少可选依赖时不会以明文保存凭据。

站点授权不绕过验证码、付费或平台风控，扫码成功也不代表可以不受限制地自动抓取。未适配的网站会提示改为提供允许阅读的正文或字幕，不会要求用户在 QQ 里发送密码或 Cookie。

## 目录

| 位置 | 内容 |
| --- | --- |
| `bubblepost_pet/` | Python 包；入口为 `__main__.py` |
| `bubblepost_pet/admin.py`、`bubblepost_pet/web/` | 管理面板路由、模板、CSS 和浏览器脚本 |
| `android/` | Kotlin Android 客户端、Gradle 工程和 JVM 测试 |
| `deploy/` | 统一 Compose 构建与配置渲染、Linux 初始化和脱敏诊断 |
| `docker-compose.yml` | NapCat+QQNT 与 BubblePost 单入口部署；不公开 NapCat/OneBot 端口 |
| `tools/` | 冒烟测试和发布打包工具 |
| `docs/family.example.md` | 可公开的家庭背景空白模板；其他使用与运维笔记不随仓库发布 |
| `data/` | 本机数据库、个人设定、会话目标和图库；不进入 Git 或标准部署包 |

## 测试

```sh
python -m bubblepost_pet --selftest
python tools/smoke_isolation.py
python tools/smoke_onebot.py
python tools/smoke_chunked.py
python tools/smoke_group.py
python tools/smoke_content.py
python tools/smoke_content_edge.py
python tools/smoke_auth.py
python tools/smoke_content_admin.py
python tools/smoke_napcat_client.py
python tools/smoke_qq_channel.py
python tools/smoke_qq_admin.py
python tools/smoke_deploy.py
python tools/smoke_build.py
```

授权测试默认完全离线。安装了可选浏览器组件后，可以额外验证真实 Chromium 的截图、点击和 Cookie 导出闭环；页面由本地注入，不访问外部网站：

```sh
python tools/smoke_auth.py --worker-probe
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
```

例如源码为 `0.1.0` 时，正式包版本为 `0.1.0`，成功后源码变为 `0.1.1`；下一次正式包版本即为 `0.1.1`。只有部署包完整写入并校验成功后才递增，打包失败不会虚增版本。次版本（如 `0.2.0`）由人工明确调整，不由脚本自动提升。

`.env`、`data/`、本机启动脚本、构建产物、ASR 模型缓存、签名密钥和本地运维笔记均不进入公开仓库。

## 许可证

[MIT](LICENSE)
