# TouchFish V5 API 文档（搜索）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

本页的 POST 均为 secret 接口，示例为封装前的业务请求和解封后的响应，省略公共 `token`。用户搜索、群搜索分别受 `search.user`、`search.group` 控制，共用按 UID 的搜索限流（默认每 10 秒 20 次）。业务限流在详细模式下返回 HTTP 429 `RATE_LIMITED`，普通模式下可能只收到时间戳加 `False`。入口限流另见[错误文档](errors.md)。

`keyword` 建议传字符串，去掉首尾空白后须达到 `min_search_length`（默认 2）。1–18 位 ASCII 数字或带对应前缀的编号不受最短长度限制。`limit` 转为整数后限制在 1–20，无法转换时取 20；群搜索的 `offset` 最小为 0，无法转换时取 0。下文含 `<…>` 的代码块为结构模板。

未命中时，用户搜索返回空数组，群搜索返回空的 `groups`。关键词过短时，详细模式返回 HTTP 400 `VALIDATION_SEARCH_KEYWORD_TOO_SHORT`。

### 用户与群搜索字段

---

- `^ POST /user/search` 按用户名搜索用户；`keyword` 为纯数字或 `U<uid>` 时按 UID 精确查找。

请求体：

```json
{
    "keyword" : <keyword>,
    "limit" : <limit>
}
```

`<limit>`（可选，默认 20）为返回上限，最大 20。

返回体（前缀匹配优先，其次按用户名升序）：

```json
[
    {
        "uid" : <uid>,
        "username" : <username>,
        "sign" : <personal_sign>
    }
]
```

- 结果中**不包含 email**。
- 排除封禁用户（`stat == "banned"`）；仅模糊匹配排除自己。
- 匹配为大小写不敏感的模糊匹配，`%` 与 `_` 会被转义为字面量。
- **UID 精确查找**：`keyword` 为纯数字或 `U<uid>`（`u` 也可）时，先按 `uid` 精确匹配，
  命中返回该用户（数组只含一项），**不受 `min_search_length` 限制**。
  - 带 `U` 前缀仅搜索用户
  - 纯数字未命中时会继续按用户名模糊搜索（用户名本身可能就是一串数字）
  - 精确查找**不排除自己**（按 UID 就是定位该账号）
    按用户名模糊搜索则继续排除自己
  - 不搜索封禁

---

- `^ POST /group/search` 按群名搜索群组（分页）；`keyword` 为纯数字或 `G<gid>` 时按 GID 精确查找。

请求体：

```json
{
    "keyword" : <keyword>,
    "limit" : <limit>,
    "offset" : <offset>
}
```

`<offset>`（可选，默认 0）用于分页。

返回体：

```json
{
    "success" : true,
    "groups" : [
        {
            "gid" : <gid>,
            "groupname" : <groupname>,
            "introduction" : <introduction>,
            "member_count" : <member_count>,
            "allow_direct_join" : <bool>,
            "require_review" : <bool>,
            "public_messages" : <bool>,
            "searchable" : <bool>,
            "join_policy" : "open" | "approval" | "invite" | "admin_invite"
        }
    ],
    "has_more" : <bool>
}
```

- **不返回成员/管理员 UID 列表**。
- `has_more` 表示在本次 `offset + limit` 之后是否还有更多结果。
- 只返回 `searchable = true` 的群。设为不可搜索后，群不会出现在任何搜索结果里（含 GID 精确查找），
  但通过 GID 直达的 `/group/preview`、邀请与邀请链接仍可正常访问。
- `join_policy` 语义见 [group.md](group.md) 的 入群机制 ，客户端据此决定展示"加入"/"申请"/"仅邀请"。
- **GID 精确查找**：仅 `offset = 0` 时优先匹配编号，命中则只返回该群（`has_more = false`）。`G<gid>` 或 `g<gid>` 未命中返回空结果，纯数字未命中继续按群名搜索。`offset > 0` 时按去掉有效编号前缀后的关键词模糊匹配，前缀匹配优先，其次按 gid 升序。

### 群预览

`^ POST /group/preview` 接受整数 `gid`，登录用户无需先入群。与搜索不同，成功体是群对象，不带 `success`；`members` 最多 10 人，角色为 `owner`、`admin` 或 `member`，仅群成员额外收到 `enter_hint`。

```json
{"gid":<gid>}
```

HTTP 200（非成员查看）：

```json
{"gid":<gid>,"groupname":<groupname>,"introduction":<introduction>,"member_count":<member_count>,"is_member":false,"allow_direct_join":true,"require_review":false,"public_messages":false,"essence_enabled":true,"join_policy":"open","searchable":true,"members":[{"uid":<uid>,"username":<username>,"nickname":<nickname>,"role":"owner"}]}
```

查询不存在的群：

```json
{"gid":<gid>,"detail_error":true}
```

HTTP 404：

```json
{"success":false,"error":"RESOURCE_NOT_FOUND","error_message":"Requested resource was not found"}
```

## 兼容说明

`* GET /group/groupname_search/<groupname>` 为旧版明文接口，**已废弃**，仅为兼容老客户端保留。
新客户端请使用 `POST /group/search`。

## 会话内消息搜索

`POST /message/search` 在**单个会话**内按关键词搜索历史消息（分页、可翻到任意久远位置），
不返回跨会话结果。参数、返回体与权限说明见 [message.md](message.md) 的「搜索会话内消息」。

