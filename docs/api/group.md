# TouchFish V5 API 文档（群聊相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

TFV5 群聊系统支持创建群组、成员管理、管理员管理、入群审核、群主转让等功能。

## 角色层级

群聊中有三个角色层级（对应 `is_admin` 返回值）：

- 2（群主/owner）：群创建者或被转让的新群主。拥有全部权限。
- 1（管理员/admin）：由群主任命。可添加/移除成员、审核入群申请。
- 0（普通成员/member）：可发送消息、查看群信息。

权限规则：高角色可操作低角色。群主不可被移除或降级。管理员不可操作同级管理员。

## 入群机制

**可被搜索 与 允许加入 独立**：

- `searchable`：群是否出现在 `/group/search`（按群名或 GID）。默认 `true`。
  设为 `false` 后群不会出现在任何搜索结果里。通过 GID 直达、邀请仍可正常打开群资料。
- `edit_messages`：群成员能否编辑自己发出的消息。默认 `true`。关闭后该群的 `/message/edit` 一律返回 `edit_disabled`（错误码 `EDIT_DISABLED`；仍以全服 `features.chat.edit_message` 为前提）。
- `join_policy`：进群策略。

`join_policy` 取值：

| 取值 | 含义 | 自己申请加入 | 成员邀请 |
| --- | --- | --- | --- |
| `open` | 允许自由加入 | 直接入群 | 直接入群 |
| `approval` | 允许审批加入 | 提交申请，管理员审批 | 提交申请（管理员邀请直接入群） |
| `invite` | 仅允许邀请 | 拒绝（详细模式 `PERMISSION_DENIED`） | 直接入群 |
| `admin_invite` | 仅允许管理员邀请 | 拒绝（详细模式 `PERMISSION_DENIED`） | 仅群主/管理员可邀请，直接入群 |

`allow_direct_join` / `require_review` 保留为**兼容**，由 `join_policy` 唯一决定：

| join_policy | allow_direct_join | require_review |
| --- | --- | --- |
| `open` | 1 | 0 |
| `approval` | 1 | 1 |
| `invite` | 0 | 0 |
| `admin_invite` | 0 | 1 |

新客户端应只读写 `join_policy` / `searchable`。


## Secret API

> 因为这些接口属于 secret 类型，所以请求体仍然需要按照[主文档](main.md)中的 RSA + AES 方式加密。

### 创建群聊

- `^ POST /group/create_group` 创建群聊。

请求体：

```json
{
    "groupname" : <groupname>,
    "introduction" : <introduction>,
    "enter_hint" : <enter_hint>,
    "join_policy" : <join_policy>,
    "searchable" : <searchable>
}
```

其中：
- `<groupname>`（必填）是群名称。
- `<introduction>`（可选，默认 `""`）是群简介。
- `<enter_hint>`（可选，默认 `""`）是入群欢迎语，显示在聊天界面。
- `<join_policy>`（可选，默认 `approval`）入群策略，取值见「入群机制」。非法值在详细模式下返回 `VALIDATION_INVALID_REQUEST`。
- `<searchable>`（可选，默认 `true`）是否可被搜索到。
- 兼容：仍接受旧的 `allow_direct_join` / `require_review`。只给这两个字段时按上表反推策略；
  两者都不给时使用新默认策略 `approval`（**不是**旧默认的 `admin_invite`）。

创建需启用 `chat.group_create`。下文示例省略公共 `token`，展示封装前的请求和解封后的响应。普通模式下含错误的业务对象通常变为时间戳加 `False`；详细模式下创建失败可见 `VALIDATION_INVALID_REQUEST`、`AUTH_FAILED`、`RESOURCE_USER_BANNED` 或 `RESOURCE_UNAVAILABLE`，见[错误文档](errors.md)。

成功时直接返回 `gid`，没有 `success` 字段。传入不支持的策略时，详细模式返回 HTTP 400 `VALIDATION_INVALID_REQUEST`。

创建者自动成为群主（owner）和第一个成员。群组数量受 `groups_limit` 服务器配置限制。

---

### 查询群信息

- `* GET /group/group_info/<gid>` 查看群基本信息。

请求体：无（public 接口）。

返回：一个数组，前 5 项为 `[gid, creater, groupname, members, admins]`，其后依次为 `enter_hint, introduction, allow_direct_join, require_review, essence, ...`。若群不存在返回 `{}`。

