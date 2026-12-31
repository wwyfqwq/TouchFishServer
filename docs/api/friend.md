# TouchFish V5 API 文档（好友相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

TFV5 的好友系统基于申请-审核机制：一方发起好友申请后，关系进入 `pending` 状态，另一方处理（通过或拒绝）后结束流程。

申请规则：

- 只要双方不存在拉黑，**随时可以重复申请**（即使处于 `pending` 或曾经被拒绝）。
- 数据上**只保留最新一条 `pending`**：同一人重复申请就地更新留言与时间，不新增记录；
  对方反过来申请时申请者翻转（由原申请者处理）。
- 重复申请不会重复推送通知（首次申请、以及翻转后的新申请会推送）。
- 已有 `friend` 关系不可再申请。

## Secret API

> 因为这些接口属于 secret 类型，所以请求体仍然需要按照[主文档](main.md)中的 RSA + AES 方式加密。

- `^ POST /friend/add_friend` 向其他用户发起好友申请。

请求体：

```json
{
    "added" : <added_uid>,
    "req_word" : <request_message>
}
```

其中 `<added_uid>` 是被添加用户的 uid，`<req_word>`（可选）是申请留言，
去除首尾空白后按服务器配置 `max_request_message_length` 限制长度（默认 200，非正数不检查），超长时详细模式返回 `VALIDATION_REQUEST_MESSAGE_TOO_LONG`。
留言会保存在关系记录中并随申请展示给接收方。

返回：申请结果仍按 bool 约定返回——成功返回时间戳加 `True`，被拒（如已成为好友）返回时间戳加 `False`。

`chat.friend_request` 需开启。申请接口在详细模式下可返回 HTTP 401 `AUTH_FAILED`、404 `RESOURCE_NOT_FOUND`、400 `VALIDATION_REQUEST_MESSAGE_TOO_LONG` 或 403 `FRIEND_BLOCKED`。普通模式下业务错误按[错误文档](errors.md)转为时间戳加 `False`；已是好友等直接返回 bool 的分支即使请求详细模式也不转换为错误对象。

例：任一方已拉黑另一方。以下 POST 示例省略公共 `token`，只展示业务体。

```json
{"added":34,"detail_error":true}
```

HTTP 403（不能据此判定拉黑方向）：

```json
{"success":false,"error":"FRIEND_BLOCKED","error_message":"This user is not accepting friend requests"}
```

成功且为新申请（含翻转）时会向对方推送 `friend.request` 事件（参见[通知文档](notification.md)，meta 含 `message`）。

---

- `^ POST /friend/requests` 查看发给当前用户的待处理好友申请（不含自己发出的）。

请求体：

```json
{

}
```

返回体（按申请时间倒序）：

```json
[
    {
        "uid" : <applicant_uid>,
        "username" : <applicant_username>,
        "sign" : <applicant_personal_sign>,
        "message" : <request_message>,
        "request_at" : <timestamp>
    }
]
```

该列表是申请的持久视图（通知被处理后仍可查看，直到申请被处理）。

---

- `^ POST /friend/deal_ship` 处理好友申请（通过或拒绝）。

请求体：

```json
{
    "dealt" : <dealt_uid>,
    "stat" : <stat>
}
```

其中 `<dealt_uid>` 是发起好友申请的用户的 uid，`<stat>` 为 `"allow"` 或 `"reject"`。

- `"allow"`：通过申请，关系变为 `friend`。
- `"reject"`：拒绝申请，关系记录被删除（之后任一方可以重新申请）。

返回：若操作成功，返回时间戳加 `True`，否则返回时间戳加 `False`。

成功通过时会向对方推送 `friend.accepted` 事件（参见[通知文档](notification.md)）。

---

- `^ POST /friend/block` 拉黑用户。

请求体：

```json
{
    "target" : <target_uid>
}
```

**破坏性操作**：现有关系（含好友关系与进行中的申请）会被覆盖为 `blocked`；
被拉黑者无法再向拉黑方发起好友申请，也无法向拉黑方发送私聊消息（沿用好友校验）。解除拉黑不会自动恢复好友关系。

- `^ POST /friend/unblock` 解除拉黑（幂等）。

请求体同上。仅清除自己的拉黑标记；双方都解除后关系记录被删除，可重新申请。
未拉黑时调用为幂等空操作。

- `^ POST /friend/relationship` 查询自己与目标用户的当前关系（含拉黑方向）。

请求体：

