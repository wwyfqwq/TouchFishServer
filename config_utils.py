import re


DEFAULT_MIN_PASSWORD_LENGTH = 8


def password_allowed(password, cfg):
    minimum = int(cfg.get("min_password_length", DEFAULT_MIN_PASSWORD_LENGTH))
    return isinstance(password, str) and len(password) >= max(1, minimum)


# 服务器功能开关
FEATURE_DEFAULTS = {
    "chat": {
        "private_chat": True,
        "group_chat": True,
        "group_create": True,
        # 入群申请 / 受邀入群
        "group_join": True,
        # 群设置、管理员、精华、置顶、踢人、转让、解散
        "group_manage": True,
        # 历史键，暂时不管了
        "friend_request": True,
        "read_receipt": True,
        "edit_message": True,
        # 撤回
        "recall_message": True,
        # 转发：合并转发 / 单条转发
        "forward": True,
    },
    "friend": {
        # 拉黑 / 取消拉黑 / 黑名单列表
        "block": True,
    },
    "presence": True,
    "forum": True,
    "forum_ops": {
        "create": True,
        "post": True,
        "comment": True,
        # 删版块/删帖/删评论/审核/置顶/成员管理
        "moderate": True,
    },
    "sticker": True,
    "sticker_ops": {
        # 新建/改名/删除/排序贴图包与贴图
        "create": True,
        # 上传贴图图片本体
        "upload": True,
    },
    "announcement": True,
    "tickets": {
        "report": True,
        "consult": True,
        "appeal": True,
    },
    "files": {
        # 上传/秒传/分片/认领文件
        "upload": True,
        # 用户、群、版块、默认头像与站点 Logo
        "avatar": True,
    },
    "search": {
        "message": True,
        "user": True,
        "group": True,
    },
}


def _feature_default(key):
    """按点分路径取默认值"""
    node = FEATURE_DEFAULTS
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node if isinstance(node, bool) else None


def _spec(key, section, parent=None):
    """
    构造开关元数据
    """
    default = _feature_default(key)
    if default is None:
        raise ValueError("feature spec refers to unknown key: {}".format(key))
    item = {"key": key, "section": section, "default": default}
    if parent:
        item["parent"] = parent
    return item


# 开关元数据
FEATURE_SPEC = [
    _spec("chat.private_chat", "chat"),
    _spec("chat.group_chat", "chat"),
    _spec("chat.group_create", "chat"),
    _spec("chat.group_join", "chat", parent="chat.group_chat"),
    _spec("chat.group_manage", "chat", parent="chat.group_chat"),
    _spec("chat.edit_message", "chat"),
    _spec("chat.recall_message", "chat"),
    _spec("chat.forward", "chat"),
    _spec("chat.read_receipt", "chat"),
    _spec("chat.friend_request", "friend"),
    _spec("friend.block", "friend"),
    _spec("presence", "presence"),
    _spec("forum", "forum"),
    _spec("forum_ops.create", "forum", parent="forum"),
    _spec("forum_ops.post", "forum", parent="forum"),
    _spec("forum_ops.comment", "forum", parent="forum"),
    _spec("forum_ops.moderate", "forum", parent="forum"),
    _spec("sticker", "sticker"),
    _spec("sticker_ops.create", "sticker", parent="sticker"),
    _spec("sticker_ops.upload", "sticker", parent="sticker"),
    _spec("announcement", "announcement"),
    _spec("tickets.report", "tickets"),
    _spec("tickets.consult", "tickets"),
    _spec("tickets.appeal", "tickets"),
    _spec("files.upload", "files"),
    _spec("files.avatar", "files"),
    _spec("search.message", "search"),
    _spec("search.user", "search"),
    _spec("search.group", "search"),
]

# 父开关索引
FEATURE_PARENTS = {
    item["key"]: item["parent"] for item in FEATURE_SPEC if item.get("parent")
}


def feature_spec():
    """下发用元数据副本"""
    return [dict(item) for item in FEATURE_SPEC]


def _merge_defaults(defaults, raw):
    """把用户配置按默认树深合并"""
    if not isinstance(defaults, dict):
        return raw if isinstance(raw, bool) else defaults
    raw = raw if isinstance(raw, dict) else {}
    merged = {}
    for key, default in defaults.items():
        merged[key] = _merge_defaults(default, raw.get(key))
    return merged


