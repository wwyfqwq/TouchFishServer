# TouchFish V5 API 文档（公告、工单与处罚相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

- [公告](#公告)：服务器发给所有人的消息。
- [工单](#工单)：向管理人员举报、咨询、申诉及跟进处理结果。
- [工单管理](#工单管理)：查看待办、回复和分派工单。
- [处罚](#处罚)：查询、下发和撤销处罚。

下文 `^ POST` 示例省略公共 `token`，需要详细错误时在请求体中加入 `"detail_error" : true`。`True` / `False` 指带服务器时间戳的纯文本，例如 `<timestamp>False`，不是 JSON 布尔值。接口直接返回此类文本时，两种模式均为 HTTP 200。若业务层返回错误对象，普通模式则为 HTTP 200 和时间戳加 `False`，详细模式返回下文列出的 HTTP 状态与错误码。会话校验、功能开关和请求限流另见[错误文档](errors.md)。

## 公告

- `* GET /announcement/query_all` 获取全部公告。

不需参数。返回体示例：

```json
{
    "1700000000.25" : {
        "content" : "周日维护",
        "sender" : 42
    }
}
```

其中键为发布时的时间戳，`sender` 为发布者的 uid。**保留这个键的原始字符串**，查询、编辑和删除时都要用它。

---

- `* GET /announcement/query_single/<time_stamp>` 获取一条公告。

例如要获取上面那条公告，请访问 `/announcement/query_single/1700000000.25`。

返回体示例：

```json
{
    "content" : "周日维护",
    "sender" : 42
}
```

公告不存在时返回 `{}`。服务器关闭 `announcement` 后，上述两个查询接口也都返回 `{}`，不能据此判断登录已失效。

---

> 下面三个接口仅限 admin 和 root，且要求 `announcement` 开启。请求体按[主文档](main.md)的约定省略 `token`。成功返回时间戳加 `True`，权限不足时返回时间戳加 `False`。开关关闭等情况另见[错误文档](errors.md)。

- `^ POST /announcement/upload_announcement` 发布公告。

请求体示例：

```json
{
    "content" : "周日维护"
}
```

`content` 为公告正文（字符串）。成功会向全服发送 `announcement.created` 通知。**返回的是 bool，不是公告编号**。要编辑刚刚发布的公告，请从公告列表或通知的 `meta.time_stamp` 中取编号。

---

- `^ POST /announcement/edit_announcement` 编辑公告。

请求体示例：

```json
{
    "time_stamp" : "1700000000.25",
    "content" : "维护调整至周一"
}
```

`content` 为替换后的完整正文。返回：是否成功（bool）。成功会发出 `announcement.edited` 通知，原编号不变。

---

- `^ POST /announcement/delete_announcement` 删除公告。

请求体示例：

```json
{
    "time_stamp" : "1700000000.25"
}
```

返回：是否成功（bool）。成功会发出 `announcement.deleted` 通知。若收不到响应，请先查询公告是否还存在，不要重复发布。

## 工单

- `^ POST /ticket/create` 提交工单。

请求体示例：

```json
{
    "type" : "consult",
    "title" : <title>,
    "content" : <content>
}
```

- `type`（必填，字符串）：`report` 为举报，`consult` 为咨询，`appeal` 为申诉。分别受 `tickets` 下对应的开关控制。只读封禁期间仅可提交申诉，24 小时内限一次；完全封禁时不能登录，不保证能从此入口申诉。
- `title`、`content`（必填）：字符串。标题截取前 120 个字符；空标题使用正文前 40 个字符或附件默认名。正文最多 4000 字符，无附件时不能为空。
- `attachments`（可选）：已上传的[文件](file.md)哈希组成的数组，每项是 64 位十六进制字符串，最多 9 项，重复的哈希只保留一次。无权引用的文件会报 `invalid_attachments`。正文为空时至少要有一个有效附件。

- `target_type`、`target_id`（可选）：举报对象的种类和编号，前者可为 `post`、`comment`、`user`、`forum`，不识别的种类按 `null` 处理。
- `priority`（可选）：`low`、`normal`、`high`、`urgent`，省略或值不合法时使用 `normal`。

例如举报帖子 81：

```json
{
    "type" : "report",
    "title" : "广告帖",
    "content" : "帖子中有重复广告。",
    "target_type" : "post",
    "target_id" : 81
}
```

返回体示例：

```json
{
    "success" : true,
    "ticket_id" : <ticket_id>
}
```

`ticket_id` 是之后查询详情和追加消息用的工单号。提交者收到 `ticket.created`，其他管理人员收到 `ticket.pending`。若提交后断线，请先查自己的工单列表，以免重复建单。

缺少 `title` 或 `content`，或两者不是字符串时直接返回 `False`。以下为处理函数返回错误对象时的对照：

| 情况 | 封装前业务码 | 详细模式 |
| --- | --- | --- |
| 只读封禁期间提交非申诉工单 | `forbidden` | HTTP 403，`PERMISSION_DENIED` |
| 申诉过于频繁 | `rate_limited` | HTTP 429，`RATE_LIMITED` |
| 类型无效、该类工单未开启 | `invalid_ticket_type`、`ticket_type_disabled` | HTTP 500，`SERVER_ERROR` |
| 正文过长、没有正文和附件 | `content_too_long`、`empty_content` | HTTP 500，`SERVER_ERROR` |
| 附件格式或引用无效、去重前超过 9 项 | `invalid_attachments`、`too_many_attachments` | HTTP 500，`SERVER_ERROR` |

例如类型无效时，详细模式返回以下内容。这里的 500 是当前未登记业务码的回退值，应检查输入，不要原样重试。

```json
{
    "success" : false,
    "error" : "SERVER_ERROR",
    "error_message" : "invalid_ticket_type"
}
```

---

- `^ POST /ticket/list` 分页查询自己提交的工单。

请求体示例：

```json
{
    "offset" : 0,
    "take" : 30
}
```

两个字段均可省略。`offset` 是跳过的条数，最小为 0；`take` 是这一页要取的条数，范围为 1–100。示例中的值为默认值。

返回体示例（还没提交过工单）：

```json
{
    "tickets" : [],
    "total" : 0
}
```

`total` 是符合条件的工单总数，不是当前页的长度。分页值无法转为整数时返回 `False`。`tickets` 中的每一项与下面的详情结构相同，但不含 `messages`，查询列表不会清除未读数。

---

- `^ POST /ticket/detail` 查看一张工单及其回复。

请求体示例：

```json
{
    "ticket_id" : <ticket_id>
}
```

返回的是一张工单，外层不再有 `tickets`。管理员通过 `/ticket/handle` 回复后，工单详情的结构如下：

```json
{
    "id" : <ticket_id>,
    "uid" : <uid>,
    "title" : <title>,
    "content" : <content>,
    "type" : "consult",
    "target_type" : null,
    "target_id" : null,
    "status" : "processing",
    "priority" : "normal",
    "creator_name" : <creator_name>,
    "handler_uid" : <handler_uid>,
    "assignee_uid" : null,
    "assignee_name" : null,
    "reply" : <reply>,
    "created_at" : <created_at>,
    "updated_at" : <updated_at>,
    "attachments" : [],
    "user_unread" : 0,
    "messages" : [
        {
            "id" : <reply_id>,
            "ticket_id" : <ticket_id>,
            "sender_uid" : <sender_uid>,
            "sender_name" : <sender_name>,
            "is_staff" : true,
            "content" : <reply>,
            "attachments" : [],
            "created_at" : <created_at>
        }
    ]
}
```

- 最外层的 `id` 是工单号，`messages` 中每一项的 `id` 是**回复编号**。继续追问时传 `<ticket_id>`，不要传 `<reply_id>`。
- `messages` 按 `created_at` 升序排列，时间以 Unix 秒表示，可含小数。最初提交的正文在最外层 `content`。`is_staff` 表示该条消息是否为工作人员的回复。最外层 `reply` 是管理接口保存的答复，不能代替完整的 `messages`。
- `handler_uid` 是处理者，`assignee_uid` 是被指派的负责人，两者可不同，也可以为空。查不到名称时，`creator_name`、`assignee_name`、`sender_name` 可能是 `null`。
- 创建和回复时传入的 `attachments` 是哈希字符串数组；返回时每项是含 `hash`、`width`、`height`、`blurhash`、`has_thumb` 的对象。宽、高或模糊预览信息尚不可用时为 `null`，`has_thumb` 为布尔值。
- 工单创建者打开自己的未读工单后，`user_unread` 归零。工单不存在或既不是创建者也不是管理员时返回 `False`。


---

- `^ POST /ticket/message/send` 追加一条回复。

请求体示例：

```json
{
    "ticket_id" : <ticket_id>,
    "content" : "我在群聊页没有找到入口。"
}
```

`content` 最长 4000 字符。`attachments` 的填写方式同创建工单，只有附件时可省略正文。

仅创建者和管理人员可以回复。工单号无效、无权回复、正文过长或正文和附件均为空时返回 `False`。附件错误的详细响应与创建工单相同。

成功返回 `{"success": true}`。管理人员回复他人的工单时，创建者的未读数加一并收到 `ticket.replied`；创建者追加消息时，其他管理人员收到 `ticket.pending`。追加消息不会自动重新打开已结单的工单。超时后请先查看详情再决定是否重发。

---

- `^ POST /ticket/my_count` 查询本人的工单未读数。

请求体：

```json
{}
```

返回体示例：

```json
{
    "success" : true,
    "unread" : 2
}
```

`unread` 是本人所有工单的 `user_unread` 之和，不是未读工单的张数，也不是管理人员看到的待处理工单数。

## 工单管理

> 以下接口仅供服务器管理员或 root 使用。通过认证但不是管理人员，或工单服务不可用时，处理函数直接返回 `False`。

- `^ POST /ticket/queue` 查询工单队列。

请求体示例（按时间查看尚未处理完的举报）：

```json
{
    "scope" : "pending",
    "type" : "report",
    "sort" : "time"
}
```

以下字段均为可选项：

- `scope` 为 `pending`（默认，包含 `open` 和 `processing`）或 `all`（包含已结单）。
- `status` 为 `open`、`processing`、`resolved` 或 `rejected`。传入具体状态时优先使用该状态，例：`{"status":"resolved"}` 可直接查询已解决的工单。
- `creator_uid` 指定提交者的整数 uid。`type`、`priority` 的取值与创建工单相同。
- `sort` 为 `priority`（默认，先紧急后低优先级，同级先显示较早更新的工单）或 `time`（最近更新的排在前面）。`offset` 和 `take` 与 `/ticket/list` 相同。

返回体同 `/ticket/list`，区别在于可以看到其他用户的工单。筛选枚举无效或分页、提交者编号无法转成整数时返回 `False`。

---

- `^ POST /ticket/pending_count` 获取待处理工单数，统计全服 `open` 与 `processing` 状态的工单，不受当前队列筛选条件影响。

请求体：`{}`。返回体示例：

```json
{
    "success" : true,
    "count" : 3
}
```

---

- `^ POST /ticket/staff` 查询可分派工单的管理人员。

请求体：`{}`。返回体示例：

```json
{
    "success" : true,
    "staff" : [
        {
            "uid" : <uid>,
            "username" : <username>
        }
    ]
}
```

---

- `^ POST /ticket/handle` 处理工单。

请求体示例（将工单分派给管理员，并将状态改为处理中）：

```json
{
    "ticket_id" : <ticket_id>,
    "assignee_uid" : <assignee_uid>,
    "status" : "processing"
}
```

除整数 `ticket_id` 外，按需要传入要改动的内容。`status`、`priority` 取值见 `/ticket/queue`；`reply` 为回复字符串，去掉首尾空白后只保留前 2000 字符，可同时传入 `attachments`。要取消分派，请传 `"clear_assignee" : true`。

`clear_assignee` 为 `true` 时忽略 `assignee_uid`。`reply` 为空或不是字符串时不追加回复，也不处理 `attachments`。要只发附件，请用 `/ticket/message/send`。

| 当前状态 | 可以改为 |
| --- | --- |
| `open` | `processing`、`resolved`、`rejected` |
| `processing` | `resolved`、`rejected` |
| `resolved`、`rejected` | 不能改为其他状态 |

可以省略 `status` 或传原状态。例如处理中的工单答复并结单：

```json
{
    "ticket_id" : <ticket_id>,
    "reply" : "已处理。",
    "status" : "resolved"
}
```

成功返回 `{"success": true}`。新指派给其他管理人员时，负责人收到 `ticket.assigned`；处理他人的工单时，创建者收到 `ticket.handled`。

- `ticket_id` 缺失或格式不对直接返回 `False`；工单不存在时，详细模式返回 HTTP 404 `RESOURCE_NOT_FOUND`。
- `invalid_status`、`invalid_priority`、`invalid_transition` 和 `invalid_assignee`（如指派给普通用户）在详细模式下均返回 HTTP 500 `SERVER_ERROR`，`error_message` 为对应的业务码。
- 工单字段先保存，之后才检查回复附件。即使收到附件错误，状态、指派等也可能已生效。请先查详情再补发回复。

## 处罚

- `^ POST /punishment/list` 查看处罚记录。

请求体（查自己）：

```json
{}
```

管理员可传 `target_uid` 查询指定用户。普通用户查询他人或提交无法转为整数的编号时返回 `False`。没有记录时返回 `{"punishments": []}`。以下是禁言生效期间的查询示例：

```json
{
    "punishments" : [
        {
            "id" : 12,
            "uid" : <uid>,
            "kind" : "mute",
            "reason" : "连续刷屏",
            "issued_by" : <issued_by>,
            "created_at" : <created_at>,
            "expires_at" : <expires_at>,
            "revoked_at" : null,
            "revoked_by" : null,
            "active" : true
        }
    ]
}
```

时间为 Unix 秒，可带小数。`expires_at` 为 `null` 表示不自动到期。尚未撤销且未到期时 `active` 为 `true`；撤销后保留原因，`revoked_at` 和 `revoked_by` 记录撤销时间与操作者 uid。

---

- `^ POST /punishment/create` 对用户作出处罚。

请求体示例（禁言一小时）：

```json
{
    "target_uid" : <target_uid>,
    "kind" : "mute",
    "reason" : "连续刷屏",
    "duration_seconds" : 3600
}
```

仅管理员和 root 可用。不能处罚自己，只有 root 能处罚管理员。`kind` 可为 `warn`（警告）、`mute`（禁言）、`ban`（只读封禁）、`ban_full`（完全封禁）。`reason` 是非空字符串，去除首尾空白后取前 500 字符；`duration_seconds` 为秒数，省略或不大于 0 时不设置到期时间。

成功返回 `{"success": true, "punishment_id": 12}`，向当事人发送 `punishment.created`。`punishment_id` 是处罚编号，不是用户 uid。`ban_full` 还会使原认证版本失效并尝试断开连接。此接口不直接改写账号角色，与[账号管理](auth.md#管理接口)的 `/auth/manage/ban` 不同。

无管理权限、`target_uid` 缺失或无法转为整数时直接返回 `False`。以下为详细模式的其他失败响应：

| 情况 | HTTP | `error` |
| --- | --- | --- |
| 用户不存在 | 404 | `RESOURCE_USER_NOT_FOUND` |
| 非 root 操作 admin 或 root | 403 | `PERMISSION_DENIED` |
| 类型错误、理由为空、期限格式错误或处罚自己 | 500 | `SERVER_ERROR`，`error_message` 分别为 `invalid_kind`、`reason_required`、`invalid_duration`、`cannot_punish_self` |

例如目标用户不存在时：

```json
{
    "success" : false,
    "error" : "RESOURCE_USER_NOT_FOUND",
    "error_message" : "User does not exist"
}
```

---

- `^ POST /punishment/revoke` 撤销处罚。

请求体示例：

```json
{
    "punishment_id" : 12
}
```

仅管理员或 root 可用。不能撤销自己受到的处罚。被处罚者当前是管理人员，或原处罚人当前是 root 时，只有 root 能撤销。

成功返回时间戳加 `True`，向当事人发送 `punishment.revoked` 通知，不会恢复已失效的会话。非管理人员、处罚编号格式错误或记录不存在时直接返回 `False`。详细模式下，角色限制返回 HTTP 403 `PERMISSION_DENIED`；重复撤销或尝试撤销自己受到的处罚返回 HTTP 500 `SERVER_ERROR`，`error_message` 分别为 `already_revoked` 或 `cannot_revoke_self`。不确定是否生效时可查询 `/punishment/list` 中对应编号的 `revoked_at`。
