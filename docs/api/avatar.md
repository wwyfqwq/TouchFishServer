# TouchFish V5 API 文档（头像相关部分）

**请确保在阅读本文档前阅读了[主文档](main.md)。**

## Public API

- `* GET /avatar/get_avatar/<typ>/<tid>` 获取头像。

其中 `<typ>` 表示头像类型，`<tid>` 是对应的编号，只能由数字组成。

- `user`：用户头像，传入用户的 uid。如 `/avatar/get_avatar/user/42`。
- `group`：群头像，传入群号 gid。如 `/avatar/get_avatar/group/12`。
- `forum`：论坛头像，传入论坛编号 fid。如 `/avatar/get_avatar/forum/3`。

返回体：图片的二进制数据，**不是 Base64 字符串**。

比如用户 42 从未上传过头像，直接访问 `/avatar/get_avatar/user/42` 就能拿到默认用户头像，不需要再发一次请求。不过，即使不存在用户 42，你也能拿到默认头像，所以不能用这个接口判断用户是否存在。

> 类型不在上述范围内或编号格式不对时，当前服务端可能返回 HTTP 500，并不一定是 404。

---

- `* GET /avatar/get_default/<typ>` 获取默认头像。

`<typ>` 除了上述三种类型外还可以是 `logo`。

例如 `/avatar/get_default/group` 返回服务器当前的默认群头像。即使某个群另设了头像，这里取到的也仍然是默认图。

返回体：图片的二进制数据。

---

- `* GET /avatar/get_logo` 获取服务器标志。

不需要额外参数，返回体与 `/avatar/get_default/logo` 相同。

> 上面三个接口均支持条件请求，返回 HTTP 304 时继续使用缓存的图片。更换头像不会改变 URL。上传成功后，请更新对应的缓存；更换默认头像时，使用该默认图的用户、群聊或论坛也要更新。

## Secret API

> 以下接口均需认证，且受 `files.avatar` 开关控制。按[主文档](main.md)的约定，下面的请求体省略公共的 `token` 字段。

`<pic>` 是将图片原始字节用标准 Base64 编码后得到的字符串，**不要带 `data:image/png;base64,` 前缀**，也不要换行。

- 大小以 Base64 解码后的字节数为准。上限见[服务器信息](info.md)中的 `max_avatar_size`，未配置时沿用 `max_file_size`。`-1` 表示不限制这一项，请求体的大小限制仍然生效。
- 图片须通过校验，超过 4000 万像素会被拒绝。多帧 GIF 保留原图。其他图片按 EXIF 方向校正，长边超过 512 像素时等比缩小，再保存为 PNG。

---

**恢复默认图**：服务端声明 `profile_versions_v1` 后，用户、群、论坛的三个上传接口还支持在原请求中同时传入 `"capabilities": ["profile_versions_v1"]`、`"reset_to_default": true` 和 `"pic": ""`。群和论坛仍需传整数 `<gid>` 或 `<fid>`，权限与上传完全相同。成功后清除该对象的自定义图，头像 URL 不变，返回 `<timestamp>True` 并按同一规则更新版本和推送。未协商的空图片仍然失败。此操作不修改服务器默认图或 Logo。

- `^ POST /avatar/upload_user_avatar` 修改自己的头像。

请求体：

```json
{
    "pic" : <pic>
}
```

不需要另传 uid。上传成功后，用 `/avatar/get_avatar/user/<uid>` 查看新头像。

返回：按 bool 约定返回。成功时如 `<timestamp>True`，图片无效或保存失败时如 `<timestamp>False`。

---

- `^ POST /avatar/upload_group_avatar` 修改群头像。

请求体：

```json
{
    "gid" : <gid>,
    "pic" : <pic>
}
```

其中 `<gid>` 为群号。只有该群的管理员（含群主）可以更换群头像。`<pic>` 的填写方法同上。

返回：修改是否成功（bool）。不是该群管理员时返回 `False`。

---

- `^ POST /avatar/upload_forum_avatar` 修改论坛头像。

请求体：

```json
{
    "fid" : <fid>,
    "pic" : <pic>
}
```

