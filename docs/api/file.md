# TouchFish V5 API 文档（文件存储相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

TFV5 的文件存储系统基于哈希去重和用户配额管理。同一文件可被多个用户上传，但分别计入各自的存储额度。

## 概念说明

- 哈希：上传时对文件内容计算 SHA256，相同内容的文件共享同一物理存储。
- 引用计数 (`ref_count`)：文件的总保留引用数，包括有效的用户所有权引用，以及聊天消息、论坛帖子等内容引用。
- 上传用户计数 (`upload_user_count`)：拥有该文件有效所有权的用户数，不包含聊天或论坛内容引用。手动释放最后一份所有权会触发文件清理。
- `sender` 是已废弃的兼容字段，不能用于判断当前文件所有权；查看上传者请使用管理员明细接口。
- 存储配额 (`user_storage_quota`)：每个用户的存储空间上限，单位为字节。`-1` 表示不限。

## 公开 API

- `GET /file/get_file/<hashes>` 下载文件。

无需加密，直接访问。文件不存在或已被清理时返回 404。


新版本支持 重定向下载。

当服务器启用 OSS2 对象存储且 `file_download_mode` 为 `redirect`（默认值）时，该接口返回 `307 Temporary Redirect`，`Location` 指向 OSS2 的预签名直链，客户端应跟随重定向直接从对象存储下载（字节不再经过 TFV5 服务器）。预签名直链有效期 15 分钟，且已携带与代理下载一致的 `Content-Disposition`（含原始文件名，中文等非 ASCII 文件名使用 RFC 5987 编码）。

关于重定向直链的限制：

- 直链域名取**公网** endpoint，且使用 `https`。
- 直链**不带** `response-content-type` 覆盖。

重定向模式的已知差异：

- 响应不再携带服务端生成的 `ETag` / `Last-Modified` / `Cache-Control` 头（由对象存储侧决定）。
- 若文件仍登记在数据库中但对象已在存储桶中被外部删除，将返回对象存储的 404 响应（XML 格式），而非服务端的空 404。
- 未启用 OSS2 的本地存储模式永远走服务端直接发送（不重定向）。

`file_download_mode` 设为 `proxy` 时和旧版相同。

- `GET /file/get_thumbnail/<hashes>` 获取图片缩略图（大边 512 的 WebP）。

无需加密。仅对生成成功的图片有效：缩略图未生成、文件不是图片、或（开关关闭前未生成的）存量文件返回 404，客户端应回退到原图。原图本身不超过 512px 时该端点直接返回原图。OSS2 模式下同样遵循 `file_download_mode` 的 redirect / proxy 行为。

- `GET /file/get_file_info/<hashes>` 获取文件基本信息。

无需加密。哈希格式错误或查不到元数据时返回 `{}`。`file_type` 为类型标识，非图片可回退到文件扩展名，并非 MIME。返回体：

```json
{
    "file_name" : <file_name>,
    "filename" : <file_name>,
    "send_time" : <send_time_or_null>,
    "hash" : <hash>,
    "state" : <state>,
    "deleted_by" : <deleted_by_or_null>,
    "can_adopt" : <bool>,
    "size" : <size>,
    "file_type" : <file_type>,
    "extension" : <extension>,
    "upload_user_count" : <upload_user_count>,
    "download_url" : "/file/get_file/<hash>",
    "width" : <image_width_or_null>,
    "height" : <image_height_or_null>,
    "blurhash" : "<blurhash_or_null>",
    "has_thumb" : <bool>,
    "thumb_url" : "/file/get_thumbnail/<hash>（无缩略图时为 null）"
}
```

## Secret API

> 因为这些接口属于 secret 类型，所以请求体仍然需要按照[主文档](main.md)中的 RSA + AES 方式加密。

### 上传文件

- `^ POST /file/upload_file` 上传文件。

请求体：

```json
{
    "filename" : <filename>,
    "file_b64" : <file_b64>
}
```

其中 `<filename>` 是文件名，`<file_b64>` 是文件内容的 Base64 编码。

返回：若成功，返回文件哈希及下载地址：

```json
{
    "success" : true,
    "result" : "<timestamp>True",
    "hash" : <hash>,
    "download_url" : "/file/get_file/<hash>",
    "info_url" : "/file/get_file_info/<hash>",
    "file" : {
        "hash" : <hash>,
        "file_name" : <file_name>,
        "filename" : <file_name>,
        "size" : <size>,
        "file_type" : <file_type>,
        "extension" : <extension>,
        "download_url" : "/file/get_file/<hash>",
        "send_time" : <send_time>,
        "width" : <width_or_null>,
        "height" : <height_or_null>,
        "blurhash" : <blurhash_or_null>,
        "has_thumb" : <bool>,
        "thumb_url" : <thumb_url_or_null>
    }
}
```

