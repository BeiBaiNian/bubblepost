# 泡泡来信 · BubblePost

泡泡来信是一只住在聊天软件里的电子宠物鱼。它能聊天、按会话保存记忆、自己玩游戏、写日记和发送表情包。网页管理面板与 Android App 共用同一实例的数据，支持状态、额度、记忆、指令、人格和表情包管理。

仓库与部署目录使用 `bubblepost-pet`，Python 包使用 `bubblepost_pet`。面板项目名为「泡泡来信」，宠物昵称通过 `PET_NAME` 单独设置。

## 功能

- 私聊、群聊、引用图片、会话隔离和长期记忆。
- 链接正文/字幕总结、长文分块、跨历史追问和异步完成通知。
- 白名单内自主阅读、内容归纳、主人私聊分享与每日汇总。
- 宠物数值、作息、主动行为、日记和自定义人格。
- OpenCode Go 本地与官方额度统计。
- 响应式管理面板：移动端四项导航、设置中心和记忆卡片详情。
- Kotlin Android 客户端：安全连接、Keystore 凭据、同源 WebView 和系统文件选择。
- OneBot/NapCat、Telegram 与终端接入，Linux systemd 运维和 NapCat 看门狗。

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

## 内容阅读与自主访问

在 QQ 里直接发送公开网页、哔哩哔哩或抖音链接。宠物会先确认接收，读取成功后把总结发回原会话；消息里同时写问题时，会在读完后回答该问题。之后可继续说“这个链接”“刚才那篇”“视频里为什么……”追问，正文和分块不依赖普通聊天历史保存。

管理面板的“设置 → 内容”提供以下能力：

- 添加精确链接、链接前缀或域名白名单，控制自主发现和访问。
- 设置发现间隔、每日内容数、主动分享上限和日报时间。
- 查看标题、读取范围、摘要、失败原因，并重试或删除内容。

自主访问默认关闭，空白名单不会抓取任何网站。用户明确发送的链接不要求白名单，但两种路径都会拦截私网地址、非法重定向、超限响应和不支持的文件。域名写成 `example.com` 只允许该主机，写成 `.example.com` 才同时允许其子域名。不会绕过登录、验证码、付费或平台风控；只有标题和简介时会明确说明，不冒充看完了完整视频。

汇报明确失败时会限次退避重试；如果连接异常导致“可能已发出但结果未知”，则标记为 `unknown` 并停止自动重发，可在管理面板“汇报记录”里人工确认后重试，避免重复打扰。

无字幕媒体可在独立虚拟环境中安装 `faster-whisper`，并准备 `ffmpeg` 后开启 `CONTENT_ASR_ENABLED=true`。虚拟环境位于项目内时，用该环境的 Python 启动主程序；未启用或缺少依赖不影响网页、字幕和聊天功能。

## 目录

| 位置 | 内容 |
| --- | --- |
| `bubblepost_pet/` | Python 包；入口为 `__main__.py` |
| `bubblepost_pet/admin.py`、`bubblepost_pet/web/` | 管理面板路由、模板、CSS 和浏览器脚本 |
| `android/` | Kotlin Android 客户端、Gradle 工程和 JVM 测试 |
| `deploy/` | Linux 初始化、NapCat 诊断和看门狗脚本 |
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
python tools/smoke_build.py
```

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
