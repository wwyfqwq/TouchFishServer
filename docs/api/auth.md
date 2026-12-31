# TouchFish V5 API 文档（账号相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

更换自己的[头像](avatar.md#secret-api)请用 `/avatar/upload_user_avatar`。

> 本页 `^ POST` 示例可省略公共 `token`，调用需要认证的接口时仍须。
> 以下“详细模式”指请求体含布尔值 `"detail_error" : true`。见[错误文档](errors.md)。

## 登录和刷新

**`auth_errors_v2`**：查看 [GET /info](info.md#功能开关和客户端能力) 的 `capabilities`。

支持时，在 `/auth/login`、`/auth/external/login` 和 `/auth/refresh` 的每次请求中分别传 `"capabilities": ["auth_errors_v2"]`。不存在或非数组或不含该字符串均沿用原协议。

`detail_error: true` 独立控制是否返回详细错误码和对应 HTTP 状态，建议一同传入。只传 `detail_error` 不会启用。

下列登录、刷新模板展示已协商的请求。未协商时成功体没有 `refresh_expires_at`，原字段和错误行为保持不变。

查询失败，不要据此退出登录或重放请求。

- `^ POST /auth/login` 使用 UID 或已协商的用户名与密码换取会话令牌（access token + refresh token）。

**路径选择**：只在当前服务器的 `capabilities` 字符串数组明确包含 `login_username_v1` 时，才能直接提交用户名。

否则需要先[按用户名查询](#查询用户)取得 UID，按原流程登录。只

在提交密码前选择一次。

**用户名方式**（当服务器同时声明 `auth_errors_v2` 时）：

```
{
    "username" : <username>,
    "password" : <password>,
    "capabilities" : ["login_username_v1", "auth_errors_v2"],
    "detail_error" : true
}
```

`username` 为非空字符串，匹配规则与按用户名查询一致。

不能同时传 `uid`。

可选设备字段同 UID 方式。两个能力各自独立。

若只支持 `login_username_v1`，只传该项。

成功时在下方会话返回体中额外提供 `"user" : <self_profile>`，结构和字段权限与 [POST /auth/query_self](#查询用户) 一致，包含整数 `uid`、账号原始大小写、本人邮箱和隐私选项。

该快照用于初始化本人资料，公开资料后续仍按[资料快照](avatar.md#资料快照)更新。

> **注意**：当前不再接受 `UID+PWD` 或旧 JWT，若客户端需连接 v5.5.3，请在登录请求中保留 `"jwt": true`。

请求体：

```json
{
    "uid" : <uid>,
    "password" : <password>,
    "capabilities" : ["auth_errors_v2"],
    "detail_error" : true,
    "device_id" : <optional device id>,
    "device_name" : <optional device name>,
    "platform" : <optional platform int, default 0>
}
```

成功返回：

```json
{
    "token": <access_token>,
    "refresh_token": <refresh_token>,
    "expires_in": <access_seconds>,
    "refresh_expires_in": <refresh_seconds>,
    "expires_at": <ts>,
    "refresh_expires_at": <refresh_expires_at>
}
```

- `token` 为短期 access token（默认 3600 秒），用于业务请求与 WebSocket 鉴权。
- `refresh_token` 为长期刷新凭证（默认 604800 秒），仅用于 `/auth/refresh` 轮换。
- `expires_in` / `refresh_expires_in` 可分别通过配置 `jwt_expires_seconds` / `jwt_refresh_expires_seconds` 调整。
- 达到单用户最大会话数时，最早的会话会被自动吊销，返回体额外包含 `"revoked_oldest": true`。

失败时，未传 `detail_error` 的客户端可能只收到时间戳加 `False`。以下是开启 `detail_error: true` 后的常见情况，详见[错误文档](errors.md#登录失败)：

| 情况 | HTTP | `error` |
| --- | --- | --- |
| 凭据错误 | 401 | `AUTH_FAILED` |
| 达到会话数上限且无法替换旧会话 | 403 | `AUTH_TOKEN_LIMIT_REACHED` |
| 账号被封禁 | 403 | `account_banned` |
| 用户名方式：用户不存在 | 404 | `RESOURCE_USER_NOT_FOUND` |
| 密码正确但账号未激活 | 403 | `pending_activation`，用户名方式还会返回 `uid`（可为 `0`），用于激活及重发验证码 |
| 用户名方式：空白用户名、用户名和 UID 同传、密码非字符串 | 400 | `VALIDATION_INVALID_REQUEST` |
| UID 方式且声明 `auth_errors_v2`：`uid` 非整数或 `password` 非字符串 | 400 | `VALIDATION_INVALID_REQUEST` |
| 已声明 `auth_errors_v2`：会话创建、签发、登记等内部故障 | 503 | `AUTH_SERVICE_UNAVAILABLE` |

未协商时，创建会话、签发或登记令牌失败也可能返回 `AUTH_FAILED`，处理异常可能直接返回时间戳加 `False`，不一定是密码错误。

`revoked_oldest` 指的是先前的会话，不是这次拿到的 `token`。本次没有替换旧会话时，返回体不带这个字段。`expires_in` 和 `refresh_expires_in` 的单位都是秒，`expires_at` 是访问令牌到期时的 Unix 时间戳。

---

- `^ POST /auth/refresh` 用 refresh token 轮换会话（无需 access token）

请求体：

```json
{
    "refresh_token": <refresh_token>,
    "capabilities": ["auth_errors_v2"],
    "detail_error": true
}
```

成功时返回与登录相同的令牌及时间字段。请将新 `token` 和 `refresh_token` 一起保存，旧的刷新令牌立即失效。三个接口协商后返回的 `refresh_expires_at` 均取自本次创建或轮换写入的会话到期时间，单位为 Unix 秒（整数）。旧协议仅在字段齐全时按 `expires_at - expires_in + refresh_expires_in` 估算，不能将刷新时长直接加到访问令牌到期时间上。

刷新令牌缺失、不是字符串或为空时，详细模式返回 HTTP 400 `VALIDATION_INVALID_REQUEST`。账号已完全封禁或待激活时可能返回 HTTP 403 `account_banned` 或 `pending_activation`。

| 刷新结果（详细模式） | 已协商 `auth_errors_v2` | 未协商 |
| --- | --- | --- |
| 找到会话且已到期 | 401 `AUTH_REFRESH_EXPIRED` | 401 `AUTH_FAILED` |
| 刷新令牌无效、已轮换，或会话无明确原因地失效 | 401 `AUTH_REFRESH_INVALID` | 401 `AUTH_FAILED` |
| 服务或存储异常、签发失败、无法确认轮换失败原因 | 503 `AUTH_SERVICE_UNAVAILABLE` | 401 `AUTH_FAILED` |

明确过期或无效时需要重新验证；503 不表示会话已失效，保留凭据。如果请求结果不确定，不要盲目重放刷新。已记录的撤销原因在两种协议中均按下表返回（详细模式 HTTP 401，普通模式 HTTP 200 和时间戳加 `False`）：

| 吊销原因 | 业务层原值 | 详细模式下收到的 `error` |
| --- | --- | --- |
| 达到登录上限，被新会话替换 | `session_replaced` | `AUTH_SESSION_REPLACED` |
| 被其他设备登出 | `session_revoked` | `AUTH_SESSION_REVOKED` |
| 被管理员强制下线 | `session_terminated` | `AUTH_SESSION_TERMINATED` |

> 同一会话只发起一次刷新。收到上面三种错误时需要重新登录；超时、限流或服务器暂时不可用则不能说明会话已被吊销。不要拿旧的刷新令牌反复请求。

---

- `^ POST /auth/validate` 会话探活（仅 access token）

请求体：

```json
{
    "token" : <access_token>
}
```

返回体示例：

```json
{
    "valid" : true,
    "uid" : 42,
    "stat" : "user"
}
```

`uid` 是当前登录用户的编号，`stat` 是该用户的账号状态。本接口**不签发新令牌**。访问令牌过期时请调用 `/auth/refresh`，不要拿刷新令牌来这里校验。

无认证信息时业务错误为 `not_authenticated`，令牌失效时为 `token_expired`。详细模式下分别为 HTTP 401 `AUTH_NOT_AUTHENTICATED` 和 `AUTH_TOKEN_EXPIRED`。会话被吊销时，具体原因与上面的刷新接口相同。

> [主文档](main.md)中的 `envelope_probe` 例外：客户端不带 token，用详细模式探测 HTTP 信封版本。此时收到可正常解封的 401 是预期结果。

---

## 会话和设备

- `^ POST /auth/sessions/list` 列出当前用户的活跃会话（设备）列表（session 粒度）

请求体：空（携带 `token`）。

返回体示例：

```json
{
    "sessions" : [
        {
            "session_id" : <session_id>,
            "created_at" : 1700000000,
            "last_seen_at" : 1700000010,
            "expires_at" : 1700604800,
            "ip" : "192.0.2.1",
            "ua" : "Example",
            "device_id" : <device_id>,
            "device_name" : "书房电脑",
            "label" : "",
            "platform" : 0,
            "location" : "",
            "is_current" : true
        }
    ],
    "max_per_user" : 5
}
```

`is_current` 标记当前请求所属会话。这里的 `expires_at` 是会话的到期时间（Unix 秒），不是登录响应里的 access token 到期时间。管理员可传 `{"target_uid":42}` 列出指定用户的会话（admin 可查看 user/banned，root 可查看全部）；此时 `is_current` 均为 `false`。目标编号非整数、用户不存在或权限不足时，详细模式返回 HTTP 403 `PERMISSION_DENIED`。

- `^ POST /auth/sessions/rename` 给活跃会话所属的设备改备注。

请求体示例：

```json
{
    "session_id" : <session_id>,
    "label" : "书房电脑"
}
```

`session_id` 为上面会话列表中的非空字符串，`label` 为必填字符串。修改的是设备备注，该设备上的其他会话也会看到新名称。详细模式下，参数不合法返回 HTTP 400 `VALIDATION_INVALID_REQUEST`，找不到对应会话返回 HTTP 404 `RESOURCE_NOT_FOUND`。未关联设备或更新失败时，当前返回 HTTP 500 `SERVER_ERROR`，`error_message` 分别为 `no_device_id` 或 `update_failed`。

成功返回 `{"success": true}`。如果已经知道 `device_id`，也可以直接使用下面的 `/auth/devices/update_label`。

---

- `^ POST /auth/sessions/revoke` 按 `session_id` 吊销指定会话（踢出设备）

请求体：

```json
{
    "session_id": "<session_id>"
}
```

成功返回 `{"success": true}`，被吊销会话立即失效，服务端会主动断开该会话的 WebSocket 连接。详细模式下，以下错误同样适用于旧接口 `/auth/tokens/revoke`：

| 情况 | HTTP | `error` |
| --- | --- | --- |
| 缺少会话编号或编号不是非空字符串 | 400 | `VALIDATION_INVALID_REQUEST` |
| 指定会话不属于目标用户或已不活跃 | 404 | `RESOURCE_NOT_FOUND` |
| 尝试吊销当前会话 | 500 | `SERVER_ERROR`，`error_message` 为 `current_session`，不是 `current_token` |
| 已吊销，但通知连接断开失败 | 503 | `RESOURCE_UNAVAILABLE`，应先重新查询列表 |

管理员可在请求体携带 `"target_uid": <uid>` 吊销指定用户的会话（权限同上，不受 `current_session` 限制）。

- `^ POST /auth/sessions/revoke_all` 吊销其他会话

普通用户：吊销除当前会话外的全部会话；管理员携带 `"target_uid": <uid>` 时吊销该用户全部会话。返回 `{"success": true}`。

- `^ POST /auth/tokens/list` **[deprecated]** 兼容旧客户端，语义等价于 `/auth/sessions/list`（返回同时含 `tokens` 与 `sessions` 两个字段，条目内 `jti` 即 `session_id`）。

- `^ POST /auth/tokens/revoke` **[deprecated]** 兼容旧客户端，语义等价于 `/auth/sessions/revoke`（`jti` 字段即 `session_id`）。

> 自会话模型引入后，`jti` 不再作为独立设备标识；一切设备管理以 `session_id` 为粒度。旧字段仅作为兼容别名保留。

- `^ POST /auth/devices/list` 查询本人的设备（按设备而非会话列举）。

请求体：`{}`。返回体示例：

```json
{
    "devices" : [
        {
            "device_id" : <device_id>,
            "device_name" : "PC",
            "platform" : 0,
            "last_seen" : 1700000000,
            "label" : "书房电脑"
        }
    ]
}
```

`last_seen` 为最后活动时间戳。`label` 是自己设置的备注，没设置时是空字符串。

---

- `^ POST /auth/devices/update_label` 修改设备备注。

请求体示例：

```json
{
    "device_id" : <device_id>,
    "label" : "笔记本"
}
```

`device_id` 为非空字符串。`label` 最多保留前 64 个字符，省略或传空字符串表示清除备注。成功返回 `{"success": true}`。

---

- `^ POST /auth/devices/revoke` 登出指定设备上的会话。

请求体示例：

```json
{
    "device_id" : <device_id>
}
```

返回体示例：

```json
{
    "success" : true,
    "sessions_revoked" : 2
}
```

`sessions_revoked` 是实际吊销的会话数。只想登出一个会话时，请用 `/auth/sessions/revoke`。

---

- `^ POST /auth/logout` 登出：吊销当前请求所使用的 token

请求体：空（携带 `token`）。

返回：`{"success": true}`。当前会话被吊销，服务端尝试断开其 WebSocket 连接。未携带 token 时，详细模式返回 HTTP 401 `AUTH_NOT_AUTHENTICATED`；已失效的 token 也可能在进入接口前被拒，见 `/auth/validate`。

## 个人资料

- `^ POST  /auth/change_sign` 改变个性签名

请求体：

```json
{
    "new_sign" : <sign>
}
```

其中 `<sign>` 是新的个性签名。

返回：若更改成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST  /auth/change_introduction` 改变个人简介

请求体：

```json
{
    "new_introduction" : <new_intro>
}
```

其中 `<new_intro>` 是新的个人简介

返回：若更改成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST  /auth/change_pwd`  改变用户密码

请求体：

```json
{
    "new_pwd" : <new_pwd>
}
```

其中 `<new_pwd>` 是新密码。注册、重置密码、自助改密和管理端设置密码均使用服务器的 `min_password_length`，未配置时为 8。

返回：若密码更改成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

修改或重置密码成功后，服务端会撤销该用户的访问令牌和刷新会话，并断开已有 WebSocket 连接。使用带有效期的访问令牌建立的 WebSocket 在令牌过期时关闭；客户端应刷新令牌并重新连接。

- `^ POST /auth/change_auth`

请求体：

```json
{
    "change_uid" : <uid>,
    "new_auth": <user_stat>
}
```

其中 `<uid>` 是被操作者的用户编号，`<new_auth>` 是用户的新角色，有：`root, admin, user`。

最新版本的服务器中，不再接受 `banned` 选项。
封禁请用 `/auth/manage/ban`，解封请用 `/auth/manage/unban`。
被封禁中的账号（`stat = banned`）也不能改角色，需先解封。

权限约束如下：

- `root` 可操作所有账号（包括其他同级 `root` 与 `root` 自己），也可把账号角色修改为 `root`
- `admin` 只能操作 `user` 账号，且只能改成 `user`
- `root` 账号只有 `root` 能修改
- 服务端必须始终至少保留一个 `root`；最后一个 `root` 不能被降级，也不能被删除

返回体：若更改成功，返回时间戳加 `True`。若无权限或更改失败，返回时间戳加 `False`。

## 徽章

- `^ POST /auth/badges/list` 查看徽章定义和生效的用户徽章。

请求体：`{}`。例如管理员查询时，服务器上只有一个手动授予的徽章：

```json
{
    "success" : true,
    "badges" : [
        {
            "id" : "demo",
            "label" : "活动参与者",
            "description" : "参加过社区活动",
            "color" : "#2563EB",
            "icon" : "",
            "auto_roles" : []
        }
    ],
    "effective" : {"42" : ["demo"]},
    "grants" : {"42" : ["demo"]}
}
```

`badges` 是定义列表。`effective` 按字符串形式的 uid 给出生效的徽章编号数组，合并角色自动授予与手动授予，不限当前用户；无徽章的用户可不出现。只有管理人员能看到手动授予的 `grants`。写入后请重新查询以取得生效结果。

---

- `^ POST /auth/badges/save` 创建或修改徽章（仅 root）。

请求体示例：

```json
{
    "label" : "活动参与者",
    "description" : "参加过社区活动",
    "color" : "#2563EB",
    "icon" : "",
    "auto_roles" : []
}
```

最小创建请求：`{"label":"活动参与者","color":"#2563EB"}`。修改时另传原徽章的 `id`（1–32 个小写英文字母或数字），会替换整个定义。`label` 非空且最长 24 字符，`description` 最长 200 字符，`color` 格式为 `#RRGGBB`，`icon` 最长 64 字符，仅用小写英文字母、数字和下划线。`auto_roles` 是不重复的角色数组，可选 `admin`、`banned`、`root`、`user`。未传 `description`、`icon` 时按空字符串处理，未传 `auto_roles` 时按空数组处理。

成功返回 `{"success": true, "id": "demo"}`。下文的 `demo` 均应换成这里取得的编号。

---

- `^ POST /auth/badges/grant` 授予或收回徽章（admin 或 root）。

请求体示例：

```json
{
    "id" : "demo",
    "target_uid" : 42,
    "enabled" : true
}
```

`target_uid` 必须为 0 至 2147483647 的整数。admin 仅能操作 `user` 和 `banned`，root 可操作上述四种角色。`enabled` 是布尔值。设为 `false` 取消手动授予，**不会删除徽章定义**，也不取消角色自动授予。成功返回 `{"success": true, "id": "demo"}`。

---

- `^ POST /auth/badges/delete` 删除徽章定义（仅 root）。

请求体示例：

```json
{
    "id" : "demo"
}
```

删除定义同时清除它的手动授予记录，成功返回 `{"success": true, "id": "demo"}`。

徽章接口的详细模式错误：字段错误为 HTTP 400 `VALIDATION_INVALID_REQUEST`；权限不足为 403 `PERMISSION_DENIED`；找不到徽章或用户为 404 `RESOURCE_BADGE_NOT_FOUND` 或 `RESOURCE_USER_NOT_FOUND`；已有 32 个定义时再创建为 409 `BADGE_LIMIT`；服务不可用为 503 `RESOURCE_UNAVAILABLE`。普通模式下这些业务错误均为 HTTP 200 和时间戳加 `False`。

---

## 管理接口

以下接口要求操作者至少拥有 `admin` 权限。

统一约束：

- `root` 可操作所有账号
- `admin` 只能操作 `user` 与 `banned`
- `root` 账号仅允许 `root` 修改或删除
- 服务端必须至少保留一个 `root`

以下五种写入操作成功和失败均可能只返回 HTTP 200 和时间戳加 `True` / `False`，开启详细模式也不会改变直接返回的 bool。修改角色或密码、封禁、删除账号时，数据写入和断开连接是先后执行的；后一步失败也可能返回 `False`。断线或结果不明时先用 `/auth/manage/list` 核对账号状态，不要自动重复提交。

- `^ POST /auth/manage/create`

请求体：

```json
{
    "token" : <access_token>,
    "username" : <username>,
    "target_password" : <target_password>,
    "email" : <email>,
    "new_auth" : <user_stat>,
    "sign" : <sign>,
    "introduction" : <introduction>
}
```

其中 `token` 是操作者的会话 access token。除它以外，仅 `username` 和 `target_password` 必填。

用户名与密码分别满足 `min_username_length` 和 `min_password_length`（未配置时为 4 和 8）；用户名还须为 4–20 个字符，不含空格且不能是保留名。`new_auth` 默认 `user`；`admin` 只能创建 `user`。`root` 可创建 `user`、`admin`、`root`，当前建号实现也接受 `pending`（待激活，必须提供有效邮箱）。`banned` 会被拒绝，封禁请在建号后使用 `/auth/manage/ban`。

返回体：若创建成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST /auth/manage/update`

请求体：

```json
{
    "token" : <access_token>,
    "change_uid" : <target_uid>,
    "username" : <username>,
    "target_password" : <target_password>,
    "email" : <email>,
    "new_auth" : <user_stat>,
    "sign" : <sign>,
    "introduction" : <introduction>
}
```

除 `token` 和目标用户编号 `change_uid` 外，至少提供一个要更新的字段。仅修改签名时提供 `change_uid` 和 `sign` 即可。修改密码或角色会使目标用户原认证版本失效，并尝试断开连接。

更新时 `new_auth` 只接受 `user/admin/root`。目标账号标记为 `banned` 时不允许改角色，需先解除封禁。

权限约束与 `/auth/change_auth` 一致。若要清空邮箱，可将 `email` 设为 `null` 或空字符串。

返回体：若更新成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST /auth/manage/ban`

请求体：

```json
{
    "token" : <access_token>,
    "change_uid" : <target_uid>
}
```

该接口等价于把目标账号状态改为 `banned`，并写入 `ban_full`（完全封禁）处罚。

处罚分两档，均支持永久与临时：

- `ban_full` 完全封禁：无法登录，也无法用 refresh token 续期。
- `ban` 只读封禁：可以登录、浏览，不能发送消息、修改资料等。新建[工单](operations.md#工单)仅允许 `appeal`，24 小时内限一次。

`root` 可封禁任意账号，`admin` 只能封禁 `user` 或 `banned` 账号。

账号状态封禁持续到管理员明确解除。通过 `/punishment/create` 添加的限时处罚独立到期。升级时，旧数据库中已有的 `banned` 账号会保留该状态；早期版本曾以同一状态表示待激活，管理员需核对账号历史，再决定是否解除封禁。

返回体：若封禁成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST /auth/manage/unban`

请求体：

```json
{
    "token" : <access_token>,
    "change_uid" : <target_uid>
}
```

撤销目标账号所有生效中的 `ban_full` 处罚。仅当账号角色原来是 `banned` 时才重置为 `user`；不清除 `ban` 或 `mute`。要撤销单条处罚，使用[处罚撤销](operations.md#处罚)接口。

权限与 `/auth/manage/ban` 一致。返回时间戳加 `True` / `False`。

- `^ POST /auth/manage/delete`

请求体：

```json
{
    "token" : <access_token>,
    "change_uid" : <target_uid>
}
```

`root` 可删除任意账号，但最后一个 `root` 不可删除；`admin` 只能删除 `user` 或 `banned` 账号。

返回体：若删除成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST /auth/manage/list`

请求体：

```json
{
    "token" : <access_token>,
    "offset" : 0,
    "limit" : 50,
    "query" : <query>,
    "sort" : "name"
}
```

除 `token` 外均可省略。`offset` 为从 0 开始的偏移量（默认 `0`），`limit` 为本次返回上限（默认 `50`，至少 1，超过 `500` 按 500 处理）。`sort` 为 `time`（默认，创建时间降序，同时间按 uid 降序）或 `name`（用户名升序，同名按 uid 升序）。

`query` 可选，按用户名、邮箱或 UID 的子串在**全部用户**中搜索（不区分大小写的用户名/邮箱匹配），搜索时 `offset` 仍作用于过滤后的结果集。

返回体：

```json
{
    "users" : [
        {
            "uid" : <uid>,
            "username" : <username>,
            "email" : <email>,
            "stat" : <stat>,
            "create_time" : <create_time>,
            "personal_sign" : <personal_sign>,
            "introduction" : <introduction>
        }
    ],
    "offset" : <offset>,
    "limit" : <limit>,
    "total" : <matching_total>,
    "sort" : <sort>,
    "has_more" : <has_more>
}
```

`total` 为符合 `query` 条件（未传则全部）的用户总数，`has_more` 表示当前偏移之后是否还有更多用户。

例如没有符合条件的用户时：

```json
{
    "users" : [],
    "offset" : 0,
    "limit" : 50,
    "total" : 0,
    "sort" : "name",
    "has_more" : false
}
```

此接口与前述写入接口不同，失败时能返回详细错误：非管理人员为 HTTP 403 `PERMISSION_DENIED`，`query` 非字符串且非 `null` 或 `sort` 未知为 HTTP 400 `VALIDATION_INVALID_REQUEST`，分页参数解析异常等为 HTTP 503 `RESOURCE_UNAVAILABLE`。普通模式均为 HTTP 200 和时间戳加 `False`。

## 服务配置接口

以下接口要求操作者必须拥有 `root` 权限。

- `^ POST /auth/server_settings/query`

请求体：

```json
{
    "token" : <access_token>
}
```

返回体：

```json
{
    "server_name" : <server_name>,
    "port_api" : <port_api>,
    "port_tcp" : <port_tcp>,
    "captcha" : <captcha>,
    "captcha_provider" : <captcha_provider>,
    "captcha_site_key" : <captcha_site_key>,
    "file_last_time" : <file_last_time>,
    "file_ref_last_time" : <file_ref_last_time>,
    "groups_limit" : <groups_limit>,
    "single_group_max_people" : <single_group_max_people>,
    "max_file_size" : <max_file_size>,
    "email_activate" : <email_activate>,
    "verify_email" : <verify_email>,
    "rate_limits" : <rate_limits>,
    "settings_spec" : [ ... ],
    "default_asset_urls" : {
        "logo" : "/avatar/get_logo",
        "forum" : "/avatar/get_default/forum",
        "user" : "/avatar/get_default/user",
        "group" : "/avatar/get_default/group"
    }
}
```

其中 `verify_email` 仅在已启用邮箱验证时返回。

`settings_spec` 是服务器可配置项的规格列表，客户端据此只展示当前支持的设置项：

```json
[ {"key" : "server_name", "type" : "str", "default" : "TouchFish", "category" : "general"}, ... ]
```

`type` 为 `str` / `int` / `bool` / `enum` / `object`；`int` 项可带 `min`、`max`、`allow_unlimited`；`enum` 项带 `options`；`category` 用于分组展示。

- `^ POST /auth/server_settings/update`

请求体：

```json
{
    "token" : <access_token>,
    "server_name" : <server_name>,
    "captcha" : <captcha>,
    "file_last_time" : <file_last_time>,
    "file_ref_last_time" : <file_ref_last_time>,
    "groups_limit" : <groups_limit>,
    "single_group_max_people" : <single_group_max_people>,
    "max_file_size" : <max_file_size>,
    "features" : { "forum" : false, "chat" : {"private_chat" : false} },
    "allow_register" : true,
    "external_auth_url" : "https://auth.example.touchfish.xin",
    "platform_auth_enabled" : false,
    "platform_auth_issuer" : "https://tf.example.touchfish.xin",
    "platform_auth_allow_ips" : "10.0.0.0/8,127.0.0.1",
    "platform_auth_shared_token" : "<token 或空串表示清除>"
}
```

以上字段均为可选，接口只会更新请求体中显式传入的字段。

约束：

- `server_name` 必须是非空字符串
- `file_last_time` 必须是大于等于 `0` 的整数
- `file_ref_last_time` 支持 `-1` 表示引用永不过期（默认）
- `groups_limit`、`single_group_max_people`、`max_file_size` 支持传入 `-1` 表示不限制
- `features` 只接受已知键（见 `/info` 的 `features` 结构），叶值必须是布尔；未提交的键保持不变（深合并）。关闭后受功能开关拦截的写端点在详细模式下返回 `FEATURE_DISABLED_*`（403），普通模式下返回时间戳加 `False`（200）
- `allow_register` 控制是否允许平台与客户端自助注册新账号；关闭后既有账号不受影响
- `external_auth_url` 填 TouchFish Auth 基址；留空表示禁用外部登录
- `platform_auth_*` 见下文「平台专用端点 `/auth/platform/*`」一节
- `platform_auth_shared_token` 传空串 `""` 表示**清除**已配置的令牌；不提交该字段表示保持不变。
  **不回显**：`/auth/server_settings/query` 只返回 `platform_auth_shared_token_set` 布尔（是否已配置），不返回令牌本身，与 SMTP 密码一致

返回体与 `/auth/server_settings/query` 相同。更新成功后服务端会立即热重载配置（含 WS 功能开关快照）。

修改默认头像或站点标志请看[头像文档](avatar.md#secret-api)。这些接口也允许 admin 调用，不要求 root。

- `^ POST /auth/change_rate_limits` 修改请求频率限制（仅 root）。

请求体示例：

```json
{
    "rate_limits" : {
        "default" : {"requests" : 60, "range" : 60},
        "/auth/login" : {"requests" : 10, "range" : 60}
    }
}
```

`requests` 为次数，`range` 为秒数。上例中登录接口每 60 秒最多请求 10 次。传 `{"rate_limits": null}` 会清空整套限制，不是只删除某条规则。

返回：修改是否成功（bool）。限流时客户端如何处理见[主文档](main.md#限流)。

---

- `^ POST /auth/change_captcha` 改变是否要开启验证码注册，以及验证码的提供方

请求体：

```json
{
    "token" : <access_token>,
    "change_to" : <new_stat>,
    "captcha_provider" : <captcha_provider>,
    "captcha_site_key" : <captcha_site_key>,
    "captcha_secret" : <captcha_secret>
}
```

`<new_stat>` 为布尔对象，如果为 `true` 表示启用验证码注册，如果为 `false` 表示不启用验证码注册。

需注意只有 `root` 用户有修改这个的权限。

`captcha_provider`、`captcha_site_key`、`captcha_secret` 均为可选，只有显式传入的字段才会更新：

| 字段 | 说明 |
| --- | --- |
| `captcha_provider` | 验证码类型：`image`（内置图片验证码，默认）、`turnstile`（Cloudflare Turnstile）、`hcaptcha`、`recaptcha`（Google reCAPTCHA） |
| `captcha_site_key` | 第三方验证码的 site key（公钥），会随 `/info` 下发用于客户端渲染 |
| `captcha_secret` | 第三方验证码的 secret（私钥），仅供服务端调用供应商校验接口使用，**不会下发** |

`captcha_provider` 传入未知取值时，普通模式为 HTTP 200 和时间戳加 `False`，详细模式为 HTTP 400 `VALIDATION_INVALID_REQUEST`。

返回体：修改成功为时间戳加 `True`，修改失败为时间戳加 `False`。

#### 第三方验证码流程

当 `captcha_provider` 不是 `image` 时，验证码不在客户端本地渲染，流程如下：

1. 客户端从 `/info` 读取 `captcha`、`captcha_provider`、`captcha_site_key`；
2. 打开 `/auth/captcha/page` 渲染第三方验证码组件；
3. 用户在组件中完成人机校验，页面回调把 token 交回客户端；
4. 客户端在 `/auth/register` 的 `captcha_token` 字段中提交该 token，由服务端调用供应商的 `siteverify` 接口完成最终校验（校验结果不做缓存，注册接口每次调用都会实时校验）。

`captcha_secret` 必须与 `captcha_site_key` 取自同一个供应商的同一组密钥，否则校验必然失败。

- `^ POST /auth/change_email_verify` 改变是否要开启邮箱验证

请求体：

```json
{
    "change_to" : <new_stat>,
    "verify_email" : <verify_email>,
    "email_password" : <email_pwd>
}
```

`<new_stat>` 含义同上，只不过修改的是是否启用邮箱验证。如果它的值为 `true`，请附上后面两项。

`verify_email` 是发送验证邮件的邮箱，`email_password` 是发送验证邮件的的邮箱的 SMTP 授权码（**不是密码！**）。

返回体：修改成功为时间戳加 `True`，否则为时间戳加 `False`。

- `^ POST /auth/change_email` 改变用户的邮箱地址

请求体：

```json
{
    "new_email" : <email>
}
```

其中 `<email>` 是新邮箱地址，必须满足邮箱地址格式。

返回体：操作成功返回时间戳加 `True`，否则返回时间戳加 `False`。

- `* GET /auth/captcha` 获取验证码图片

请求体：无

该请求用处是为注册做准备。

需要注意的是：这只有部分服务器会要求，具体是否要求请询问服主或者查询服务器信息。

返回体：若未启用验证码，返回体为空。若启用了验证码且 `captcha_provider` 为 `image`，返回体为：

```json
{
    "pic" : <pic>,
    "stamp" : <stamp>
}
```

`<pic>` 是 `png` 格式图片的 Base64 编码用 `utf-8` 解码后的格式，`<stamp>` 是验证码标识码（整数）。

若服务器启用了第三方验证码（`captcha_provider` 非 `image`），本接口同样返回空对象，客户端应改用 `/auth/captcha/page`。

- `* GET /auth/captcha/page` 获取第三方验证码渲染页

请求体：无

仅当服务器启用了第三方验证码时才有意义：

- 验证码未启用时返回 `404`，响应体为纯文本 `Captcha is disabled.`；
- `captcha_provider` 为 `image` 或未配置 `captcha_site_key` 时返回 `400`，响应体为纯文本 `Captcha provider not configured.`；
- 否则返回 `text/html`，页面会加载对应供应商的脚本并渲染验证码组件。

校验成功（用户完成人机验证）后，页面按运行环境择一回调：

- 在 Flutter WebView 中：调用 `flutter_inappwebview.callHandler('captchaDone', token)`；
- 页面被嵌入 iframe 时：向父窗口 `postMessage` 字符串 `captcha_tk=<token>`。

客户端拿到 token 后，在 `/auth/register` 中以 `captcha_token` 字段提交。

## 查询用户

- `* GET /auth/uids?uids=<uid1>,<uid2>` 批量查询用户公开资料。

例如已从[好友列表](friend.md)取到了 12、34 两个 uid，直接请求 `/auth/uids?uids=12,34` 即可，**不需要逐个查询**。最多取 100 个数字编号，忽略不存在的用户。

返回体结构：

```json
{
    "12" : <user_info>,
    "34" : <user_info>
}
```

其中 `<user_info>` 与下方单个用户查询的返回体相同。键是字符串，未公开的邮箱返回空字符串。没有查到任何用户时返回 `{}`。

---

- `* GET /auth/uid/<uid>` 查询用户（以 `uid` 为键）相关信息

`<uid>` 是用户编号。

返回体：

```json
{
    "uid" : <uid>,
    "username" : <username>,
    "email" : <email>,
    "stat" : <stat>,
    "create_time" : <create_time>,
    "personal_sign" : <personal_sign>,
    "introduction" : <introduction>
}
```

`<create_time>` 是用户创建时间，**为字符串形式的时间戳**。`<personal_sign>` 是个性签名，`<introduction>` 是自我介绍（约束中使用 Markdown 格式）。`<stat>` 是用户权限。

`<email>` 遵守用户的「公开邮箱」开关：关闭后这里返回空字符串（字段保留）。
本人查看自己的邮箱不受影响（见 `/auth/query_self`）。

- `* GET /auth/username/<username>` 查询用户，以 `username` 查询。

返回体和返回体含义同上。例如 `GET /auth/username/example-user` 未找到该用户时，返回 HTTP 200 和空对象 `{}`。请求超时、非 200、收到 HTML 或无法解析的响应均不能据此判断用户不存在。

- `^ POST /auth/query_self` 查询自己的完整资料（鉴权）。

请求体：同其它 secret 接口（无需额外字段）。

返回体与 `/auth/uid/<uid>` 相同，但 `<email>` 返回账号登记值，不受公开开关影响。以下是追加字段示例：

```json
{
    "public_email" : false,
    "show_read_status" : true,
    "show_online_status" : false,
    "restriction" : null
}
```

有正在生效的只读封禁或禁言时，`restriction` 形如 `{"kind":"mute","reason":"连续刷屏","expires_at":1700003600}`。`kind` 为 `ban` 或 `mute`，`expires_at` 为 Unix 秒，未设置到期时间时为 `null`。

- `^ POST /auth/change_public_email` 设置邮箱是否对外公开（鉴权）。

请求体：

```json
{
    "public_email" : <true_or_false>
}
```

`<public_email>` 必须为布尔值。新注册用户默认隐藏邮箱，已有可见性设置会保留。关闭后公共查询接口返回空邮箱，管理端仍可查询。

- `^ POST /auth/change_privacy` 设置隐私开关（鉴权）。

请求体（字段可选，缺省表示不改动；至少提供一个）：

```json
{
    "show_read_status" : <true_or_false>,
    "show_online_status" : <true_or_false>
}
```

- `show_read_status`：是否向他人展示自己的已读状态（默认展示）。关闭后私聊对方不再收到你的已读回执与推送。
- `show_online_status`：是否向好友展示自己的在线状态（默认展示）。关闭后好友侧立即清除在线指示，且不再收到你的上下线事件。

例如只关闭在线状态，保留原来的已读设置（省略公共 `token`）：

```json
{
    "show_online_status" : false,
    "detail_error" : true
}
```

两个开关至少传一个，必须用 JSON 布尔值，不能用字符串 `"false"` 或数字 `0`。成功时两种模式都返回 HTTP 200 和时间戳加 `True`，例如 `1700000000.0True`。

| 处理函数拒绝的原因 | 普通模式 | `detail_error: true` |
| --- | --- | --- |
| 没有提供开关，或开关类型错误 | HTTP 200，时间戳加 `False` | HTTP 400，`VALIDATION_INVALID_REQUEST` |
| 用户校验失败 | HTTP 200，时间戳加 `False` | HTTP 401，`AUTH_FAILED` |

例如仅传 `token` 和 `detail_error: true`，未传两个开关时，解密后得到：

```json
{
    "success" : false,
    "error" : "VALIDATION_INVALID_REQUEST",
    "error_message" : "Request parameters are invalid"
}
```

`invalid_request`、`auth_failed` 是封装前的业务码。进入处理函数之前，会话失效或账号只读等也可能被拒，见[错误文档](errors.md)。

成功后服务端尝试向该账号的在线连接推送 `{"type":"PRIVACY.UPDATED","show_online_status":false}`，只带这次提交的开关。**两个开关依次校验并写入**：如果 `show_read_status` 合法而 `show_online_status` 非法，前者可能已经生效，但不会发出这次推送。收到失败响应或断线后，可调用 `/auth/query_self` 核对实际值。

- `^ POST /auth/mention_candidates` 获取可被 @提及的用户列表。

请求体：

```json
{

}
```

返回体：

```json
[
    {
        "uid" : <uid>,
        "username" : <username>
    }
]
```

过滤掉当前用户以及被封禁的账号。返回结果按 `username` 升序排列。用于客户端在输入 `@` 时提供候选用户列表。

## 找回密码

- `POST /auth/forgot_password` 请求发送重置密码的邮件。

请求体示例：

```json
{
    "email" : <email>
}
```

返回：是否成功（bool）。不需要登录。发送成功后请等待邮件，不要反复提交。

---

- `POST /auth/reset_password` 使用邮件中的验证码重置密码。

请求体示例：

```json
{
    "email" : <email>,
    "activate_code" : "012345",
    "new_pwd" : <new_pwd>
}
```

`email` 须与找回时的一致。六位验证码可用字符串传递，这样不会丢掉开头的 0。

返回：是否成功（bool）。验证码错误或已失效时返回 `False`。修改成功后请使用新密码登录。

---

- `POST /auth/activate` 激活账号（只有要求邮箱验证的服务器会要求）

请求体：
```json
{
    "uid" : <uid>,
    "activate_code" : <code>
}
```

`<code>` 是整数类型。

返回体：如果激活成功返回时间戳加 `True`，否则返回时间戳加 `False`。

验证码在 `/auth/register` 返回时就已写入服务端（只是邮件发送是异步的），
所以注册成功后可以立刻调用本接口。邮箱验证码按账号及用途绑定，有效期十分钟，连续五次错误后失效。升级前签发的邮箱验证码需要重新申请。

- `POST /auth/resend_activation` 重发激活验证码

请求体：
```json
{
    "uid" : <uid>,
    "password" : <password>
}
```

用于注册邮件没送达（SMTP 失败、邮箱写错后重新注册等）的情况。只有仍处于
`pending`（待激活）的账号会收到新码。已激活账号直接返回成功，管理员封禁的账号返回失败。

返回体：验证码已生成并开始发送时返回时间戳加 `True`；凭据错误、账号不存在、
服务器未启用邮箱验证或发信队列已满时返回时间戳加 `False`。

- `POST /auth/register`

请求体：

```json
{
    "username" : <username>,
    "password" : <password>,
    "captcha_stamp" : <captcha_stamp>,
    "captcha_code" : <captcha_code>,
    "captcha_token" : <captcha_token>,
    "email" : <email>
}
```

如果服务器不启用验证码，验证码相关字段是可以省略的。

验证码字段的选用取决于服务器的 `captcha_provider`（可从 `/info` 获取）：

- `image`（默认）：传入 `captcha_stamp` 和 `captcha_code`。`captcha_stamp` 请填写 `/auth/captcha` 返回体中的 `stamp`；该值返回为整数，服务端校验时会将其转为整数处理。图片验证码**一次性有效**：无论校验是否通过，该 `stamp` 都会立即作废，客户端必须重新调用 `/auth/captcha` 获取新验证码后才能重试。
- 第三方（`turnstile` / `hcaptcha` / `recaptcha`）：传入 `captcha_token`，即 `/auth/captcha/page` 渲染页回调返回的 token。

若验证码和邮箱激活均未启用，只需提供 `username` 和 `password`。注册成功返回时间戳加 `True`。需要邮箱验证时必须提供邮箱，用户初始状态为 `pending`。

| 情况 | 普通模式 | 详细模式 |
| --- | --- | --- |
| 验证码错误、过期或已使用 | HTTP 200，时间戳加 `False` | HTTP 400 `CAPTCHA_INVALID`，需重新获取验证码 |
| 注册关闭（`/info` 中 `allow_register` 为 `false`） | HTTP 200，时间戳加 `False` | HTTP 403 `REGISTER_DISABLED`，不创建账号 |
| 用户名或密码未达长度要求、缺少要求的邮箱、创建失败 | HTTP 200，时间戳加 `False` | 与普通模式相同 |

`allow_register` 默认 `true`，关闭时客户端应隐藏注册入口。普通模式不能凭 `False` 单独判断验证码是否错误。

## 第三方签发（外部平台登录）

服务端支持**外部平台登录（断言模型，非 OAuth）**：外部平台用自己的私钥签发 JWT，本服凭配置的公钥验签，再经 `/auth/external/login` 换取本地 access/refresh 会话。换取之后，刷新、设备（会话）管理、踢出、WebSocket 鉴权全部与密码登录完全一致。

流程总览：

1. 用户在外部平台完成登录，外部平台签发 JWT；
2. 客户端把该 JWT 作为 `external_token` 调用 `/auth/external/login`；
3. 服务端验签，按 `(iss, sub)` 查找已绑定的本地账号（或按 issuer 配置自动建号），签发本地会话；
4. 之后所有请求（HTTP 与 WebSocket）都使用本地 access token，不再需要外部 token。

### 配置方式

在 `res/<port_api>/config.json` 中新增 `jwt_external_issuers` 数组，每个元素描述一个可信的外部签发方：

```json
{
  "jwt_external_issuers": [
    {
      "iss": "https://idp.example.touchfish.xin",
      "algorithms": ["RS256", "ES256"],
      "audience": "touchfish",
      "jwks_uri": "https://idp.example.touchfish.xin/.well-known/jwks.json",
      "allow_auto_create": false
    },
    {
      "iss": "https://login.example.touchfish.xin",
      "algorithms": ["RS256"],
      "discovery": true,
      "require_exp": true
    },
    {
      "iss": "https://legacy.example.touchfish.xin",
      "algorithms": ["RS256"],
      "public_key_pem": "res/<port_api>/secret/idp_public.pem"
    }
  ]
}
```

字段说明：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `iss` | 是 | 外部签发方的 `issuer`，token 的 `iss` 必须与之匹配 |
| `algorithms` | 否 | 允许的签名算法，默认 `["RS256"]`；支持 RS256/384/512、PS256/384/512、ES256/384/512。**不支持 HS\* 与 none** |
| `audience` | 否 | 期望的 `aud`（字符串或字符串数组）；不填则不校验 audience |
| `public_key_pem` / `public_key` | 否 | 静态公钥：RSA/EC PEM 字符串，或指向 PEM 文件的路径 |
| `public_key_jwk` | 否 | 静态单把 JWK（RFC 7517） |
| `jwks` | 否 | 静态 JWKS 文档，如 `{"keys": [...]}` |
| `jwks_uri` | 否 | 远程 JWKS 地址；自动拉取、缓存、按 `kid` 选钥 |
| `discovery` | 否 | 为 `true` 且未配置 `jwks_uri` 时，从 `<iss>/.well-known/openid-configuration` 解析 `jwks_uri` |
| `discovery_url` | 否 | 显式指定 discovery 地址（issuer 不是标准 URL 时使用） |
| `jwks_cache_seconds` | 否 | JWKS 缓存秒数，默认 600 |
| `jwks_timeout_seconds` | 否 | 拉取超时秒数，默认 5（0.5~30） |
| `jwks_stale_seconds` | 否 | 拉取失败时允许继续使用旧缓存的秒数，默认 86400 |
| `allow_insecure_http` | 否 | 是否允许 `http://` 与回环/内网地址，默认 `false`；仅本地联调使用 |
| `leeway_seconds` | 否 | 时钟偏移容忍，默认 30（0~300） |
| `require_exp` | 否 | 是否强制要求 `exp`，默认 `false`（兼容老 issuer）；新接入建议设为 `true` |
| `required_claims` | 否 | 必须存在的 claim 列表，例如 `["email"]` |
| `allow_auto_create` | 否 | 未绑定的外部身份是否自动创建本地账号，默认 `false`（即默认只允许绑定已有账号）。自动建号使用随机密码、状态为 `user`；用户名优先取 token 的 `username`/`preferred_username` claim，缺失或冲突时回退为 `ext_<sub>` 并加数字后缀 |

`public_key_pem` 既可以直接内联 PEM 文本，也可以填文件路径（如 `res/<port_api>/secret/idp_public.pem`）。

公钥来源优先级：`public_key_jwk` > `jwks` > `public_key_pem` > `jwks_uri` > `discovery`。
同一 `iss` 只应配置一次（重复时按配置顺序取第一条）。

> 修改 `config.json` 后，HTTP 侧按 mtime 自动热加载；WebSocket 侧的 issuer 快照要等下一次配置刷新（保存服务器设置）或重启后生效。

### 外部 token 的要求

- `iss`：必须命中 `jwt_external_issuers` 中某个条目的 `iss`；
- `sub`：非空字符串，是外部平台内部的用户标识（**不是**本地 uid）；
- `alg`：必须是 RS/PS/ES 等非对称算法；`none` 与 `HS*` 一律拒绝；
- `kid`：可选；JWKS 有多把钥匙时用它精确选钥，轮换后新 `kid` 会触发一次自动刷新；
- `exp`：默认仍按 PyJWT 规则校验（存在即校验过期）；`require_exp=true` 时缺失直接拒绝；
- `nbf` / `iat`：`nbf` 按 `leeway_seconds` 容忍时钟偏移，`iat` 不做严格校验；
- `username` / `preferred_username` / `email`：可选 claim，仅在自动建号时使用（`email` 需通过格式与唯一性校验才会写入）；
- 映射键为 `(iss, sub)`：一个本地账号在同一 issuer 下最多绑定一个外部身份。

### POST /auth/external/login 外部登录

用外部 token 换取本地会话，无需预先认证。

请求体：

```json
{
    "external_token": <external_token>,
    "capabilities": ["auth_errors_v2"],
    "detail_error": true,
    "device_id": "<可选，设备标识>",
    "device_name": "<可选，设备名称>",
    "platform": "<可选，平台编号>"
}
```

`device_id` / `device_name` / `platform` 语义与 `jwt:true` 的 `/auth/login` 相同。

成功返回与[密码登录](#登录和刷新)相同，`refresh_expires_at` 仅在本次请求协商后出现：

```json
{
    "token": <access_token>,
    "refresh_token": <refresh_token>,
    "expires_in": <access_seconds>,
    "refresh_expires_in": <refresh_seconds>,
    "expires_at": <ts>,
    "refresh_expires_at": <refresh_expires_at>
}
```

普通模式遇到以下错误均返回 HTTP 200 和时间戳加 `False`，详细模式如下：

| HTTP | `error` | 说明 |
| --- | --- | --- |
| 401 | `EXTERNAL_TOKEN_INVALID` | 外部 token 缺失、验签失败、过期、`iss` 未配置或找不到已绑定的用户 |
| 403 | `EXTERNAL_NOT_LINKED` | 身份有效但未绑定本地账号，且该 issuer 未开启 `allow_auto_create`（应先用 `/auth/external/bind` 绑定） |
| 403 | `RESOURCE_USER_BANNED` | 未协商：所绑定账号已被封禁或尚未激活 |
| 403 | `account_banned` / `pending_activation` | 已协商：所绑定账号被封禁 / 尚未激活 |
| 409 | `CONFLICT` | 自动建号或绑定冲突 |
| 403 | `AUTH_TOKEN_LIMIT_REACHED` | 达到 `jwt_max_per_user` 上限且无法自动替换旧会话 |
| 401 | `AUTH_FAILED` | 未协商：本地会话签发失败 |
| 503 | `AUTH_SERVICE_UNAVAILABLE` | 已协商：匹配的签发方无可用验签密钥、本地会话签发失败或其他内部故障 |

> **注意**：外部 token 必须放在 `external_token` 字段中，**不能放在 `token` 字段**——`token` 字段会被当成本地认证信息处理。

### POST /auth/external/bind 绑定外部身份

把外部身份绑定到当前登录的本地账号，需携带本地会话 `token`。

请求体：

```json
{
    "token": "<本地 access token>",
    "external_token": "<外部签发的 JWT>"
}
```

返回 `{"success": true}`；重复绑定同一身份到同一账号时为幂等成功。

详细模式错误：外部身份无效为 HTTP 401 `EXTERNAL_TOKEN_INVALID`；该身份已绑定其他账号，或当前账号在该 issuer 下已有其他绑定时为 HTTP 409 `EXTERNAL_ALREADY_LINKED`。

### POST /auth/external/unbind 解绑外部身份

请求体：

```json
{
    "token": "<本地 access token>",
    "iss": "<issuer>"
}
```

返回 `{"success": true}`；详细模式下 `iss` 缺失或不是非空字符串为 HTTP 400 `VALIDATION_INVALID_REQUEST`，无此绑定为 HTTP 404 `RESOURCE_NOT_FOUND`。解绑不影响本地账号、既有会话与密码。

### POST /auth/external/list 查询已绑定身份

请求体：

```json
{
    "token": "<本地 access token>"
}
```

返回：

```json
{
    "identities": [
        {"iss": <issuer>, "sub": <外部用户标识>, "created_at": <ts>}
    ]
}
```

### 平台专用端点 `/auth/platform/*`

供**受信任的外部登录平台**（本仓的 `touchfish-auth`）使用。与 `/auth/external/*` 的区别：
平台端点不需要本地会话，改用「IP 白名单 + 可选共享令牌」鉴权，且**不创建本服会话、不消耗
`jwt_max_per_user` 配额**——解绑与探测绑定状态时尤其重要。

配置（实例 `config.json`）：

```json
{
    "platform_auth_enabled": true,
    "platform_auth_issuer": "https://auth.example.com",
    "platform_auth_allow_ips": "127.0.0.1,::1",
    "platform_auth_shared_token": "<openssl rand -hex 32>"
}
```

鉴权规则：

- `platform_auth_enabled` 为 `false` 时所有 `/auth/platform/*` 一律 `403`；
- `remote_addr` 必须命中 `platform_auth_allow_ips`（逗号分隔，支持 CIDR；留空等价于 `127.0.0.1,::1`）；
- `platform_auth_shared_token` 非空时，还必须带 `X-Platform-Token` 头且与之相等。

> **风险提示**：启用 `reverse_proxy_enabled` 后 `remote_addr` 来自 `X-Forwarded-For`，可被客户端伪造。
> 生产环境**须**同时配置 `platform_auth_shared_token`

> **配额（升级存量部署注意）**：新装服务器默认给 `/auth/platform/*` 独立配额（bind/unbind 300/min、status 600/min），
> 但**存量 `config.json` 没有这几项时会落到 `default` 60/min**。启用平台登录后，每次 TFV5 账号密码登录
> 都会调一次 `platform_bind`，平台侧本地限流是 120/min——远端 60 会先被拒。请在 `config.json` 的
> `rate_limits` 里补上：
> ```json
> "rate_limits": {
>     "default": {"requests": 60, "range": 60},
>     "/auth/platform/bind": {"requests": 300, "range": 60},
>     "/auth/platform/unbind": {"requests": 300, "range": 60},
>     "/auth/platform/status": {"requests": 600, "range": 60}
> }
> ```
> 改完保存即可，服务端热重载。

#### POST /auth/platform/bind

校验 TouchFish 凭据并建立 `(iss, sub) -> uid` 映射。

```json
{
    "iss": "<平台 issuer>",
    "sub": "<平台用户标识>",
    "identifier": "<用户名或数字 uid>",
    "password": "<明文密码>"
}
```

返回：`{"success": true, "uid": <uid>, "username": "<name>", "created": <true_or_false>}`。
**总是先校验密码再判断映射**：`(iss, sub)` 已指向同一 uid 时幂等返回 `created: false`，
因此它也可以当作"只验密码、无副作用"的接口使用。

通过平台调用方检查后，绑定失败在普通模式为 HTTP 200 和时间戳加 `False`。详细模式下：

- HTTP 400：`PLATFORM_NOT_CONFIGURED`（未配置 issuer）或 `VALIDATION_INVALID_REQUEST`（参数错误）。
- HTTP 401：`EXTERNAL_TOKEN_INVALID`（iss 不匹配）或 `AUTH_FAILED`（账号或密码错误）。
- HTTP 403：`RESOURCE_USER_BANNED`（账号标记为封禁或待激活）。
- HTTP 409：`EXTERNAL_ALREADY_LINKED`（外部身份已绑定他人，或该 uid 已绑定其他 sub）。

#### POST /auth/platform/unbind

按 `(iss, sub)` 解绑，不递增 `auth_version`（不会踢掉该用户所有设备）。

```json
{"iss": "<平台 issuer>", "sub": "<平台用户标识>"}
```

返回 `{"success": true}`；无此映射时同样返回成功（幂等）。详细模式下，issuer 未配置或不匹配为 HTTP 401 `EXTERNAL_TOKEN_INVALID`，`sub` 不合法为 HTTP 400 `VALIDATION_INVALID_REQUEST`，解除映射失败为 HTTP 409 `CONFLICT`。

#### GET /auth/platform/status

明文只读，供平台判断绑定是否仍然有效，避免自己维护副本。

```
GET /auth/platform/status?iss=<issuer>&sub=<平台用户标识>
```

返回 `{"linked": true, "uid": <uid>, "username": "<name>", "stat": "<user_or_banned>"}`
或 `{"linked": false}`。

> 注意：`status` 不校验调用方身份（除上述 IP/令牌外），会返回该身份对应的 uid 与用户名。
> 这正是必须配共享令牌的原因。

### 校验流程

`resolve_auth` 的 token 校验顺序：

1. 先用本服签名密钥验签：默认 HS256 用 `jwt_secret`；配置非对称算法后按 header 的 `kid` 从密钥环选钥。本服 token 还要通过 `jti` 登记 + `sid` 会话 + `auth_version` 校验；无 `sid` 的旧版 JWT 一律拒绝；
2. 外部签发的 JWT 不能直接作为 bearer 使用，必须先经 `/auth/external/login` 换取本地会话 access token；
3. 其他 token 返回 `token_expired`。

HTTP 的 `token` 字段与 WebSocket 的 `AUTH.LOGIN.token` 使用同一套验签逻辑；HS256 与 RS/ES 等算法切换后两端行为一致。

### 安全说明

- `sub` 绝不会被自动解释为本地 uid，外部身份必须显式绑定（`/auth/external/bind`）或在 issuer 允许时自动建号；
- 修改密码会吊销本地会话（`auth_version` 递增），但不会删除绑定关系；封禁账号会拒绝外部登录（`user_banned`）；
- `/info` 会下发 `external_login_issuers`（仅 `iss` 标识列表，不含任何密钥），供客户端发现可用的外部登录方式；
- 自动建号的账号初始密码为随机值，本人无法用密码登录；登录后可通过 `/auth/change_pwd` 设置密码。

### 不支持

- 完整的 OAuth 2.0 / OIDC Provider
- `sub` 必须为字符串（PyJWT 会校验），非字符串 `sub` 的签发方需要调整；
- 自动建号不支持指定初始权限（固定为 `user`）
- 外部 token 的 `sub` 不会被直接映射为本地 uid；外部 JWT 不能直接作为 bearer 使用，必须先经 `/auth/external/login` 换取本地会话 access token；

## 本服作为签发方（非对称 JWT / JWKS / Discovery）

本服默认仍用 HS256 签发，存量部署零变化。配置非对称算法后，access token 的 header 会带 `kid`，
外部平台可以通过 `/.well-known/jwks.json` 取公钥独立验签，不需要共享 `jwt_secret`。

### 配置

在 `res/<port_api>/config.json` 中按需增加：

```json
{
  "jwt_signing_algorithm": "RS256",
  "jwt_issuer": "https://tf.example.com",
  "jwt_audience": "",
  "jwt_key_retention_days": 30,
  "jwt_rsa_key_size": 2048,
  "jwt_jwks_enabled": true,
  "jwt_discovery_enabled": true,
  "jwt_public_base_url": "https://tf.example.touchfish.xin"
}
```

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `jwt_signing_algorithm` | `HS256` | `HS256/HS384/HS512/RS256/RS384/RS512/PS256/PS384/PS512/ES256/ES384/ES512`；非对称算法首次签到时自动生成并保存密钥 |
| `jwt_issuer` | 空 | token 的 `iss`；空则沿用端口号字符串（与升级前一致），建议设为对外 URL |
| `jwt_audience` | 空 | 可选 `aud`；空则不下发 |
| `jwt_key_retention_days` | 30 | 轮换后旧公钥继续发布/验签的天数 |
| `jwt_rsa_key_size` | 2048 | 生成 RSA 密钥的位数（2048~8192） |
| `jwt_jwks_enabled` | true | 是否暴露 JWKS 端点；关闭时 discovery 也返回 404 |
| `jwt_discovery_enabled` | true | 是否暴露 discovery 端点 |
| `jwt_public_base_url` | 空 | JWKS/discovery 的对外基址；空则用请求的 `url_root`（反向代理后请显式配置） |

密钥文件位于 `res/<port_api>/secret/jwt_keys/`：`index.json` 记录元数据，`<kid>.pem` 是 PKCS8 私钥。
`kid` 使用 RFC 7638 JWK Thumbprint，与密钥内容强绑定。签名密钥与请求信封的 `pri.pem/pub.pem` **互相独立**。

### GET /.well-known/jwks.json

公开、无需加密信封、无需认证；`/.well-known/jwks` 是同一响应的别名。响应示例：

```json
{
  "keys": [
    {
      "kty": "RSA",
      "n": "base64url...",
      "e": "AQAB",
      "alg": "RS256",
      "use": "sig",
      "kid": "EsJYaNb7fX9Xm9Q35IktXf_3MGj62O49jAG63hdiDqc"
    }
  ]
}
```

HS256 模式下返回 `{"keys": []}`（合法但无可验证公钥）；启用非对称签名后自动出现当前钥与保留期内的旧钥。
响应带 `Cache-Control: public, max-age=300`。

### GET /.well-known/openid-configuration

只声明验签所需元数据，不声明尚未实现的 `authorization_endpoint`/`token_endpoint`：

```json
{
  "issuer": "https://tf.example.touchfish.xin",
  "jwks_uri": "https://tf.example.touchfish.xin/.well-known/jwks.json",
  "id_token_signing_alg_values_supported": ["RS256"],
  "subject_types_supported": ["public"],
  "claims_supported": ["sub", "iss", "aud", "exp", "iat", "nbf", "jti", "sid", "av", "name", "nick", "region", "perk_level", "is_superuser"]
}
```

只依赖 `jwks_uri` 的验签库可以直接使用；要求完整 OIDC Provider 元数据的客户端会因缺少 authorize/token 而无法完成登录流程。

> **未配置 issuer 时返回 404**：`jwt_issuer` 必须是 `http(s)` 绝对 URL（建议同时设置 `jwt_public_base_url`）。
> 默认配置（如 `"jwt_issuer": "7001"`）不满足该条件，此端点返回 `404 {"error": "issuer_not_configured"}`。
> 注意 `external_auth_url` / `platform_auth_enabled` 是**独立的实例配置项**，无条件下发，
> 与 `jwt_issuer` 是否合法无关——即未配 issuer 仍可在站点设置里开启平台登录开关。

### 兼容与迁移

- **默认 HS256**：不配置 `jwt_signing_algorithm` 时行为与升级前完全一致；
- **新旧 token 并存**：验签按 header.`alg` 分流，`HS*` 继续用 `jwt_secret`，所以切换算法后存量 token 仍有效，直到自然过期或被吊销；
- **refresh token** 是不透明随机串，与 JWT 算法无关，切换不需要重新登录；
- 切换建议：先用 `/auth/manage/signing_keys/rotate`（或手工配置）生成 RS256 密钥并切换，旧 HS256 token 到期后自然退出；
- 若外部平台需要稳定的 `iss`，务必设置 `jwt_issuer` 与 `jwt_public_base_url`，不要依赖请求 Host。

### POST /auth/manage/signing_keys/list

root 专用，走加密信封。请求体：

```json
{"token": "<root access token>"}
```

返回：

```json
{
  "keys": [
    {"kid": "...", "algorithm": "RS256", "created_at": 1789707673.8, "retired_at": null, "active": true}
  ],
  "signing_algorithm": "RS256",
  "issuer": "https://tf.example.touchfish.xin",
  "jwks_uri": "https://tf.example.touchfish.xin/.well-known/jwks.json",
  "retention_days": 30
}
```

### POST /auth/manage/signing_keys/rotate

root 专用，走加密信封。生成指定算法的新钥并默认切换 `jwt_signing_algorithm`：

```json
{
  "token": "<root access token>",
  "algorithm": "RS256",
  "issuer": "https://tf.example.touchfish.xin",
  "activate": true
}
```

- `algorithm`：必须是 RS/PS/ES 非对称算法，默认 `RS256`；
- `issuer`：可选，传入时同时写入 `jwt_issuer`；
- `activate`：默认 `true`；为 `false` 时只生成密钥、不改 `jwt_signing_algorithm`。
  注意：无论 `activate` 取值，新钥都会成为该算法的 **active** 签发钥，旧钥进入保留期。

返回：

```json
{
  "success": true,
  "kid": "...",
  "algorithm": "RS256",
  "previous_algorithm": "HS256",
  "signing_algorithm": "RS256",
  "jwks_uri": "https://tf.example.touchfish.xin/.well-known/jwks.json"
}
```

旧钥不会立即删除：在 `jwt_key_retention_days` 内继续出现在 JWKS 中并可验签，之后由清理逻辑移除。
轮换不会强制现有会话下线。

> 运维细节（密钥备份、轮换周期、反向代理、性能）见 [`docs/jwt_keys.md`](../jwt_keys.md)。
