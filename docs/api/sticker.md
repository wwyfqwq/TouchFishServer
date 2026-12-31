# 表情包 API

> 这么点内容真的要单开文档吗？

表情资源只以内容 SHA-256 标识。

现在表情包不再依赖 MIME 判断类型。

通常的表情字符串为 `:pack+sticker`，其中 `pack` 是表情包的前缀，`sticker` 是表情标识符（下记作 `slug`）。

`file_type` 由服务端通过内容特征识别，目前服务器支持识别 `png`、`jpg`、`gif`、`bmp`、`svg`、`tgs`。

- `* GET /sticker/market?offset=0&limit=20&order=usage|date&query=`：市场（分页）。

- `* GET /sticker/pack/<pack_id>`：获取表情包及内容。

- `* GET /sticker/lookup/<identifier>`：表情代码查询。比如 `:fish+hello` 请用 `/sticker/lookup/fish+hello`，不带冒号。找不到时返回 HTTP 404 和 `{"error": "not_found"}`。

- `* GET /sticker/get/<hashes>`：读取表情文件。传上传后取得的哈希，返回文件原始字节，找不到时为 HTTP 404，正文可为空。

- `^ POST /sticker/mine`：已收藏包。

- `^ POST /sticker/created`：当前用户创建的包。

- `^ POST /sticker/pack/create`：`name`、`prefix`、可选 `description`。

- `^ POST /sticker/item/create`：`pack_id`、`slug`、`file_hash`、可选 `name/size/mode`。

- `^ POST /sticker/ownership`：`pack_id`、`owned` 添加或移除收藏。

- `^ POST /sticker/ownership/reorder`：完整 `pack_ids` 数组，按收藏顺序重排。

新建贴图包会自动加入创建者的收藏列表。创建贴图项时，`file_hash` 必须是当前用户有效拥有的上传文件。

服务器默认限制：

普通用户最多 24 个贴图包、每包 24 张、每日创建不限。
管理员和 root 不受限制。
服务器 JSON 配置项 `max_sticker_packs_per_user`、`max_stickers_per_pack`、`daily_sticker_pack_creation_limit` 可通过 JSON 或 root 设置 API 更新。

## 从创建到收藏

公开 GET 不经过 secret 错误转换。市场的 `offset` 最低为 0，`limit` 限制在 1–50，无法解析时返回空页；`query` 匹配名称、描述或前缀。`order=usage` 按使用次数降序，其他值按创建时间倒序。`GET /sticker/pack/<pack_id>` 成功时直接返回下例的 `pack` 对象，不带外层 `success`；包不存在时 HTTP 404 `{"error":"not_found"}`。

POST 须登录，以下省略公共 `token`。`mine` 和 `created` 受 `sticker` 控制；修改包、创建条目、收藏和排序需启用 `sticker_ops.create`。错误对象按[详细模式](errors.md)展示；普通模式下含 `error` 的失败通常为时间戳加 `False`，只有 `success: false` 而无 `error` 的对象仍是 JSON。

### 创建包和条目

`POST /sticker/pack/create`，`name` 去掉首尾空白后不能为空。`prefix` 与条目的 `slug` 都是去掉首尾空白后 1–64 个字符的字符串，不允许内部空白、冒号、加号、斜杠和反斜杠。

```json
{"name":<name>,"prefix":<prefix>}
```

HTTP 200（时间为 Unix 秒，`icon_hash` 可为空）：

```json
{
    "success":true,
    "pack":{
        "id":<pack_id>,"creator_uid":<uid>,"name":<name>,
        "description":"","prefix":<prefix>,"icon_hash":null,"created_at":<created_at>,
        "updated_at":<updated_at>,"usage_count":0,"stickers":[]
    }
}
```

前缀含加号时，详细模式返回 HTTP 400 `VALIDATION_INVALID_REQUEST`。

`POST /sticker/item/create` 优先检查当前用户的贴图上传记录，也兼容有效的普通文件所有权。`name` 可省略，过长会截至 64 字符。`size`、`mode` 是整数渲染参数，默认均为 0；此处 `size` 不是文件字节数。成功体为 `success: true` 和 `sticker` 对象，含 `id`、`pack_id`、`slug`、`name`、`file_hash`、`file_type`、`order`、`size`、`mode`、`created_at`、`download_url`。例如调用者未拥有该文件：

```json
{"pack_id":<pack_id>,"slug":<slug>,"file_hash":<file_hash>,"detail_error":true}
```