> `members`/`admins` 恒为 `"[]"`（不返回成员 uid 列表）。需要成员信息请使用 `POST /group/members`（仅成员）或 `POST /group/preview`（任意登录用户）。

---

### 群组预览

- `^ POST /group/preview` 群组预览，任意登录用户可查看（加入前预览用）。

请求体：

```json
{
    "gid" : <gid>
}
```

返回体：

```json
{
    "gid" : <gid>,
    "groupname" : <groupname>,
    "introduction" : <introduction>,
    "member_count" : <int>,
    "is_member" : <true_or_false>,
    "allow_direct_join" : <true_or_false>,
    "require_review" : <true_or_false>,
    "public_messages" : <true_or_false>,
    "essence_enabled" : <true_or_false>,
    "join_policy" : <join_policy>,
    "searchable" : <true_or_false>,
    "members" : [
        { "uid" : <uid>, "username" : <username>, "nickname" : <nickname>, "role" : "owner" | "admin" | "member" }
    ]
}
```

- `members` 最多返回 10 个，群主/管理员优先。
- `enter_hint` 仅当操作者本身是群成员时才包含（非成员预览不返回入群提示）。
- `public_messages` 为 `true` 时，非成员可通过 `POST /message/history` 只读拉取该群历史消息（见 [message.md](message.md)）。

---

### 搜索群聊

- `* GET /group/groupname_search/<groupname>` 按群名模糊搜索。

> **已废弃**：仅为兼容老客户端保留。返回结构不变，但成员/管理员列表已清空为 `"[]"`，结果上限 50。
> 新客户端请使用 [搜索文档](search.md) 中的 `POST /group/search`。

请求体：无（public 接口）。

返回：匹配的群聊列表，每项格式同上（`members`/`admins` 恒为 `[]`）。

---

### 群设置（查看）

- `^ POST /group/settings` 查看群完整设置。

请求体：

```json
{
    "gid" : <gid>
}
```

群内任意成员均可读取完整设置（用于客户端展示/权限判断），非成员在详细模式下收到 HTTP 403 `PERMISSION_NOT_GROUP_MEMBER`。修改设置的权限见下方。

返回体：

```json
{
    "gid" : <gid>,
    "creater" : <creater_uid>,
    "groupname" : <groupname>,
    "enter_hint" : <enter_hint>,
    "introduction" : <introduction>,
    "allow_direct_join" : <true_or_false>,
    "require_review" : <true_or_false>,
    "essence_enabled" : <true_or_false>,
    "public_messages" : <true_or_false>,
    "searchable" : <true_or_false>,
    "edit_messages" : <true_or_false>,
    "join_policy" : <join_policy>
}
```

---

### 群设置（更新）

- `^ POST /group/update_settings` 更新群设置。

请求体：

```json
{
    "gid" : <gid>,
    "groupname" : <new_groupname>,
    "enter_hint" : <new_enter_hint>,
    "introduction" : <new_introduction>,
    "join_policy" : <join_policy>,
    "searchable" : <true_or_false>,
    "essence_enabled" : <true_or_false>,
    "public_messages" : <true_or_false>,
    "edit_messages" : <true_or_false>
}
```

`gid` 必填，另须传入至少一个可更新字段。需要开启 `chat.group_manage`。群主可改全部设置，管理员只能修改 `groupname`；管理员同时提交其他设置会导致整次更新失败。

- `join_policy` 非法值直接返回失败（不会部分写入），并同步派生 `allow_direct_join` / `require_review`。
- `searchable` 只影响能否被搜索，不影响已有的邀请、GID 直达与群资料访问。
- `edit_messages` 只影响群成员编辑**自己**消息的入口；管理员与群主同样不能编辑他人消息。
- 兼容：仍接受 `allow_direct_join` / `require_review`；同时传 `join_policy` 时以 `join_policy` 为准。

> `public_messages` 为 `true` 时允许非群成员只读查看该群历史消息。

返回：更新成功返回时间戳加 `True`，失败返回时间戳加 `False`。

---

### 查看群成员

- `^ POST /group/members` 查看群成员列表及角色。

请求体：

```json
{
    "gid" : <gid>
}
```

需要操作者为该群成员。

返回体：

