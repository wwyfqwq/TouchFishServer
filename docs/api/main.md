# TouchFishServer V5 API 文档，主页面

欢迎参阅 TouchFish V5 API 文档（对于 TouchFishServer V5，下简称 TFV5），对于查阅你需要使用的 API 前，请仔细阅读该文档，以免造成不必要的误解和麻烦。

本文章主要介绍 TFV5 API 中的约定俗成以及加密规定，作为所有 API 的基础。

因为 TFV5 API 体系较为庞大，如有问题可在 Github 上或 TF 群里咨询。

**错误访问和访问失败可能会返回 API 规定的结果，也可能返回空 JSON 或字符串 `Wrong Requests!`。**

**请不要频繁访问 API，遵循服主要求。**

## 文档目录

- [avatar.md](avatar.md) 用户、群聊、论坛头像和服务器标志，以及[批量资料快照](avatar.md#资料快照)和[资料变更提示](notification.md#资料变更提示)
- [operations.md](operations.md) 公告、工单和处罚相关 API
- [auth.md](auth.md) 账号相关 API
- [forum.md](forum.md) 论坛相关 API
- [info.md](info.md) 服务器信息 API
- [file.md](file.md) 文件存储 API
- [friend.md](friend.md) 好友相关 API
- [group.md](group.md) 群聊相关 API
- [message.md](message.md) 消息与聊天相关 API
- [notification.md](notification.md) 通知系统与实时推送 API
- [search.md](search.md) 用户/群组搜索 API
- [sticker.md](sticker.md) 表情包相关（为什么要单开呢？我也不知道） API
- [errors.md](errors.md) 错误码、详细错误响应与兼容规则
- [jwt_keys.md](../jwt_keys.md) JWT 签名密钥、JWKS / Discovery 与外部平台接入（运维与安全）

- [inventory.md](inventory.md) 按路径或推送类型查找接口
- [认证能力协商](info.md#功能开关和客户端能力) 登录和刷新协议的兼容说明

## 文档约定

约定 1：secret 类型的 API 条目前面**不加**星号，public 类型的 API 条目前面**加**星号。

> 例如：
> `* /get_rsa_pub` 获取该服务器的 RSA 公钥。

至于何为 secret 类型 API，何为 public 类型 API，详见[API类型和对应请求方法](#api-类型和对应请求方法)。

约定 2：要带~~用户 uid 和密码~~ 验证信息的 API 条目前面**加** ^ 号，不带~~用户 uid 和密码~~ 验证信息的 API 条目前面**不加** ^ 号。

**~~用户密码~~ 验证信息要以明文字段放在真正的请求体里**，但保证带有 ^ 号的一定不加 * 号。以确保密码传输时仍走 secret 类型加密。

对于约定 2 中如何上传请求体，详见[API类型和对应请求方法](#api-类型和对应请求方法)。

约定 3：`<access_token>`、`<refresh_token>` 分别表示登录或刷新后取得的访问令牌和刷新令牌。API 中 `<uid>` 表示填入用户编码的占位符，`<fid>` 表示填入论坛编码的占位符，`<gid>` 表示填入群聊编码的占位符，`<aid>` 表示填入公告编码的占位符。

## 获取服务器的 RSA 公钥

持有 RSA 公钥是访问 TFV5 API 的必要前提，否则你将无法访问大部分的 TFV5 API（因为它们都需要加密）。

以下是获取 RSA 公钥的 API：

- `* GET /get_rsa_pub` 获取该服务器的 RSA 公钥。

请求体：无。

返回值：PEM 格式的 RSA 公钥文件，文件名为 `<port_api>.pem`，其中 `port_api` 是服务器的 API 端口。

服务器在部署成功后会自动生成公钥哈希值，TFV5 要求部署者将哈希值通过可靠的方式公布于用户中。**为防止中间人攻击，务必对公钥文件进行 SHA256 哈希并校对部署者提供的公钥哈希值**。

> 注意：`/get_rsa_pub` 返回的是 **请求信封加密**用的 RSA 公钥，与 JWT 签名公钥是两套密钥。
> 如果服务器启用了非对称 JWT 签发，外部平台应改用 `GET /.well-known/jwks.json` 获取 JWT 验签公钥；
> 元数据见 `GET /.well-known/openid-configuration`。默认 HS256 模式下 JWKS 为空数组；
> 若 `jwt_issuer` 不是 `http(s)` 绝对 URL（如默认的 `"7001"`），该端点返回 `404 issuer_not_configured`。
> 详见[账号文档](auth.md)与 [JWT Keys](../jwt_keys.md)。

## API 类型和对应请求方法

TFV5 API 分为两类：secret 和 public。

> 下文及各分册的 JSON 结构中，`<...>` 代表应填入的值，竖线 `|` 表示任选其一，`...` 表示省略的字段或数组元素。标有“示例”的请求体给出了具体值；请将示例中的 token 和编号换成自己的。

约定4：TFV5 API 文档中，secret 请求类型一般为 POST，public 请求类型一般为 GET。

对于 secret 请求，请使用 RSA + AES 混合加密，服务器将返回使用你的 AES 密钥加密后的值。对于 public 请求，请明文上传请求体。

### 对于 secret 类型

**务必先获取服务器的 RSA 密钥并校对**。

新客户端优先使用 V2，旧客户端可以继续发送不含 `v` 的 V1 信封。两种版本仍使用相同的业务认证规则。

#### 客户端如何选择版本

首次连接未确认版本的服务器时，客户端先用 V2 向 `POST /auth/validate` 发送加密的 `{"detail_error":true,"envelope_probe":true}`，不附带账号、密码或 token。此时收到加密的 `401 AUTH_NOT_AUTHENTICATED` 属于预期结果，能通过 V2 认证即确认服务器支持 V2。

仅当探测返回 HTTP 200 和文本 `Wrong Requests!` 时，客户端才用 V1 发送第二次无凭据探测。更新后的服务端在探测响应中附带 `envelope_version: 2`；旧服返回可解密的 `401 AUTH_NOT_AUTHENTICATED` 且未声明 V2 时，客户端暂用 V1，最多缓存 10 分钟。HTTP 和 WebSocket 共用版本选择结果。

客户端按服务器地址和端口持久记录已确认的 V2 支持。登录失败、超时、限流、时钟偏差或响应认证错误不会触发业务请求改用 V1 重发。旧服的 V1 连接没有 V2 的防重放保护。

WebSocket 使用[独立握手和帧格式](notification.md#建立连接)。

#### V2 请求（推荐）

**V2 提供更加强大的安全性保护，但仍然基于 RSA + AES，不保证量子安全**

（至于现在要不要关心量子安全不如去问 Anthropic）

以 `POST /auth/validate` 为例，外层 JSON 如下。

示例时间戳仅用于说明格式。

```json
{
    "v": 2,
    "ts": 1700000000,
    "iv": "<Base64 随机数>",
    "key": "<Base64 RSA 密文>",
    "content": "<Base64 密文及认证标签>"
}
```

1. 每次请求用安全随机数生成器生成**全新的 32 字节 AES 密钥**和 12 字节 IV。将 IV 首字节最高位置 0。`ts` 是 Unix 时间戳，单位为秒，`v` 和 `ts` 都是 JSON 整数。
2. 将 ASCII 前缀 `TFHTTP2:` 与原始密钥字节拼接，用服务器 RSA 公钥加密。使用 OAEP，摘要和 MGF1 均为 SHA-256，标签为空。结果放入 `key`。
3. 将业务 JSON 对象（包括需要的 `token`、`detail_error` 等）编码为 UTF-8，用 AES-256-GCM 加密。附加认证数据（AAD）为 UTF-8 字符串 `TFHTTP2:POST:<路径>:<ts>`，例如 `TFHTTP2:POST:/auth/validate:1700000000`。路径以服务端实际收到的 `request.path` 为准，不含域名、查询串或代理已剥离的前缀。
4. 将密文和 16 字节认证标签按此顺序拼接，放入 `content`。`iv`、`key`、`content` 均用标准 Base64 编码，不换行。

服务端只接受与当前时间相差不超过 300 秒的请求。信封通过认证后，服务端在调用业务处理函数前原子登记密钥摘要。同一请求密钥在有效窗口内只能使用一次，即使业务处理失败也不会撤销登记。

**重试时重新生成密钥、IV 和时间戳。** 

如果写请求超时，先确认操作结果重新加密的请求会被视为新请求。

信封去重不能替代业务幂等。

#### V1 请求（仅兼容旧客户端）

V1 使用 RSA-OAEP（SHA-256、MGF1-SHA-256、空标签）直接包裹原始 AES 密钥，业务数据使用 AES-CBC 和 PKCS#7 填充。V1 不具备 V2 的安全保证。请求体如下：

```json
{
    "iv": <iv>,
    "key": <key>,
    "content" : <content>
}
```

AES 加密需要有初始向量（IV），在 Python 中，它的生成代码是（意味着 iv 的 bytes 形式长度为 16）：

```python
os.urandom(16)
```

**IV 是不需要保密的**，请直接将 IV Base64 编码后再用 UTF-8 解码成字符串并传入 `<iv>`。但请保证每次使用不同的 IV。

再随机生成一个 AES 密钥，AES 鉴于其快速的特点**强烈建议每一次使用不同的 AES 密钥**，在 Python 中，它的生成代码是（意味着 AES 密钥的 bytes 形式长度为 32）：

```python
os.urandom(32)
```

**将你生成的 AES 密钥使用服务器的 RSA 公钥进行 RSA 加密，得到 bytes 串，将该 bytes 串使用 Base64 编码后再用 UTF-8 解码成字符串并传入 `<key>`**。

接着 `Content` 是 secret API 真正要求的请求体，格式为以字符串形式表示的 JSON。

**请将真正的请求体的字符串形式使用你的 AES key 进行 AES 加密，加密后将加密后的 bytes 串使用 Base64 编码后再用 UTF-8 解码成字符串并传入 <content>**。

### 对于 public 类型

依照 API 要求，直接明文传输请求体即可。

### 认证方式（仅 access token）

所有需要认证的接口以及 WebSocket 连接统一使用登录签发的会话 access token（请求体 `token` 字段 / WebSocket `AUTH.LOGIN.token`）。

> **破坏性变更**：不再接受请求体中的 `uid` + `password` 直接认证，也不再支持旧版 JWT（无 `sid` 的旧 token）以及外部 JWT 直接作为 bearer。旧版认证已完全移除，请求体里的 `uid`、`password` 字段（凭据类接口除外）不再参与身份认证。

1. **登录**：在提交密码前选择一次 `/auth/login` 请求格式。当前服务器明确声明 `login_username_v1` 时，可按[用户名方式](auth.md#登录和刷新)直接提交用户名，省去一次串行查询并取得本人资料。能力未知或未支持则先查 UID；旧客户端仍可使用下方 UID 方式。两种方式共用原登录限流，失败或超时不要自动切换或重放。

   UID 请求体携带 `uid`、`password`（可选 `device_id`、`device_name`、`platform`）。需要兼容 v5.5.3 时保留 `jwt: true`，否则旧服可能只返回布尔值。`detail_error` 只选择错误格式。

   ```json
   {
       "uid": <uid>,
       "password": <password>,
       "jwt": true,
       "detail_error": true,
       "device_id": <device_id>,
       "device_name": <device_name>,
       "platform": 0
   }
   ```

   成功后返回 access token 与 refresh token 对（AES 加密后的 JSON）：

   ```json
   {
       "token": <access_token>,
       "refresh_token": <refresh_token>,
       "expires_in": <access_seconds>,
       "refresh_expires_in": <refresh_seconds>,
       "expires_at": <expires_at>
   }
   ```

   - `token` 为短期 access token，用于业务请求与 WebSocket 鉴权；`refresh_token` 用于 `/auth/refresh` 轮换会话。
   - 若达到该用户的最大会话数（服务器配置 `jwt_max_per_user`），最早会话会被自动吊销，返回中附带 `revoked_oldest: true`。
   - 上例未协商扩展。若 `GET /info` 的 `capabilities` 数组含 `auth_errors_v2`，客户端可在 `/auth/login`、`/auth/external/login`、`/auth/refresh` 的每次请求中分别传 `"capabilities": ["auth_errors_v2"]`。成功时额外返回 `refresh_expires_at`（实际会话到期的 Unix 秒数）。该能力不依赖 HTTP 信封版本。
   - 在详细模式下，密码凭据错误为 HTTP 401 `AUTH_FAILED`，会话满且无法替换为 HTTP 403 `AUTH_TOKEN_LIMIT_REACHED`。协商后，认证服务故障为 503 `AUTH_SERVICE_UNAVAILABLE`，不一定是凭据失效。普通模式仍可能只返回时间戳加 `False`。见[错误规则](errors.md)与[登录和刷新](auth.md#登录和刷新)。

2. **请求携带 token**：所有需要认证的 secret API，请求体中携带 `token` 字段：

   ```json
   {
       "token": <access_token>
   }
   ```

   若需区分失败原因，在每次请求里加 `"detail_error": true`。缺少认证信息时可收到 `AUTH_NOT_AUTHENTICATED`，令牌失效时可收到 `AUTH_TOKEN_EXPIRED`；会话被替换、被其他设备登出、被管理员强制下线的详细码见[会话错误表](auth.md#登录和刷新)。不要依赖普通模式能返回 JSON 错误对象。

3. **会话探活**：`POST /auth/validate`（加密，携带 token）返回 `{"valid": true, "uid": 0, "stat": "root"}`，用于客户端启动时恢复会话。

4. **吊销**：改密、封禁或删除账号会使旧凭据失效。单台设备可通过 `/auth/sessions/revoke` 单独吊销。按明确的会话错误提示用户；单次网络中断不代表会话被吊销。

5. **会话数量**：服务器配置 `jwt_max_per_user`（默认 5）限制每用户可同时持有的会话数量；`jwt_expires_seconds`（access token 有效期）与 `jwt_refresh_expires_seconds`（会话/refresh 有效期）均可通过 `/auth/server_settings/update` 修改。

6. **设备（Token）管理**：签发时服务器会记录来源 IP 与 User-Agent。

   - 新接入请用[会话和设备](auth.md#会话和设备)中的 `/auth/sessions/list` 和 `/auth/sessions/revoke`。
   - 兼容接口 `POST /auth/tokens/list` 返回相同的 `tokens` 与 `sessions` 数组，每行的 `jti` 是 `session_id` 的别名。`POST /auth/tokens/revoke` 优先读 `session_id`，再读 `jti`，吊销的是整个会话。不能吊销当前会话：内部错误为 `current_session`，当前详细模式为 HTTP 500 `SERVER_ERROR`（`error_message` 为 `current_session`），普通模式为时间戳加 `False`。

### 对于 secret 类型 API 的返回值

#### V2 响应

```json
{"v": 2, "iv": "<Base64 随机数>", "content": "<Base64 密文及认证标签>"}
```

响应沿用本次请求的 AES 密钥，使用新的 12 字节 IV，首字节最高位为 1。AAD 为 `TFHTTP2:response:<实际 HTTP 状态码>` 的 UTF-8 字节，例如 `TFHTTP2:response:200`。按请求相同的方式拆分密文和标签，验证通过后再解析业务内容。代理应保留原始 HTTP 状态码。

以下是信封错误，不是加密的业务错误，无需降级处理或切换协议版本。

| HTTP 状态 | 文本 | 处理建议 |
| --- | --- | --- |
| 400 | `Invalid envelope` | 检查版本、时间、密钥是否复用、路径与认证参数。 |
| 503 | `Service unavailable` | 服务端无法登记去重记录，未执行业务。检查数据库目录权限、磁盘及锁状态。 |

#### V1 响应

响应仍为：

```json
{
    "iv" : <iv>,
    "content": <content>
}
```

服务器会生成一个长度 16 位的 Bytes iv，**并将其 Base64 编码后用 UTF-8 解码成字符串，传入 `<iv>`**。

服务器还会用这个 iv 和请求体中的 AES key 加密 API 文档中规定的返回体的字符串格式，生成的 Bytes **用 Base64 编码后再用 UTF-8 解码成字符串，传入 `<content>`**。

## 限流

服务器对每个用户的请求进行限流，超出配置的请求数时返回 HTTP 429。

服务端能处理请求信封时，按请求版本加密返回 `{"success": false, "error": "rate_limited"}`。V2 响应的 AAD 为 `TFHTTP2:response:429`。无法处理信封时可能直接返回文本 `Too Many Requests`。请遵循 `Retry-After` 响应头指示的等待时间（当前为 60 秒）；如果代理没有转发该响应头，请逐渐延长重试间隔。
