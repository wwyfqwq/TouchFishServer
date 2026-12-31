# TouchFish V5 API 文档（通知相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

TFV5 的通知系统由两部分组成：

1. Secret API：查询、清理持久化通知，以及服务端已读状态管理。
2. TCP WebSocket：推送实时通知。

需要注意的是，WebSocket 只负责推送新通知，不会在登录后自动补发历史通知。客户端应先通过查询 API 拉取历史通知，再保持 TCP 连接接收后续推送。

## 消息与通知分离

注意：TouchFish 已重构通知系统！旧版将不保证兼容性！

新协议中聊天消息不再写入通知系统：

- 消息实时推送将使用 `MESSAGE.NEW`（见[消息文档](message.md)），历史/断线补拉 `/message/sync`；
- 通知表（notifications）将只保存系统事件（好友、群聊、论坛、公告等），并新增服务端已读状态（`read_at`）与事件类别（`kind`，消息事件=1，系统事件=0）；
- 旧版本写入通知表的消息事件记录会保留在库中（不删除数据），但所有查询 API 均不再返回。


## 通知数据结构

无论是查询 API 还是实时推送，单条通知都使用下面的结构：

```json
{
    "id" : <id>,
    "time_stamp" : <time_stamp>,
    "read_at" : <read_at_or_null>,
    "info" : {
        "event" : <event>,
        "title" : <title>,
        "content" : <content>,
        "sender" : <sender_uid>,
        "meta" : <meta>
    }
}
```

其中：

- `<id>` 是通知唯一 ID，用于单条已读。
- `<time_stamp>` 是通知生成时间，为时间戳。
- `<read_at>` 是服务端已读时间，未读时为 `null`。
- `<event>` 是事件类型。
- `<title>` 是通知标题。
- `<content>` 是通知正文。
- `<sender_uid>` 是通知触发者 uid，没有触发者时也可能为空。
- `<meta>` 是附加信息，通常包含论坛、群聊、公告等上下文编号。

当前内置事件类型有：

- `friend.request`
- `friend.accepted`
- `auth.stat.changed`
- `forum.approved`
- `forum.rejected`
- `forum.review.submitted`
- `forum.review.pending`
- `forum.comment.created`
- `forum.comment.mentioned`
- `forum.post.mentioned`
- `forum.post.deleted`
- `forum.comment.deleted`
- `announcement.created`
- `announcement.edited`
- `group.admin.added`
- `group.member.removed`
- `group.admin.removed`
- `group.deleted`
- `group.owner.transferred`
- `group.join.request`
- `group.invited`
- `group.invited.pending`
- `group.join.approved`

消息事件（`message.plain` / `message.file` / `message.recalled`）已不再出现在通知系统中。

## Secret API

> 因为这些接口属于 secret 类型，所以请求体仍然需要按照[主文档](main.md)中的 RSA + AES 方式加密。

- `^ POST /notification/query_all` 分页查询当前用户的通知（返回最近的一页，数组内按时间正序）。

*注意：不应频繁调用通知接口实现通知收取，在有 WebSocket 连接时，推荐优先使用实时推送。*

请求体（`limit` 默认 500、夹在 `1..1000`；`offset` 默认 0）：

```json
{
    "limit" : <limit>,
    "offset" : <offset>
}
```

> 行为变更：旧版不传参会一次返回该用户的全部通知，现在默认只返回最近 500 条。
> 返回值始终按时间正序排列，`offset` 用来往**更早**的数据翻页：
> 例如 `{"limit" : 500, "offset" : 500}` 返回再往前 500 条。

返回体：

```json
[
    {
        "time_stamp" : <time_stamp>,
        "info" : {
            "event" : <event>,
            "title" : <title>,
            "content" : <content>,
            "sender" : <sender_uid>,
            "meta" : <meta>
        }
    }
]
```

- `^ POST /notification/query_before` 查询指定时间戳之前的通知。

请求体示例：

```json
{
    "time_stamp" : 1700000000.25,
    "limit" : 50
}
```

`time_stamp`（必填）取自当前页**最早**的一条通知。`limit`（可选）是要再往前取的条数，默认为 50，小于 1 按 1 处理，大于 200 按 200 处理。

返回体同 `/notification/query_all`，没有更早的通知时返回 `[]`。要查询断线期间收到的新通知，用下方的 `/notification/query_after`，不要把两个方向弄反了。

---

- `^ POST /notification/query_after` 查询指定时间戳之后的通知。

*注意：不应频繁调用通知接口实现通知收取，在有 WebSocket 连接时，推荐优先使用实时推送。*

请求体：