```json
{
    "members" : [
        {
            "uid" : <uid>,
            "username" : <username>,
            "nickname" : <nickname>,
            "role" : "owner" | "admin" | "member"
        }
    ],
    "settings" : {
        "gid" : <gid>,
        "creater" : <creater_uid>,
        "groupname" : <groupname>,
        "enter_hint" : <enter_hint>,
        "introduction" : <introduction>,
        "allow_direct_join" : <true_or_false>,
        "require_review" : <true_or_false>
    }
}
```

---

### 入群申请

- `^ POST /group/join` 申请加入群聊。

请求体：

```json
{
    "gid" : <gid>,
    "message" : <request_message>
}
```

需要群 `join_policy` 为 `open` 或 `approval`；`invite` / `admin_invite` 一律返回 `PERMISSION_DENIED`（详细模式）。

`<request_message>`（可选）为申请留言，长度上限为服务器配置 `max_request_message_length`（默认 200），
超长在详细模式下返回 `VALIDATION_REQUEST_MESSAGE_TOO_LONG`。重复申请时只更新最新留言与时间，不新增申请记录。

返回：
- `join_policy = open`：直接加入成功返回 `{"pending": false}`。
- `join_policy = approval`：创建入群申请，返回 `{"rid": <rid>, "pending": true}`。群主和所有管理员会收到 `group.join.request` 通知（通知 meta 携带 `message`）。
- 详细模式：`AUTH_FAILED`、`VALIDATION_INVALID_REQUEST`、`RESOURCE_USER_BANNED`、`RESOURCE_NOT_FOUND`（群不存在）、`CONFLICT`（已在群内或申请时已满）、`RESOURCE_UNAVAILABLE`（写入失败）、`PERMISSION_DENIED`（不接受直接加入）、`VALIDATION_REQUEST_MESSAGE_TOO_LONG`。普通模式不保证收到 JSON。

需启用 `chat.group_join`。`pending: true` 只表示已提交申请，不代表已入群。

---

### 邀请入群

- `^ POST /group/invite` 邀请好友加入群聊。

请求体：

```json
{
    "gid" : <gid>,
    "invited_uid" : <invited_uid>,
    "message" : <invite_message>
}
```

需要操作者为群成员，且被邀请者为操作者的好友。

`<invite_message>`（可选）为走审核流程时的邀请留言（长度约束同 `/group/join` 的 `message`）；
免审直入路径不使用该字段。重复邀请同样只更新最新留言与时间。

返回：
- `join_policy = admin_invite` 且邀请者不是群主/管理员：`PERMISSION_DENIED`（详细模式）。
- `join_policy = approval` 且邀请者是普通成员：创建入群申请，返回 `{"rid": <rid>, "pending": true}`。
  群主和所有管理员会收到 `group.join.request` 通知，被邀请者也会收到 `group.invited.pending` 通知。
- 其余情况（`open` / `invite` / `admin_invite` 的管理员邀请 / `approval` 的管理员邀请）：被邀请者直接加入，
  返回 `{"pending": false}`，被邀请者收到 `group.invited` 通知。

---

### 查看入群申请

- `^ POST /group/join_requests` 查看待处理的入群申请。

请求体：

```json
{
    "gid" : <gid>
}
```

需要操作者为管理员或群主（`is_admin >= 1`）。

返回体：

```json
[
    {
        "rid" : <rid>,
        "gid" : <gid>,
        "uid" : <applicant_uid>,
        "username" : <applicant_username>,
        "inviter_uid" : <inviter_uid>,
        "inviter_name" : <inviter_name>,
        "status" : "pending",
        "request_time" : <timestamp>,
        "message" : <request_message>
    }
]
```

其中 `inviter_uid` 为 0 表示申请人自行申请；非 0 表示由某群成员邀请。
`message` 为申请/邀请留言，可为空字符串。

---

### 处理入群申请

- `^ POST /group/handle_join_request` 通过或拒绝入群申请。

请求体：

```json
{
    "rid" : <rid>,
    "approved" : <true_or_false>
}
```

需要操作者为管理员或群主（`is_admin >= 1`）。

`approved = true` 通过申请，申请人加入群聊并收到 `group.join.approved` 通知。`approved = false` 拒绝申请。

