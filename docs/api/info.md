# TouchFish V5 API 文档（信息相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

- `* GET /info` 查询服务器信息

请求体：无

返回体；

```json
{
    "capabilities" : ["auth_errors_v2", "profile_versions_v1", "profile_events_v1", "login_username_v1"],
    "captcha" : <is_captcha>,
    "captcha_provider" : <captcha_provider>,
    "captcha_site_key" : <captcha_site_key>,
    "default_asset_urls" : {
        "logo" : "/avatar/get_logo",
        "forum" : "/avatar/get_default/forum",
        "user" : "/avatar/get_default/user",
        "group" : "/avatar/get_default/group"
    },
    "email_activate" : <is_email_activate>,
    "external_login_issuers" : [<iss>, ...],
    "external_auth_url" : "https://auth.example.touchfish.xin",
    "external_auth_providers" : [{"id": "github", "name": "GitHub"}],
    "allow_register" : <true_or_false>,
    "platform_auth_enabled" : <true_or_false>,
    "jwt_signing_algorithm" : <jwt_signing_algorithm>,
    "jwt_issuer" : <jwt_issuer>,
    "jwt_jwks_uri" : <jwt_jwks_uri>,
    "jwt_jwks_enabled" : <true_or_false>,
    "file_last_time" : <file_last_time>,
    "groups_limit" : <groups_limit>,
    "max_file_size" : <max_file_size>,
    "max_avatar_size" : <max_avatar_size>,
    "user_storage_quota" : <user_storage_quota>,
    "max_message_length" : <max_message_length>,
    "max_request_message_length" : <max_request_message_length>,
    "min_search_length" : <min_search_length>,
    "features" : {
        "chat" : {
            "private_chat" : <true_or_false>,
            "group_chat" : <true_or_false>,
            "group_create" : <true_or_false>,
            "group_join" : <true_or_false>,
            "group_manage" : <true_or_false>,
            "friend_request" : <true_or_false>,
            "read_receipt" : <true_or_false>,
            "edit_message" : <true_or_false>,
            "recall_message" : <true_or_false>
        },
        "friend" : { "block" : <true_or_false> },
        "forum" : <true_or_false>,
        "forum_ops" : {
            "create" : <true_or_false>,
            "post" : <true_or_false>,
            "comment" : <true_or_false>,
            "moderate" : <true_or_false>
        },
        "sticker" : <true_or_false>,
        "sticker_ops" : { "create" : <true_or_false>, "upload" : <true_or_false> },
        "announcement" : <true_or_false>,
        "tickets" : {
            "report" : <true_or_false>,
            "consult" : <true_or_false>,
            "appeal" : <true_or_false>
        },
        "files" : { "upload" : <true_or_false>, "avatar" : <true_or_false> },
        "search" : {
            "message" : <true_or_false>,
            "user" : <true_or_false>,
            "group" : <true_or_false>
        },
        "presence" : <true_or_false>
    },
    "feature_spec" : [
        {"key" : "chat.private_chat", "section" : "chat", "default" : true},
        {"key" : "forum_ops.post", "section" : "forum", "default" : true, "parent" : "forum"},
        ...
    ],
    "min_group_name_length" : <min_group_name_length>,
    "max_group_name_length" : <max_group_name_length>,
    "port_api" : <port_api>,
     "port_tcp" : <port_tcp>,
     "ice_servers" : [
         {"urls": ["stun:stun.epygi.com", "stun:stun.fitauto.ru"]}
     ],
     "server_name" : <servername>,
    "single_group_max_people" : <single_group_max_people>
}
```

Example:

```json
{"captcha":false,"captcha_provider":"image","captcha_site_key":"","default_asset_urls":{"logo":"/avatar/get_logo","forum":"/avatar/get_default/forum","user":"/avatar/get_default/user","group":"/avatar/get_default/group"},"email_activate":false,"file_last_time":72,"groups_limit":30,"max_file_size":-1,"max_avatar_size":-1,"user_storage_quota":-1,"max_message_length":10000,"min_group_name_length":1,"max_group_name_length":50,"port_api":7001,"port_tcp":1145,"ice_servers":[{"urls":["stun:stun.epygi.com","stun:stun.fitauto.ru"]}],"server_name":"TouchFish","single_group_max_people":200}
```

`captcha_provider` 为验证码类型：`image` 表示内置图片验证码，其余（`turnstile` / `hcaptcha` / `recaptcha`）为第三方验证码，此时 `captcha_site_key` 供客户端渲染 `GET /auth/captcha/page` 页面使用；服务端私钥 `captcha_secret` 不会下发。详见[账号文档](auth.md)。

`ice_servers` is used by the client for WebRTC ICE negotiation. Set
`rtc.turn_enabled` to `true` and configure `rtc.ice_servers` in the instance
configuration to publish TURN servers.

`external_login_issuers` 为已配置的外部登录签发方 `iss` 列表（仅标识，不含任何密钥）；为空数组表示服务器未启用外部平台登录。详见[账号文档](auth.md)的「第三方签发（外部平台登录）」。