上传前会检查：
- 用户是否被 ban
- 请求体是否超过服务器上限（超限时在解析/解密前直接返回纯文本 `413 Payload Too Large`）
- 文件大小是否超过 `max_file_size` 限制
- 文件名和扩展名是否合法
- 用户存储配额是否足够（若文件内容已存在且用户已有该文件则不重复计费）

请求体上限由 `max_file_size` 推算，已包含 secret 请求的两层 base64 膨胀
（文件 → `file_b64` 是一层，整个 JSON 再 AES + base64 是第二层，合计约 ×16/9），
并保证不小于单块 10MiB 所需的体积；管理员可在 `config.json` 里用
`max_request_body_size` 显式覆盖。更大的文件请走 `/file/chunked_upload`
（单块 ≤10MiB，整文件 ≤200MiB）。

普通上传、分块、秒传和转存均须登录并启用 `files.upload`。下列示例省略公共 `token`。`detail_error: true` 时，普通上传的业务错误包括 `AUTH_FAILED`、`VALIDATION_INVALID_REQUEST`、`RESOURCE_USER_BANNED`、`FILE_STORAGE_QUOTA_EXCEEDED` 和 `FILE_UPLOAD_FAILED`。未启用详细模式时，含错误的业务对象通常变为时间戳加 `False`，不要直接当 JSON 读。入口层拒绝超大请求是另一种情形，见[错误文档](errors.md)。

例如额度足够但 `file_b64` 不是合法 Base64：

```json
{"filename":"sample.txt","file_b64":"%%%","detail_error":true}
```

HTTP 400：

```json
{"success":false,"error":"VALIDATION_INVALID_REQUEST","error_message":"Request parameters are invalid"}
```

#### 分块上传

`^ POST /file/chunked_upload` 使用从零开始的整数 `chunk_index`，要求 `0 ≤ chunk_index < chunk_total ≤ 200`。每块独立编码为标准 Base64。文件名、块数和可选的整文件 SHA-256 `expected_hash` 应保持一致；仍受文件大小及用户额度限制。

假设允许 `.txt`，两块中的第一块：

```json
{"filename":"sample.txt","chunk_index":0,"chunk_total":2,"chunk_data":"YWJj"}
```

HTTP 200（尚未合并）：

```json
{"success":true,"file_id":<file_id>}
```

当前实现每次收到第 0 块都会新建 `file_id`，不能通过指定相同 ID 保证首块重试幂等。后续块必须携带返回的 `file_id`。最后一块触发合并；成功返回 `success`、`file_hash`、`hash`、`verified`、`download_url`、`info_url`、`file`，不再是中间块响应。未提供 `expected_hash` 时 `verified` 为 `false`，不表示上传失败。

第二块漏传 ID：

```json
{"filename":"sample.txt","chunk_index":1,"chunk_total":2,"chunk_data":"ZA==","detail_error":true}
```

HTTP 400：

```json
{"success":false,"error":"FILE_MISSING_FILE_ID","error_message":"file_id is required"}
```

### 秒传

- `^ POST /file/instant_upload` 使用文件的 SHA256 哈希登记用户文件，避免重复上传已经存在于服务器上的文件。

请求体：

```json
{
    "filename": "example.png",
    "file_hash": "<64 位十六进制 SHA256>",
    "detail_error": true
}
```

也可以使用兼容字段 `hash` 代替 `file_hash`。请求还需要按照主文档携带认证信息：请求体携带 `token`（access token）。

服务端会依次检查用户身份、封禁状态、文件名和扩展名、哈希格式，以及文件是否已在本地或对象存储中存在。文件不存在时不会报错，而是返回 `instant: false`，调用方应改用普通上传或分块上传。

文件已存在并成功登记时返回（`file` 同普通上传，以下仅列部分字段）：

```json
{
    "success": true,
    "instant": true,
    "file_hash": "<sha256>",
    "hash": "<sha256>",
    "download_url": "/file/get_file/<sha256>",
    "info_url": "/file/get_file_info/<sha256>",
    "file": {
        "hash": "<sha256>",
        "file_name": "example.png",
        "size": 1024,
        "file_type": "png",
        "extension": ".png"
    }
}
```

