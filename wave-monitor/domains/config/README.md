# 域 · config（配置中心）

## 业务逻辑
本地网页查看并修改 `config.yaml`，改完下一轮扫描自动生效（项目无常驻进程，每轮 task 重新加载配置）。写回保留全部注释与格式，每次保存生成版本快照，支持查看 diff 与一键回滚到指定版本。

## 代码位置
| 文件 | 职责 |
|---|---|
| `schema.py` | 配置项元数据（分组/键路径/控件/只读标记），从实际 cfg 动态生成字段；buy_filter 可排序 |
| `store.py` | 定点写回（保注释）、symbols 按 code 改 mode、buy_filter 重排、版本管理、原子替换 |
| `auth.py` | 鉴权：PBKDF2 口令哈希、HMAC 会话 Cookie（2h）、CSRF token、登录限流 |
| `server.py` | 标准库 `ThreadingHTTPServer`（绑 127.0.0.1:8765）+ 鉴权路由 + API |
| `page.html` | 前端页面（登录框 + 左导航 + 右表单 + 历史版本） |
| `api.py` | 对外接口 |

## 启动与鉴权（重要）
1. **先设口令**（一次性）：`.venv/bin/python -m domains.config.server --set-password`
   - 口令以 PBKDF2 哈希写入 `~/.env` 的 `CONFIG_WEB_PASSWORD_HASH`（权限 600，不回显）。
   - **未设口令服务拒绝启动**（防止公网裸奔）。
2. 手动启动（调试）：`.venv/bin/python -m domains.config.server` → 浏览器打开 `http://127.0.0.1:8765`，输入口令登录。
3. 生产：由 launchd `com.wave-monitor.config` 常驻自启（见 `install.sh` 提示手动注册）。
4. 外网：cloudflared 隧道 `com.wave-monitor.config-tunnel` 常驻；拿到固定域名后填入 `scan_log.py` 的 `SETTINGS_URL`。
   - 隧道是 HTTPS；本地直连 HTTP 时 Cookie 不带 Secure 属性（按 `X-Forwarded-Proto` 自动判断）。
5. 会话 2 小时；服务重启后旧会话失效（签名密钥进程随机）。写操作需 CSRF token。

## 安全要点
- 口令只存 `~/.env`（哈希），禁止硬编码、入 git、打日志。
- 所有 API 需登录：`/api/login` 外一律校验会话 Cookie；写操作（preview/save/rollback）额外校验 `X-CSRF-Token`。
- 登录失败按 IP 限流（5 次锁 60 秒）；日志不记口令。
- Cookie 属性 HttpOnly + SameSite=Strict；HTTPS 下加 Secure。

## 编辑边界（重要）
- `symbols`：只可改 `mode`（trade=参与交易 / observe=仅观察）；code/name/period 只读（项目红线 `constraints.md` #3）。
- `general.timezone`、`notify.webhook_key_env`：只读；webhook 真实密钥在 `~/.env`，页面不读不显。
- `buy_filter`：可拖拽调整顺序；顺序由 YAML 键序承载。过滤条件是布尔 AND 组合，顺序不影响信号结果。
- 只读项在 schema 标 `readonly`，前端禁用、后端 `apply_changes` 二次拒绝。

## 配置读取兼容
生产 config.yaml 用新结构（`buy_filter`/`sell_rules`/`backfill`）。读取点（`main.py`/`sell_rules.py`/tools）保留对新旧结构的兼容回退（`new or old or {}`），便于旧备份/旧测试夹具仍可读；生产只有一份新结构，不构成双源。

## 版本管理
- 每次保存前把改动前内容快照到 `data/config_versions/config.vNNNN.yaml`，记入 `index.json`。
- 回滚 = 用历史快照覆盖 config.yaml，并再追加一条版本记录（不删历史）。
- 最多保留最近 30 个版本。旧 `config.yaml.bak.*` 为旧结构，本工具不读写它们。

## 对外接口（api.py）
`build_schema`、`read_config`、`preview_diff`、`apply_changes`、`history`、`get_version`、`rollback_to`、`serve`。

## 变更记录
- 2026-12-12：初始版本。配置顶层重组（buy_filter/sell_rules/backfill）、观察开关、版本管理、过滤顺序可调。