`rid` 是申请编号，不是群号。请显式传布尔值 `approved`，省略时按拒绝处理。以下为群管理员批准 81 号申请：

```json
{"rid":81,"approved":true,"detail_error":true}
```

HTTP 200，成功体是 JSON，不是时间戳加 `True`。拒绝成功时 `status` 为 `rejected`。

```json
{"success":true,"status":"approved"}
```

另一位管理员尝试处理同一条已批准记录：

```json
{"rid":81,"approved":false,"detail_error":true}
```

HTTP 409，`status` 表示已生效的决定，客户端应移除待处理项。找不到记录、无管理权限则分别为 404 `RESOURCE_NOT_FOUND`、403 `PERMISSION_DENIED`。

```json
{"success":false,"error":"GROUP_JOIN_REQUEST_ALREADY_HANDLED","status":"approved","error_message":"Join request has already been handled"}
```

---

### 添加管理员

- `^ POST /group/add_admin` 将群成员提升为管理员。

请求体：

```json
{
    "gid" : <gid>,
    "added" : <target_uid>
}
```

仅群主（`is_admin == 2`）可操作。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。成功时被提升者收到 `group.admin.added` 通知。

---

### 移除管理员

- `^ POST /group/remove_admin` 取消某成员的管理员身份。

请求体：

```json
{
    "gid" : <gid>,
    "removed" : <target_uid>
}
```

仅群主（`is_admin == 2`）可操作。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。成功时被移除者收到 `group.admin.removed` 通知。

---

### 移除成员

- `^ POST /group/remove_member` 将成员移出群聊。

请求体：

```json
{
    "gid" : <gid>,
    "removed" : <target_uid>
}
```

仅高角色可移除低角色（`is_admin(operator) > is_admin(target)`）。群主不可被移除。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。成功时被移除者收到 `group.member.removed` 通知。

---

### 转让群主

- `^ POST /group/transfer_owner` 将群主转让给另一群成员。

请求体：

```json
{
    "gid" : <gid>,
    "new_owner" : <new_owner_uid>
}
```

仅当前群主（`is_admin == 2`）可操作。`<new_owner_uid>` 必须为群成员。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。成功时新群主收到 `group.owner.transferred` 通知。

---

### 退出群聊

- `^ POST /group/leave` 退出已加入的群聊。

请求体：

```json
{
    "gid" : <gid>
}
```

返回：是否成功（bool）。群主不能直接退出，请先转让群主或解散群聊。

---

### 解散群聊

- `^ POST /group/delete_group` 解散群聊。

请求体：

```json
{
    "gid" : <gid>
}
```

仅群主（`is_admin == 2`）可操作。解散后清除群头像、入群申请记录、群记录，并向所有成员推送 `group.deleted` 通知。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。

---

### 置顶消息

- `^ POST /group/pin_message` 将群内的某条消息置顶。

请求体：

```json
{
    "gid" : <gid>,
    "mid" : <mid>
}
```

需要操作者为管理员或群主（`is_admin >= 1`）。`<mid>` 必须是该群内未被撤回的消息，且不能重复置顶同一消息。

置顶后所有群成员会收到 `messages.pinned` 通知。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。

---

### 取消置顶消息

- `^ POST /group/unpin_message` 取消置顶一条消息。

请求体：

```json
{
    "gid" : <gid>,
    "pin_id" : <pin_id>
}
```

需要操作者为管理员或群主（`is_admin >= 1`）。`<pin_id>` 为置顶记录 ID（从查看置顶列表获取）。

取消置顶后所有群成员会收到 `messages.unpinned` 通知。

返回：成功返回时间戳加 `True`，失败返回时间戳加 `False`。

---

### 查看置顶消息列表

- `^ POST /group/pinned_messages` 查看群内所有置顶消息。

请求体：

```json
{
    "gid" : <gid>
}
```

需要操作者为该群成员。

返回体：

```json
[
    {
        "pin_id" : <pin_id>,
        "message_id" : <mid>,
        "group_id" : <gid>,
        "pinned_by_uid" : <pinned_by_uid>,
        "created_at" : <created_at>,
        "message" : <message_object>
    }
]
```

其中 `<message_object>` 为置顶消息的完整消息对象（参见[消息文档](message.md)）。置顶消息按创建时间升序排列。

---

### 修改群昵称

- `^ POST /group/set_nickname` 修改群内显示的昵称。

