# TouchFish V5 API 文档（接口索引）

按接口路径查找时，点击对应的分册名即可跳到说明。第一次接入请先阅读[主文档](main.md)。

[账号](#账号) · [公告、工单与处罚](#公告工单与处罚) · [头像](#头像) · [消息](#消息) · [文件](#文件) · [论坛](#论坛) · [好友](#好友) · [主文档](#主文档) · [群聊](#群聊) · [搜索](#搜索) · [服务器信息](#服务器信息) · [通知](#通知) · [表情包](#表情包) · [WebSocket](#websocket)

> 以下为服务端源码对照结果。**A** 表示发布版本中已有同名 API，**B** 表示仅 Dev Version。

字段列仅供查找参数，省略公共认证字段。


星号表示处理函数用下标取值。


请以分册中的请求体为准。开关列只列装饰器上声明的开关，`—` 不代表允许匿名访问。

## 账号

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`GET /.well-known/jwks`|—|—|[账号](auth.md#get-well-knownjwksjson)|A|
|`GET /.well-known/jwks.json`|—|—|[账号](auth.md#get-well-knownjwksjson)|A|
|`GET /.well-known/openid-configuration`|—|—|[账号](auth.md#get-well-knownopenid-configuration)|A|
|`POST /auth/activate`|—|`activate_code`|[账号](auth.md#找回密码)|A|
|`POST /auth/badges/delete`|—|`id`|[账号](auth.md#徽章)|B|
|`POST /auth/badges/grant`|—|`id`, `target_uid`, `enabled`|[账号](auth.md#徽章)|B|
|`POST /auth/badges/list`|—|—|[账号](auth.md#徽章)|B|
|`POST /auth/badges/save`|—|`id`, `label`, `description`, `color`, `icon`, `auto_roles`|[账号](auth.md#徽章)|B|
|`GET /auth/captcha`|—|—|[账号](auth.md#第三方验证码流程)|A|
|`GET /auth/captcha/page`|—|—|[账号](auth.md#第三方验证码流程)|A|
|`POST /auth/change_auth`|—|`change_uid`\*, `new_auth`\*|[账号](auth.md#个人资料)|A|
|`POST /auth/change_captcha`|—|`change_to`\*, `captcha_provider`, `captcha_site_key`, `captcha_secret`|[账号](auth.md#服务配置接口)|A|
|`POST /auth/change_email`|—|`new_email`\*|[账号](auth.md#第三方验证码流程)|A|
|`POST /auth/change_email_verify`|—|`change_to`\*, `verify_email`\*, `email_password`\*|[账号](auth.md#第三方验证码流程)|A|
|`POST /auth/change_introduction`|—|`new_introduction`\*|[账号](auth.md#个人资料)|A|
|`POST /auth/change_privacy`|—|`show_read_status`, `show_online_status`|[账号](auth.md#查询用户)|A|
|`POST /auth/change_public_email`|—|`public_email`|[账号](auth.md#查询用户)|A|
|`POST /auth/change_pwd`|—|`new_pwd`\*|[账号](auth.md#个人资料)|A|
|`POST /auth/change_rate_limits`|—|`rate_limits`\*|[账号](auth.md#服务配置接口)|A|
|`POST /auth/change_sign`|—|`new_sign`\*|[账号](auth.md#个人资料)|A|
|`POST /auth/devices/list`|—|—|[账号](auth.md#会话和设备)|A|
|`POST /auth/devices/revoke`|—|`device_id`|[账号](auth.md#会话和设备)|A|
|`POST /auth/devices/update_label`|—|`device_id`, `label`|[账号](auth.md#会话和设备)|A|
|`POST /auth/external/bind`|—|`external_token`|[账号](auth.md#post-authexternalbind-绑定外部身份)|A|
|`POST /auth/external/list`|—|—|[账号](auth.md#post-authexternallist-查询已绑定身份)|A|
|`POST /auth/external/login`|—|`external_token`, `device_id`, `device_name`, `platform`, `capabilities`|[账号](auth.md#post-authexternallogin-外部登录)|A|
|`POST /auth/external/unbind`|—|`iss`|[账号](auth.md#post-authexternalunbind-解绑外部身份)|A|
|`POST /auth/forgot_password`|—|`email`|[账号](auth.md#找回密码)|A|
|`POST /auth/login`|—|`uid` 或 `username`（须声明 `login_username_v1`）, `password`\*, `device_id`, `device_name`, `platform`, `capabilities`|[账号](auth.md#登录和刷新)|A|
|`POST /auth/logout`|—|—|[账号](auth.md#会话和设备)|A|
|`POST /auth/manage/ban`|—|`change_uid`\*|[账号](auth.md#管理接口)|A|
|`POST /auth/manage/create`|—|`username`\*, `target_password`\*, `new_auth`, `email`\*, `sign`\*, `introduction`\*|[账号](auth.md#管理接口)|A|
|`POST /auth/manage/delete`|—|`change_uid`\*|[账号](auth.md#管理接口)|A|
|`POST /auth/manage/list`|—|`offset`, `limit`, `query`, `sort`|[账号](auth.md#管理接口)|A|
|`POST /auth/manage/signing_keys/list`|—|—|[账号](auth.md#post-authmanagesigning_keyslist)|A|
|`POST /auth/manage/signing_keys/rotate`|—|`algorithm`, `activate`, `issuer`|[账号](auth.md#post-authmanagesigning_keysrotate)|A|
|`POST /auth/manage/unban`|—|`change_uid`\*|[账号](auth.md#管理接口)|A|
|`POST /auth/manage/update`|—|`change_uid`\*, `new_auth`|[账号](auth.md#管理接口)|A|
|`POST /auth/mention_candidates`|—|`keyword`, `limit`|[账号](auth.md#查询用户)|A|
|`POST /auth/platform/bind`|—|`iss`, `sub`, `identifier`|[账号](auth.md#post-authplatformbind)|A|
|`GET /auth/platform/status`|—|—|[账号](auth.md#get-authplatformstatus)|A|
|`POST /auth/platform/unbind`|—|`iss`, `sub`|[账号](auth.md#post-authplatformunbind)|A|
|`POST /auth/query_self`|—|—|[账号](auth.md#查询用户)|A|
|`POST /auth/refresh`|—|`refresh_token`, `capabilities`|[账号](auth.md#登录和刷新)|A|
|`POST /auth/register`|—|`username`, `captcha_token`, `captcha_stamp`, `captcha_code`, `email`\*|[账号](auth.md#找回密码)|A|
|`POST /auth/resend_activation`|—|—|[账号](auth.md#找回密码)|A|
|`POST /auth/reset_password`|—|`email`, `activate_code`, `new_pwd`|[账号](auth.md#找回密码)|A|
|`POST /auth/server_settings/query`|—|—|[账号](auth.md#服务配置接口)|A|
|`POST /auth/server_settings/update`|—|`server_name`\*, `captcha`\*, `file_last_time`\*, `groups_limit`\*, `single_group_max_people`\*, `default_join_targets`\*, `max_file_size`\*, `max_avatar_size`\*, `user_storage_quota`\*, `max_user_storage_quota`\*, `max_sticker_storage_quota`\*, `max_message_length`\*, `max_request_message_length`\*, `min_group_name_length`\*, `max_group_name_length`\*, `max_sign_length`\*, `max_introduction_length`\*, `max_post_content_length`\*, `min_username_length`\*, `min_password_length`\*, `max_sticker_packs_per_user`\*, `max_stickers_per_pack`\*, `daily_sticker_pack_creation_limit`\*, `max_sticker_size`\*, `smtp_host`\*, `smtp_port`\*, `smtp_use_ssl`\*, `allow_register`\*, `external_auth_url`\*, `platform_auth_enabled`\*, `platform_auth_issuer`\*, `platform_auth_allow_ips`\*, `platform_auth_shared_token`\*, `reverse_proxy_enabled`\*, `proxy_count`\*, `trusted_proxy_cidrs`\*, `transport_encryption_mode`\*, `plaintext_shared_secret`\*, `ws_auth_concurrency`\*, `ws_auth_rate_limit`\*, `ws_auth_fail_rate_limit`\*, `ws_auth_anon_fail_rate_limit`\*, `ws_msg_rate_limit`\*, `ws_hotpath_merged`\*, `hot_cache_ttl_seconds`\*, `jwt_expires_seconds`\*, `jwt_refresh_expires_seconds`\*, `jwt_max_per_user`\*, `file_download_mode`\*, `media_features`\*, `features`\*|[账号](auth.md#服务配置接口)|A|
|`POST /auth/sessions/list`|—|—|[账号](auth.md#会话和设备)|A|
|`POST /auth/sessions/rename`|—|`session_id`, `label`|[账号](auth.md#会话和设备)|A|
|`POST /auth/sessions/revoke`|—|`session_id`|[账号](auth.md#会话和设备)|A|
|`POST /auth/sessions/revoke_all`|—|`target_uid`|[账号](auth.md#会话和设备)|A|
|`POST /auth/tokens/list`|—|—|[账号](auth.md#会话和设备)|A|
|`POST /auth/tokens/revoke`|—|`session_id`, `jti`|[账号](auth.md#会话和设备)|A|
|`GET /auth/uid/<uid>`|—|—|[账号](auth.md#查询用户)|A|
|`GET /auth/uids`|—|—|[账号](auth.md#查询用户)|A|
|`GET /auth/username/<username>`|—|—|[账号](auth.md#查询用户)|A|
|`POST /auth/validate`|—|`envelope_probe`|[账号](auth.md#登录和刷新)|A|

## 公告、工单与处罚

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /announcement/delete_announcement`|announcement|`time_stamp`\*|[公告、工单与处罚](operations.md#公告)|A|
|`POST /announcement/edit_announcement`|announcement|`time_stamp`\*, `content`\*|[公告、工单与处罚](operations.md#公告)|A|
|`GET /announcement/query_all`|—|—|[公告、工单与处罚](operations.md#公告)|A|
|`GET /announcement/query_single/<time_stamp>`|—|—|[公告、工单与处罚](operations.md#公告)|A|
|`POST /announcement/upload_announcement`|announcement|`content`\*|[公告、工单与处罚](operations.md#公告)|A|
|`POST /punishment/create`|—|`target_uid`\*, `kind`, `reason`, `duration_seconds`|[公告、工单与处罚](operations.md#处罚)|A|
|`POST /punishment/list`|—|`target_uid`|[公告、工单与处罚](operations.md#处罚)|A|
|`POST /punishment/revoke`|—|`punishment_id`\*|[公告、工单与处罚](operations.md#处罚)|A|
|`POST /ticket/create`|—|`type`, `title`, `content`, `attachments`, `target_type`, `target_id`, `priority`|[公告、工单与处罚](operations.md#工单)|A|
|`POST /ticket/detail`|—|`ticket_id`\*|[公告、工单与处罚](operations.md#工单)|A|
|`POST /ticket/handle`|—|`ticket_id`\*, `status`, `reply`, `priority`, `assignee_uid`, `clear_assignee`, `attachments`|[公告、工单与处罚](operations.md#工单管理)|A|
|`POST /ticket/list`|—|`offset`, `take`|[公告、工单与处罚](operations.md#工单)|A|
|`POST /ticket/message/send`|—|`ticket_id`\*, `content`, `attachments`|[公告、工单与处罚](operations.md#工单)|A|
|`POST /ticket/my_count`|—|—|[公告、工单与处罚](operations.md#工单)|A|
|`POST /ticket/pending_count`|—|—|[公告、工单与处罚](operations.md#工单管理)|A|
|`POST /ticket/queue`|—|`status`, `scope`, `offset`, `take`, `sort`, `type`, `priority`, `creator_uid`|[公告、工单与处罚](operations.md#工单管理)|A|
|`POST /ticket/staff`|—|—|[公告、工单与处罚](operations.md#工单管理)|A|

## 头像

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`GET /avatar/get_avatar/<typ>/<tid>`|—|—|[头像](avatar.md#public-api)|A|
|`GET /avatar/get_default/<typ>`|—|—|[头像](avatar.md#public-api)|A|
|`GET /avatar/get_logo`|—|—|[头像](avatar.md#public-api)|A|
|`POST /avatar/upload_default_avatar`|files.avatar|`pic`\*, `type`, `asset_type`|[头像](avatar.md#secret-api)|A|
|`POST /avatar/upload_forum_avatar`|files.avatar|`fid`\*, `pic`\*|[头像](avatar.md#secret-api)|A|
|`POST /avatar/upload_group_avatar`|files.avatar|`gid`\*, `pic`\*|[头像](avatar.md#secret-api)|A|
|`POST /avatar/upload_logo`|files.avatar|`pic`\*|[头像](avatar.md#secret-api)|A|
|`POST /avatar/upload_user_avatar`|files.avatar|`pic`\*|[头像](avatar.md#secret-api)|A|
|`POST /profile/snapshot`|—|`capabilities`, `items`|[资料快照](avatar.md#资料快照)|B|

## 消息

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /chat/list`|—|`limit`, `offset`|[消息](message.md#聊天列表)|A|
|`POST /chat/preferences/update`|—|`room_id`, `is_pinned`, `notify_level`, `alias`, `description`|[消息](message.md#聊天室偏好设置)|A|
|`POST /message/edit`|chat.edit_message|`mid`\*, `content`\*|[消息](message.md#编辑消息)|A|
|`POST /message/forward`|chat.forward|`recipient`\*, `client_mid`, `mid`\*|[消息](message.md#单条转发)|B|
|`POST /message/history`|—|`target_uid`, `group_id`, `before_mid`, `after_mid`, `around_mid`, `limit`, `capabilities`|[消息](message.md#历史消息)|A|
|`POST /message/read_receipt`|chat.read_receipt|`room_id`\*, `mid`\*|[消息](message.md#查询已读回执)|A|
|`POST /message/recall`|chat.recall_message|`mid`\*|[消息](message.md#撤回消息)|A|
|`POST /message/recalled_original`|chat.recall_message|`mid`\*|[消息](message.md#查看被撤回消息原文root)|A|
|`POST /message/redirect`|chat.forward|`recipient`\*, `mids`, `client_mid`|[消息](message.md#合并转发)|A|
|`POST /message/send`|—|`recipient`\*, `content`\*, `content_type`, `client_mid`, `quote`, `forwarded`, `duration_ms`, `file_hash`|[消息](message.md#发送消息统一接口)|A|
|`POST /message/sync`|—|`room_id`\*, `last_seq`, `last_mid`, `limit`, `capabilities`|[消息](message.md#增量同步)|A|

## 文件

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /file/admin_force_delete_file`|—|`hash`\*|[文件](file.md#强行删除文件)|A|
|`POST /file/admin_get_all_files`|—|`target_uid`|[文件](file.md#查看所有用户文件)|A|
|`POST /file/admin_get_file_details`|—|`hash`|[文件](file.md#查看文件上传者与引用明细)|B|
|`POST /file/adopt_file`|files.upload|`hash`\*, `file_name`|[文件](file.md#转存文件)|A|
|`POST /file/chunked_upload`|files.upload|`filename`\*, `chunk_index`\*, `chunk_total`\*, `chunk_data`\*, `file_id`, `expected_hash`|[文件](file.md#上传文件)|A|
|`POST /file/delete_file`|—|`hash`\*|[文件](file.md#删除用户文件)|A|
|`POST /file/dereference_file`|—|`hash`\*|[文件](file.md#减少引用)|A|
|`GET /file/get_file/<hashes>`|—|—|[文件](file.md#公开-api)|A|
|`GET /file/get_file_info/<hashes>`|—|—|[文件](file.md#公开-api)|A|
|`POST /file/get_storage_info`|—|—|[文件](file.md#查看存储信息)|A|
|`GET /file/get_thumbnail/<hashes>`|—|—|[文件](file.md#公开-api)|A|
|`POST /file/get_user_files`|—|—|[文件](file.md#查看用户文件)|A|
|`POST /file/instant_upload`|files.upload|`filename`\*, `file_hash`, `hash`|[文件](file.md#秒传)|A|
|`POST /file/upload_file`|files.upload|`filename`\*, `file_b64`\*|[文件](file.md#上传文件)|A|

## 论坛

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /forum/add_member`|forum_ops.moderate|`fid`\*, `target_uid`\*, `role`|[论坛](forum.md#论坛成员)|A|
|`POST /forum/approve_forum`|forum_ops.moderate|`qid`\*|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/change_member_role`|forum_ops.moderate|`fid`\*, `target_uid`\*, `new_role`\*|[论坛](forum.md#论坛成员)|A|
|`POST /forum/comment`|forum_ops.comment|`fid`\*, `pid`\*, `comment`\*|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/create_forum`|forum_ops.create|`forum_name`\*, `introduction`\*, `request_id`|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/edit_forum`|forum_ops.moderate|`fid`\*, `forum_name`, `introduction`|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`GET /forum/get_all_comments/<fid>/<pid>`|—|—|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/get_approving_forum_list`|forum_ops.moderate|—|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`GET /forum/get_forum_list`|—|—|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`GET /forum/get_post/<fid>/<pid>`|—|—|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`GET /forum/get_post_list/<fid>`|—|—|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/join`|forum|`fid`\*|[论坛](forum.md#论坛成员)|A|
|`POST /forum/leave`|forum|`fid`\*|[论坛](forum.md#论坛成员)|A|
|`POST /forum/members`|forum|`fid`\*|[论坛](forum.md#论坛成员)|A|
|`POST /forum/my_memberships`|forum|—|[论坛](forum.md#论坛成员)|A|
|`POST /forum/pin_post`|forum_ops.moderate|`fid`\*, `pid`\*|[论坛](forum.md#置顶帖子)|A|
|`POST /forum/reject_forum`|forum_ops.moderate|`qid`\*, `reason`|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/remove_comment`|forum_ops.moderate|`fid`\*, `pid`\*, `send_time`\*|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/remove_forum`|forum_ops.moderate|`fid`\*|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/remove_member`|forum_ops.moderate|`fid`\*, `target_uid`\*|[论坛](forum.md#论坛成员)|A|
|`POST /forum/remove_post`|forum_ops.moderate|`fid`\*, `pid`\*|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`GET /forum/search`|—|—|[论坛](forum.md#搜索)|A|
|`POST /forum/send_post`|forum_ops.post|`fid`\*, `title`\*, `content`\*, `attachments`, `attachment_hashes`|[论坛](forum.md#touchfish-v5-api-文档论坛相关部分)|A|
|`POST /forum/unpin_post`|forum_ops.moderate|`fid`\*|[论坛](forum.md#置顶帖子)|A|

## 好友

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /friend/add_friend`|chat.friend_request|`added`\*, `req_word`|[好友](friend.md#secret-api)|A|
|`POST /friend/block`|friend.block|`target`|[好友](friend.md#secret-api)|A|
|`POST /friend/blocked`|friend.block|—|[好友](friend.md#secret-api)|A|
|`POST /friend/deal_ship`|—|`dealt`\*, `stat`\*|[好友](friend.md#secret-api)|A|
|`POST /friend/list`|—|—|[好友](friend.md#secret-api)|A|
|`POST /friend/presence`|presence|`uids`|[好友](friend.md#secret-api)|A|
|`POST /friend/relationship`|—|`target`\*|[好友](friend.md#secret-api)|A|
|`POST /friend/requests`|—|—|[好友](friend.md#secret-api)|A|
|`POST /friend/unblock`|friend.block|`target`|[好友](friend.md#secret-api)|A|

## 主文档

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`GET /get_rsa_pub`|—|—|[主文档](main.md#文档约定)|A|

## 群聊

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /group/add_admin`|chat.group_manage|`gid`\*, `added`\*|[群聊](group.md#添加管理员)|A|
|`POST /group/add_essence`|chat.group_manage|`gid`\*, `mid`\*|[群聊](group.md#添加群精华)|A|
|`POST /group/create_group`|chat.group_create|`groupname`\*, `introduction`, `enter_hint`, `allow_direct_join`, `require_review`, `join_policy`, `searchable`|[群聊](group.md#创建群聊)|A|
|`POST /group/delete_group`|chat.group_manage|`gid`\*|[群聊](group.md#解散群聊)|A|
|`GET /group/group_info/<gid>`|—|—|[群聊](group.md#查询群信息)|A|
|`POST /group/handle_join_request`|chat.group_join|`rid`\*, `approved`|[群聊](group.md#处理入群申请)|A|
|`POST /group/invite`|chat.group_join|`gid`\*, `invited_uid`\*, `message`|[群聊](group.md#邀请入群)|A|
|`POST /group/join`|chat.group_join|`gid`\*, `message`|[群聊](group.md#入群申请)|A|
|`POST /group/join_requests`|chat.group_join|`gid`\*|[群聊](group.md#查看入群申请)|A|
|`POST /group/leave`|—|`gid`\*|[群聊](group.md#退出群聊)|A|
|`POST /group/members`|—|`gid`\*|[群聊](group.md#查看群成员)|A|
|`POST /group/pin_message`|chat.group_manage|`gid`\*, `mid`\*|[群聊](group.md#置顶消息)|A|
|`POST /group/pinned_messages`|—|`gid`\*|[群聊](group.md#查看置顶消息列表)|A|
|`POST /group/query_essence`|—|`gid`\*|[群聊](group.md#查询群精华消息)|A|
|`POST /group/remove_admin`|chat.group_manage|`gid`\*, `removed`\*|[群聊](group.md#移除管理员)|A|
|`POST /group/remove_essence`|chat.group_manage|`gid`\*, `mid`\*|[群聊](group.md#移除群精华)|A|
|`POST /group/remove_member`|chat.group_manage|`gid`\*, `removed`\*|[群聊](group.md#移除成员)|A|
|`POST /group/set_nickname`|chat.group_chat|`gid`\*, `target_uid`, `nickname`|[群聊](group.md#修改群昵称)|B|
|`POST /group/settings`|—|`gid`\*|[群聊](group.md#群设置查看)|A|
|`POST /group/transfer_owner`|chat.group_manage|`gid`\*, `new_owner`\*|[群聊](group.md#转让群主)|A|
|`POST /group/unpin_message`|chat.group_manage|`gid`\*, `pin_id`\*|[群聊](group.md#取消置顶消息)|A|
|`POST /group/update_settings`|chat.group_manage|`gid`\*|[群聊](group.md#群设置更新)|A|

## 搜索

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`GET /group/groupname_search/<groupname>`|—|—|[搜索](search.md#兼容说明)|A|
|`POST /group/preview`|—|`gid`\*|[搜索](search.md#touchfish-v5-api-文档搜索)|A|
|`POST /group/search`|search.group|`keyword`, `limit`, `offset`|[搜索](search.md#touchfish-v5-api-文档搜索)|A|
|`POST /message/search`|search.message|`target_uid`, `group_id`, `before_mid`, `keyword`, `limit`|[搜索](search.md#会话内消息搜索)|A|
|`POST /user/search`|search.user|`keyword`, `limit`|[搜索](search.md#touchfish-v5-api-文档搜索)|A|

## 服务器信息

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`GET /info`|—|—|[服务器信息](info.md#touchfish-v5-api-文档信息相关部分)|A|

## 通知

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /notification/delete_all`|—|—|[通知](notification.md#secret-api)|A|
|`POST /notification/delete_before`|—|`time_stamp`\*|[通知](notification.md#secret-api)|A|
|`POST /notification/delete_ids`|—|`ids`|[通知](notification.md#secret-api)|A|
|`POST /notification/list`|—|`offset`, `take`|[通知](notification.md#secret-api)|A|
|`POST /notification/mark_all_read`|—|—|[通知](notification.md#secret-api)|A|
|`POST /notification/mark_read`|—|`time_stamp`, `ids`|[通知](notification.md#secret-api)|A|
|`POST /notification/query_after`|—|`time_stamp`|[通知](notification.md#secret-api)|A|
|`POST /notification/query_all`|—|`limit`, `offset`|[通知](notification.md#secret-api)|A|
|`POST /notification/query_before`|—|`time_stamp`\*, `limit`|[通知](notification.md#secret-api)|A|
|`POST /notification/unread_count`|—|—|[通知](notification.md#secret-api)|A|

## 表情包

| 方法和路径 | 功能开关 | 请求字段 | 说明 | 版本 |
|---|---|---|---|---|
|`POST /sticker/created`|sticker|—|[表情包](sticker.md#表情包-api)|A|
|`GET /sticker/get/<hashes>`|—|—|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/item/create`|sticker_ops.create|`pack_id`, `file_hash`, `slug`, `name`, `size`, `mode`|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/item/delete`|sticker_ops.create|`pack_id`, `sticker_id`|[表情包](sticker.md#管理表情包)|A|
|`POST /sticker/item/reorder`|sticker_ops.create|`pack_id`, `sticker_ids`|[表情包](sticker.md#管理表情包)|A|
|`GET /sticker/lookup/<identifier>`|—|—|[表情包](sticker.md#表情包-api)|A|
|`GET /sticker/market`|—|—|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/mine`|sticker|—|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/ownership`|sticker_ops.create|`pack_id`, `owned`|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/ownership/reorder`|sticker_ops.create|`pack_ids`|[表情包](sticker.md#表情包-api)|A|
|`GET /sticker/pack/<pack_id>`|—|—|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/pack/create`|sticker_ops.create|`name`, `prefix`, `description`|[表情包](sticker.md#表情包-api)|A|
|`POST /sticker/pack/delete`|sticker_ops.create|`pack_id`|[表情包](sticker.md#管理表情包)|A|
|`POST /sticker/pack/update`|sticker_ops.create|`pack_id`, `name`, `prefix`, `description`|[表情包](sticker.md#管理表情包)|A|
|`POST /sticker/upload`|sticker_ops.upload|`filename`\*, `file_b64`\*|[表情包](sticker.md#上传表情文件)|A|

## WebSocket

C 表示客户端，S 表示服务端。下表列出外层 `type`，通知中的 `event` 不是单独的指令。

| 帧 | 方向 | 说明 | 版本 |
|---|---|---|---|
|`WS AUTH.FAILED`|S → C|[通知](notification.md#登录)|A|
|`WS AUTH.LOGIN`|C → S|[通知](notification.md#登录)|A|
|`WS AUTH.LOGIN_SUCCEEDED`|S → C|[通知](notification.md#登录)|A|
|`WS USER.PROFILE_UPDATED`|S → C|[通知](notification.md#资料变更提示)|B|
|`WS GROUP.PROFILE_UPDATED`|S → C|[通知](notification.md#资料变更提示)|B|
|`WS FORUM.PROFILE_UPDATED`|S → C|[通知](notification.md#资料变更提示)|B|
|`WS ASSET.UPDATED`|S → C|[通知](notification.md#资料变更提示)|B|
|`WS FILE.MEDIA_READY`|S → C|[文件](file.md#媒体元数据与缩略图)|A|
|`WS badges_changed`|S → C|[通知](notification.md#哪些推送可以补回来)|B|
|`WS MESSAGE.EDITED`|S → C|[消息](message.md#编辑消息)|A|
|`WS MESSAGE.NEW`|S → C|[消息](message.md#接收消息推送)|A|
|`WS MESSAGE.RECALLED`|S → C|[消息](message.md#消息撤回推送)|A|
|`WS NOTIFICATION.EPHEMERAL`|S → C|[通知](notification.md#瞬时通知notificationephemeral)|A|
|`WS NOTIFICATION.NEW`|S → C|[通知](notification.md#接收实时通知)|A|
|`WS PREFERENCES.UPDATED`|S → C|[通知](notification.md#哪些推送可以补回来)|A|
|`WS PRIVACY.UPDATED`|S → C|[通知](notification.md#哪些推送可以补回来)|A|
|`WS REQ.PLAIN_TRANSPORT`|C → S|[通知](notification.md#登录)|A|
|`WS REQ.UPDATE_AES_KEY`|C → S|[通知](notification.md#v2-握手与帧格式推荐)|A|
|`WS REQ.UPDATE_AES_KEY_V2`|C → S|[通知](notification.md#v2-握手与帧格式推荐)|B|
|`WS REQ.WS_CHALLENGE`|C → S|[通知](notification.md#v2-握手与帧格式推荐)|B|
|`WS WS.CHALLENGE`|S → C|[通知](notification.md#v2-握手与帧格式推荐)|B|
|`WS call.ack`|S → C|[通知](notification.md#通话信令)|A|
|`WS call.answer`|双向|[通知](notification.md#通话信令)|A|
|`WS call.hangup`|双向|[通知](notification.md#通话信令)|A|
|`WS call.ice`|双向|[通知](notification.md#通话信令)|A|
|`WS call.invite`|双向|[通知](notification.md#通话信令)|A|
|`WS message.ack`|S → C|[消息](message.md#发送确认ack)|A|
|`WS message.file`|C → S|[消息](message.md#发送文件消息websocket)|A|
|`WS message.plain`|C → S|[消息](message.md#发送文本消息websocket)|A|
|`WS message.read`|双向|[消息](message.md#已读回执)|A|
|`WS message.read_receipt`|S → C|[消息](message.md#已读回执)|A|
|`WS presence.update`|S → C|[通知](notification.md#哪些推送可以补回来)|A|
|`WS typing.start`|双向|[消息](message.md#输入状态)|A|
|`WS typing.stop`|双向|[消息](message.md#输入状态)|A|
|`WS PING`|C → S|[通知](notification.md#心跳ping--pong)|A|
|`WS PONG`|S → C|[通知](notification.md#心跳ping--pong)|A|

