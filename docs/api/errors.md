# TouchFish V5 API 错误码

## 详细错误响应

所有 secret API 都支持在解密后的真实请求体中加入：

```json
{
    "detail_error": true
}
```

### 登录失败

以[账号登录](auth.md)为例，密码错误时，即使收到 HTTP 200 也不表示登录成功。

- 未传 `detail_error`（或值不是布尔值 `true`）时，通常只能看到类似 `1700000000.0False` 的纯文本。这里的 `False` 前面是服务器的时间戳。不要把它当 JSON 解析，也不要据此推断一定是密码错误。
- 传入 `detail_error: true` 时，凭据错误返回 HTTP 401。解密后的返回体如下：

```json
{
    "error" : "AUTH_FAILED",
    "error_message" : "Authentication failed"
}
```

`error` 是程序用来判断错误的业务码，`error_message` 为英文说明。业务接口原来带有的其他字段会保留。例如 `success` 原本不存在时，开启详细错误也不会自动补上它。

**详细错误码并非一定大写。** 账号被封禁时返回 HTTP 403：

```json
{
    "error" : "account_banned",
    "error_message" : "User account is banned"
}
```

账号尚未激活时，同样返回 HTTP 403，`error` 为 `pending_activation`。`account_banned`、`pending_activation`、`account_readonly` 与 `account_muted` 均保持小写。外部登录未协商时，`user_banned` 转换为 `RESOURCE_USER_BANNED`（403）；协商后使用 `account_banned` 或 `pending_activation`。

