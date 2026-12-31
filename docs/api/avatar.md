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
> 上传中途断开时，先重新获取图片再决定是否再次提交。当前没有专门的头像变更推送，其他设备需重新获取图片。