HTTP 403：

```json
{"success":false,"error":"FILE_NOT_OWNED","error_message":"You do not own this file"}
```

当前 `pack_limit`、`daily_limit`、`sticker_limit`、`slug_exists` 未登记为独立的详细错误码；这些分支会返回 HTTP 500 `SERVER_ERROR`，原值在 `error_message` 中。达到数量限制或标识冲突时，不要反复重试相同创建操作。

### 列表和收藏

`POST /sticker/mine` 和 `POST /sticker/created` 均无需额外参数。前者返回数组，每项含 `pack_id`、`order` 和 `pack`，无收藏为 `[]`；后者和市场一样返回 `items` 与 `total`，当前只取本人创建的前 100 个包。

取消收藏 `POST /sticker/ownership`，`owned` 默认为 `true`，请使用 JSON 布尔值而非字符串：

```json
{"pack_id":<pack_id>,"owned":false}
```

HTTP 200：

```json
{"success":true}
```

`POST /sticker/ownership/reorder` 需传完整且不重复的字符串 ID 列表。如仍有收藏却传入空数组：

```json
{"pack_ids":[],"detail_error":true}
```

HTTP 200（字段类型正确，但集合不匹配）：

```json
{"success":false}
```

## 上传表情文件

- `^ POST /sticker/upload`：上传文件，取得创建表情时要填的 `file_hash`。

请求体：

```json
{
    "filename" : "hello.png",
    "file_b64" : <file_b64>
}
```

`file_b64` 是原文件的 Base64 编码字符串。文件大小由 `max_sticker_size` 限制（默认 1 MiB），个人用量由 `max_sticker_storage_quota` 限制（默认 30 MiB）。需要开启 `sticker_ops.upload`。

返回体：

```json
{
    "success" : true,
    "hash" : <hash>,
    "download_url" : <url>,
    "sticker" : {
        "hash" : <hash>,
        "file_name" : <filename>,
        "file_type" : <mime_type>,
        "size" : <bytes>,
        "download_url" : <url>
    }
}
```

`size` 以字节为单位，`download_url` 为相对路径。把 `hash` 的值作为 `/sticker/item/create` 的 `file_hash` 即可。**上传文件不会自动在包里添加一个表情。**

详细模式下文件名不合法、Base64 无效、存储用量超限分别为 HTTP 400 `VALIDATION_INVALID_FILENAME`、400 `VALIDATION_INVALID_BASE64`、507 `STICKER_QUOTA_EXCEEDED`；不支持的格式为 400 `STICKER_UNSUPPORTED_TYPE`。上传阶段的 `sticker.file_type` 取存储记录的 MIME 字段，不能假定与创建条目后的格式标识相同。

## 管理表情包

> 下列接口均需要 `sticker_ops.create`。`pack_id` 和 `sticker_id` 都是字符串，不能拿文件哈希代替。管理者为包创建者、服务器管理员或 root。下文括号外的错误均指详细模式。

- `^ POST /sticker/pack/update`：修改表情包。

请求体示例：

```json
{
    "pack_id" : <pack_id>,
    "name" : "鱼的日常"
}
```

`name`、`prefix`、`description` 按需传入，上例只修改包名。成功返回 `{"success": true, "pack": <pack>}`。前缀与别的包冲突时返回 HTTP 409 `CONFLICT`，请换一个前缀。

---

- `^ POST /sticker/item/reorder`：调整包内的表情顺序。

请求体示例：

```json
{
    "pack_id" : <pack_id>,
    "sticker_ids" : ["wave", "hello"]
}
```

`sticker_ids` 是排好序的表情编号数组。返回 `{"success": true}` 或 `{"success": false}`。如果要调整的是自己收藏的**包**的顺序，请用 `/sticker/ownership/reorder`。

---

- `^ POST /sticker/item/delete`：从包中删除一个表情。

请求体示例：

```json
{
    "pack_id" : <pack_id>,
    "sticker_id" : "wave"
}
```

成功返回 `{"success": true}`。未找到该表情时返回 HTTP 404 `RESOURCE_NOT_FOUND`。

---

- `^ POST /sticker/pack/delete`：删除整个表情包。

请求体示例：

```json
{
    "pack_id" : <pack_id>
}
```

成功返回 `{"success": true}`。如果只是想取消收藏，请用 `/sticker/ownership` 并传 `"owned" : false`。没有管理权限时返回 HTTP 403 `PERMISSION_DENIED`。