def get_features(cfg) -> dict:
    """
    读取功能开关并与默认值深合并
    """
    raw = cfg.get("features") if isinstance(cfg, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    return _merge_defaults(FEATURE_DEFAULTS, raw)


def _read_feature(cfg, key):
    """按点分路径读显式值"""
    node = cfg.get("features") if isinstance(cfg, dict) else None
    for part in key.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node if isinstance(node, bool) else None


def feature_gate(cfg, *path) -> bool:
    """
    按路径读取功能开关，并向上检查父开关
    """
    key = ".".join(str(part) for part in path)
    default = _feature_default(key)
    if default is None:
        return True
    cursor = key
    seen = set()
    explicit_leaf = None
    while cursor and cursor not in seen:
        seen.add(cursor)
        value = _read_feature(cfg, cursor)
        if value is False:
            return False
        if cursor == key:
            explicit_leaf = value
        cursor = FEATURE_PARENTS.get(cursor)
    return default if explicit_leaf is None else explicit_leaf


def merge_features(current, incoming) -> dict:
    """
    把客户端提交的 features 深合并进当前值
    """
    if not isinstance(incoming, dict):
        raise ValueError("features must be an object")
    merged = get_features({"features": current})

    def apply(target, defaults, payload, prefix):
        for key, value in payload.items():
            if not isinstance(defaults, dict) or key not in defaults:
                raise ValueError("unknown feature key: {}".format(prefix + key))
            default = defaults[key]
            if isinstance(default, dict):
                if not isinstance(value, dict):
                    raise ValueError("feature group must be an object: {}".format(prefix + key))
                apply(target.setdefault(key, {}), default, value, prefix + key + ".")
            else:
                if not isinstance(value, bool):
                    raise ValueError("feature value must be boolean: {}".format(prefix + key))
                target[key] = value

    apply(merged, FEATURE_DEFAULTS, incoming, "")
    return merged


# 服务器可配置项
# type: str / int / bool / enum
# enum 附带 options
SETTINGS_SPEC = [
    {"key": "server_name", "type": "str", "default": "TouchFish", "category": "general"},
    {"key": "media_features", "type": "bool", "default": True, "category": "general"},
    {"key": "legacy_auth_enabled", "type": "bool", "default": True, "category": "security"},
    {"key": "jwt_expires_seconds", "type": "int", "min": 60, "default": 3600, "category": "security"},
    {"key": "jwt_refresh_expires_seconds", "type": "int", "min": 60, "default": 604800, "category": "security"},
    {"key": "jwt_max_per_user", "type": "int", "min": 0, "allow_unlimited": True, "default": 5, "category": "security"},
    {"key": "captcha", "type": "bool", "default": False, "category": "security"},
    {"key": "file_last_time", "type": "int", "min": 0, "default": 72, "category": "storage"},
    {"key": "file_ref_last_time", "type": "int", "min": 0, "allow_unlimited": True, "default": -1, "category": "storage"},
    {"key": "max_file_size", "type": "int", "min": 0, "allow_unlimited": True, "default": -1, "category": "storage"},
    {"key": "max_avatar_size", "type": "int", "min": 0, "allow_unlimited": True, "default": -1, "category": "storage"},
    {"key": "user_storage_quota", "type": "int", "min": 0, "allow_unlimited": True, "default": -1, "category": "storage"},
    {"key": "max_user_storage_quota", "type": "int", "min": 0, "allow_unlimited": True, "default": 73400320, "category": "storage"},
    {"key": "max_sticker_storage_quota", "type": "int", "min": 0, "allow_unlimited": True, "default": 31457280, "category": "storage"},
    {"key": "file_download_mode", "type": "enum", "options": ["redirect", "proxy"], "default": "redirect", "category": "storage"},
    {"key": "max_message_length", "type": "int", "min": 1, "default": 10000, "category": "limits"},
    {"key": "max_request_message_length", "type": "int", "min": 1, "default": 200, "category": "limits"},
    {"key": "min_search_length", "type": "int", "min": 1, "default": 2, "category": "limits"},
    {"key": "min_group_name_length", "type": "int", "min": 1, "default": 1, "category": "limits"},
    {"key": "max_group_name_length", "type": "int", "min": 1, "default": 50, "category": "limits"},
    {"key": "min_username_length", "type": "int", "min": 4, "default": 4, "category": "limits"},
    {"key": "min_password_length", "type": "int", "min": 1, "default": DEFAULT_MIN_PASSWORD_LENGTH, "category": "limits"},
    {"key": "max_sign_length", "type": "int", "min": 1, "allow_unlimited": True, "default": 100, "category": "limits"},
    {"key": "max_introduction_length", "type": "int", "min": 1, "allow_unlimited": True, "default": 500, "category": "limits"},
    {"key": "max_post_content_length", "type": "int", "min": 1, "allow_unlimited": True, "default": 20000, "category": "limits"},
    {"key": "groups_limit", "type": "int", "min": 1, "allow_unlimited": True, "default": 30, "category": "groups"},
    {"key": "single_group_max_people", "type": "int", "min": 1, "allow_unlimited": True, "default": 200, "category": "groups"},
    {"key": "max_sticker_packs_per_user", "type": "int", "min": 1, "allow_unlimited": True, "default": 24, "category": "sticker"},
    {"key": "max_stickers_per_pack", "type": "int", "min": 1, "allow_unlimited": True, "default": 24, "category": "sticker"},
    {"key": "daily_sticker_pack_creation_limit", "type": "int", "min": 1, "allow_unlimited": True, "default": -1, "category": "sticker"},
    {"key": "max_sticker_size", "type": "int", "min": 1, "allow_unlimited": True, "default": 1048576, "category": "sticker"},
    {"key": "smtp_host", "type": "str", "default": "", "category": "smtp"},
    {"key": "smtp_port", "type": "int", "min": 1, "default": 465, "category": "smtp"},
    {"key": "smtp_use_ssl", "type": "bool", "default": True, "category": "smtp"},
    {"key": "reverse_proxy_enabled", "type": "bool", "default": False, "category": "network"},
    {"key": "proxy_count", "type": "int", "min": 0, "default": 1, "category": "network"},
    {"key": "trusted_proxy_cidrs", "type": "str", "default": "127.0.0.1/32,::1/128", "category": "network"},
    {"key": "transport_encryption_mode", "type": "enum", "options": ["required", "optional"], "default": "required", "category": "security"},
    {"key": "ws_auth_concurrency", "type": "int", "min": 1, "default": 16, "category": "limits"},
    {"key": "ws_auth_rate_limit", "type": "int", "min": 0, "allow_unlimited": True, "default": 60, "category": "limits"},
    {"key": "ws_auth_fail_rate_limit", "type": "int", "min": 0, "allow_unlimited": True, "default": 10, "category": "limits"},
    {"key": "ws_auth_anon_fail_rate_limit", "type": "int", "min": 0, "allow_unlimited": True, "default": 30, "category": "limits"},
    {"key": "ws_msg_rate_limit", "type": "int", "min": 0, "allow_unlimited": True, "default": 10, "category": "limits"},
    {"key": "ws_hotpath_merged", "type": "bool", "default": True, "category": "general"},
    {"key": "hot_cache_ttl_seconds", "type": "int", "min": 0, "allow_unlimited": True, "default": 30, "category": "general"},
    {"key": "allow_register", "type": "bool", "default": True, "category": "security"},
    {"key": "external_auth_url", "type": "str", "default": "", "category": "security"},
    {"key": "platform_auth_enabled", "type": "bool", "default": False, "category": "security"},
    {"key": "platform_auth_issuer", "type": "str", "default": "", "category": "security"},
    {"key": "platform_auth_allow_ips", "type": "str", "default": "127.0.0.1,::1", "category": "security"},
    {"key": "platform_auth_shared_token", "type": "str", "default": "", "category": "security"},
    {"key": "features", "type": "object", "default": FEATURE_DEFAULTS, "category": "features"},
]


def normalize_default_join_targets(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.replace(',', ' ').split()
    if not isinstance(raw, list):
        raise ValueError("default_join_targets must be a list")
    targets = []
    for value in raw:
        target = str(value).strip().upper()
        if not re.fullmatch(r"[UG][1-9][0-9]*", target):
            raise ValueError("invalid default join target")
        if target not in targets:
            targets.append(target)
    return targets