`external_auth_url` 为外部登录平台（TouchFish Auth）的基址，例如 `https://auth.example.touchfish.xin`；空字符串表示未配置。
**客户端的外部登录发现流程依赖该字段**：先读它，再请求 `{external_auth_url}/.well-known/auth-config` 获取登录方式清单；
为空时应隐藏「用外部平台登录」入口，而不是硬编码地址。

`external_auth_providers` 是认证平台当前可用的**第三方登录方式**（如 GitHub），由本服务代为拉取
`{external_auth_url}/api/site` 的 `oauth_providers` 后下发，**成功缓存 60 秒、失败缓存 30 秒**。


客户端应据此渲染 GitHub 登录等按钮。


`allow_register` 表示本服是否允许自助注册（默认 `true`）。为 `false` 时 `POST /auth/register` 返回 `REGISTER_DISABLED`，
外部平台也应据此拒绝新账户的开通。客户端应隐藏注册入口。

`platform_auth_enabled` 表示是否启用平台专用端点（`/auth/platform/*`，见[账号文档](auth.md)）。
该字段只表示开关状态，不泄露白名单与令牌等安全配置。

`jwt_signing_algorithm` 为本服当前签发 access token 的算法（默认 `HS256`；配置非对称算法后为 `RS256`/`ES256` 等）。
`jwt_issuer` 为 token 的 `iss`；`jwt_jwks_uri` 为可供外部平台验签的 JWKS 地址（绝对 URL）；
`jwt_jwks_enabled` 表示 JWKS 端点是否开放；关闭时 `jwt_jwks_uri` 为空字符串。
HS256 模式下 JWKS 为空数组，属正常现象。
详见[账号文档](auth.md)的「本服作为签发方（非对称 JWT / JWKS / Discovery）」。

`features` 为服务器功能开关的当前值（在实例 config.json 的 `features` 中配置，缺省全部开启）。
细分开关关闭后对应操作会被服务端拒绝（错误码 `FEATURE_DISABLED_*`），客户端应据此隐藏入口。

数据形状是嵌套布尔树。

开关清单（`config_utils.FEATURE_DEFAULTS` 与 `FEATURE_SPEC` 是唯一事实来源，新增开关必须同时登记两处）：

| 路径 | 含义 |
| --- | --- |
| `chat.private_chat` / `chat.group_chat` | 私聊 / 群聊发消息（HTTP 与 WS 双重校验） |
| `chat.group_create` / `chat.group_join` | 建群 / 入群与邀请 |
| `chat.group_manage` | 群设置、管理员、精华、置顶、踢人、转让、解散 |
| `chat.friend_request` / `friend.block` | 好友申请 / 拉黑 |
| `chat.read_receipt` / `chat.edit_message` / `chat.recall_message` / `chat.forward` | 已读回执 / 编辑 / 撤回 / 转发（单条与合并转发） |
| `presence` | 好友在线状态 |
| `forum` + `forum_ops.{create,post,comment,moderate}` | 论坛总开关与其子操作 |
| `sticker` + `sticker_ops.{create,upload}` | 贴图总开关与其子操作 |
| `announcement` | 公告读写 |
| `tickets.{report,consult,appeal}` | 三类工单 |
| `files.{upload,avatar}` | 文件上传 / 头像上传 |
| `search.{message,user,group}` | 三类搜索 |


`feature_spec` 是同一批开关的元数据。
`key` 为点分路径，`section` 为展示分组，`default` 为默认值，`parent` 表示父开关关闭时本开关一并失效。


客户端**不应**硬编码开关清单，遇到不认识但存在于 `features` 的键也应原样透传保存。

`max_request_message_length` 为好友/入群申请留言的最大长度（默认 200）。
`min_search_length` 为搜索关键词的最小长度（默认 2）。

## 功能开关和客户端能力

例如 `GET /info` 返回体中有这样一段：

```json
{
    "features" : {
        "files" : {
            "avatar" : true
        }
    },
    "max_avatar_size" : 1048576
}
```

这表示服务端允许[上传头像](avatar.md)，解码后的上限为 1 MiB。你仍然需要是群管理员才能修改群头像。

`GET /info` 的 `capabilities` 是服务端支持的可选协议列表，与 `features` 的功能开关分开。含 `auth_errors_v2` 时，客户端可在密码登录、外部登录和刷新请求的 `capabilities` 数组中逐次声明同名能力，以获取 `refresh_expires_at` 和细分错误。

仅发现能力不会改变响应，读取错误还须传 `detail_error: true`。详见[登录和刷新](auth.md#登录和刷新)。

- `login_username_v1`：在 `/auth/login` 中显式声明后，用 `username` 代替 `uid`，成功时附带本人 `user` 快照。

- `profile_versions_v1`：在 [POST /profile/snapshot](avatar.md#资料快照) 的请求体中声明，批量读取公开资料和实际使用的头像版本。
- `profile_events_v1`：在每条 WS 连接的 [AUTH.LOGIN](notification.md#登录) 中声明，接收有关联的资料变化提示，不需要另发订阅帧。

只支持快照时可在恢复前台或手动刷新时按需对账。

发现失败不会使会话失效，不需要重放。

无需声明[消息同步](message.md#断线恢复示例)的 `event_stream_v1`，也不会为 WebSocket 订阅新事件。