[用户名登录](auth.md#登录和刷新)须显式声明 `login_username_v1`。详细模式下，用户不存在为 HTTP 404 `RESOURCE_USER_NOT_FOUND`（不是任意 HTTP 404）；密码验证通过但账号待激活时，HTTP 403 `pending_activation` 还附带 `"uid" : <uid>`，无需重新查询。UID 方式不增加此字段。普通模式不能依赖错误响应带 UID；两种方式都不应因失败改用另一条路径重试。

[认证错误扩展](auth.md#登录和刷新)只用于密码登录、外部登录及刷新。请求的 `capabilities` 含 `auth_errors_v2` 时：

内部故障使用 `auth_service_unavailable`，刷新过期、无效分别使用 `auth_refresh_expired`、`auth_refresh_invalid`。

下表中的详细码与 HTTP 状态还需 `detail_error: true`，普通模式仍返回 HTTP 200 和 `<timestamp>False`。


503 不表示凭据失效。

### 普通模式与详细模式对照

以下仅针对 secret 接口进入业务处理后的返回值。表中的“业务码”指封装前的值，不能直接拿它匹配客户端收到的 `error`。普通模式下，含 `error` 且 `success` 不为布尔值 `true` 的对象会转成时间戳加 `False`。详细模式下，服务端保留原对象的其他字段，再转换 `error` 并补充 `error_message`。

| 业务返回值 | 普通模式（默认） | `detail_error: true` |
| --- | --- | --- |
| 直接返回 bool 失败文本 | HTTP 200，时间戳加 `False` | 同左，不会补出错误码 |
| `invalid_request` | HTTP 200，时间戳加 `False` | HTTP 400，`VALIDATION_INVALID_REQUEST` |
| `not_authenticated` / `token_expired` | 同上 | HTTP 401，`AUTH_NOT_AUTHENTICATED` / `AUTH_TOKEN_EXPIRED` |
| `forbidden` | 同上 | HTTP 403，`PERMISSION_DENIED` |
| `not_found` | 同上 | HTTP 404，`RESOURCE_NOT_FOUND` |
| `rate_limited`（业务限流） | 同上 | HTTP 429，`RATE_LIMITED`，不保证有 `Retry-After` |
| `unavailable` | 同上 | HTTP 503，`RESOURCE_UNAVAILABLE` |
| 未登记的业务码，如 `invalid_ticket_type` | 同上 | HTTP 500，`SERVER_ERROR`，默认以原业务码作为 `error_message` |

例如[工单](operations.md#工单)类型不合法，详细模式返回 HTTP 500：

```json
{
    "success" : false,
    "error" : "SERVER_ERROR",
    "error_message" : "invalid_ticket_type"
}
```

这类 500 也可能表示参数错误。不要把 `error_message` 作为稳定的错误码，也不要见到 500 就自动重放写入请求。`error_message` 如果已由业务接口提供，转换时保留原值。

### 常见问题

- **声明了 `detail_error` 为什么还会收到 `False`？** 详细模式转换的是含 `error` 的错误对象。接口自己返回的 bool 不经过这个转换，比如[上传头像](avatar.md)时图片校验失败。
- **收到 `{}` 是不是要重新登录？** 不一定。公开查询找不到用户、公告功能关闭等都可能返回 `{}`。请按各接口的返回约定处理。超时、代理返回的 HTML 和无法解密的响应也不能判断密码有误。
- **HTTP 429 时该怎么做？** 请求进入业务接口前的限流不经过上表转换。无论是否开启详细模式，当前都返回 HTTP 429、`Retry-After: 60` 和 `{"success": false, "error": "rate_limited"}`（按传输方式解封），无法封装时可能是纯文本 `Too Many Requests`。优先按响应头指定的秒数等待；遇到没有该头的业务限流则按接口约定退避。登录、刷新或写入超时不要切换协议重新提交。详见[主文档](main.md#限流)。
- **其他纯文本响应呢？** 请求体过大可能在处理前收到 HTTP 413 `Payload Too Large`；平台专用端点的调用方检查失败会返回 HTTP 403 `Forbidden`。这两种响应也不受 `detail_error` 控制。

> `detail_error` 不用于选择 HTTP 信封版本。错误响应按原请求的传输方式返回。未登记的错误在详细模式下回落到 `SERVER_ERROR`（500）；关闭功能时动态生成 `FEATURE_DISABLED_*`（403），缺少分片时返回 `FILE_MISSING_CHUNK`（400）。

## 错误码列表

### 认证、权限与资源

| 错误码 | `error_message` | HTTP |
| --- | --- | ---: |
| `pending_activation` | Account activation is pending | 403 |
| `RESOURCE_BADGE_NOT_FOUND` | Badge does not exist | 404 |
| `REGISTER_DISABLED` | Registration is disabled on this server | 403 |
| `PLATFORM_NOT_CONFIGURED` | External auth platform is not configured | 400 |
| `BADGE_LIMIT` | A server can have at most 32 badge templates | 409 |
| `AUTH_CANNOT_REVOKE_CURRENT` | Cannot revoke the current session token | 400 |
| `AUTH_FAILED` | Authentication failed | 401 |
| `AUTH_SERVICE_UNAVAILABLE` | Authentication service is unavailable | 503 |
| `AUTH_REFRESH_EXPIRED` | Refresh token has expired | 401 |
| `AUTH_REFRESH_INVALID` | Refresh token is invalid | 401 |
| `AUTH_INVALID_PASSWORD` | Password is incorrect | 401 |
| `AUTH_NOT_AUTHENTICATED` | Authentication required | 401 |
| `AUTH_TOKEN_EXPIRED` | Token has expired | 401 |
| `AUTH_SESSION_REPLACED` | Session was replaced because the active session limit was reached | 401 |
| `AUTH_SESSION_REVOKED` | Session was signed out from another device | 401 |
| `AUTH_SESSION_TERMINATED` | Session was terminated by an administrator | 401 |
| `AUTH_TOKEN_LIMIT_REACHED` | Maximum number of active sessions reached | 403 |
| `EXTERNAL_TOKEN_INVALID` | External token is invalid | 401 |
| `EXTERNAL_NOT_LINKED` | External identity is not linked to a local account | 403 |
| `EXTERNAL_ALREADY_LINKED` | External identity is already linked | 409 |
| `PERMISSION_DENIED` | You do not have permission to perform this action | 403 |
| `account_banned` | User account is banned | 403 |
| `account_readonly` | Account is read-only due to a ban | 403 |
| `account_muted` | User account is muted | 403 |
| `PERMISSION_NOT_FRIENDS` | Users are not friends | 403 |
| `FRIEND_BLOCKED` | This user is not accepting friend requests | 403 |
| `PERMISSION_NOT_GROUP_MEMBER` | User is not a member of this group | 403 |
| `FEATURE_DISABLED_PRIVATE_CHAT` | Private chat is disabled on this server | 403 |
| `FEATURE_DISABLED_GROUP_CHAT` | Group chat is disabled on this server | 403 |
| `FEATURE_DISABLED_GROUP_CREATE` | Creating groups is disabled on this server | 403 |
| `FEATURE_DISABLED_FRIEND_REQUEST` | Friend requests are disabled on this server | 403 |
| `FEATURE_DISABLED_FORUM` | The forum is disabled on this server | 403 |
| `FEATURE_DISABLED_STICKER` | Stickers are disabled on this server | 403 |
| `FEATURE_DISABLED_ANNOUNCEMENT` | Announcements are disabled on this server | 403 |
| `FEATURE_DISABLED_CHAT_READ_RECEIPT` | Read receipts are disabled on this server | 403 |
| `FEATURE_DISABLED_CHAT_EDIT_MESSAGE` | Editing messages is disabled on this server | 403 |
| `FEATURE_DISABLED_CHAT_FORWARD` | This feature is disabled on this server | 403 |
| `FEATURE_DISABLED_PRESENCE` | Presence is disabled on this server | 403 |
| `RESOURCE_NOT_FOUND` | Requested resource was not found | 404 |
| `RESOURCE_USER_NOT_FOUND` | User does not exist | 404 |
| `RESOURCE_GROUP_NOT_FOUND` | Group does not exist | 404 |
| `RESOURCE_USER_BANNED` | User account is banned | 403 |
| `RESOURCE_UNAVAILABLE` | Resource is unavailable | 503 |

### 请求验证

| 错误码 | `error_message` | HTTP |
| --- | --- | ---: |
| `VALIDATION_INVALID_REQUEST` | Request parameters are invalid | 400 |
| `VALIDATION_SEARCH_KEYWORD_TOO_SHORT` | Search keyword is too short | 400 |
| `VALIDATION_INVALID_UID` | User ID is invalid | 400 |
| `VALIDATION_INVALID_FILENAME` | Filename is invalid | 400 |
| `VALIDATION_EXTENSION_NOT_ALLOWED` | File extension is not allowed | 400 |
| `VALIDATION_INVALID_FILE_HASH` | File hash is invalid | 400 |
| `VALIDATION_INVALID_CHUNK_PARAMETERS` | Chunk parameters are invalid | 400 |
| `VALIDATION_INVALID_BASE64` | Base64 data is invalid | 400 |
| `VALIDATION_INVALID_TARGET` | Message target is invalid | 400 |
| `VALIDATION_INVALID_QUOTE` | Quoted message is invalid | 400 |
| `VALIDATION_INVALID_CALL_ID` | Call ID is invalid | 400 |
| `VALIDATION_MESSAGE_TOO_LONG` | Message is too long | 400 |
| `VALIDATION_REQUEST_MESSAGE_TOO_LONG` | Request message is too long | 400 |
| `VALIDATION_MISSING_PARAMETER` | A required parameter is missing | 400 |
| `CAPTCHA_INVALID` | Captcha is invalid or expired, please refresh | 400 |

### 文件

注意下列原始业务码的大小写和空格。它们在普通模式下均返回 HTTP 200 和时间戳加 `False`，详细模式下则不同：

- `Invalid file hash`（带空格）对应 `FILE_INVALID_HASH`（400）；`invalid_file_hash`（下划线）才对应 `VALIDATION_INVALID_FILE_HASH`（400）。
- `Storage quota exceeded` 对应 `FILE_STORAGE_QUOTA_EXCEEDED`（507）；转存接口 `/file/adopt_file` 的 `quota_exceeded` 尚未登记，实际为 `SERVER_ERROR`（500），`error_message` 为 `quota_exceeded`。

| 错误码 | `error_message` | HTTP |
| --- | --- | ---: |
| `FILE_TOO_MANY_CHUNKS` | Upload exceeds the maximum chunk count | 400 |
| `FILE_NAME_MISMATCH` | Filename does not match the upload | 400 |
| `FILE_INVALID_HASH` | File checksum is invalid | 400 |
| `FILE_HASH_MISMATCH` | Expected checksum does not match the upload | 400 |
| `FILE_NOT_OWNED` | You do not own this file | 403 |
| `FILE_UNAVAILABLE` | File is unavailable | 404 |
| `FILE_TOO_LARGE` | File exceeds the maximum size | 413 |
| `FILE_CHUNK_TOO_LARGE` | Chunk exceeds the maximum size | 413 |
| `FILE_STORAGE_QUOTA_EXCEEDED` | Storage quota has been exceeded | 507 |
| `FILE_TOO_MANY_UPLOADS` | Too many concurrent uploads | 429 |
| `FILE_DECODE_FAILED` | File data could not be decoded | 400 |
| `FILE_MISSING_FILE_ID` | file_id is required | 400 |
| `FILE_INVALID_FILE_ID` | File ID is invalid | 400 |
| `FILE_CHUNK_TOTAL_MISMATCH` | Chunk total does not match the upload | 400 |
| `FILE_MISSING_CHUNK` | One or more file chunks are missing | 400 |
| `FILE_WRITE_FAILED` | File could not be written | 500 |
| `FILE_DIRECTORY_CREATION_FAILED` | Upload directory could not be created | 500 |
| `FILE_CHUNK_INFO_FAILED` | Chunk information could not be recorded | 500 |
| `FILE_CHUNK_READ_FAILED` | Chunk information could not be read | 500 |
| `FILE_HASH_VERIFICATION_FAILED` | File hash verification failed | 400 |
| `FILE_FINALIZATION_FAILED` | File upload finalization failed | 500 |
| `FILE_REFERENCE_FAILED` | File reference could not be created | 500 |
| `FILE_UPLOAD_FAILED` | File upload failed | 500 |

### 表情包、消息及其他

| 错误码 | `error_message` | HTTP |
| --- | --- | ---: |
| `GROUP_JOIN_REQUEST_ALREADY_HANDLED` | Join request has already been handled | 409 |
| `STICKER_UNSUPPORTED_TYPE` | Sticker type is not supported | 400 |
| `STICKER_TOO_LARGE` | Sticker exceeds the maximum size | 413 |
| `STICKER_QUOTA_EXCEEDED` | Sticker storage quota has been exceeded | 507 |
| `MESSAGE_CLIENT_MID_CONFLICT` | Message client ID conflicts with existing content | 409 |
| `MESSAGE_ALREADY_RECALLED` | Message has already been recalled | 409 |
| `EDIT_FORBIDDEN` | You can only edit your own messages | 403 |
| `EDIT_DISABLED` | Editing messages is disabled in this group | 403 |
| `NOT_EDITABLE` | This message cannot be edited | 400 |
| `RATE_LIMITED` | Too many requests | 429 |
| `CONFLICT` | Resource conflict | 409 |
| `SERVER_ERROR` | Internal server error | 500 |