文件不存在，或文件登记失败但没有发生参数、权限或配额错误时返回：

```json
{
    "success": true,
    "instant": false
}
```

可能的详细错误包括：`AUTH_FAILED`、`AUTH_INVALID_PASSWORD`、`RESOURCE_USER_NOT_FOUND`、`RESOURCE_USER_BANNED`、`VALIDATION_INVALID_FILENAME`、`VALIDATION_EXTENSION_NOT_ALLOWED`、`FILE_INVALID_HASH`、`FILE_TOO_LARGE`、`FILE_STORAGE_QUOTA_EXCEEDED`、`VALIDATION_MISSING_PARAMETER` 和 `SERVER_ERROR`。详细错误格式参见[错误码文档](errors.md)。

### 查看用户文件

- `^ POST /file/get_user_files` 查看当前用户的所有已上传文件（仍存在的）。

请求体：无（仅需 `token`）。

返回体：

```json
[
    {
        "hash" : <hash>,
        "file_name" : <file_name>,
        "upload_time" : <upload_time>,
        "size" : <size>,
        "ref_count" : <ref_count>,
        "upload_user_count" : <upload_user_count>,
        "content_ref_count" : <content_ref_count>,
        "mime_type" : <mime_type>,
        "extension" : <extension>,
        "download_url" : "/file/get_file/<hash>"
    }
]
```

### 查看存储信息

- `^ POST /file/get_storage_info` 查看当前用户的存储使用情况。

请求体：无（仅需 `token`）。

返回体：

```json
{
    "quota" : <quota>,
    "used" : <used>,
    "remaining" : <remaining>
}
```

其中 `<quota>` 为配置的用户存储配额（-1 表示不限），`<used>` 为已用字节数，`<remaining>` 为剩余可用字节数。

### 删除用户文件

- `^ POST /file/delete_file` 从当前用户的存储中删除文件。

请求体：

```json
{
    "hash" : <hash>
}
```

返回：成功返回时间戳加 `True`。

删除行为：
- 将用户与该文件的关联标记为无效（不再计入存储额度）
- 移除一条有效所有权引用，同时减少该文件的 `upload_user_count` 和 `ref_count`
- 手动删除以剩余有效上传者为准，不要求内容引用数为零。仍有其他上传者则保留；最后一名上传者放弃所有权后，即使帖子或消息仍引用文件，也会触发物理清理。

### 消息文件转发约束

文件消息转发由消息接口处理，参见[消息文档](message.md)。服务端不会把转发者登记为文件上传者，也不会绕过普通文件发送的所有权检查：

- 普通发送文件时，发送者必须在 `user_file` 中拥有该哈希的有效记录。
- 转发已有文件消息时，服务端根据来源消息读取文件哈希，只要求该哈希**存在任一有效 `user_file` 记录**（`acquire_forward_reference`），不要求转发者是所有者，也不存在 `file.sender` 字段。
- 初始上传者删除文件后，只要还有其他用户持有该哈希的有效所有权，转发仍可成功。文件不可用时，详细模式返回 HTTP 404 `FILE_UNAVAILABLE`。历史消息仍存在不代表附件仍可下载。

### 减少引用

- `^ POST /file/dereference_file` 旧版入口，当前等价于 `/file/delete_file`，会释放调用者的文件所有权。不要把它当作撤销一条消息引用的接口。

请求体：

```json
{
    "hash" : <hash>
}
```

返回：成功返回时间戳加 `True`。

*调用者必须仍然拥有该文件；不能减少其他用户文件的引用计数。*

### 转存文件

- `^ POST /file/adopt_file` 把仍存在的文件登记为自己的文件，自己成为其上传者。
  转存后，其他人删除该文件不会再销毁它。

请求体：

```json
{
    "hash" : <hash>,
    "file_name" : <可选，缺省沿用元数据中的名字>
}
```

返回：

```json
{
    "success" : true,
    "hash" : <hash>,
    "size" : <字节数>
}
```

行为：

- 写入 `user_file` 并登记为 uploader，文件计入调用者的存储配额。已持有时成功体额外含 `already_owned: true`。转存超额的内部值 `quota_exceeded` 尚未登记；当前详细模式为 HTTP 500 `SERVER_ERROR`，`error_message` 为 `quota_exceeded`，不同于普通上传的 507。
- 转存后自己成为该文件的上传者，其他人放弃所有权不会再销毁它。
- 文件已被销毁时，详细模式为 HTTP 404 `FILE_UNAVAILABLE`；普通模式返回时间戳加 `False`。

