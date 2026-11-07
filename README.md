# 泡泡来信 · BubblePost

泡泡来信是一只住在聊天软件里的电子宠物鱼。它能聊天、记录各个会话的记忆、自己玩游戏、写日记和发送表情包。管理面板可以查看运行状态、额度和记忆，也可以管理指令、人格和表情包。

仓库和部署目录使用 `bubblepost-pet`，Python 包使用 `bubblepost_pet`。管理面板显示项目名，宠物昵称通过 `PET_NAME` 单独设置。

## 本地启动

需要 Python 3.10 或更高版本。应用和测试均使用 Python 标准库。请在本文件所在目录运行命令。

```powershell
# Windows，首次使用时运行
Copy-Item .env.example .env
python -m bubblepost_pet --selftest
python -m bubblepost_pet
```

Linux 或 macOS 首次使用时执行 `cp .env.example .env`，再用 `python3` 运行相同命令。默认接入终端，API Key 留空时使用模拟回复。接入模型时在 `.env` 设置 `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL` 和 `DEEPSEEK_MODEL`。

## 管理面板

在本地 `.env` 设置以下管理面板参数，并在项目根目录启动应用。Windows 使用 `python -m bubblepost_pet`；Linux/macOS 使用 `python3 -m bubblepost_pet`。应用和面板共用进程，使用期间需要保持终端窗口运行。

```ini
ADMIN_ENABLED=true
ADMIN_HOST=127.0.0.1
ADMIN_PORT=5800
ADMIN_TOKEN=<自行生成的随机令牌>
```

在浏览器打开 `http://127.0.0.1:5800/?token=<你的令牌>`。概览先展示本地统计，启用远程额度查询时自动更新额度卡片。表情包库支持 PNG、JPEG、GIF 和 WebP，单张上限 5 MiB。点击卡片上的「编辑」可修改名称和描述。

Android 客户端的首版范围、服务器连接方式及 APK 验收步骤见 [App 开发计划](docs/android-app-plan.md)。

## 接入与配置

| 用途 | 操作 |
| --- | --- |
| QQ | 按 [OneBot 接入指南](docs/onebot.md) 配置接收上报和发送接口 |
| Telegram | 设置 `ADAPTER=telegram`、`TELEGRAM_BOT_TOKEN`。可用 `TELEGRAM_CHAT_ID` 指定对话 |
| 额度统计 | [OpenCode Go 额度说明](docs/quota.md) |
| 人格 | 在面板「人格」页保存后，下一次对话生效 |
| 记忆、作息和主动行为 | 见 [.env.example](.env.example) 中的分组配置 |

常用命令有 `python -m bubblepost_pet --state`、`--stats`、`--quota`、`--memory` 和 `--stickers`。终端聊天可输入 `/quit` 退出，完整命令见 `python -m bubblepost_pet --help`。

## 目录

| 位置 | 内容 |
| --- | --- |
| `bubblepost_pet/` | Python 包。入口为 `__main__.py`，聊天接入、宠物行为、存储和额度分别在 `adapters.py`、`life.py`、`store.py` 和 `quota.py` |
| `bubblepost_pet/admin.py`、`bubblepost_pet/web/` | 管理面板的 HTTP 路由、HTML 模板、CSS 和浏览器脚本 |
| `docs/`、`deploy/` | 接入文档和 Linux 部署脚本 |
| `tools/` | 冒烟测试和发布打包工具 |
| `data/` | 本机数据库、会话目标、个人设定和可编辑的表情包库，由应用管理 |

首次启动会创建 `data/stickers/` 图库。仓库暂不分发内置表情包，把自己的图片（PNG、JPEG、GIF、WebP）放进该目录即可使用，面板「表情包」页可维护名称与描述。已有图库继续使用原目录。备份个人实例时请保存 `.env` 和整个 `data/`，复制 SQLite 文件前先停止服务。

从旧目录迁移已有实例时，先停掉旧进程，备份并将 `.env` 和整个 `data/` 一起放入新目录。默认库名为 `data/bubblepost-pet.db`；如果同时重命名数据库，请给现存的 `-wal`、`-shm` 和 `-journal` 文件更换相同的前缀，并在 `.env` 核对 `DB_PATH`。已使用自定义数据库路径的实例可以继续指向原库。在 Linux 上切换 systemd 单元前先停用旧单元，再启动 `bubblepost-pet.service`。

## 测试与打包

```sh
python -m bubblepost_pet --selftest
python tools/smoke_isolation.py
python tools/smoke_onebot.py
python tools/smoke_chunked.py
python tools/smoke_group.py
python tools/build_package.py dist/bubblepost-pet-deploy.tar.gz
```

部署包解压后顶层目录为 `bubblepost-pet/`。打包器按清单收集应用源码、面板资源和文档；本机专用的启动脚本不进入部署包。`.env`、运行数据和数据库备份只在本机保存。Linux 上可以从解压目录运行 `python3 -m bubblepost_pet`；面向 RHEL 系的 NapCat 和 systemd 安装流程见 [部署脚本](deploy/install.sh)。

## 许可证

[MIT](LICENSE)
