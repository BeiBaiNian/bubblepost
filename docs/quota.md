# OpenCode Go 额度

BubblePost 将模型响应里的 `usage.opencode.allowance` 记入本地 SQLite。管理面板展示 5 小时、本周和本月三个窗口的余额、用量及数据来源。本地累计只覆盖经当前实例发起的请求。

| 配置 | 用途 |
| --- | --- |
| `DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY` | 配置模型端点与凭据 |
| `GO_USAGE_PROBE` | 启用内置查询。模型地址含 `opencode` 且已配置 Key 时生效 |
| `GO_USAGE_URL` | 可选的自定义查询地址。请仅填写受信任的服务，请求会携带 API Key |
| `GO_ORG_ID` | 需要指定工作区时发送的组织 ID |
| `GO_USAGE_CACHE_SECONDS` | 查询结果缓存时长，默认 300 秒 |
| `GO_MONTHLY_LIMIT` | 覆盖代码中按模型选择的月额度上限 |

概览先显示本地额度，再异步查询官方数据。内置查询请求 `GET https://opencode.ai/zen/go/v1/usage`，以返回的百分比和重置时间更新对应窗口。接口超时、鉴权失败或缺少某个窗口时，使用对应窗口的本地累计。

额度详情页可查看查询时间和最近一次错误。「强制刷新官方数据」会绕过缓存。命令行可执行 `python -m bubblepost_pet --quota --refresh`。在聊天中发送「显示额度」可直接查本地累计。