> 生命周期：**所有上传者都放弃所有权时，文件立刻销毁**。
>
> 引用只用于自动清理过期文件！
>
> 文件被销毁后，历史消息里的附件返回 `deleted: true` 的墓碑，此时无法再转存。
>
> 自动清理对从未发出的上传同样适用。

## 管理员 API

> 以下接口仅 admin 或 root 用户可访问。

### 查看所有用户文件

- `^ POST /file/admin_get_all_files` 查看所有用户的已上传文件（或指定用户的文件）。

请求体：

```json
{
    "token" : <access_token>,
    "target_uid" : <optional, 不填则查询所有用户>
}
```

返回体：

```json
[
    {
        "uid" : <file_owner_uid>,
        "username" : <file_owner_username>,
        "hash" : <hash>,
        "file_name" : <file_name>,
        "upload_time" : <upload_time>,
        "size" : <size>,
        "ref_count" : <ref_count>,
        "upload_user_count" : <upload_user_count>,
        "content_ref_count" : <content_ref_count>,
        "sender" : <deprecated, 恒为空字符串>,
        "mime_type" : <mime_type>,
        "extension" : <extension>,
        "download_url" : "/file/get_file/<hash>"
    }
]
```

### 查看文件上传者与引用明细

- `^ POST /file/admin_get_file_details` 查看指定文件的有效上传者列表与内容引用列表。

请求体：

```json
{
    "token" : <access_token>,
    "hash" : <hash>
}
```

这是[接口索引](inventory.md)中的 **B 类开发入口**，不能假定旧服支持。旧服可继续展示 `/file/admin_get_all_files` 的已有字段；未取到明细不代表引用数为零。`hash` 必填，为 64 位十六进制字符串。`source_id` 始终是字符串，`referrer_uid` 可为 `null`。成功时直接返回对象，不带 `success`。详细模式下非法哈希为 HTTP 400 `VALIDATION_INVALID_REQUEST`，不存在为 404 `RESOURCE_NOT_FOUND`，普通模式下业务失败为时间戳加 `False`。

管理员传入 `hash` 查询文件，普通用户即使拥有文件也没有管理权限，详细模式返回 HTTP 403 `PERMISSION_DENIED`。

完整字段模板：

```json
{
    "hash" : <hash>,
    "file_name" : <file_name>,
    "size" : <size>,
    "mime_type" : <mime_type>,
    "file_type" : <file_type>,
    "extension" : <extension>,
    "state" : <"active" | "pending_delete" | ...>,
    "ref_count" : <有效上传者数 + 有效内容引用数>,
    "upload_user_count" : <有效上传者数>,
    "content_ref_count" : <有效内容引用数>,
    "uploaders" : [
        {
            "uid" : <uploader_uid>,
            "username" : <uploader_username>,
            "created_at" : <首次登记为该文件上传者的时间>
        }
    ],
    "references" : [
        {
            "source_type" : <"message" | "forum_post" | "sticker" | ...>,
            "source_id" : <来源对象 ID>,
            "referrer_uid" : <引用者 UID 或 null>,
            "referrer_username" : <引用者用户名或空字符串>,
            "created_at" : <首次引用时间>,
            "last_referenced_at" : <最近引用时间>
        }
    ],
    "references_truncated" : <是否因数量超过上限而只返回最近 200 条>,
    "download_url" : "/file/get_file/<hash>"
}
```

说明：
- `uploaders` 按 `created_at` 升序排列，包含转存获得有效所有权的用户。
- `references` 仅包含 `revoked = 0` 的有效内容引用（聊天消息、论坛帖子、表情等），按 `last_referenced_at` 倒序排列，最多返回最近 200 条。超出时 `references_truncated` 为 `true`，`content_ref_count` 仍为完整数量。
- `sender` 字段已 `deprecated`，本接口不返回。

### 强行删除文件

- `^ POST /file/admin_force_delete_file` 强行删除文件，忽略引用计数和上传用户计数。

请求体：

```json
{
    "token" : <access_token>,
    "hash" : <hash>
}
```

返回：成功返回时间戳加 `True`。

删除行为：
- 立即从服务器磁盘删除文件
- 删除数据库中的文件记录
- 删除所有用户与该文件的关联记录（`user_file` 表）
- **不检查引用计数**，即使文件仍被帖子或消息引用也会被删除