```json
{
    "time_stamp" : <time_stamp>
}
```

返回体同上，只不过只返回比 `<time_stamp>` 更新的通知。

- `^ POST /notification/delete_before` 删除某个时间戳及之前的所有通知。

请求体：

```json
{
    "time_stamp" : <time_stamp>
}
```

返回体：删除成功返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST /notification/delete_ids` 删除指定的通知。

请求体示例：

```json
{
    "ids" : [12, 34]
}
```

`ids` 为通知编号数组，也接受逗号分隔的字符串（如 `"12,34"`）。只能删除自己的通知。

返回：删除是否成功（bool）。

> **这个接口可能只删掉一部分。** 假设 12 是可以删除的通知，34 是还在生效的处罚通知，服务器会删掉 12，保留 34，同时返回 `punishment_locked` 业务错误。此时请刷新列表，不要把 12 和 34 一起重发。失败体的格式见[错误文档](errors.md)。

---

- `^ POST /notification/delete_all` 删除当前用户的全部通知。

请求体：

```json
{

}
```

返回体：删除成功返回时间戳加 `True`，否则返回时间戳加 `False`。

- `^ POST /notification/unread_count` 查询未读通知数（仅系统事件）。

请求体：

```json
{

}
```

返回体：

```json
{
    "count" : <未读数>
}
```

- `^ POST /notification/mark_read` 将通知标记为已读（服务端写入 `read_at`）。

请求体（二选一）：

```json
{
    "time_stamp" : <时间戳>
}
```

将 `<time_stamp>` 及之前的系统通知全部标为已读；或：

```json
{
    "ids" : [<通知 id>, ...]
}
```

按 id 单条标记。返回体：

```json
{
    "success" : true,
    "changed" : <影响行数>
}
```

- `^ POST /notification/mark_all_read` 将全部系统通知标记为已读。

请求体：

```json
{

}
```

返回体同 `mark_read`。

- `^ POST /notification/list` 分页查询系统通知（按时间倒序）。

请求体：

```json
{
    "offset" : <偏移>,
    "take" : <每页条数，默认 50，最大 100>
}
```

返回体：

```json
{
    "items" : [<通知结构>, ...],
    "total" : <总条数>,
    "has_more" : <是否还有下一页>
}
```

## 数据迁移说明

升级到 v2 时，服务端自动完成以下无损迁移：

- `messages` 表新增 `room_key`（房间规范化 key）与 `room_seq`（房间内单调递增序号），旧数据按 `mid` 升序回填，不删除任何消息；
- `notifications` 表新增 `read_at`（已读时间）与 `kind`（0=系统事件，1=消息事件）列；旧记录按事件类型回填，旧消息事件**保留在库中但不再展示**；
- 旧通知一律视为已读（`read_at = time_stamp`），升级后未读数从 0 开始。

## TCP WebSocket 实时推送

通知实时推送使用服务器的 `port_tcp` 端口，端口值可通过 `GET /info` 获取。

连接地址格式如下：

```text
ws://<server_host>:<port_tcp>
```

### 建立连接

WebSocket 信封版本与通知数据版本相互独立。新版客户端在握手前按 [HTTP 版本探测结果](main.md#客户端如何选择版本)选择 V2 或旧服所需的 V1。整次建连期间保持所选版本，握手失败不切换协议。两者均使用[服务器请求信封公钥](main.md#获取服务器的-rsa-公钥)，RSA 加密参数为 OAEP、SHA-256、MGF1-SHA-256、空标签。所有 Base64 字段使用标准编码。

#### V2 握手与帧格式（推荐）

**请优先使用 V2 握手与帧格式以获得更强的安全性。**

建立连接后，按顺序交换以下三个未加密的 JSON 控制帧：

| 方向 | 控制帧 |
| --- | --- |
| 客户端 → 服务端 | `{"type":"REQ.WS_CHALLENGE"}` |
| 服务端 → 客户端 | `{"type":"WS.CHALLENGE","challenge":"<Base64 挑战值>"}` |
| 客户端 → 服务端 | `{"type":"REQ.UPDATE_AES_KEY_V2","aes_key":"<Base64 RSA 密文>"}` |

服务端为每条连接生成 16 字节随机挑战值。客户端新生成 32 字节 AES 密钥，将 ASCII 前缀 `TFWS2:`、**解码后的 16 字节挑战值**、原始 AES 密钥依次拼接，再用 RSA 公钥加密并进行 Base64 编码。发出第三帧后直接发送加密登录帧，无需等待密钥确认。

从 `AUTH.LOGIN` 开始，登录结果、推送和应用层心跳均使用以下格式，不再发送 `iv` 或 `key`：

```json
{"seq": 0, "content": "<Base64 密文及认证标签>"}
```

- 每个方向独立从整数 `0` 开始，逐帧加 1。登录请求和登录结果分别使用各自方向的 `0`。接收方只接受下一个预期序号，认证通过后才推进序号。
- AES-256-GCM 的 12 字节 nonce 为 4 字节 ASCII 方向前缀加 8 字节无符号大端序号。客户端发往服务端用 `c2s:`，反向用 `s2c:`。
- AAD 为 `TFWS2:` 加挑战值的 **Base64 文本**，按 UTF-8 编码。业务 JSON 按 UTF-8 编码后加密，密文后追加 16 字节认证标签，整体 Base64 编码后写入 `content`。
- 序号异常或认证失败时终止当前连接。重连须重新获取挑战值、生成密钥并重置两个方向的序号，不得沿用旧帧或降级。

#### V1 握手（仅兼容）

直接用 RSA 加密原始 AES 密钥，首帧为：

```json
{
    "type" : "REQ.UPDATE_AES_KEY",
    "aes_key" : <rsa_encrypted_aes_key_base64>
}
```

后续 V1 帧使用本连接的 AES 密钥和每帧独立的 16 字节 IV，以 AES-CBC 和 PKCS#7 填充加密，外层仅含 Base64 编码的 `iv` 和 `content`。V1 没有 V2 的挑战值和序号校验。

#### 登录

按选定版本加密第一条业务消息，解密后应为：

```json
{
    "type" : "AUTH.LOGIN",
    "token" : <access_token>,
    "capabilities" : ["profile_events_v1"]
}
```

> 旧的 `uid` + `password` 握手已移除，WebSocket 仅接受 `token`。

access token 过期时，先按[登录和刷新](auth.md#登录和刷新)通过 HTTP 续期，成功后用新 token 建立新连接。明确撤销或账号受限时按对应原因处理，不要无限重连。每次重连都要重新握手，接着分别补查消息和持久通知。

`capabilities` 可省略。仅在 `/info` 声明支持且需要接收[资料变更提示](#资料变更提示)时加入 `profile_events_v1`。该声明只绑定当前连接，重连需要重新声明，同账号的其他连接不会自动开通。无需另发订阅帧，登录成功的 ACK 不变。

登录成功后，服务器按当前 WS 帧格式返回：

```json
{
    "type" : "AUTH.LOGIN_SUCCEEDED"
}
```

若收到 `AUTH.FAILED`，说明本次连接登录失败；若只是网络连接中断，不能据此判断 token 已失效。`REQ.PLAIN_TRANSPORT` 只在部署明确允许时使用，不能把它当作握手失败后的备用请求。

### 接收实时通知

登录成功后，服务器会主动推送新的通知。以下为 WS 帧解封后的业务对象：

```json
{
    "type" : "NOTIFICATION.NEW",
    "notification" : {
        "time_stamp" : <time_stamp>,
        "info" : {
            "event" : <event>,
            "title" : <title>,
            "content" : <content>,
            "sender" : <sender_uid>,
            "meta" : <meta>
        }
    }
}
```

客户端收到 `NOTIFICATION.NEW` 后，可以直接展示，也可以用其中的 `time_stamp` 配合 `query_after` 或 `delete_before` 做本地同步与清理。

#### 瞬时通知（NOTIFICATION.EPHEMERAL）

部分事件只是即时提示，没有需要用户逐条处理或标记已读的语义，服务端不写入、不产生未读数，
只推给当前在线的客户端：

```json
{
    "type" : "NOTIFICATION.EPHEMERAL",
    "notification" : {
        "id" : -1,
        "time_stamp" : <time_stamp>,
        "read_at" : null,
        "info" : {
            "event" : "group.essence.add",
            "title" : "<title>",
            "content" : "<content>",
            "sender" : <sender_uid>,
            "meta" : {"gid" : <gid>}
        }
    }
}
```

`id` 固定为 `-1`，表示该通知无法（也不需要）按 id 标记已读。客户端应当只做即时提醒
（应用内横幅 / 系统通知）并按需刷新对应页面，**不要**放进通知中心列表或计入未读角标。

当前属于瞬时事件的类型：

- `group.essence.add` — 消息被设为精华
- `group.essence.remove` — 消息被移除精华
- `messages.pinned` — 群内有消息被置顶
- `messages.unpinned` — 群内有消息取消置顶


### 聊天消息的实时推送（v2）

自 v2 起，聊天消息不再通过 `NOTIFICATION.NEW` 推送，改为独立的 `MESSAGE.NEW` 事件：

```json
{
    "type" : "MESSAGE.NEW",
    "message" : {
        "event" : "message.plain",
        "title" : "<send_time>",
        "content" : <content>,
        "sender" : "<sender_id>",
        "mid" : <mid>,
        "client_mid" : <client_mid>,
        "room_id" : "<room_id>",
        "group_id" : <group_id>,
        "room_seq" : <房间序号>,
        "quote_preview" : <quote_preview_or_null>,
        "forwarded" : <forwarded_mid>,
        "forward_preview" : <forward_preview_or_null>,
        "mentioned_uids" : [<uid>, ...],
        "mentions_me" : <true_or_false>,
        "should_alert" : <true_or_false>
    }
}
```

`room_seq` 是该房间内单调递增的消息序号，客户端据此检测缺口并通过 `/message/sync` 补拉（详见[消息文档](message.md#增量同步)）。文件消息为 `"event": "message.file"`，字段与旧协议一致。

#### 消息撤回推送（MESSAGE.RECALLED）

撤回成功后会推送：

```json
{
    "type" : "MESSAGE.RECALLED",
    "message" : {
        "event" : "message.recalled",
        "content" : null,
        "sender" : <operator_uid>,
        "mid" : <mid>,
        "deleted" : true,
        "deleted_at" : <deleted_at>,
        "deleted_by" : <operator_uid>,
        "room_id" : <room_id>,
        "group_id" : <group_id_or_null>,
        "room_seq" : <递增后的房间序号>
    }
}
```

撤回还会使 `messages` 表中该消息所在房间的 `room_seq` 递增，离线客户端重连后通过 `/message/sync` 获取记录（不再残留原文）。

### 发送消息与确认

TFV5 在 WebSocket 中支持发送文本和文件消息，可带引用。

每条消息可携带 `client_mid`（客户端生成的唯一标识），该字段可选。仅当 `client_mid` 非 `null` 时，服务端才会返回 `message.ack` 确认包（成功时含服务端 `mid`），并利用 `client_mid` 对重传做去重；省略或传入 `null` 时仍可发送消息，但不会收到成功或失败 ACK。

服务端对每个用户实施每秒 10 条消息的限流。详情参见[消息文档](message.md)。

**文本消息**格式如下（按[建立连接](#建立连接)中选定的 WS 版本封装，不能直接复用 HTTP 请求体）：

```json
{
    "type" : "message.plain",
    "client_mid" : "<client_mid>",
    "content" : {
        "send_to" : "<id>",
        "plain" : "<content>",
        "quote" : <mid>
    }
}
```

其中 `<id>` 是**字符串**：
- 发给用户：`"U<Uid>"`，例如 `"U0"`
- 发到群聊：`"G<Gid>"`

不引用时 `<mid>` 为 `-1`。

**文件消息**格式如下：

```json
{
    "type" : "message.file",
    "client_mid" : "<client_mid>",
    "content" : {
        "send_to" : "<id>",
        "file_hashes" : "<hashes>",
        "quote" : <mid>
    }
}
```

`<hashes>` 是文件取件码，由上传文件 API 返回。

### 发送确认（message.ack）

仅当发送请求中的 `client_mid` 非 `null` 时，服务端处理消息后返回 ACK：

```json
{
    "type" : "message.ack",
    "client_mid" : "<client_mid>",
    "mid" : <mid>,
    "status" : "sent"
}
```

若消息被拒绝：

```json
{
    "type" : "message.ack",
    "client_mid" : "<client_mid>",
    "status" : "failed",
    "error" : "<error_code>"
}
```

错误码包括：`not_friends`、`not_group_member`、`rate_limited`、`message_too_long`、`invalid_quote`、`invalid_target`、`invalid_file_hash`、`file_not_owned`、`client_mid_conflict`、`group_not_found`、`banned`。详见[消息文档](message.md)。

客户端必须保证 `send_to` 是非空的 `"U<uid>"` 或 `"G<gid>"`。缺少字段、空字符串或不可转换的编号属于畸形协议包，当前实现可能关闭连接而不返回 ACK。

### 输入状态（typing.start / typing.stop）

客户端发送输入状态，服务端广播给聊天室内其他在线成员（群聊时不广播给自己）：

请求：
```json
{
    "type" : "typing.start",
    "room_id" : "<room_id>"
}
```

```json
{
    "type" : "typing.stop",
    "room_id" : "<room_id>"
}
```

请求可选字段：

- `scope`：活动类型，`typing` 或 `uploading`（缺省 `typing`）。
- `ts`：客户端毫秒时间戳（可选；缺省使用服务器时间）。
- `progress`：上传进度，`0 ~ 1` 的浮点数（仅 `scope=uploading` 时有效，可选）。

带新字段的请求示例：

```json
{
    "type" : "typing.start",
    "room_id" : "U123",
    "scope" : "uploading",
    "ts" : 1770000000000,
    "progress" : 0.65
}
```

广播：
```json
{
    "type" : "typing.start",
    "room_id" : "<room_id>",
    "uid" : <typer_uid>,
    "scope" : "<typing|uploading>",
    "ts" : <server_unix_ms>
}
```

`progress` 仅当请求携带且合法时才会出现在广播负载中（`uploading` 时为 `0 ~ 1` 浮点数，否则为 `null`）。

### 资料变更提示

仅向登录时声明 `profile_events_v1` 的相关在线连接推送。以下是 WS 业务帧结构，不包含新的图片或资料内容：

```
{
    "type" : "USER.PROFILE_UPDATED",
    "data" : {
        "type" : "user",
        "id" : <uid>,
        "avatar_version" : <avatar_version>,
        "profile_version" : <profile_version>,
        "changed_fields" : [<field>]
    }
}
```

| 外层 type | data.type 与 id | 接收范围 | changed_fields 中的字段 |
|---|---|---|---|
| `USER.PROFILE_UPDATED` | `user`、`<uid>` | 本人、好友、共同群或论坛的成员 | `avatar`、`username`、`personal_sign`、`introduction` |
| `GROUP.PROFILE_UPDATED` | `group`、`<gid>` | 本群成员 | `avatar`、`name`、`introduction` |
| `FORUM.PROFILE_UPDATED` | `forum`、`<fid>` | 本论坛成员和创建者 | `avatar`、`name`、`introduction` |
| `ASSET.UPDATED` | `default`、`user` / `group` / `forum`，或 `logo`、`logo` | 已声明能力的在线连接，每个全站资产发一条，不逐个实体广播 | `avatar` |

`changed_fields` 表示应重新核对的字段，可能有多项。收到提示后合并同一对象的请求，按需拉取[资料快照](avatar.md#资料快照)，忽略重复和较旧版本。默认图变动只影响对应类型中 `uses_default` 为真的对象。以上帧不写入通知或消息表，不改变未读数、没有单独 ACK，断线后不会逐条补发。先完成 WS 登录再对账可见对象，快照返回前若有新提示，以较新版本为准。

### 哪些推送可以补回来？

- `NOTIFICATION.NEW`：通知已入库。重连后按最后保存的时间戳调用 `/notification/query_after`，按通知 id 去重，再查一次未读数。
- `MESSAGE.NEW`、`MESSAGE.EDITED`、`MESSAGE.RECALLED`：消息变更见[消息同步](message.md#断线恢复示例)。不要去通知列表找漏掉的聊天记录。
- `NOTIFICATION.EPHEMERAL`、`presence.update`、`typing.start`、`typing.stop`：只推送当时的状态，不会逐条补发。在线状态可按[好友文档](friend.md)重新查询。
- `PRIVACY.UPDATED`、`PREFERENCES.UPDATED`：提示设置发生了变化。客户端重连后需要重新读取相应设置。
- `FILE.MEDIA_READY`：后台生成缩略图等元数据后，在线接收方按 `items` 更新文件展示，见[媒体字段与样例](file.md#媒体元数据与缩略图)。断线时不保证重推，重新查询相关消息中的文件信息。不要把它当成头像变更事件。
- `badges_changed`（开发版）：服务端向已登录的在线连接广播下列帧。没有用户 ID、增量数据或通知序号；合并短时间内的多次提示，按需重新请求 [POST /auth/badges/list](auth.md#徽章)。不要增加未读数，也不要在旧服上依赖此推送。新客户端应忽略未识别的业务帧。

```json
{"type":"badges_changed"}
```

通知数据的 v2 迁移和 WebSocket 的 V2 握手是两回事。`AUTH.LOGIN` 传登录令牌，不需要为通知另发订阅请求。

### 通话信令

呼叫方发 `call.invite`，接听方用 `call.answer` 应答。双方可交换 `call.ice`，结束时发送 `call.hangup`。`call.ack` 是服务器对信令的确认，**不是对方已接听**。掉线期间的通话信令不会存到消息历史。

### 心跳（PING / PONG）

保持连接活跃：

请求：
```json
{
    "type" : "PING"
}
```

响应：
```json
{
    "type" : "PONG"
}
```

心跳不计入消息频率限制，但心跳仍然有频率限制。