其中 `<fid>` 是论坛编号。只有该论坛的创建者、服务器管理员或 root 可以修改。

返回：修改是否成功（bool）。论坛不存在时也返回 `False`。

---

- `^ POST /avatar/upload_default_avatar` 修改默认头像。

请求体：

```json
{
    "type" : <typ>,
    "pic" : <pic>
}
```

仅限服务器管理员或 root。`type` 的取值与 `/avatar/get_default/<typ>` 相同。兼容旧写法 `asset_type`，仅在未传 `type` 时读取它。

例如将 `type` 设为 `user`，已经上传了个人头像的用户仍显示自己的头像。

返回：修改是否成功（bool）。类型不正确时返回 `False`。

---

- `^ POST /avatar/upload_logo` 修改服务器标志。

请求体：

```json
{
    "pic" : <pic>
}
```

仅限服务器管理员或 root。相当于调用 `/avatar/upload_default_avatar` 并指定 `"type" : "logo"`。

返回：修改是否成功（bool）。

> 即使加了 `detail_error: true`，原本由上传接口直接返回的 `False` 也不会变为错误对象。认证失败、功能关闭和限流等情况见[错误文档](errors.md)。
>
> 上传中途断开时，先重新获取图片再决定是否再次提交。原上传接口、返回值、取图路径均不变。> 已声明能力的相关在线设备也能收到[资料变更提示](notification.md#资料变更提示)。（注：和上传者版本无关）

## 资料快照

`^ POST /profile/snapshot` 

只读 secret 接口。须登录且账号可用，不要求具备头像上传权限。[GET /info](info.md#功能开关和客户端能力) 确认支持 `profile_versions_v1` 才可，每次查询都要声明。

```
{
    "token" : <access_token>,
    "capabilities" : ["profile_versions_v1"],
    "items" : [
        {"type" : "user", "id" : <uid>},
        {"type" : "group", "id" : <gid>},
        {"type" : "forum", "id" : <fid>},
        {"type" : "default", "id" : <typ>},
        {"type" : "logo", "id" : "logo"}
    ]
}
```

`items` 可混合类型，每批 1 到 100 项。

前三类编号是非负整数（包括 `0`），不能用字符串、布尔值或带前缀的 Room ID。

`default` 的 `<typ>` 只接受 `user`、`group`、`forum` 字符串。

Logo 只用 `logo` 类型。按 `(type, id)` 去重，保留首次出现的顺序，不存在的实体不返回。按标识合并，不能按数组位置配对。

返回体（以用户项为例）：

```
{
    "items" : [{
        "type" : "user",
        "id" : <uid>,
        "avatar_version" : <avatar_version>,
        "profile_version" : <profile_version>,
        "uses_default" : <uses_default>,
        "uid" : <uid>,
        "username" : <username>,
        "personal_sign" : <personal_sign>,
        "introduction" : <introduction>
    }]
}
```

- 前五项为公共字段。`profile_version` 与 `avatar_version` 均为递增的整数版本标识，不是时间戳，不保证连续。仅改签名等文字资料时头像版本不变。客户端可在原取图路径后加 `?v=<avatar_version>`，不必清空所有图片缓存。
- `uses_default` 是布尔值。实体没有自定义图片时为 `true`，此时 `avatar_version` 已计入默认图的版本。更换默认图不会改变自定义头像的版本。`default` 和 `logo` 本身为 `false`。
- 用户只返回上述公开字段，查询本人也不附带邮箱、隐私选项等私有信息。群、论坛分别附带 `gid`、`fid`，名称统一为 `name`，另有 `introduction`；签名、简介可能为 `null`。与现有公开资料、群预览和论坛列表一致，查看不要求好友或成员关系。查询不会订阅陌生用户的变更。
- `detail_error: true` 时，缺少能力、条数或格式不符整批返回 HTTP 400 `VALIDATION_INVALID_REQUEST`；未认证为 401 `AUTH_NOT_AUTHENTICATED`，账号受限为 403 `PERMISSION_DENIED`，暂时无法对账为 503 `RESOURCE_UNAVAILABLE`。普通模式参见[错误文档](errors.md)。失败时保留缓存，不要将其视为空快照。