## 管理员配置

管理员可通过 `^ POST /auth/server_settings/update` 配置存储相关参数：

- `max_file_size`：单个文件最大上传大小（字节），`-1` 不限。
- `user_storage_quota`：每个用户的存储配额（字节），`-1` 不限。新增于 TFV5。
- `file_download_mode`：下载模式，`redirect`（默认，OSS2 模式下返回 307 预签名直链）或 `proxy`（服务端中转）。仅在启用 OSS2 对象存储时生效；可随时切换，无需重启。
- `media_features`：媒体元数据与缩略图开关（布尔，默认 `true`）。关闭后新上传不再生成、已有缩略图/blurhash 继续下发；重新打开后由惰性自愈逐步补齐缺口。

此外 `file_last_time` 控制引用计数为 0 且超时的文件自动清理（单位：小时）。

`file_ref_last_time` 控制**引用本身的有效期**（单位：小时，默认 `-1` 表示引用永不过期）。
它与 `file_last_time` 相互独立：

| 文件状态 | 依据 | 配置 |
| --- | --- | --- |
| 没有任何活跃引用 | 引用归零时刻（无则上传时间） | `file_last_time` |
| 仍有活跃引用 | 最近一次引用时间 | `file_ref_last_time`（`-1` 关闭） |


OSS2 相关参数不在管理接口内，需写在 `res/<port>/config.json`：`storage_backend`、`oss2_authid`、`oss2_authkey`、`oss2_endpoint`、`oss2_bucket`。可选 `oss2_public_endpoint` 指定预签名直链使用的公网域名（含或不含 `http(s)://` 均可，不带协议时按 `https` 处理）

不配置时由 `oss2_endpoint` 去掉 `-internal` 自动推导，因此常规内网 endpoint（`oss-cn-xxx-internal.aliyuncs.com`）无需额外配置。若 `oss2_endpoint` 是自定义 CNAME 且仅内网可达，则必须显式配置 `oss2_public_endpoint`。

## 媒体元数据与缩略图

启用 `media_features`（默认）后，图片类文件（png/jpg/gif/bmp/webp）会附带媒体元数据：

- **宽高在响应中立即可用**（上传时同步读取文件头）；**缩略图与 blurhash 由后台队列异步生成**，生成完成后通过 WebSocket 推送 `FILE.MEDIA_READY` 事件。
- 元数据字段（`file` 对象 / `get_file_info` / 消息附件的 `metadata` 中）：`width`、`height`、`blurhash`（4×3，可用于模糊占位图）、`has_thumb`、`thumb_url`。
- 缩略图规格：大边 512 的 WebP（质量 80）；原图不超过 512px 时不生成缩略图，`thumb_url` 直接指向原图（服务端自动处理）。
- 存量边界：功能首次启用时会记录 `media_features_since` 时间戳，早于该时刻上传的文件不会被自动补齐（客户端对这类文件继续直出原图）。
- 生命周期：缩略图与元数据跟随原文件；原文件被删除/回收时级联清理，不参与 `file_last_time` 自动回收。

`FILE.MEDIA_READY` WebSocket 事件（推送给文件所有者与引用该文件的会话在线成员）：

```json
{
    "type": "FILE.MEDIA_READY",
    "items": [
        {
            "hash": "<sha256>",
            "width": 1920,
            "height": 1080,
            "blurhash": "L6Pj0^...",
            "has_thumb": true,
            "thumb_url": "/file/get_thumbnail/<sha256>"
        }
    ]
}
```

客户端收到后应按 `hash` 更新已渲染消息的媒体信息；未收到（离线/错过）时，下次拉取消息/文件列表时的新元数据即为最新值。

## 自动清理机制

两种情况下文件会被清理：

1. **无拥有者且无引用**：当 `upload_user_count = 0` 且 `ref_count = 0` 时，文件可立即从服务器删除。
2. **总保留引用计数为 0 且超时**：当 `ref_count = 0` 且超过 `file_last_time` 小时，服务端可清理文件，并将仍残留的关联用户文件标记为无效。

消息撤回不会减少文件引用，因为 root 仍可查看撤回记录。帖子删除、用户内容清理等真正移除引用关系的操作才会减少对应引用计数。管理员强制删除是例外，会忽略所有引用。

服务器启动时会根据有效用户所有权、聊天消息和论坛附件重新校准 `upload_user_count` 与 `ref_count`，以兼容旧版数据库并防止历史附件被误清理。
