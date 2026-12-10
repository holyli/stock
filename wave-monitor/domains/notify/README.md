# 域 · notify（推送）

## 业务逻辑
企业微信群机器人 markdown 推送。`webhook key` 只存 `~/.env`（`WECOM_WEBHOOK_KEY`），禁止硬编码/入 git/打日志。
- `send_signal`：买卖点信号（`format_signal`）。
- `send_trade`：成交通知。
- `send_risk_exit`：风控卖点原因（简短）。
- 失败不影响主流程（只记日志）。

## 代码位置
| 文件 | 职责 |
|---|---|
| `notifier.py` | `Notifier`（`send_signal`/`send_trade`/`send_risk_exit`/`_post`）、`format_signal`/`format_trade`/`fmt` |

## 配置键
`notify.webhook_key_env`、`notify.rate`（频率上限 20 条/分钟）。

## 对外接口（api.py）
`Notifier`、`format_signal`、`format_trade`、`fmt`。

## 变更记录
- 2026-12-06：新增 `send_risk_exit`。
- 2026-12-09：随业务域重构移入 `domains/notify/`。
