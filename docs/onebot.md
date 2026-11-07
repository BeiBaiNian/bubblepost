# 通过 OneBot 接入 QQ

BubblePost 使用 OneBot v11 的两个 HTTP 连接。以下示例适用于 BubblePost 与协议端运行在同一台机器的情况。使用 NapCat 时，先完成安装和登录，打开启动日志中显示的 WebUI 地址。[NapCat 文档](https://napneko.github.io/)

| 在协议端建立的连接 | 示例地址 | 用途 |
| --- | --- | --- |
| HTTP 服务端 | `127.0.0.1:3000` | BubblePost 调用它发送消息 |
| HTTP 客户端 / 事件上报 | `http://127.0.0.1:5700/` | 协议端将收到的事件发给 BubblePost |

在 BubblePost 的 `.env` 中设置：

```ini
ADAPTER=onebot
ONEBOT_API=http://127.0.0.1:3000
ONEBOT_LISTEN_HOST=127.0.0.1
ONEBOT_LISTEN_PORT=5700
ONEBOT_TOKEN=
OWNER_IDS=<你的QQ号>
GROUP_ENABLED=true
GROUP_REQUIRE_AT=true
```

如果 HTTP 服务端要求访问令牌，把同一值填入 `ONEBOT_TOKEN`。多个主人账号用逗号分隔。`GROUP_ALLOW_IDS` 可限制允许回复的群。

## 验证

1. 运行 `python tools/smoke_onebot.py`，用模拟事件检查 BubblePost 的收发链路。
2. 启动协议端后调用它的 `get_login_info` 接口确认登录账号。若设置了令牌，请带上相应的认证头。
3. 运行 `python -m bubblepost_pet`，从主人账号给宠物发一条私聊。在群聊里可以 @ 它发送 `/state`。

能发但收不到时，检查上报地址、端口和群聊过滤条件。能收到但发不出时，检查 `ONEBOT_API`、协议端的发送权限及令牌。Docker 桥接网络中的 `127.0.0.1` 指向容器自身，连接地址需按实际网络填写。