请求体示例：

```json
{
    "gid" : <gid>,
    "nickname" : <nickname>
}
```

这是[接口索引](inventory.md)中的 **B 类开发入口**，由 `chat.group_chat` 控制。`gid` 和 `target_uid` 用整数，后者省略时修改自己。双方都必须是群成员。群主可修改管理员及普通成员，管理员只能代改普通成员，不能代改同级。

`nickname` 是字符串，去掉首尾空白后最多 20 个字符，不能含有换行符、回车符或制表符。**省略或传空字符串都会清除群昵称**，不会修改账号的用户名。

成功时 HTTP 200，正文为 `<timestamp>True`。字段校验不通过时 HTTP 200，正文为纯文本 `<timestamp>False`，不是 JSON 布尔值。处理函数直接返回的 bool 不因 `detail_error` 而改变；认证和功能开关在进入处理函数前可能返回其他错误。成功后可重新查询 `/group/members` 或 `/group/preview` 的 `members[].nickname`；空字符串或旧服缺少此字段时回退到 `username`。旧服无修改入口时隐藏编辑功能。

---


## 通知事件类型

群聊相关的事件通知（参见[通知文档](notification.md)）：

- `group.admin.added` — 被提升为管理员
- `group.admin.removed` — 管理员权限被移除
- `group.member.removed` — 被移出群聊
- `group.deleted` — 群聊被解散
- `group.left` — 当前账户在另一会话主动退出群聊
- `group.owner.transferred` — 被转让为群主
- `group.join.request` — 收到新的入群申请（发送给群主）
- `group.join.approved` — 入群申请被通过（发送给申请人）
- `group.invited` — 被邀请加入群聊（无需审核直接加入时）
- `group.invited.pending` — 被邀请加入群聊，等待审核
- `messages.pinned` — 群内有消息被置顶（**瞬时通知**：`NOTIFICATION.EPHEMERAL`）
- `messages.unpinned` — 群内有消息取消置顶（**瞬时通知**）
- `group.essence.add` — 群内有消息被设为精华（**瞬时通知**：`NOTIFICATION.EPHEMERAL`）
- `group.essence.remove` — 群内有消息被移除精华（**瞬时通知**）

---

### 群头像

- `* GET /avatar/get_avatar/group/<gid>` 获取群头像。
- `^ POST /avatar/upload_group_avatar` 更换群头像（群主、管理员）。

上传示例、大小限制和默认头像的处理见[头像文档](avatar.md)。

### 添加群精华

- `^ POST /group/add_essence` 添加群精华

```json
{
    "gid" : <gid>,
    "mid" : <mid>
}
```

只有群管理员和群主有权操作，`<gid>` 和 `<mid>` 都是整数类型，代表群编号和群消息编号。

---

### 查询群精华消息

- `^ POST /group/query_essence` 查看群内的精华消息（仅群成员）。

请求体示例：

```json
{
    "gid" : 12
}
```

返回体示例（已经开启精华功能，但尚未添加精华消息）：

```json
{
    "essence" : [],
    "essence_enabled" : true,
    "messages" : []
}
```

`essence` 为消息编号列表，`messages` 为对应的[消息对象](message.md)列表。已撤回的消息会被过滤。是否开启精华功能应看 `essence_enabled`，不能根据数组是否为空判断。

不是该群成员时详细模式返回 HTTP 403 `PERMISSION_NOT_GROUP_MEMBER`。

---

### 移除群精华

- `^ POST /group/remove_essence` 将一条消息移出精华列表。

请求体：

```json
{
    "gid" : <gid>,
    "mid" : <mid>
}
```

`<mid>` 是要移除的**消息编号**。需具备群管理权限，受 `chat.group_manage` 开关控制。

返回：是否成功（bool）。成功时发出 `group.essence.remove` 临时通知。移出精华不会删除原消息。

---

## 服务端配置

群聊相关配置项可通过 `^ POST /auth/server_settings/update` 设置：

- `groups_limit`：每人最多创建的群数。`-1` 不限。
- `single_group_max_people`：单个群最大人数。`-1` 不限。
- `min_group_name_length`：群名称最小字符数，默认 `1`，最小为 `1`。
- `max_group_name_length`：群名称最大字符数，默认 `50`，最小为 `1`。