```json
{
    "target" : <target_uid>
}
```

响应：

```json
{
    "success" : true,
    "relationship" : "none" | "pending" | "friend" | "blocked",
    "is_friend" : <true_or_false>,
    "blocked_by_me" : <true_or_false>,
    "blocked_by_peer" : <true_or_false>
}
```

拉黑是双向共用一个 `friendship` 行，资料页用 `blocked_by_me` 决定显示「拉黑」还是「解除拉黑」。`target` 为另一名用户的整数 UID；自己、无法转换的 UID 或不存在的目标在详细模式下返回 HTTP 400 `VALIDATION_INVALID_REQUEST`。`block`、`unblock`、`blocked` 需要 `friend.block` 开关；前两者在处理函数内返回时间戳加 `True` 或 `False`。

例如查询 34 号用户：

```json
{"target":34}
```

HTTP 200（仅自己拉黑了对方）：

```json
{"success":true,"relationship":"blocked","is_friend":false,"blocked_by_me":true,"blocked_by_peer":false}
```

- `^ POST /friend/blocked` 列出自己拉黑的用户（不含拉黑自己的）。

响应：

```json
{
    "success" : true,
    "blocked" : [ <uid>, ... ]
}
```

只包含 `blocked_by_userX` 指向自己的一方——拉黑自己的人才需要对方来解除，所以不出现在这里。

本端点按 uid 限流（默认每 10 秒 30 次），超出时详细模式返回 HTTP 429 `RATE_LIMITED`，普通模式业务失败返回时间戳加 `False`。

---

- `^ POST /friend/list` 获取当前用户的好友列表。

请求体：

```json
{}
```

返回体示例：

```json
[12, 34]
```

数组中只有好友的 uid，不包括未处理的好友申请，也不包含在线状态。没有好友时返回 `[]`。认证失败时返回的 `False` **不是空列表**。

例如要显示上面两名好友的用户名，可继续请求 `GET /auth/uids?uids=12,34`，详见[账号文档](auth.md)。在线状态见下方 `/friend/presence`。

---

- `^ POST /friend/presence` 批量查询好友在线状态（不推送、不持久化）。需全服 `presence` 开关开启。

请求体：

```json
{
    "uids" : [<uid>, ...]
}
```

- `<uids>`（可选）要查询的 uid 列表；缺省表示全部好友。服务端取「请求集合 ∩ 好友」，**非好友的 uid 不会返回任何状态**（天然防止任意探测）。

本端点按 uid 单独限流（默认每 10 秒 30 次），详细模式超限返回 HTTP 429 `RATE_LIMITED`。`uids` 传空数组表示查零人，并不等于省略；非列表或元素无法转为整数时，详细模式返回 HTTP 400 `VALIDATION_INVALID_REQUEST`。

响应：

```json
{
    "success" : true,
    "presence" : {
        "<uid>" : "online" | "offline"
    },
    "ts" : <服务器时间>
}
```

已关闭「展示在线状态」的好友不会出现在 `presence` 中（调用方按未知处理即可）。

`presence` 对象用字符串作为键，`ts` 是服务端计算本次快照时的 Unix 毫秒时间戳。

客户端应把它和 `presence.update` 的 `ts` 一起排序：
快照是异步返回的，可能在一条更新的上下线推送之后才到达。

**实时推送**：好友上下线时，其在线好友会实时收到 WebSocket 事件：

```json
{
    "type" : "presence.update",
    "uid" : <上下线用户uid>,
    "status" : "online" | "offline" | "hidden",
    "ts" : <服务器毫秒时间戳>
}
```

- `online` / `offline`：好友上线/下线（下线有 5s 宽限以覆盖移动端重连抖动）。
- `hidden`：好友关闭了展示在线状态，收到后应清除其在线指示。
- 关闭在线状态的用户不会触发任何上下线事件。

**实时推送不是可靠投递**：离线期间的事件不会补发。
客户端必须在 WS 每次重新认证后（以及回到前台时）重新调用 `POST /friend/presence`。

**连接活性**：服务端按应用层上行帧判断连接是否还活着，超过 `ws_idle_timeout`
（配置项，默认 300 秒，0 表示关闭）没有任何上行帧的连接会被主动断开。

## 注意事项

- 无法对自己发起好友申请。
- 收到申请的一方才能处理该申请（申请者不能自行通过）。
- 只有 `pending` 状态可被处理；翻转后由被申请方处理。
