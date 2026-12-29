# TouchFish V5 性能调优、可信反代与 TLS 卸载运维手册

## 1. 反向代理与真实 IP 配置（防 `X-Forwarded-For` 伪造）

当服务端运行在 Nginx / Caddy / Cloudflare 等反向代理之后时，请在 `res/<port_api>/config.json` 中显式配置可信代理网段：

```json
{
  "reverse_proxy_enabled": true,
  "proxy_count": 1,
  "trusted_proxy_cidrs": "172.18.0.0/16,10.0.0.0/8"
}
```

* **本机同机反代**（Nginx 与 TouchFish 同机监听 `127.0.0.1`）：保持默认 `"trusted_proxy_cidrs": "127.0.0.1/32,::1/128"` 即可。
* **Docker / 异机反代示例**：必须把反代所在内网网段（如 `172.18.0.0/16` 或反代宿主机 IP `10.10.0.5/32`）加入 `trusted_proxy_cidrs`。**若保持默认仅回环而反代在容器/异机上，服务启动会打印告警，且所有客户端将被识别为反代 IP 并共享同一限流桶。**
* **安全边界**：HTTP 与 WebSocket 层均只信任来自 `trusted_proxy_cidrs` 的 `X-Forwarded-For`，并对非可信直连或长度不足 `proxy_count` 的伪造头部自动回退为真实 TCP 对端 IP。严禁在公网直连环境下配置 `0.0.0.0/0`。

---

## 2. 可选 TLS 卸载明文模式（`transport_encryption_mode = "optional"`）

默认模式（`"transport_encryption_mode": "required"`）要求 secret HTTP 接口和 WebSocket 业务消息使用加密信封。注意：即使 required 模式启用，服务端仍同时兼容 V1 和 V2 加密。

仅 V2 加密提供保护。协议细节见 [HTTP 信封](api/main.md#对于-secret-类型)和 [WebSocket 握手](api/notification.md#建立连接)。

### 启用明文卸载

当且仅当外层反向代理已终结 HTTPS/WSS TLS，且**反代 → 源站一跳为受信任隔离内网或内部 TLS 链路**时，可启用双模卸载（老加密客户端仍可同端口兼容连接）：

```json
{
  "reverse_proxy_enabled": true,
  "proxy_count": 1,
  "trusted_proxy_cidrs": "172.18.0.0/16",
  "transport_encryption_mode": "optional",
  "plaintext_shared_secret": "replace-with-random-32byte-hex-secret"
}
```

* **非回环网段强制共享密钥**：当 `trusted_proxy_cidrs` 包含非回环网段时，必须同时配置非空 `plaintext_shared_secret`（由反代在转发时注入请求头 `X-TF-Plaintext-Secret: <secret>`），否则明文卸载请求将被拒绝。
* **客户端显式声明**：支持卸载的客户端通过 HTTP 请求头 `X-TF-Plaintext: 1` 或 WS 首帧 `{"type": "REQ.PLAIN_TRANSPORT"}` 声明明文通道；不会对加解密失败请求做静默降级。
* **热切换收紧**：通过 `/auth/server_settings/update` 将 `transport_encryption_mode` 从 `optional` 切回 `required` 时，服务端会立即以 `1008 (Encryption required)` 主动断开所有存量明文 WS 连接。

---

## 3. WebSocket 限流与重启重连风暴 Runbook

| 配置项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `ws_auth_concurrency` | `16` | WS 握手 RSA/JWT 并发工作线程许可数 |
| `ws_auth_rate_limit` | `60` | 每真实 IP 每 60s 允许建连握手次数（`0` 不限） |
| `ws_auth_fail_rate_limit` | `10` | 仅在 JWT 验签提取出可信 `uid` 后的每 `(ip, uid)` 60s 失败次数上限 |
| `ws_auth_anon_fail_rate_limit` | `30` | 畸形首帧/验签失败的匿名每 IP 60s 失败上限（不阻断已持合法 JWT 用户） |
| `ws_msg_rate_limit` | `10` | 每 `uid` 每秒允许发送的 WS 消息条数（`0` 不限） |
| `ws_hotpath_merged` | `true` | 合并 WS 消息热路径的 `to_thread` 调度，可热切 `false` 回滚旧路径 |

* **校园网/机房重启重连风暴处置**：默认 `ws_auth_rate_limit = 60`（1 次/秒/IP）可承载常规 NAT 并发；若遇到服务器重启导致同一 NAT 出口下数百客户端在数秒内同时重连，可通过管理员接口 `/auth/server_settings/update` 临时将 `ws_auth_rate_limit` 调大至 **`300`**（或内网环境设为 `0`），待风暴平息后再恢复为 `60`~`120`。**注意**：服务端不会对未验签的 token 豁免限流，以防止攻击者构造随机 token 触发 RSA 解密 DoS。

---

## 4. 热点缓存策略（SQLite vs 外部数据库）

* **SQLite 单机模式**：`HotCache` 默认 TTL **`30s`** + 全路径写时失效（基于 per-key 单调版本号防止并发读写脏回填）。可通过 `hot_cache_ttl_seconds` 调整，`0` 表示彻底关闭。
* **外部数据库（MySQL 8 / PostgreSQL）多实例模式**：
  * **强制禁用关系与风控缓存（`TTL = 0`）**：`PunishmentsDb`（封禁/禁言）、`is_friend`（好友/拉黑状态）与 `GroupDb`（群成员列表）在非 SQLite 方言下强制不缓存，确保多实例部署时踢人、拉黑、封禁零延迟生效。
  * **资料与偏好缓存（`TTL = 2s`）**：仅 `uid_query`、`get_show_status_flags` 与 `room_preferences` 保留 `2s` 短 TTL 缓存（可通过 `hot_cache_ttl_seconds: 0` 全部关闭）。
