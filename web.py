from flask import Flask, send_file, redirect, request as flask_request, g as flask_g
from flask import render_template_string, Response
from werkzeug.middleware.proxy_fix import ProxyFix
from proxy_trust import (
    DEFAULT_TRUSTED_PROXY_CIDRS,
    is_plaintext_allowed,
    parse_trusted_proxy_cidrs,
    resolve_forwarded_ip,
    ip_in_networks,
)
import functools
import json
import register_tool
import captcha_service
import base64
import binascii
from collections import OrderedDict, deque
from functools import lru_cache
import os
import secrets
import hmac
import ipaddress
import re
from db import *
from db import badges
from db.group import JOIN_POLICIES, MAX_GROUP_NICKNAME_LENGTH, can_edit_nickname
from db.sticker import StickerQuotaExceeded
from db.punishments import PUNISHMENT_KINDS
from db.user import (
    USERS_COL_PUBLIC_EMAIL,
    USERS_COL_SHOW_READ_STATUS,
    USERS_COL_SHOW_ONLINE_STATUS,
)
import avatar
import profile_sync
import notification_locks
import file

import announcements
import jwt_tool
import jwt_keys
from crypto import generate_rsa_keys, return_app_route, open_http, seal_http
from rate_limiter import RateLimiter, parse_limits
from mention_utils import resolve_mentioned_uids, should_alert
import time
import threading
from config_utils import (
    get_features,
    normalize_default_join_targets,
    feature_gate,
    feature_spec,
    merge_features,
    SETTINGS_SPEC,
)
from config_utils import DEFAULT_MIN_PASSWORD_LENGTH, password_allowed
from json_store import read_json, update_json
from datetime import datetime
from file_types import IMAGE_TYPES, detect_file_type, is_valid_file_hash, mime_from_name
import oss_proxy
import oss_store
import external_auth_providers
from sync_limits import SYNC_MAX_LIMIT, parse_sync_missing_sequences
from error_codes import legacy_bool_text

def bool_res() -> tuple:
    return (legacy_bool_text(False), legacy_bool_text(True))

# 工单类型
TICKET_TYPE_LABELS = {"report": "举报", "consult": "咨询", "appeal": "申诉"}

# 端点级内存限流：按 (uid, bucket) 计数，各端点各占一个桶
_rate_limit_lock = threading.Lock()
_rate_limit_hits: dict = {}

def check_rate_limit(uid, bucket: str, max_per_window: int,
                     window: float = 10.0) -> bool:
    """按 (uid, bucket) 限流
    """
    if max_per_window <= 0:
        return False
    with _rate_limit_lock:
        now = time.monotonic()
        cutoff = now - window
        # Each endpoint uses a fixed window. Accepted timestamps also order the
        # users by their last activity, so expired entries form a prefix.
        users = _rate_limit_hits.get(bucket)
        if users is None:
            users = _rate_limit_hits[bucket] = OrderedDict()
        while users and next(iter(users.values()))[-1] <= cutoff:
            users.popitem(last=False)
        hits = users.get(uid)
        if hits is None:
            hits = users[uid] = deque()
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= max_per_window:
            return False
        hits.append(now)
        users.move_to_end(uid)
        return True

def check_search_rate(uid, max_per_window: int = 20, window: float = 10.0) -> bool:
    """搜索端点 不准你乱搜"""
    return check_rate_limit(uid, "search", max_per_window, window)

# 配额检查 + 写入必须原子：否则两个并发上传都读到旧用量，双双通过。
# 用按 uid 分条的锁，避免所有用户共用一个全局锁。
_QUOTA_LOCK_STRIPES = 64
_quota_locks = [threading.Lock() for _ in range(_QUOTA_LOCK_STRIPES)]


def quota_lock(uid):
    try:
        index = int(uid) % _QUOTA_LOCK_STRIPES
    except (TypeError, ValueError):
        index = 0
    return _quota_locks[index]

# 单条 SQL 的占位符数量有上限（SQLite 默认 32766），公告又是按全量用户扇出的；
# 不分批的话 `IN (...)` 直接抛错，异常被副作用包装吞掉 —— 一条通知都发不出去。
NOTIFY_BATCH_SIZE = 500


def normalize_notification_targets(target_uids):
    """去重 + 排序 + 丢掉无法转成 int 的项（bool 不是 uid）。"""
    unique = set()
    for value in target_uids:
        if isinstance(value, bool):
            continue
        try:
            unique.add(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(unique)


def notification_batches(uids, size: int = NOTIFY_BATCH_SIZE):
    """把规范化后的 uid 列表按批切开，每批一条 IN 查询 + 一个事务。"""
    for start in range(0, len(uids), size):
        yield uids[start:start + size]


def normalize_search_request(keyword, min_len, limit, offset=0):
    """归一化搜索请求"""
    keyword = str(keyword or "").strip()
    if min_len > 0 and len(keyword) < min_len:
        return keyword, 0, 0, "search_keyword_too_short"
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 20))
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    offset = max(0, offset)
    return keyword, limit, offset, None

# 陈年老 bug 没注意到，tf.xin 上早就修了
FILE_CACHE_MAX_AGE = 365 * 24 * 3600

# max_file_size 未配置（-1）时请求体的兜底上限：大文件请走 /file/chunked_upload
DEFAULT_MAX_UPLOAD_BYTES = 64 * 1024 * 1024

# secret 接口的请求体是「两层 base64」：正文里的 file_b64 是第一层（4/3），
# 整个 JSON 又被 AES 加密后再 base64（第二层，再 4/3），合计 16/9。
# 只按 4/3 估算会在大文件上误判超限（413 Payload Too Large）。
SECRET_ENVELOPE_RATIO = 16 / 9
# JSON 信封 / RSA 字段 / PKCS7 填充 / 文件名的余量
REQUEST_BODY_MARGIN = 2 * 1024 * 1024


def _positive_int(value):
    """把配置值收成正整数；-1（不限制）/ 缺失 / 非法值返回 None。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def request_body_limit(cfg):
    """单个请求的请求体上限。
    """
    override = cfg.get("max_request_body_size")
    if isinstance(override, int) and not isinstance(override, bool) and override > 0:
        return override
    # max_file_size 为 -1（不限制）时按兜底值算：大文件请走分块上传
    payloads = [
        _positive_int(cfg.get("max_file_size")) or DEFAULT_MAX_UPLOAD_BYTES,
        file.MAX_CHUNK_SIZE,
    ]
    for key in ("max_sticker_size", "max_avatar_size"):
        value = _positive_int(cfg.get(key))
        if value is not None:
            payloads.append(value)
    return int(max(payloads) * SECRET_ENVELOPE_RATIO) + REQUEST_BODY_MARGIN


def can_recall_message(operator_uid : int, operator_auth : str, message : dict,
                       group_role : int = 0) -> bool:
    if message["sender_uid"] == operator_uid:
        return True
    if message["group_id"] is not None:
        return operator_auth in {"admin", "root"} or group_role >= 1
    return operator_auth in {"admin", "root"}


def public_email_visible(row) -> bool:
    """仅在用户资料允许时对外展示邮箱。"""
    index = USERS_COL_PUBLIC_EMAIL
    return len(row) > index and bool(row[index])


def show_read_status_visible(row) -> bool:
    """users 表 show_read_status 列（位序见 db.user.USERS_COL_*），没有就是展示！"""
    index = USERS_COL_SHOW_READ_STATUS
    value = row[index] if len(row) > index else 1
    return value is None or bool(value)


def show_online_status_visible(row) -> bool:
    """users 表 show_online_status 列（位序见 db.user.USERS_COL_*），没有就是展示！"""
    index = USERS_COL_SHOW_ONLINE_STATUS
    value = row[index] if len(row) > index else 1
    return value is None or bool(value)

def main(port_api : int, port_tcp : int, pub_pem, pri, ImgCaptcha, user_cursor, forum_cursor, file_cursor, notification_cursor, messages_cursor, group_cursor, instant_contact, sticker_cursor=None, jwt_secret=None, jwt_key_store=None, tickets_cursor=None, punishments_cursor=None):
    """
    pri 是 cryptography 库的私钥对象
    pub_pem 是二进制 pem 文件路径
    ImgCaptcha 是 captcha.ImageCaptcha 对象
    ~_cursor 表示 db.tool.Db 对象
    jwt_secret 是 HS256 JWT 签名密钥（不传时自动加载/生成）
    jwt_key_store 是本服非对称签名密钥环（不传时自动创建）
    """
    app = Flask(__name__)
    jwt_secret = jwt_tool.load_secret(port_api) if jwt_secret is None else jwt_secret
    if jwt_key_store is None:
        jwt_key_store = jwt_keys.KeyStore("res/{}/secret".format(port_api))

    def resolve_auth(content):
        """
        加密请求解密后的身份解析（仅接受本服会话 access token）。
        返回 (ok, result)：
          ok=True: result = identity dict 或 None（未携带认证信息）
          ok=False: result = 错误响应 dict
        身份解析成功后设置 flask.g.auth_identity。
        """
        token = content.get("token")
        if not token:
            return True, None
        # 本服签发 token：HS* 用 jwt_secret，非对称用密钥环（按 kid 选钥）
        payload = jwt_tool.verify_local_token(jwt_secret, token, jwt_key_store)
        if payload is None:
            return False, {"error": "token_expired"}
        try:
            uid = int(payload.get("sub"))
        except (TypeError, ValueError):
            return False, {"error": "token_expired"}
        jti = payload.get("jti")
        sid = payload.get("sid")
        # 无 jti / sid 的旧版 JWT 不再接受
        if not jti or not sid:
            return False, {"error": "token_expired"}
        # 一条 JOIN 同时校验 token 登记 / 会话状态 / 用户存在 / auth_version
        row = user_cursor.resolve_session_identity(uid, jti, sid)
        if row is None:
            # 会话可能不是过期
            ended = (user_cursor.session_end_reason(sid, uid)
                     if user_cursor is not None else None)
            if ended == "session_limit":
                return False, {"error": "session_replaced"}
            if ended == "device_management":
                return False, {"error": "session_revoked"}
            if ended == "admin_revoke":
                return False, {"error": "session_terminated"}
            return False, {"error": "token_expired"}
        auth_version = int(row[1])
        if int(payload.get("av", -1)) != auth_version:
            return False, {"error": "token_expired"}
        identity = {
            "uid": uid,
            "stat": row[0],
            "auth_version": auth_version,
            "jti": jti,
            "sid": sid,
        }
        flask_g.auth_identity = identity
        return True, identity

    def verify_user(uid, pwd=None):
        """请求已通过会话 access token 解析 & uid 与 token 主体一致。"""
        identity = flask_g.get("auth_identity")
        if identity is None:
            return False
        try:
            return int(identity.get("uid", -1)) == int(uid)
        except (TypeError, ValueError):
            return False

    def verify_password_strict(uid, pwd):
        """
        敏感操作的重认证
        """
        if not isinstance(pwd, str) or not pwd:
            return False
        try:
            return user_cursor.verify_user(uid, pwd)
        except Exception:
            return False

    @app.after_request
    def allow_cross_origin_requests(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = flask_request.headers.get(
            "Access-Control-Request-Headers", "Content-Type, Authorization"
        )
        return response

    def _is_http_plaintext_allowed(req):
        cfg = read_config()
        peer_ip = req.environ.get("tf.peer_ip") or req.remote_addr
        return is_plaintext_allowed(peer_ip, req.headers, cfg)

    replay_db = f'res/{port_api}/http_replay.sqlite3'
    _route_api = return_app_route(
        app, pri, resolve_auth, replay_db=replay_db,
        feature_checker=lambda path: feature_gate(read_config(), *path),
        plaintext_checker=_is_http_plaintext_allowed)

    def api(*args, **kwargs):
        """
        写入检查
        """
        route = _route_api(*args, **kwargs)
        path = args[0] if args else kwargs.get("path", "")

        def decorator(func):
            @functools.wraps(func)
            def guarded(req, *a, **kw):
                blocked = _readonly_write_block(req.get("uid"), path)
                if blocked is not None:
                    return json.dumps({"success": False, "error": blocked})
                return func(req, *a, **kw)

            return route(guarded)

        return decorator

    limiter = RateLimiter()
    manager_auths = {"admin", "root"}
    managed_auths = {"user", "banned", "pending", "admin", "root"}
    # 受限状态：
    # pending = 邮箱未激活，banned = 被封禁
    # 现在我们有区别了
    _BLOCKED_STATS = {"banned", "pending"}

    def _active_ban(uid):
        """当前生效的封禁"""
        if punishments_cursor is None:
            return None
        return punishments_cursor.active_ban(uid)

    def _full_ban_rejection(uid):
        """
        完全封禁
        读都不允许
        """
        if _active_ban(uid) is not None:
            return {"error": "account_banned"}
        return None

    def _content_block(uid, user_stat):
        if user_stat == "pending":
            return "pending_activation"
        if user_stat == "banned":
            _sweep_legacy_ban(uid)
            row = user_cursor.uid_query(uid)
            user_stat = row[0][4] if row else user_stat
            if user_stat == "banned":
                return "account_banned"
        punishment = punishments_cursor.active_restriction(uid) \
            if punishments_cursor is not None else None
        if punishment is None:
            return None
        kind = punishment[2]
        if kind == "ban_full":
            return "account_banned"
        if kind == "ban":
            # 只读封禁：能登录、能浏览，但内容写入一律拒绝
            return "account_readonly"
        if kind == "mute":
            return "account_muted"
        return None

    # 写入路径
    _READONLY_BLOCKED_PATHS = frozenset({
        # 消息与会话设置
        "/message/send", "/message/forward", "/message/redirect", "/message/recall", "/message/edit",
        "/chat/preferences/update",
        # 好友关系
        "/friend/add_friend", "/friend/deal_ship",
        "/friend/block", "/friend/unblock",
        # 群
        "/group/create_group", "/group/update_settings", "/group/delete_group",
        "/group/join", "/group/invite", "/group/invite_member",
        "/group/handle_join_request", "/group/leave", "/group/remove_member",
        "/group/add_admin", "/group/remove_admin", "/group/transfer_owner",
        "/group/set_nickname",
        "/group/pin_message", "/group/unpin_message",
        "/group/add_essence", "/group/remove_essence",
        # 论坛
        "/forum/create_forum", "/forum/edit_forum", "/forum/remove_forum",
        "/forum/send_post", "/forum/comment", "/forum/remove_post",
        "/forum/remove_comment", "/forum/join", "/forum/leave",
        "/forum/add_member", "/forum/remove_member",
        "/forum/change_member_role", "/forum/pin_post", "/forum/unpin_post",
        "/forum/approve_forum", "/forum/reject_forum",
        "/auth/badges/save", "/auth/badges/delete", "/auth/badges/grant",
        # 自身信息
        "/auth/change_pwd", "/auth/change_email", "/auth/change_email_verify",
        "/auth/change_sign", "/auth/change_introduction",
        "/auth/change_privacy", "/auth/change_public_email",
        "/auth/change_captcha", "/auth/change_rate_limits",
        "/auth/devices/update_label", "/auth/devices/revoke",
        "/auth/sessions/rename", "/auth/sessions/revoke",
        "/auth/sessions/revoke_all", "/auth/tokens/revoke",
        "/auth/platform/bind", "/auth/platform/unbind",
        "/auth/external/bind", "/auth/external/unbind",
        # 头像
        "/avatar/upload_user_avatar", "/avatar/upload_forum_avatar",
        "/avatar/upload_group_avatar", "/avatar/upload_logo",
        "/avatar/upload_default_avatar",
        # 文件
        "/file/upload_file", "/file/chunked_upload", "/file/instant_upload",
        "/file/delete_file", "/file/dereference_file", "/file/adopt_file",
        # 贴图
        "/sticker/upload",
        "/sticker/item/create", "/sticker/item/delete", "/sticker/item/reorder",
        "/sticker/pack/create", "/sticker/pack/delete", "/sticker/pack/update",
        "/sticker/ownership", "/sticker/ownership/reorder",
        # 管理操作
        "/auth/manage/ban", "/auth/manage/unban",
        "/auth/manage/create", "/auth/manage/delete",
        "/auth/manage/update", "/auth/manage/signing_keys/rotate",
        "/auth/change_auth", "/auth/server_settings/update",
        "/punishment/create", "/punishment/revoke", "/ticket/handle",
        "/announcement/upload_announcement", "/announcement/edit_announcement",
        "/announcement/delete_announcement",
        "/file/admin_force_delete_file",
    })

    def _readonly_write_block(uid, path):
        if uid is None or path not in _READONLY_BLOCKED_PATHS:
            return None
        if punishments_cursor is None:
            return None
        restriction = punishments_cursor.active_restriction(uid)
        if restriction is None:
            return None
        kind = restriction[2]
        if kind == "ban_full":
            return "account_banned"
        if kind == "ban":
            return "account_readonly"
        return None
    locks = {
        'config': threading.Lock(),
        'activate': threading.Lock(),
        'queue': threading.Lock(),
        'captcha': threading.Lock(),
        'announcement': threading.Lock(),
    }

    CONFIG_PATH = "res/{}/config.json".format(port_api)
    _config_cache = None
    _config_stat = None  # (mtime_ns, size) xsfx可以手动改 JSON

    def read_config():
        nonlocal _config_cache, _config_stat
        try:
            st = os.stat(CONFIG_PATH)
            stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            stat = None
        if _config_cache is not None and stat is not None and stat == _config_stat:
            return dict(_config_cache)
        with locks['config']:
            try:
                st = os.stat(CONFIG_PATH)
                stat = (st.st_mtime_ns, st.st_size)
            except OSError:
                stat = None
            if _config_cache is not None and stat is not None and stat == _config_stat:
                return dict(_config_cache)
            try:
                cfg = read_json(CONFIG_PATH)
                if not isinstance(cfg, dict):
                    raise ValueError("server config must be a JSON object")
            except (OSError, ValueError):
                if _config_cache is None:
                    raise
                return dict(_config_cache)
            _config_cache = cfg
            _config_stat = stat
            return dict(_config_cache)

    # ---- JWT 签发 / JWKS 配置读取（配置在启动后仍可热改） ----

    def jwt_signing_algorithm(cfg=None):
        """当前签发算法；未知值回退 HS256，保证存量服务器行为不变。"""
        cfg = read_config() if cfg is None else cfg
        return jwt_keys.normalize_algorithm(cfg.get("jwt_signing_algorithm", "HS256"))

    def jwt_issuer(cfg=None):
        """token 的 iss；未配置时沿用端口号（与升级前一致）。"""
        cfg = read_config() if cfg is None else cfg
        value = cfg.get("jwt_issuer")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return str(port_api)

    def jwt_audience(cfg=None):
        cfg = read_config() if cfg is None else cfg
        value = cfg.get("jwt_audience")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def jwt_public_base_url(cfg=None):
        """对外基址：优先 jwt_public_base_url，否则用当前请求的 url_root（ProxyFix 已生效）。"""
        cfg = read_config() if cfg is None else cfg
        value = cfg.get("jwt_public_base_url")
        if isinstance(value, str) and value.strip():
            return value.strip().rstrip("/")
        try:
            return (flask_request.url_root or "").rstrip("/")
        except Exception:
            return ""

    def jwt_jwks_uri(cfg=None):
        base = jwt_public_base_url(cfg)
        return (base + "/.well-known/jwks.json") if base else "/.well-known/jwks.json"

    def jwt_key_retention_days(cfg=None):
        cfg = read_config() if cfg is None else cfg
        try:
            days = int(cfg.get("jwt_key_retention_days", 30))
        except (TypeError, ValueError):
            days = 30
        return days if 0 <= days <= 3650 else 30

    def apply_request_body_limit(cfg):
        limit = request_body_limit(cfg)
        if app.config.get("MAX_CONTENT_LENGTH") != limit:
            app.config["MAX_CONTENT_LENGTH"] = limit

    apply_request_body_limit(read_config())

    def _warm_external_issuers():
        """后台预热外部 issuer 的 JWKS，避免首次外部登录阻塞在网络上。"""
        try:
            issuers = read_config().get("jwt_external_issuers") or []
            for entry in issuers:
                if isinstance(entry, dict):
                    jwt_tool.warm_external_issuer(entry)
        except Exception:
            pass

    threading.Thread(
        target=_warm_external_issuers, name="tfv5-jwks-warm", daemon=True
    ).start()

    group_cursor._config_reader = read_config

    _base_wsgi_app = app.wsgi_app
    _proto_fix_app = ProxyFix(_base_wsgi_app, x_for=0, x_proto=1)

    class _TrustedProxyMiddleware:
        def __init__(self, base_app, proto_fix_app):
            self._base_app = base_app
            self._proto_fix_app = proto_fix_app
            self.reverse_proxy_enabled = False
            self.proxy_count = 1
            self.trusted_cidrs_raw = DEFAULT_TRUSTED_PROXY_CIDRS
            self.trusted_networks = parse_trusted_proxy_cidrs(DEFAULT_TRUSTED_PROXY_CIDRS)

        def __call__(self, environ, start_response):
            peer_ip = environ.get("REMOTE_ADDR", "")
            environ["tf.peer_ip"] = peer_ip
            if (
                self.reverse_proxy_enabled
                and self.proxy_count > 0
                and ip_in_networks(peer_ip, self.trusted_networks)
            ):
                environ["REMOTE_ADDR"] = resolve_forwarded_ip(
                    peer_ip,
                    environ.get("HTTP_X_FORWARDED_FOR", ""),
                    reverse_proxy_enabled=True,
                    proxy_count=self.proxy_count,
                    trusted_networks=self.trusted_networks,
                )
                return self._proto_fix_app(environ, start_response)
            return self._base_app(environ, start_response)

    _trusted_proxy_mw = _TrustedProxyMiddleware(_base_wsgi_app, _proto_fix_app)
    app.wsgi_app = _trusted_proxy_mw

    def apply_proxy_fix(cfg):
        enabled = bool(cfg.get("reverse_proxy_enabled", False))
        try:
            count = max(int(cfg.get("proxy_count", 1)), 0)
        except (TypeError, ValueError):
            count = 1
        cidrs = cfg.get("trusted_proxy_cidrs", DEFAULT_TRUSTED_PROXY_CIDRS)
        if (_trusted_proxy_mw.reverse_proxy_enabled == enabled
                and _trusted_proxy_mw.proxy_count == count
                and _trusted_proxy_mw.trusted_cidrs_raw == cidrs):
            return
        _trusted_proxy_mw.trusted_networks = parse_trusted_proxy_cidrs(cidrs)
        _trusted_proxy_mw.trusted_cidrs_raw = cidrs
        _trusted_proxy_mw.reverse_proxy_enabled = enabled
        _trusted_proxy_mw.proxy_count = count

    def apply_hot_cache_config(cfg):
        if "hot_cache_ttl_seconds" not in cfg:
            return
        try:
            ttl = float(cfg["hot_cache_ttl_seconds"])
        except (TypeError, ValueError):
            return
        if ttl < 0:
            # -1（allow_unlimited）表示不随 TTL 过期，仅由写路径失效。
            ttl = float("inf")
        for cursor in (user_cursor, group_cursor, punishments_cursor, messages_cursor):
            if cursor is not None and hasattr(cursor, "configure_hot_cache"):
                cursor.configure_hot_cache(ttl)

    apply_proxy_fix(read_config())
    apply_hot_cache_config(read_config())

    def build_notification(event : str, title : str, content : str, sender=None, meta=None):
        if isinstance(meta, dict):
            meta = dict(meta)
        elif meta is not None:
            meta = {"value": meta}
        else:
            meta = {}
        if sender is not None and "pfp" not in meta and "avatar_url" not in meta:
            raw_sender = str(sender)
            uid = raw_sender.rsplit("U", 1)[-1] if "U" in raw_sender else raw_sender
            if uid.isdigit():
                meta["avatar_url"] = "/avatar/get_avatar/user/{}".format(uid)
        return {
            "event" : event,
            "title" : title,
            "content" : content,
            "sender" : sender,
            "meta" : meta
        }

    def run_side_effect(action : str, callback):
        try:
            return callback()
        except Exception as e:
            print("[WARN] 副作用失败({}): {}".format(action, e))
            return None

    profiles = profile_sync.ProfileSync(
        port_api, user_cursor, group_cursor, forum_cursor, instant_contact)

    def profile_changed(kind, ident, *fields):
        # 原写入已提交
        if fields:
            run_side_effect('profile/' + kind, lambda: profiles.changed(kind, ident, fields))

    def run_critical_side_effect(action : str, callback) -> bool:
        """
        安全关键
        失败必须让调用方感知
        """
        try:
            result = callback()
            return result is not False
        except Exception as e:
            print("[ERR] 关键副作用失败({}): {}".format(action, e))
            return False

    def run_notification_side_effect(action : str, callback):
        return run_side_effect("notification/{}".format(action), callback)

    def ensure_notification_table(target_uid : int):
        try:
            notification_cursor.create_user_table(target_uid)
            return True
        except Exception as e:
            print("[WARN] 创建通知表失败(uid={}): {}".format(target_uid, e))
            return False

    def notify_user(target_uid : int, event : str, title : str, content : str, sender=None, meta=None, ephemeral=False):
        def callback():
            if not user_cursor.uid_query(target_uid):
                return None
            return instant_contact.notify_user(
                target_uid,
                build_notification(event, title, content, sender, meta),
                ephemeral=ephemeral,
            )
        return run_notification_side_effect("notify_user/{}".format(event), callback)

    def notify_users(target_uids, event : str, title : str, content : str, sender=None, meta=None, ephemeral=False):
        def callback():
            unique = normalize_notification_targets(target_uids)
            if not unique:
                return []
            notification = build_notification(event, title, content, sender, meta)
            records = []
            for batch in notification_batches(unique):
                placeholders = ",".join("?" * len(batch))
                existing = {
                    int(row[0]) for row in user_cursor.query(
                        "SELECT uid FROM users WHERE uid IN ({})".format(placeholders),
                        tuple(batch),
                    )
                }
                prepared = [
                    (uid, dict(notification)) for uid in batch if uid in existing
                ]
                if prepared:
                    records.extend(
                        instant_contact.notify_users(prepared, ephemeral=ephemeral)
                    )
            return records
        records = run_notification_side_effect("notify_users/{}".format(event), callback)
        if records is None:
            return []
        return records

    def all_user_ids():
        ret = run_notification_side_effect("all_user_ids", lambda: [row[0] for row in user_cursor.query("SELECT uid FROM users")])
        if ret is None:
            return []
        return ret

    def update_config(mutator):
        nonlocal _config_cache, _config_stat
        with locks['config']:
            state = {}
            def apply(cfg):
                mutator(cfg)
                state["cfg"] = dict(cfg)
            update_json(CONFIG_PATH, apply)
            _config_cache = state["cfg"]
            try:
                st = os.stat(CONFIG_PATH)
                _config_stat = (st.st_mtime_ns, st.st_size)
            except OSError:
                _config_stat = None
            apply_request_body_limit(_config_cache)
            apply_proxy_fix(_config_cache)
            apply_hot_cache_config(_config_cache)
            if instant_contact is not None:
                instant_contact.refresh_config()
            return dict(_config_cache)

    def _build_ice_servers(rtc_cfg):
        """冰服务器！（ICE）"""
        default_stun = [{
            "urls": [
                "stun:stun.epygi.com",
                "stun:stun.fitauto.ru",
            ]
        }]
        if not isinstance(rtc_cfg, dict):
            return default_stun
        if not rtc_cfg.get("turn_enabled", False):
            return default_stun

        configured = rtc_cfg.get("ice_servers")
        if not isinstance(configured, list):
            return default_stun
        result = []
        for server in configured:
            if not isinstance(server, dict):
                continue
            urls = server.get("urls")
            if isinstance(urls, str):
                urls = [urls]
            if not isinstance(urls, list):
                continue
            urls = [url for url in urls if isinstance(url, str) and url]
            if not urls:
                continue
            item = {"urls": urls}
            for key in ("username", "credential"):
                if isinstance(server.get(key), str):
                    item[key] = server[key]
            result.append(item)
        return result or default_stun

    def serialize_server_settings(cfg, include_manage=False):
        ret = {
            "server_name" : cfg.get("server_name", "TouchFish"),
            "port_api" : port_api,
            "port_tcp" : port_tcp,
            "ice_servers" : _build_ice_servers(cfg.get("rtc", {})),
            "captcha" : bool(cfg.get("captcha", False)),
            "captcha_provider" : cfg.get("captcha_provider", "image"),
            "captcha_site_key" : cfg.get("captcha_site_key", ""),
            "file_last_time" : cfg.get("file_last_time", 72),
            "media_features" : bool(cfg.get("media_features", True)),
            "groups_limit" : cfg.get("groups_limit", 30),
            "single_group_max_people" : cfg.get("single_group_max_people", 200),
            "max_file_size" : cfg.get("max_file_size", -1),
            "max_avatar_size" : cfg.get("max_avatar_size", cfg.get("max_file_size", -1)),
            "user_storage_quota" : cfg.get("user_storage_quota", -1),
            "max_user_storage_quota" : cfg.get("max_user_storage_quota", 73400320),
            "max_sticker_storage_quota" : cfg.get("max_sticker_storage_quota", 31457280),
            "default_join_targets" : normalize_default_join_targets(cfg.get("default_join_targets", [])),
            "max_message_length" : cfg.get("max_message_length", 10000),
            "max_request_message_length" : cfg.get("max_request_message_length", 200),
            "min_search_length" : cfg.get("min_search_length", 2),
            "features" : get_features(cfg),
            # 开关元数据
            "feature_spec" : feature_spec(),
            "min_group_name_length" : cfg.get("min_group_name_length", 1),
            "max_group_name_length" : cfg.get("max_group_name_length", 50),
            "max_sign_length" : cfg.get("max_sign_length", 100),
            "max_introduction_length" : cfg.get("max_introduction_length", 500),
            "max_post_content_length" : cfg.get("max_post_content_length", 20000),
            "min_username_length" : cfg.get("min_username_length", 4),
            "min_password_length" : cfg.get("min_password_length", DEFAULT_MIN_PASSWORD_LENGTH),
            "max_sticker_packs_per_user" : cfg.get("max_sticker_packs_per_user", 24),
            "max_stickers_per_pack" : cfg.get("max_stickers_per_pack", 24),
            "daily_sticker_pack_creation_limit" : cfg.get("daily_sticker_pack_creation_limit", -1),
            "max_sticker_size" : cfg.get("max_sticker_size", 1048576),
            "email_activate" : bool(cfg.get("email_activate")),
            "transport_encryption_mode" : (
                cfg.get("transport_encryption_mode")
                if cfg.get("transport_encryption_mode") in ("required", "optional")
                else "required"
            ),
            "jwt_expires_seconds" : int(cfg.get("jwt_expires_seconds", 3600)),
            "jwt_refresh_expires_seconds" : int(cfg.get("jwt_refresh_expires_seconds", 604800)),
            "jwt_max_per_user" : int(cfg.get("jwt_max_per_user", 5)),
            "jwt_signing_algorithm" : jwt_signing_algorithm(cfg),
            "jwt_issuer" : jwt_issuer(cfg),
            "jwt_jwks_uri" : jwt_jwks_uri(cfg) if cfg.get("jwt_jwks_enabled", True) else "",
            "jwt_jwks_enabled" : bool(cfg.get("jwt_jwks_enabled", True)),
            "external_login_issuers" : [
                entry.get("iss") for entry in (cfg.get("jwt_external_issuers") or [])
                if isinstance(entry, dict) and isinstance(entry.get("iss"), str) and entry.get("iss")
            ],
            "external_auth_url" : (
                cfg.get("external_auth_url", "").strip().rstrip("/")
                if isinstance(cfg.get("external_auth_url"), str) else ""
            ),
            "platform_auth_enabled" : bool(cfg.get("platform_auth_enabled", False)),
            # 认证平台支持的第三方登录方式，由服务器代拉取后下发
            "external_auth_providers" : external_auth_providers.providers(
                cfg.get("external_auth_url") if isinstance(cfg.get("external_auth_url"), str) else ""
            ),
            "allow_register" : bool(cfg.get("allow_register", True)),
            "default_asset_urls" : {
                "logo" : "/avatar/get_logo",
                "forum" : "/avatar/get_default/forum",
                "user" : "/avatar/get_default/user",
                "group" : "/avatar/get_default/group"
            }
        }
        if include_manage:
            ret["rate_limits"] = cfg.get("rate_limits", {})
            ret["settings_spec"] = SETTINGS_SPEC
            ret["file_download_mode"] = oss_store.get_download_mode(port_api, cfg)
            if cfg.get("email_activate"):
                ret["verify_email"] = cfg.get("email_activate")
            ret["smtp_host"] = cfg.get("smtp_host", "")
            ret["smtp_port"] = cfg.get("smtp_port", 465)
            ret["smtp_use_ssl"] = cfg.get("smtp_use_ssl", True)
            ret["reverse_proxy_enabled"] = cfg.get("reverse_proxy_enabled", False)
            ret["proxy_count"] = cfg.get("proxy_count", 1)
            ret["trusted_proxy_cidrs"] = cfg.get("trusted_proxy_cidrs", DEFAULT_TRUSTED_PROXY_CIDRS)
            ret["plaintext_shared_secret_set"] = bool(cfg.get("plaintext_shared_secret"))
            ret["ws_auth_concurrency"] = int(cfg.get("ws_auth_concurrency", 16))
            ret["ws_auth_rate_limit"] = int(cfg.get("ws_auth_rate_limit", 60))
            ret["ws_auth_fail_rate_limit"] = int(cfg.get("ws_auth_fail_rate_limit", 10))
            ret["ws_auth_anon_fail_rate_limit"] = int(cfg.get("ws_auth_anon_fail_rate_limit", 30))
            ret["ws_msg_rate_limit"] = int(cfg.get("ws_msg_rate_limit", 10))
            ret["ws_hotpath_merged"] = bool(cfg.get("ws_hotpath_merged", True))
            if "hot_cache_ttl_seconds" in cfg:
                ret["hot_cache_ttl_seconds"] = int(cfg["hot_cache_ttl_seconds"])
            # 平台端点的非敏感项
            ret["platform_auth_issuer"] = (
                cfg.get("platform_auth_issuer", "").strip().rstrip("/")
                if isinstance(cfg.get("platform_auth_issuer"), str) else ""
            )
            ret["platform_auth_allow_ips"] = (
                cfg.get("platform_auth_allow_ips", "")
                if isinstance(cfg.get("platform_auth_allow_ips"), str) else ""
            )
            ret["platform_auth_shared_token_set"] = bool(cfg.get("platform_auth_shared_token"))
        return ret

    def validate_default_join_targets(targets):
        for target in targets:
            target_id = int(target[1:])
            if target.startswith("U"):
                if not user_cursor.uid_query(target_id):
                    raise ValueError("default friend does not exist")
            elif not group_cursor.query_gid(target_id):
                raise ValueError("default group does not exist")

    def apply_default_join_targets(uid, cfg=None):
        cfg = cfg or read_config()
        try:
            targets = normalize_default_join_targets(cfg.get("default_join_targets", []))
        except ValueError:
            return
        for target in targets:
            target_id = int(target[1:])
            try:
                if target.startswith("U"):
                    if target_id != uid and user_cursor.uid_query(target_id):
                        user_cursor.ensure_friend(uid, target_id)
                elif group_cursor.query_gid(target_id):
                    group_cursor.add_member(target_id, uid)
            except Exception as e:
                print("[WARN] default join {} 失败: {}".format(target, e))

    def parse_int_setting(value, minimum=0, allow_unlimited=False):
        if isinstance(value, bool):
            raise ValueError("bool is not a valid integer setting")
        parsed = int(value)
        if allow_unlimited and parsed == -1:
            return parsed
        if parsed < minimum:
            raise ValueError("setting is below minimum")
        return parsed

    def parse_bool_flag(value):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"1", "true", "yes", "y", "on"}:
                return True
            if lowered in {"0", "false", "no", "n", "off", ""}:
                return False
        return False

    def decode_base64_payload(payload, max_bytes=None):
        if not isinstance(payload, str) or not payload.strip():
            return None
        if max_bytes is not None and max_bytes >= 0:
            if len(payload) > (max_bytes * 4 // 3) + 8:
                return None
        try:
            return base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError, TypeError):
            return None

    def read_upload_limit(cfg, specific_key=None):
        if specific_key is not None and specific_key in cfg:
            raw_value = cfg.get(specific_key)
        else:
            raw_value = cfg.get("max_file_size", -1)
        try:
            return parse_int_setting(raw_value, minimum=0, allow_unlimited=True)
        except (TypeError, ValueError):
            return -1

    def normalize_upload_filename(filename):
        if not isinstance(filename, str):
            return None
        filename = filename.strip()
        if not filename or filename in {".", ".."} or "\x00" in filename:
            return None
        if "/" in filename or "\\" in filename:
            return None
        return filename

    def normalize_sticker_token(value):
        """贴图包前缀/贴图代码"""
        if not isinstance(value, str):
            return None
        value = value.strip()
        if not value or len(value) > 64:
            return None
        if any(ch.isspace() or ch in ":+/\\" for ch in value):
            return None
        return value

    def read_allowed_file_extensions(cfg):
        raw_value = cfg.get("allowed_file_extensions")
        if raw_value is None:
            return None
        if isinstance(raw_value, str):
            raw_items = raw_value.split(',')
        elif isinstance(raw_value, list):
            raw_items = raw_value
        else:
            return None
        normalized = set()
        for item in raw_items:
            ext = str(item).strip().lower()
            if not ext:
                continue
            if not ext.startswith('.'):
                ext = ".{}".format(ext)
            normalized.add(ext)
        return normalized or None

    def validate_avatar_upload(pic_b64, cfg):
        max_avatar_size = read_upload_limit(cfg, "max_avatar_size")
        payload = decode_base64_payload(pic_b64, max_avatar_size)
        if payload is None:
            return False
        if max_avatar_size != -1 and len(payload) > max_avatar_size:
            return False
        return True

    def validate_file_upload(filename, file_b64, cfg):
        normalized_name = normalize_upload_filename(filename)
        if normalized_name is None:
            return None, None
        max_file_size = read_upload_limit(cfg, "max_file_size")
        payload = decode_base64_payload(file_b64, max_file_size)
        if payload is None:
            return None, None
        if max_file_size != -1 and len(payload) > max_file_size:
            return None, None
        allowed_extensions = read_allowed_file_extensions(cfg)
        if allowed_extensions:
            _, ext = os.path.splitext(normalized_name.lower())
            if not ext or ext not in allowed_extensions:
                return None, None
        return normalized_name, payload

    def serialize_user_summary(row):
        return {
            "uid" : row[0],
            "username" : row[1],
            "email" : row[2],
            # 注意到 row[3] 不是 pwd hash
            "stat" : row[3],
            "create_time" : row[4],
            "personal_sign" : row[5],
            "introduction" : row[6]
        }

    def extract_mentioned_uids(comment : str):

        mentioned_uids = set()
        for block in comment.split():
            if not block.startswith('@') or len(block) < 2:
                continue
            username = block[1:].strip(".,!?，。！？:：;；)]】}>\"'")
            if not username:
                continue
            info = user_cursor.username_query(username)
            if info:
                mentioned_uids.add(info[0][0])
        return mentioned_uids

    def query_forum(fid):
        try:
            return forum_cursor.query_forum_fid(fid) or []
        except Exception:
            return []

    def query_post(fid, pid):
        try:
            return forum_cursor.query_post_pid(fid, pid) or []
        except Exception:
            return []

    def serialize_notifications(rows):
        serialized = notification_locks.apply_punishment_locks(
            notification_cursor.serialize_rows(rows), punishments_cursor)
        return json.dumps(serialized, ensure_ascii=False)

    def _locked_notification_ids(uid):
        """当前不可删除的通知"""
        if punishments_cursor is None:
            return set()
        serialized = notification_locks.apply_punishment_locks(
            notification_cursor.serialize_rows(
                notification_cursor.query_events_after(uid, 0)),
            punishments_cursor)
        return notification_locks.locked_ids(serialized)

    def get_user_row(uid):
        info = user_cursor.uid_query(uid)
        if not info:
            return None
        return info[0]

    def get_username(uid):
        """返回用户 uid 的用户名"""
        row = get_user_row(uid)
        if row is None:
            return None
        return row[1]

    def format_user_display(uid):
        """返回 '用户名(UID)' 或 'UID' """
        username = get_username(uid)
        if username is not None:
            return "{} ({})".format(username, uid)
        return str(uid)

    def group_sender_display_name(gid, uid):
        """群聊内显示名"""
        nickname = group_cursor.get_member_nickname(gid, uid)
        if nickname:
            return nickname
        username = get_username(uid)
        return username or ""

    def apply_group_sender_names(records, gid):
        """回填 sender_name"""
        if not records:
            return records
        sender_uids = sorted({
            int(record["sender_uid"]) for record in records
            if record.get("sender_uid") is not None
        })
        if not sender_uids:
            return records
        placeholders = ",".join("?" * len(sender_uids))
        rows = user_cursor.query(
            "SELECT uid, username FROM users WHERE uid IN ({})".format(placeholders),
            tuple(sender_uids),
        )
        name_map = {int(row[0]): row[1] for row in rows}
        nicknames = group_cursor.get_member_nicknames(gid)
        for record in records:
            sender_uid = record.get("sender_uid")
            if sender_uid is None:
                continue
            uid_int = int(sender_uid)
            name = nicknames.get(uid_int) or name_map.get(uid_int)
            if name:
                record["sender_name"] = name
        return records

    def verify_manager(uid, pwd):
        if not verify_user(uid, pwd):
            return None
        operator = get_user_row(uid)
        if operator is None:
            return None
        if operator[4] not in manager_auths:
            return None
        return operator

    def verify_root(uid, pwd):
        operator = verify_manager(uid, pwd)
        if operator is None or operator[4] != "root":
            return None
        return operator

    def can_manage_auth(operator_auth : str, target_auth : str):
        if operator_auth == "root":
            return target_auth in managed_auths
        if operator_auth == "admin":
            return target_auth in {"user", "banned"}
        return False

    def resolve_managed_target(operator_auth : str, target_uid : int, next_auth=None, deleting=False):
        target = get_user_row(target_uid)
        if target is None:
            return None

        target_auth = target[4]
        if not can_manage_auth(operator_auth, target_auth):
            return None
        if next_auth is not None and not can_manage_auth(operator_auth, next_auth):
            return None
        return target

    def un_optional_managed_auth(raw_auth):
        if raw_auth is None:
            return None
        if isinstance(raw_auth, str):
            raw_auth = raw_auth.strip()
            if not raw_auth:
                return None
        return raw_auth

    def collect_managed_updates(req, next_auth=None):
        updates = {}
        if "username" in req:
            updates["username"] = req["username"]
        if "target_password" in req:
            updates["password"] = req["target_password"]
        if "email" in req:
            updates["email"] = req["email"]
        if next_auth is not None:
            updates["stat"] = next_auth
        if "sign" in req:
            updates["sign"] = req["sign"]
        if "introduction" in req:
            updates["introduction"] = req["introduction"]
        return updates

    def resolve_file_size(hashes):
        size = file_cursor.get_file_size(hashes)
        if not size and oss_store.is_oss_enabled(port_api):
            size = oss_store.get_size_from_oss(port_api, "file", hashes)
        return size

    def file_metadata(file_hash, owner_uid=None):
        meta = (
            file_cursor.get_metadata(file_hash, owner_uid=owner_uid)
            if file_hash else None
        )
        if meta and not meta.get("size") and oss_store.is_oss_enabled(port_api):
            meta["size"] = oss_store.get_size_from_oss(port_api, "file", file_hash)
        if meta and file_hash:
            # 惰性自愈
            file.ensure_media(port_api, file_hash, file_cursor)
        return meta

    def with_display_file_name(metadata, display_name):
        if not metadata or not display_name:
            return metadata
        result = dict(metadata)
        result["file_name"] = display_name
        result["filename"] = display_name
        result.pop("mime_type", None)
        result["file_type"] = result.get("file_type") or "unknown"
        result["extension"] = os.path.splitext(display_name)[1].lower()
        return result

    def enrich_message_files(records):
        cached_metadata = lru_cache(maxsize=None)(file_metadata)
        state_reader = getattr(file_cursor, "lifecycle_states", None)
        states = (state_reader([record.get("file_hash") for record in records
                                if record.get("file_hash")])
                  if state_reader is not None else {})
        for record in records:
            hashes = record.get("file_hash")
            if hashes:
                metadata = cached_metadata(hashes, record.get("sender_uid"))
                if metadata and record.get("file_name"):
                    metadata = with_display_file_name(metadata, record["file_name"])
                lifecycle = states.get(hashes) or {}
                state = lifecycle.get("state", "active")
                if metadata is None or state != "active":
                    # 内容已不可用
                    ownerless = cached_metadata(hashes) or {}
                    still_present = file_cursor.file_exists(hashes)
                    tombstone = {
                        "hash": hashes,
                        "file_name": (record.get("file_name")
                                      or ownerless.get("file_name") or hashes),
                        "file_type": ownerless.get("file_type", "unknown"),
                        "extension": ownerless.get("extension", ""),
                        "size": ownerless.get("size", 0),
                        "width": ownerless.get("width"),
                        "height": ownerless.get("height"),
                        "deleted": True,
                        "deleted_by": lifecycle.get("deleted_by"),
                    }
                    if still_present:
                        tombstone["download_url"] = "/file/get_file/{}".format(hashes)
                        tombstone["info_url"] = "/file/get_file_info/{}".format(hashes)
                    record["file"] = tombstone
                else:
                    # 文件仍可用
                    metadata = dict(metadata)
                    metadata["deleted"] = False
                    metadata["can_adopt"] = True
                    record["file"] = metadata
            preview = record.get("quote_preview")
            if preview and preview.get("file_hash"):
                hashes = preview["file_hash"]
                preview["file"] = cached_metadata(hashes, preview.get("sender_uid"))
        return records

    def serialize_post_rows(rows):
        attachments = forum_cursor.get_post_attachments([row[1] for row in rows])
        cached_metadata = lru_cache(maxsize=None)(file_metadata)
        summaries = {}
        if rows:
            try:
                summaries = forum_cursor.comment_summaries(
                    rows[0][0], [row[1] for row in rows])
            except Exception as e:
                print("[WARN] 读取评论摘要失败: {}".format(e))
        result = []
        for row in rows:
            summary = summaries.get(row[1]) or {}
            item = {
                "fid": row[0], "pid": row[1], "title": row[2],
                "creater": row[3], "author_uid": row[3],
                "content": row[4], "send_time": row[5],
                # 列表卡片直接展示
                "comment_count": int(summary.get("count") or 0),
                "last_comment": summary.get("last"),
            }
            post_attachments = []
            for attachment in attachments.get(row[1], []):
                hashes = attachment["hash"]
                metadata = cached_metadata(hashes, row[3])
                if metadata:
                    display_name = attachment.get("display_name") or metadata.get("file_name")
                    metadata = dict(with_display_file_name(metadata, display_name))
                    metadata["position"] = attachment["position"]
                    post_attachments.append(metadata)
            if post_attachments:
                item["attachments"] = post_attachments
            result.append(item)
        return result

    def cleanup_forum_queue(target_uid : int):
        target_uid = int(target_uid)
        with locks['queue']:
            def cleanup(queue):
                removed_keys = [
                    key for key, value in queue.items()
                    if key.isdigit() and isinstance(value, dict) and value.get("creater") == target_uid
                ]
                for key in removed_keys:
                    del queue[key]
                queue["queue_num"] = max(queue.get("queue_num", 0) - len(removed_keys), 0)
            update_json("res/{}/forum/queue.json".format(port_api), cleanup)

        return True

    def clean_deleted_user_state(target_uid : int):
        target_uid = int(target_uid)
        messages_cursor.purge_user_state(target_uid)
        user_groups = group_cursor.get_user_group_rows(target_uid)
        owned_gids = [row[0] for row in group_cursor.query_creater(target_uid)]
        deleted_forum_ids = [row[0] for row in forum_cursor.query_forum_creater(target_uid)]

        # 通知一下噻
        for row in user_groups:
            gid = row[0]
            try:
                members = json.loads(row[3])
            except Exception:
                continue
            group_name = row[2] or str(gid)
            if row[1] == target_uid and gid in owned_gids:
                for member in members:
                    if member != target_uid:
                        notify_user(member, "group.deleted", "群聊已解散",
                            "群 {} 已被解散。".format(group_name),
                            sender=target_uid, meta={"gid": gid})
            else:
                for member in members:
                    if member != target_uid:
                        notify_user(member, "group.member.removed", "成员已退出群聊",
                            "用户 {} 已退出群 {}。".format(target_uid, group_name),
                            sender=target_uid, meta={"gid": gid})

        avatar.clean_avatar(port_api, target_uid, "user")
        for gid in owned_gids:
            avatar.clean_avatar(port_api, gid, "group")
        for fid in deleted_forum_ids:
            avatar.clean_avatar(port_api, fid, "forum")

        file.clean_user_files(port_api, target_uid, file_cursor)
        if sticker_cursor is not None:
            for row in sticker_cursor.get_user_stickers(target_uid):
                sticker_hash = row[0]
                file.delete_sticker_owner(port_api, target_uid, sticker_hash, sticker_cursor)
        group_cursor.remove_user_membership(target_uid)
        deleted_references = forum_cursor.get_file_reference_rows(
            cleanup_uid=target_uid
        )
        forum_cursor.clean_user_content(target_uid)
        for hashes, source_type, source_id, _ in deleted_references:
            file_cursor.remove_reference(hashes, source_type, source_id)
        cleanup_forum_queue(target_uid)
        return True

    STAT_BAN_REASON = "账号状态被管理员设为封禁"

    def _ensure_stat_ban(uid, operator_uid):
        if punishments_cursor is None:
            return True, None
        if punishments_cursor.active_permanent_ban(uid) is not None:
            return True, None
        punishment_id = punishments_cursor.create(
            uid, "ban_full", STAT_BAN_REASON, operator_uid
        )
        if not punishment_id:
            return False, None
        return True, punishment_id

    def perform_managed_auth_change(uid : int, pwd : str, target_uid : int, new_auth : str):
        """只改角色"""
        if new_auth not in {"user", "admin", "root"}:
            return False
        operator = verify_manager(uid, pwd)
        if operator is None:
            return False

        target = resolve_managed_target(operator[4], target_uid, next_auth=new_auth)
        if target is None:
            return False
        if target[4] == "banned":
            return False

        if not user_cursor.update_user_with_root_guard(target_uid, stat=new_auth):
            return False

        user_cursor.bump_auth_version(target_uid)
        badges_changed()
        if not run_critical_side_effect(
            "disconnect_user", lambda: instant_contact.disconnect_user(target_uid)
        ):
            return False
        notify_user(target_uid, "auth.stat.changed", "账号状态已变更",
                    "你的账号状态已更新为 {}。".format(new_auth),
                    sender=uid, meta={"new_auth": new_auth})
        return True

    def perform_managed_ban(uid : int, pwd : str, target_uid : int):
        """
        完全封禁
        """
        operator = verify_manager(uid, pwd)
        if operator is None:
            return False
        target = resolve_managed_target(operator[4], target_uid, next_auth="banned")
        if target is None:
            return False

        ok, created_ban = _ensure_stat_ban(target_uid, operator[0])
        if not ok:
            return False
        if not user_cursor.update_user_with_root_guard(target_uid, stat="banned"):
            if created_ban:
                punishments_cursor.revoke(created_ban, operator[0])
            return False

        user_cursor.bump_auth_version(target_uid)
        badges_changed()
        if not run_critical_side_effect(
            "disconnect_banned_user",
            lambda: instant_contact.disconnect_user(target_uid)
        ):
            return False

        notify_user(target_uid, "auth.stat.changed", "账号状态已变更",
                    "你的账号已被封禁。", sender=uid, meta={"new_auth": "banned"})
        return True

    def perform_managed_unban(uid : int, pwd : str, target_uid : int):
        """
        解封
        """
        operator = verify_manager(uid, pwd)
        if operator is None:
            return False
        target = resolve_managed_target(operator[4], target_uid)
        if target is None:
            return False

        if punishments_cursor is not None:
            now = time.time()
            for row in punishments_cursor.list_for_user(target_uid):
                if row[2] != "ban_full" or row[7] is not None:
                    continue
                if row[6] is not None and row[6] <= now:
                    continue
                punishments_cursor.revoke(row[0], operator[0])

        if target[4] == "banned":
            if not user_cursor.update_user_with_root_guard(target_uid, stat="user"):
                return False
            badges_changed()

        user_cursor.bump_auth_version(target_uid)
        notify_user(target_uid, "punishment.revoked", "封禁已解除",
                    "你的账号封禁已被解除，可以重新登录。", sender=uid)
        return True
    
    # 外部认证平台（TouchFish Auth）!!!!
    # 由 YWD2023 强力驱动
    PLATFORM_PREFIX = "/auth/platform/"

    def platform_issuer(cfg=None):
        cfg = read_config() if cfg is None else cfg
        value = cfg.get("platform_auth_issuer")
        if isinstance(value, str) and value.strip():
            return value.strip().rstrip("/")
        entries = cfg.get("jwt_external_issuers") or []
        if len(entries) == 1 and isinstance(entries[0], dict):
            iss = entries[0].get("iss")
            if isinstance(iss, str):
                return iss.strip().rstrip("/")
        return ""

    def platform_allow_ips(cfg):
        raw = cfg.get("platform_auth_allow_ips")
        items = [s.strip() for s in raw.split(",") if s.strip()] if isinstance(raw, str) else []
        return items or ["127.0.0.1", "::1"]

    def _ip_in_spec(addr, spec):
        try:
            if "/" in spec:
                return addr in ipaddress.ip_network(spec, strict=False)
            return addr == ipaddress.ip_address(spec)
        except ValueError:
            return False

    def platform_caller_allowed(cfg):
        if not bool(cfg.get("platform_auth_enabled", False)):
            return False
        try:
            addr = ipaddress.ip_address(flask_request.remote_addr or "")
        except ValueError:
            return False
        if not any(_ip_in_spec(addr, spec) for spec in platform_allow_ips(cfg)):
            return False
        expected = cfg.get("platform_auth_shared_token")
        if isinstance(expected, str) and expected:
            provided = flask_request.headers.get("X-Platform-Token", "")
            if not hmac.compare_digest(provided, expected):
                return False
        return True

    def warn_platform_security():
        """
        平台端点警告
        """
        try:
            cfg = read_config()
        except Exception:  # noqa: BLE001
            return
        if not bool(cfg.get("platform_auth_enabled", False)):
            return
        token = cfg.get("platform_auth_shared_token")
        if isinstance(token, str) and token:
            return
        print("[WARN] platform_auth_enabled=true 但未设置 platform_auth_shared_token："
              "当前仅靠 IP 白名单鉴权，启用反向代理后 X-Forwarded-For 可被伪造，"
              "建议配置共享令牌（openssl rand -hex 32）")

    def warn_external_login_entry():
        try:
            cfg = read_config()
        except Exception:  # noqa: BLE001
            return
        if not bool(cfg.get("platform_auth_enabled", False)):
            return
        url = cfg.get("external_auth_url")
        if not (isinstance(url, str) and url.strip()):
            issuer = cfg.get("platform_auth_issuer")
            hint = f"当前 platform_auth_issuer={issuer!r} 只用于校验令牌签发者" \
                if isinstance(issuer, str) and issuer else ""
            print("[WARN] platform_auth_enabled=true 但未设置 external_auth_url："
                  "客户端将不会显示 使用 TouchFish Auth 登录 入口。"
                  f"{hint}，客户端需要的是可访问的授权平台地址，"
                  "请在 server_settings 里填写 external_auth_url")
            return
        issuers = cfg.get("jwt_external_issuers")
        if not isinstance(issuers, list) or not issuers:
            print("[WARN] external_auth_url 已配置，但 jwt_external_issuers 为空，无法使用"
                  f"请在 jwt_external_issuers 里加一条 iss={url!r} 的配置"
                  "（jwks_uri 指向该平台的 /.well-known/jwks.json，"
                  "本地 http 调试请加入 allow_insecure_http=true）")

    warn_platform_security()
    warn_external_login_entry()

    def _rate_limited_response():
        """429 加密信封协议"""
        headers = {"Retry-After": "60"}
        payload = json.dumps(
            {"success": False, "error": "rate_limited"},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if _is_http_plaintext_allowed(flask_request):
            return Response(
                payload,
                status=429,
                mimetype="application/json",
                headers=headers,
            )
        try:
            req_data = flask_request.get_json(silent=True)
            aes_key, _, v2 = open_http(req_data, pri, replay_db)
            body = json.dumps(seal_http(payload.encode('utf-8'), aes_key, v2, 429))
            return Response(
                body,
                status=429,
                mimetype="application/json",
                headers=headers,
            )
        except Exception:
            # 非 API 请求或信封损坏时保持旧版纯文本 429。
            return Response(
                "Too Many Requests",
                status=429,
                mimetype="text/plain",
                headers=headers,
            )

    @app.before_request
    def enforce_request_limits():
        cfg = read_config()
        apply_request_body_limit(cfg)
        apply_proxy_fix(cfg)
        limit = app.config.get("MAX_CONTENT_LENGTH")
        content_length = flask_request.content_length
        if limit and content_length is not None and content_length > limit:
            return "Payload Too Large", 413
        if flask_request.path.startswith(PLATFORM_PREFIX):
            # 先于限流判断，被拒的请求不消耗配额
            if not platform_caller_allowed(cfg):
                return "Forbidden", 403
        ip = flask_request.remote_addr
        endpoint = flask_request.path
        route = flask_request.url_rule
        limiter.configure(cfg.get("rate_limits"))
        if not limiter.is_allowed(ip, endpoint, route.rule if route else None):
            return _rate_limited_response()

    @app.route("/get_rsa_pub")
    def get_rsa_key():
        return send_file("res/{}/secret/pub.pem".format(port_api), download_name="{}.pem".format(port_api))

    def _wellknown_response(document, status=200):
        response = Response(
            json.dumps(document, ensure_ascii=False),
            status=status,
            mimetype="application/json",
        )
        if status == 200:
            response.headers["Cache-Control"] = "public, max-age=300"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/.well-known/jwks.json")
    @app.route("/.well-known/jwks")
    def get_jwks():
        """本服 JWT 公钥集"""
        cfg = read_config()
        if not cfg.get("jwt_jwks_enabled", True):
            return _wellknown_response({"error": "not_found"}, status=404)
        try:
            document = jwt_keys.build_jwks(jwt_key_store, jwt_key_retention_days(cfg))
        except Exception as error:
            print("[ERR] 生成 JWKS 失败: {}".format(error))
            return _wellknown_response({"error": "server_error"}, status=500)
        return _wellknown_response(document)

    @app.route("/.well-known/openid-configuration")
    def get_openid_configuration():
        """只声明验签所需元数据"""
        cfg = read_config()
        if (not cfg.get("jwt_discovery_enabled", True)
                or not cfg.get("jwt_jwks_enabled", True)):
            # 没有可用的 JWKS
            return _wellknown_response({"error": "not_found"}, status=404)
        issuer = jwt_issuer(cfg)
        if not (isinstance(issuer, str) and issuer.startswith(("http://", "https://"))):
            return _wellknown_response({
                "error": "issuer_not_configured",
                "detail": "jwt_issuer 必须是绝对的 http(s) URL，例如 https://fish.example.com",
            }, status=404)
        try:
            document = jwt_keys.build_discovery(
                issuer, jwt_jwks_uri(cfg), jwt_key_store.algorithms()
            )
        except Exception as error:
            print("[ERR] 生成 OIDC discovery 失败: {}".format(error))
            return _wellknown_response({"error": "server_error"}, status=500)
        return _wellknown_response(document)

    AUTH_ERRORS_V2 = "auth_errors_v2"
    LOGIN_USERNAME_V1 = "login_username_v1"

    def wants_auth_errors_v2(req):
        capabilities = req.get("capabilities")
        return isinstance(capabilities, list) and AUTH_ERRORS_V2 in capabilities

    @api("/auth/login", methods=["POST"], resolve_identity=False)
    def login(req):
        auth_v2 = wants_auth_errors_v2(req)
        caps = req.get('capabilities')
        by_name = isinstance(caps, list) and LOGIN_USERNAME_V1 in caps and 'username' in req
        if by_name:
            username = req['username']
            if ('uid' in req or not isinstance(username, str) or not username.strip()
                    or not isinstance(req.get('password'), str)):
                return {'error': 'invalid_request'}
        elif auth_v2 and (type(req.get('uid')) is not int or not isinstance(req.get('password'), str)):
            return {'error': 'invalid_request'}
        try:
            if by_name:
                rows = user_cursor.username_query(username)
                if not rows:
                    return {'error': 'user_not_found'}
                # 按与公开查询相同的数据库规则匹配
                uid, canonical_name = rows[0][:2]
            else:
                uid = req['uid']
            account_error, row = password_login_account(uid, req['password'])
            if by_name and row is not None and (row[0] != uid or row[1] != canonical_name):
                return {'error': 'auth_failed'}
            if account_error is not None:
                if by_name and account_error == 'pending_activation':
                    return {'error': account_error, 'uid': uid}
                return {'error': account_error}
            # 使用验证后的同一行
            if by_name:
                profile = self_profile(row)
            result = create_session_for_user(
                uid, req.get('device_id'), req.get('device_name'), req.get('platform', 0),
                auth_v2=auth_v2,
            )
            if by_name and 'token' in result:
                result['user'] = profile
            return result
        except Exception:
            if auth_v2:
                return {"error": "auth_service_unavailable"}
            return bool_res()[False]

    @api("/auth/refresh", methods=["POST"])
    def refresh(req):
        """
        用 refresh token 轮换会话
        """
        auth_v2 = wants_auth_errors_v2(req)
        try:
            refresh_token = req.get("refresh_token")
            if not isinstance(refresh_token, str) or not refresh_token:
                return {"error": "invalid_request"}
            return refresh_with_jwt(refresh_token, auth_v2=auth_v2)
        except Exception:
            return {"error": "auth_service_unavailable" if auth_v2 else "auth_failed"}

    def password_login_account(uid, pwd):
        if not user_cursor.verify_user(uid, pwd):
            return 'auth_failed', None
        row = get_user_row(uid)
        if row is not None and row[4] == 'banned':
            _sweep_legacy_ban(uid)
            row = get_user_row(uid)
        if row is None:
            return 'auth_failed', None
        if _active_ban(uid) is not None or row[4] == 'banned':
            return 'account_banned', None
        if row[4] == 'pending':
            return 'pending_activation', row
        return None, row

    def create_session_for_user(uid, device_id=None, device_name=None, platform=0, *, auth_v2):
        """
        为已通过身份校验的用户签发本地会话（access + refresh）
        """
        issue_error = "auth_service_unavailable" if auth_v2 else "auth_failed"
        cfg = read_config()
        max_sessions = int(cfg.get("jwt_max_per_user", 5))
        access_expires = int(cfg.get("jwt_expires_seconds", 3600))
        refresh_expires = int(cfg.get("jwt_refresh_expires_seconds", 604800))
        auth_version = user_cursor.get_auth_version(uid)
        user_cursor.prune_expired_tokens()
        client_ip = flask_request.remote_addr or ""
        user_agent = flask_request.user_agent.string or ""
        if len(user_agent) > 256:
            user_agent = user_agent[:256]

        # 设备信息记录
        if device_id and device_name:
            now = time.time()
            user_cursor.upsert_device(uid, device_id, device_name, platform, now)

        # 达到会话上限时吊销最老的 session
        revoked_oldest_sid = None
        with quota_lock(uid):
            if max_sessions > 0 and user_cursor.count_active_sessions(uid) >= max_sessions:
                oldest_sid = user_cursor.get_oldest_session(uid)
                if not oldest_sid:
                    return {"error": "token_limit_reached"}
                revoked = user_cursor.revoke_session(oldest_sid, uid, reason="session_limit")
                if auth_v2 and not revoked:
                    return {"error": issue_error}
                revoked_oldest_sid = oldest_sid

            # 签发 refresh token 并建立 session
            refresh_token = secrets.token_hex(32)
            now = time.time()
            session_expires = now + refresh_expires
            session_id = user_cursor.create_session(
                uid, refresh_token, now, session_expires, ip=client_ip, ua=user_agent,
                device_id=device_id, location=None
            )
        if not session_id:
            return {"error": issue_error}

        if revoked_oldest_sid is not None:
            run_critical_side_effect(
                "disconnect_session_owner",
                lambda: instant_contact.disconnect_session(revoked_oldest_sid)
            )
            notify_user(uid, "session_replaced", "会话已被替换", "由于达到登录设备数量上限，您最早的登录会话已被自动吊销。")

        try:
            token, payload = jwt_tool.issue_token(
                jwt_secret, uid, auth_version, access_expires, jwt_issuer(),
                session_id=session_id,
                audience=jwt_audience(),
                algorithm=jwt_signing_algorithm(),
                key_store=jwt_key_store,
            )
        except Exception as error:
            print("[ERR] 签发 JWT 失败: {}".format(error))
            # 签发失败的回滚：会话从未下发给客户端，reason 保持空（不会被任何设备读到）
            user_cursor.revoke_session(session_id, uid)
            return {"error": issue_error}
        if not user_cursor.issue_token(payload["jti"], uid, payload["iat"], payload["exp"], ip=client_ip, ua=user_agent):
            # 同上：登记失败的回滚，没有客户端持有该会话
            user_cursor.revoke_session(session_id, uid)
            return {"error": issue_error}

        result = {
            "token": token,
            "refresh_token": refresh_token,
            "expires_in": int(access_expires),
            "refresh_expires_in": int(refresh_expires),
            "expires_at": payload["exp"],
        }
        if auth_v2:
            result["refresh_expires_at"] = int(session_expires)
        if revoked_oldest_sid is not None:
            result["revoked_oldest"] = True
        return result

    def refresh_session_error(row, now, auth_v2):
        invalid = "auth_refresh_invalid" if auth_v2 else "auth_failed"
        if not row:
            return invalid
        expires_at, revoked_at, revoked_reason = row[4], row[6], row[11]
        if revoked_at is not None:
            return {
                "session_limit": "session_replaced",
                "device_management": "session_revoked",
                "admin_revoke": "session_terminated",
            }.get(revoked_reason, invalid)
        if expires_at <= now:
            return "auth_refresh_expired" if auth_v2 else "auth_failed"
        return None

    def refresh_with_jwt(refresh_token, *, auth_v2):
        """
        refresh token 轮换
        """
        cfg = read_config()
        access_expires = int(cfg.get("jwt_expires_seconds", 3600))
        refresh_expires = int(cfg.get("jwt_refresh_expires_seconds", 604800))
        now = time.time()

        row = user_cursor.get_session_by_refresh(refresh_token)
        error = refresh_session_error(row, now, auth_v2)
        if error is not None:
            return {"error": error}
        session_id, uid = row[:2]
        if _active_ban(uid) is not None:
            return {"error": "account_banned"}
        refresh_row = user_cursor.uid_query(uid)
        if refresh_row and refresh_row[0][4] == "banned":
            _sweep_legacy_ban(uid)
            refresh_row = user_cursor.uid_query(uid)
            if refresh_row and refresh_row[0][4] == "banned":
                return {"error": "account_banned"}
        if not refresh_row:
            return {"error": "auth_refresh_invalid" if auth_v2 else "auth_failed"}
        if refresh_row[0][4] == "pending":
            return {"error": "pending_activation"}
        auth_version = user_cursor.get_auth_version(uid)

        new_refresh_token = secrets.token_hex(32)
        try:
            token, payload = jwt_tool.issue_token(
                jwt_secret, uid, auth_version, access_expires, jwt_issuer(),
                session_id=session_id,
                audience=jwt_audience(),
                algorithm=jwt_signing_algorithm(),
                key_store=jwt_key_store,
            )
        except Exception as error:
            print("[ERR] 签发 JWT 失败: {}".format(error))
            return {"error": "auth_service_unavailable" if auth_v2 else "auth_failed"}
        now = time.time()
        session_expires = now + refresh_expires
        if not user_cursor.rotate_session(
            session_id, refresh_token, new_refresh_token, now, session_expires,
            uid=uid, auth_version=auth_version, access_token=payload,
        ):
            if not auth_v2:
                return {"error": "auth_failed"}
            # 并发轮换或吊销后重新判断原因；不把未确认的故障当作凭据失效。
            current = user_cursor.get_session_by_refresh(refresh_token)
            error = refresh_session_error(current, time.time(), auth_v2)
            if not error and user_cursor.get_auth_version(uid) != auth_version:
                error = "auth_refresh_invalid"
            return {"error": error or "auth_service_unavailable"}

        result = {
            "token": token,
            "refresh_token": new_refresh_token,
            "expires_in": int(access_expires),
            "refresh_expires_in": int(refresh_expires),
            "expires_at": payload["exp"],
        }
        if auth_v2:
            result["refresh_expires_at"] = int(session_expires)
        return result

    def verify_external_identity(external_token, *, auth_v2=False):
        """
        验证外部签发的 JWT
        """
        if not isinstance(external_token, str) or not external_token:
            return None, None
        external_issuers = read_config().get("jwt_external_issuers")
        if not isinstance(external_issuers, list) or not external_issuers:
            return None, None
        payload = jwt_tool.verify_external_token(
            external_token, external_issuers, report_key_failure=auth_v2
        )
        if payload is None:
            return None, None
        # 只接受 TFV5 token
        # 第三方 OAuth token无法使用（来源于 https://github.com/ILoveScratch2/TouchFish-Auth ）
        token_use = payload.get("token_use")
        if token_use not in (None, "tfv5"):
            return None, None
        iss = payload.get("iss")
        sub = payload.get("sub")
        if not isinstance(iss, str) or not iss or not isinstance(sub, str) or not sub:
            return None, None
        for entry in external_issuers:
            if isinstance(entry, dict) and entry.get("iss") == iss:
                return payload, entry
        return None, None

    def build_external_username(payload, sub):
        """
        自动建号用户名
        """
        candidate = None
        for claim in ("username", "preferred_username"):
            raw = payload.get(claim)
            if isinstance(raw, str) and raw.strip():
                candidate = raw.strip()
                break
        if candidate is None:
            candidate = "ext_" + sub
        candidate = "".join("_" if ch.isspace() else ch for ch in candidate)[:20]
        if len(candidate) < 4:
            candidate = (candidate or "ext") + "_ext"
        return candidate

    def auto_create_external_user(payload, sub, *, auth_v2):
        """
        外部身份自动建号（随机密码，仅能经外部平台登录）
        """
        candidate = build_external_username(payload, sub)
        email = payload.get("email")
        if not isinstance(email, str) or not email or not user_cursor.validate_email(email):
            email = None
        uid = None
        for attempt in range(10):
            if attempt == 0:
                trial = candidate
            else:
                suffix = "_" + str(attempt)
                trial = candidate[:20 - len(suffix)] + suffix
            if not user_cursor.validate_username(trial):
                continue
            if user_cursor.user_create(trial, secrets.token_hex(32), time.time(), email,
                                       stat="user", raise_on_db_error=auth_v2):
                uid = user_cursor.username_query(trial)[0][0]
                break
        if uid is None:
            return None
        if not ensure_notification_table(uid):
            user_cursor.delete_user(uid)
            if auth_v2:
                raise RuntimeError("External account initialization failed")
            return None
        apply_default_join_targets(uid)
        return uid

    @api("/auth/external/login", methods=["POST"])
    def external_login(req):
        """
        用外部平台 JWT 换取本地会话（access + refresh）
        """
        auth_v2 = wants_auth_errors_v2(req)
        try:
            return exchange_external_token(req, auth_v2)
        except Exception:
            if auth_v2:
                return {"error": "auth_service_unavailable"}
            raise

    def exchange_external_token(req, auth_v2):
        payload, issuer_cfg = verify_external_identity(req.get("external_token"), auth_v2=auth_v2)
        if payload is None:
            return {"error": "external_token_invalid"}
        iss = payload["iss"]
        sub = payload["sub"]
        uid = user_cursor.get_identity_uid(iss, sub)
        if uid is None:
            if not issuer_cfg.get("allow_auto_create", False):
                return {"error": "external_not_linked"}
            uid = auto_create_external_user(payload, sub, auth_v2=auth_v2)
            if uid is None:
                return {"error": "conflict"}
            # 建号后绑定；失败说明并发请求刚绑定同一身份，回滚本次建号
            if not user_cursor.bind_identity(iss, sub, uid):
                existing_uid = user_cursor.get_identity_uid(iss, sub)
                user_cursor.delete_user(uid)
                if existing_uid is None:
                    return {"error": "auth_service_unavailable" if auth_v2 else "conflict"}
                uid = existing_uid
            else:
                badges_changed(new_user=True)
        row = user_cursor.uid_query(uid)
        if not row:
            return {"error": "external_token_invalid"}
        if auth_v2 and row[0][4] == "pending":
            return {"error": "pending_activation"}
        if row[0][4] in _BLOCKED_STATS or _content_block(uid, row[0][4]) == "account_banned":
            return {"error": "account_banned" if auth_v2 else "user_banned"}
        return create_session_for_user(
            uid, req.get("device_id"), req.get("device_name"), req.get("platform", 0),
            auth_v2=auth_v2,
        )

    @api("/auth/external/bind", methods=["POST"])
    def external_bind(req):
        """
        将外部平台身份绑定到当前本地账号
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        payload, _issuer_cfg = verify_external_identity(req.get("external_token"))
        if payload is None:
            return {"error": "external_token_invalid"}
        iss = payload["iss"]
        sub = payload["sub"]
        uid = identity["uid"]
        existing = user_cursor.get_identity_uid(iss, sub)
        if existing == uid:
            return {"success": True}
        if existing is not None:
            return {"error": "external_already_linked"}
        if not user_cursor.bind_identity(iss, sub, uid):
            # 身份被抢占，或该 issuer 下已有其他绑定（UNIQUE(uid, iss)）
            return {"error": "external_already_linked"}
        return {"success": True}

    @api("/auth/external/unbind", methods=["POST"])
    def external_unbind(req):
        """
        解绑当前账号在指定 issuer 下的外部身份
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        iss = req.get("iss")
        if not isinstance(iss, str) or not iss:
            return {"error": "invalid_request"}
        if not user_cursor.unbind_identity(identity["uid"], iss):
            return {"error": "not_found"}
        return {"success": True}

    @api("/auth/external/list", methods=["POST"])
    def external_list(req):
        """
        列出当前账号已绑定的外部身份
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        identities = [
            {"iss": row[0], "sub": row[1], "created_at": row[2]}
            for row in user_cursor.list_identities(identity["uid"])
        ]
        return {"identities": identities}

    def _resolve_session_target(req, identity):
        """
        解析会话管理请求的目标用户与当前会话 id
        """
        uid = identity["uid"]
        current_sid = identity.get("sid")
        target_uid = req.get("target_uid")
        if target_uid is not None:
            if not isinstance(target_uid, int):
                return None, None
            operator = verify_manager(uid, identity.get("password"))
            if operator is None:
                return None, None
            if resolve_managed_target(operator[4], target_uid) is None:
                return None, None
            uid = target_uid
            current_sid = None
        return uid, current_sid

    @api("/auth/sessions/list", methods=["POST"])
    def list_auth_sessions(req):
        """
        列出当前用户的活跃会话
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        sessions = []
        for row in user_cursor.list_sessions(uid):
            session_id, created_at, last_seen_at, expires_at, _version, ip, ua, device_id, device_name, label, platform, location = row
            sessions.append({
                "session_id": session_id,
                "created_at": int(created_at),
                "last_seen_at": int(last_seen_at),
                "expires_at": int(expires_at),
                "ip": ip or "",
                "ua": ua or "",
                "device_id": device_id or "",
                "device_name": device_name or "",
                "label": label or "",
                "platform": platform or 0,
                "location": location or "",
                "is_current": session_id == current_sid,
            })
        return {
            "sessions": sessions,
            "max_per_user": int(read_config().get("jwt_max_per_user", 5)),
        }

    @api("/auth/sessions/revoke", methods=["POST"])
    def revoke_auth_session(req):
        """
        按 session_id 吊销指定会话（踢出设备
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        session_id = req.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return {"error": "invalid_request"}
        if session_id == current_sid:
            return {"error": "current_session"}
        if not user_cursor.session_is_active(session_id, uid):
            return {"error": "not_found"}
        user_cursor.revoke_session(session_id, uid, reason="device_management")
        if not run_critical_side_effect(
            "disconnect_session_owner",
            lambda: instant_contact.disconnect_session(session_id)
        ):
            return {"error": "unavailable"}
        return {"success": True}

    @api("/auth/sessions/revoke_all", methods=["POST"])
    def revoke_all_other_sessions(req):
        """
        吊销除当前会话外的全部会话
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        target_uid = req.get("target_uid")
        if target_uid is not None:
            # 管理员操作目标用户：属于强制下线，不是用户自己在别处退出
            user_cursor.revoke_sessions(uid, reason="admin_revoke")
            if not run_critical_side_effect(
                "disconnect_user_owner",
                lambda: instant_contact.disconnect_user(uid)
            ):
                return {"error": "unavailable"}
            return {"success": True}
        # 普通用户
        disconnect_failed = False
        for session_id, *_rest in user_cursor.list_sessions(uid):
            if session_id == current_sid:
                continue
            user_cursor.revoke_session(session_id, uid, reason="device_management")
            if not run_critical_side_effect(
                "disconnect_session_owner",
                lambda sid=session_id: instant_contact.disconnect_session(sid)
            ):
                disconnect_failed = True
        if disconnect_failed:
            return {"error": "unavailable"}
        return {"success": True}

    @api("/auth/sessions/rename", methods=["POST"])
    def rename_auth_session(req):
        """
        为指定会话的设备设置自定义标签（实则就是 rename）
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        session_id = req.get("session_id")
        label = req.get("label")
        if not isinstance(session_id, str) or not session_id:
            return {"error": "invalid_request"}
        if not isinstance(label, str):
            return {"error": "invalid_request"}
        # 验证会话所有权
        owner = user_cursor.session_owner(session_id)
        if not owner or owner[0] != uid:
            return {"error": "not_found"}
        device_id = owner[1]
        if not device_id:
            return {"error": "no_device_id"}
        # 更新设备标签
        success = user_cursor.rename_device(uid, device_id, label)
        if not success:
            return {"error": "update_failed"}
        return {"success": True}

    # d e p r e c a t e d ! ! pls !
    @api("/auth/tokens/list", methods=["POST"])
    def list_auth_tokens(req):
        """
        [deprecated] 请使用 /auth/sessions/list
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        tokens = []
        for session_row in user_cursor.list_sessions(uid):
            (session_id, created_at, last_seen_at, expires_at,
             _version, ip, ua) = session_row[:7]
            tokens.append({
                "jti": session_id,
                "session_id": session_id,
                "issued_at": int(created_at),
                "last_seen_at": int(last_seen_at),
                "expires_at": int(expires_at),
                "ip": ip or "",
                "ua": ua or "",
                "is_current": session_id == current_sid,
            })
        return {
            "tokens": tokens,
            "sessions": tokens,
            "max_per_user": int(read_config().get("jwt_max_per_user", 5)),
        }

    @api("/auth/tokens/revoke", methods=["POST"])
    def revoke_auth_token(req):
        """
        [deprecated] 请使用 /auth/sessions/revoke
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        session_id = req.get("session_id") or req.get("jti")
        if not isinstance(session_id, str) or not session_id:
            return {"error": "invalid_request"}
        if session_id == current_sid:
            return {"error": "current_session"}
        if not user_cursor.session_is_active(session_id, uid):
            return {"error": "not_found"}
        user_cursor.revoke_session(session_id, uid, reason="device_management")
        if not run_critical_side_effect(
            "disconnect_session_owner",
            lambda: instant_contact.disconnect_session(session_id)
        ):
            return {"error": "unavailable"}
        return {"success": True}

    @api("/auth/logout", methods=["POST"])
    def logout_current_token(req):
        """
        登出
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        sid = identity.get("sid")
        if sid:
            user_cursor.revoke_session(sid, identity["uid"], reason="logout")
            run_critical_side_effect(
                "disconnect_session_owner",
                lambda: instant_contact.disconnect_session(sid)
            )
        return {"success": True}

    @api("/auth/devices/list", methods=["POST"])
    def list_devices(req):
        """
        列出用户的所有设备记录
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, _current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        devices = []
        for device_id, device_name, platform, last_seen, label in user_cursor.list_devices(uid):
            devices.append({
                "device_id": device_id,
                "device_name": device_name,
                "platform": platform,
                "last_seen": int(last_seen),
                "label": label or "",
            })
        return {"devices": devices}

    @api("/auth/devices/update_label", methods=["POST"])
    def update_device_label(req):
        """
        更新设备的用户自定义标签
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid = identity["uid"]
        device_id = req.get("device_id")
        label = req.get("label", "")
        if not isinstance(device_id, str) or not device_id:
            return {"error": "invalid_request"}
        if not isinstance(label, str):
            return {"error": "invalid_request"}
        if len(label) > 64:
            label = label[:64]
        user_cursor.update_device_label(uid, device_id, label)
        return {"success": True}

    @api("/auth/devices/revoke", methods=["POST"])
    def revoke_device(req):
        """
        吊销指定设备的所有会话
        """
        identity = flask_g.get("auth_identity")
        if identity is None:
            return {"error": "not_authenticated"}
        uid, _current_sid = _resolve_session_target(req, identity)
        if uid is None:
            return {"error": "forbidden"}
        device_id = req.get("device_id")
        if not isinstance(device_id, str) or not device_id:
            return {"error": "invalid_request"}
        sessions_revoked = 0
        disconnect_failed = False
        for row in user_cursor.list_sessions(uid):
            session_id = row[0]
            sess_device_id = row[7]
            if sess_device_id == device_id:
                user_cursor.revoke_session(session_id, uid, reason="device_management")
                if not run_critical_side_effect(
                    "disconnect_session_owner",
                    lambda sid=session_id: instant_contact.disconnect_session(sid)
                ):
                    disconnect_failed = True
                sessions_revoked += 1
        if disconnect_failed:
            return {"error": "unavailable"}
        return {"success": True, "sessions_revoked": sessions_revoked}

    @api("/auth/validate", methods=["POST"])
    def validate_token(req):
        if req.get('envelope_probe') is True and 'token' not in req:
            return {'error': 'not_authenticated', 'envelope_version': 2}
        identity = flask_g.get("auth_identity")
        if identity is None or "auth_version" not in identity:
            return {"error": "not_authenticated"}
        row = get_user_row(identity["uid"])
        if row is None:
            return {"error": "token_expired"}
        return {"valid": True, "uid": identity["uid"], "stat": row[4]}

    @api("/auth/query_self", methods=["POST"])
    def query_self(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        info = user_cursor.uid_query(uid)
        if not info:
            return json.dumps({"success": False, "error": "not_found"})
        return json.dumps(self_profile(info[0]), ensure_ascii=False)

    def self_profile(row):
        # 仅限本人
        restriction = None
        if punishments_cursor is not None:
            active = punishments_cursor.active_restriction(row[0])
            if active is not None and active[2] in ("ban", "mute"):
                restriction = {
                    "kind": active[2],
                    "reason": active[3],
                    "expires_at": active[6],
                }
        return {
            "uid": row[0],
            "username": row[1],
            "email": row[2],
            "stat": row[4],
            "create_time": row[5],
            "personal_sign": row[6],
            "introduction": row[7],
            "public_email": public_email_visible(row),
            "show_read_status": show_read_status_visible(row),
            "show_online_status": show_online_status_visible(row),
            # 当前生效的禁言/封禁
            "restriction": restriction,
        }

    @api("/auth/change_pwd", methods=["POST"])
    def change_pwd(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            new_pwd = req["new_pwd"]
            if not verify_password_strict(uid, pwd):
                return bool_res()[False]
            if not password_allowed(new_pwd, read_config()) or not user_cursor.change_pwd(uid, new_pwd):
                return bool_res()[False]
            return bool_res()[run_critical_side_effect(
                "disconnect_user", lambda: instant_contact.disconnect_user(uid)
            )]
        except Exception:
            return bool_res()[False]

    @app.route('/auth/captcha')
    def get_captcha():
        cfg = read_config()
        captcha = cfg.get("captcha", False)
        if not captcha:
            return {}
        # 此端点仅服务图片验证码
        if captcha_service.is_third_party(cfg.get("captcha_provider", "image")):
            return {}
        token = register_tool.generate_captcha(port_api, ImgCaptcha, locks['captcha'])
        with open('res/{}/captcha/{}.png'.format(port_api, token), "rb") as captcha_file:
            ret_b64 = base64.b64encode(captcha_file.read()).decode("utf-8")
        return {"pic" : ret_b64, "stamp" : token}, {"Cache-Control": "no-store"}

    @app.route('/auth/captcha/page')
    def get_captcha_page():
        """
        验证码 HTML
       """ 
        cfg = read_config()
        if not cfg.get("captcha", False):
            return Response("Captcha is disabled.", status=404, mimetype="text/plain")
        provider = cfg.get("captcha_provider", "image")
        site_key = cfg.get("captcha_site_key", "")
        html, _, _ = captcha_service.render_page(provider, site_key)
        if html is None:
            return Response("Captcha provider not configured.", status=400, mimetype="text/plain")
        return Response(html, mimetype="text/html", headers={"Cache-Control": "no-store"})

    @api("/auth/change_email_verify", methods=['POST'])
    def change_email_verify(req):
        uid = req["uid"]
        pwd = req["password"]

        if not verify_user(uid, pwd):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None or user_row[4] != 'root':
            return bool_res()[False]
        
        new_stat = req["change_to"]
        if new_stat:
            verify_email = req["verify_email"]
            email_password = req["email_password"]
            update_config(lambda cfg: cfg.update({
                "email_activate": verify_email,
                "email_password": email_password,
            }))
        else:
            update_config(lambda cfg: cfg.update({
                "email_activate": "",
                "email_password": "",
            }))
        return bool_res()[True]
        
    @app.route("/auth/uid/<uid>")
    def query_uid(uid):
        info = user_cursor.uid_query(uid)
        if not len(info):
            return {}
        ret = {
            "uid" : info[0][0],
            "username" : info[0][1],
            "email" : info[0][2] if public_email_visible(info[0]) else "",
            "stat" : info[0][4],
            "create_time" : info[0][5],
            "personal_sign" : info[0][6],
            "introduction" : info[0][7]
        }
        return ret

    @app.route("/auth/uids")
    def query_uids():
        """批量取用户公开信息
        """
        raw = flask_request.args.get("uids", "")
        uids = []
        for token in raw.split(","):
            token = token.strip()
            if token.isdigit() and len(uids) < 100:
                uids.append(token)
        ret = {}
        for uid in uids:
            info = user_cursor.uid_query(uid)
            if not len(info):
                continue
            ret[uid] = {
                "uid": info[0][0],
                "username": info[0][1],
                "email": info[0][2] if public_email_visible(info[0]) else "",
                "stat": info[0][4],
                "create_time": info[0][5],
                "personal_sign": info[0][6],
                "introduction": info[0][7]
            }
        return ret

    @app.route("/auth/username/<username>")
    def query_username(username):
        info = user_cursor.username_query(username)
        if not len(info):
            return {}
        ret = {
            "uid" : info[0][0],
            "username" : info[0][1],
            "email" : info[0][2] if public_email_visible(info[0]) else "",
            "stat" : info[0][4],
            "create_time" : info[0][5],
            "personal_sign" : info[0][6],
            "introduction" : info[0][7]
        }
        return ret

    @api("/auth/change_email", methods=['POST'])
    def change_email(req):
        uid = req["uid"]
        pwd = req["password"]
        if not verify_password_strict(uid, pwd):
            return bool_res()[False]
        new_email = req["new_email"]
        return bool_res()[user_cursor.change_email(uid, new_email)]

    @api("/auth/register", methods=['POST'])
    def register(req):
        username = req.get("username")
        password = req.get("password")
        cfg = read_config()
        if not cfg.get("allow_register", True):
            return {"error": "register_disabled"}
        is_captcha = cfg.get("captcha", False)
        is_email_activate = cfg.get("email_activate", "")
        if (not isinstance(username, str) or len(username) < int(cfg.get("min_username_length", 4))
                or not password_allowed(password, cfg)):
            return bool_res()[False]
        
        if is_captcha:
            provider = cfg.get("captcha_provider", "image")
            if captcha_service.is_third_party(provider):
                token = req.get("captcha_token", "")
                if not captcha_service.verify_token(provider, cfg.get("captcha_secret", ""), token):
                    return {"error": "captcha_invalid"}
            else:
                captcha_stamp = req.get("captcha_stamp")
                captcha_code = req.get("captcha_code")
                captcha_ok, _ = register_tool.verify_captcha(port_api, captcha_stamp, captcha_code, locks['captcha'])
                if not captcha_ok:
                    # 验证码错误/过期/已消费：该 stamp 已被作废，客户端需刷新后重试
                    return {"error": "captcha_invalid"}
        
        email = None
        if "email" in req.keys():
            email = req["email"] 
        
        if is_email_activate and not email:
            return bool_res()[False]
        initial_stat = "pending" if is_email_activate else "user"
        succeeded = user_cursor.user_create(username, password, time.time(), email, stat=initial_stat)
        if not succeeded:
            return bool_res()[False]
        target_uid = user_cursor.username_query(username)[0][0]
        if is_email_activate and not register_tool.email_code_async(
                cfg["email_activate"], port_api, email, cfg["email_password"],
                locks['config'], locks['activate'], uid=target_uid, purpose="activate"):
            user_cursor.delete_user(target_uid)
            return bool_res()[False]
        if not ensure_notification_table(target_uid):
            user_cursor.delete_user(target_uid)
            return bool_res()[False]
        apply_default_join_targets(target_uid, cfg)
        if initial_stat == "user":
            badges_changed(new_user=True)
        return bool_res()[True]

    @api("/auth/activate", methods=["POST"])
    def activate(req):
        uid = req.get("uid")
        activate_code = req.get("activate_code")
        uid_row = get_user_row(uid)
        if uid_row is None or uid_row[4] == "banned" or _active_ban(uid_row[0]) is not None:
            return bool_res()[False]
        email = uid_row[2]
        if uid_row[4] != "pending":
            return bool_res()[uid_row[4] not in _BLOCKED_STATS]
        if not register_tool.verify_email(port_api, email, activate_code, locks['activate'],
                                          uid=uid, purpose="activate"):
            return bool_res()[False]
        activated = user_cursor.activate_pending(uid, email)
        if activated:
            badges_changed()
            register_tool.consume_email_code(port_api, email, activate_code, locks['activate'],
                                             uid=uid, purpose="activate")
        return bool_res()[activated]

    @api("/auth/resend_activation", methods=["POST"], resolve_identity=False)
    def resend_activation(req):
        uid = req["uid"]
        password = req["password"]
        if not user_cursor.verify_user(uid, password):
            return bool_res()[False]
        uid_row = get_user_row(uid)
        if uid_row is None or uid_row[4] == "banned" or _active_ban(uid_row[0]) is not None:
            return bool_res()[False]
        if uid_row[4] == "banned":
            return bool_res()[False]
        if uid_row[4] != "pending":
            # 已经激活过：不需要再发，按成功处理（幂等）
            return bool_res()[True]
        email = uid_row[2]
        cfg = read_config()
        sender_email = cfg.get("email_activate", "")
        if not email or not sender_email:
            return bool_res()[False]
        return bool_res()[register_tool.email_code_async(
            sender_email, port_api, email, cfg.get("email_password", ""),
            locks['config'], locks['activate'], uid=uid_row[0], purpose="activate")]

    @api("/auth/forgot_password", methods=["POST"])
    def forgot_password(req):
        email = req.get("email")
        if not isinstance(email, str) or not email:
            return bool_res()[False]
        cfg = read_config()
        sender_email = cfg.get("email_activate", "")
        if not sender_email:
            return bool_res()[False]
        email_pwd = cfg.get("email_password", "")
        rows = user_cursor.email_query(email)
        if not rows:
            # 邮箱不存在也统一返回 False，不泄露账号信息
            return bool_res()[False]
        try:
            if not register_tool.email_code_async(
                    sender_email, port_api, email, email_pwd,
                    locks['config'], locks['activate'], uid=rows[0][0], purpose="reset"):
                return bool_res()[False]
        except Exception as e:
            print("[WARN] forgot_password email send failed: {}".format(e))
            return bool_res()[False]
        return bool_res()[True]

    @api("/auth/reset_password", methods=["POST"])
    def reset_password(req):
        email = req.get("email")
        activate_code = req.get("activate_code")
        new_pwd = req.get("new_pwd")
        if not isinstance(email, str) or not email:
            return bool_res()[False]
        if not password_allowed(new_pwd, read_config()):
            return bool_res()[False]
        try:
            code = int(activate_code)
        except (TypeError, ValueError):
            return bool_res()[False]
        if isinstance(activate_code, str) and re.fullmatch(r"[0-9]{6}", activate_code):
            activate_code = int(activate_code)
        rows = user_cursor.email_query(email)
        if not rows:
            return bool_res()[False]
        uid = rows[0][0]
        if not register_tool.verify_email(port_api, email, code, locks['activate'],
                                          uid=uid, purpose="reset"):
            return bool_res()[False]
        if not user_cursor.change_pwd(uid, new_pwd):
            return bool_res()[False]
        register_tool.consume_email_code(port_api, email, code, locks['activate'],
                                         uid=uid, purpose="reset")
        return bool_res()[run_critical_side_effect(
            "disconnect_user", lambda: instant_contact.disconnect_user(uid)
        )]

     

    @api("/auth/change_auth", methods=["POST"])
    def change_auth(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            oped = req["change_uid"]
            new_auth = req["new_auth"]
            return bool_res()[perform_managed_auth_change(uid, pwd, oped, new_auth)]
        except Exception:
            return bool_res()[False]

    def badges_changed(*, new_user=False):
        def push():
            if new_user and not any("user" in b["auto_roles"] for b in badges.read_templates(user_cursor)):
                return
            instant_contact.push_badges_changed()
        run_side_effect("badges_changed", push)

    @api("/auth/badges/list", methods=["POST"])
    def badge_list(req):
        if not verify_user(req.get("uid"), req.get("password")):
            return {"success": False, "error": "forbidden"}
        try:
            return badges.list_badges(user_cursor, int(req["uid"]))
        except Exception:
            return {"success": False, "error": "unavailable"}

    def change_badge(req, action):
        check = verify_manager if action == "grant" else verify_root
        if check(req.get("uid"), req.get("password")) is None:
            return {"success": False, "error": "forbidden"}
        try:
            badge_id = badges.change(user_cursor, int(req["uid"]), action, req)
        except badges.BadgeError as exc:
            return {"success": False, "error": str(exc)}
        except Exception:
            return {"success": False, "error": "unavailable"}
        badges_changed()
        return {"success": True, "id": badge_id}

    @api("/auth/badges/save", methods=["POST"])
    def badge_save(req):
        return change_badge(req, "save")

    @api("/auth/badges/delete", methods=["POST"])
    def badge_delete(req):
        return change_badge(req, "delete")

    @api("/auth/badges/grant", methods=["POST"])
    def badge_grant(req):
        return change_badge(req, "grant")

    @api("/auth/manage/create", methods=["POST"])
    def manage_create_user(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            username = req["username"]
            target_password = req["target_password"]
            new_auth = req.get("new_auth", "user")
            email = req["email"] if "email" in req else None

            operator = verify_manager(uid, pwd)
            if operator is None:
                return bool_res()[False]
            if new_auth == "banned":
                return bool_res()[False]
            if not can_manage_auth(operator[4], new_auth):
                return bool_res()[False]
            cfg = read_config()
            if (not isinstance(username, str) or len(username) < int(cfg.get("min_username_length", 4))
                    or not password_allowed(target_password, cfg)):
                return bool_res()[False]

            if not user_cursor.user_create(username, target_password, time.time(), email, stat=new_auth):
                return bool_res()[False]

            target = user_cursor.username_query(username)
            if not target:
                return bool_res()[False]

            target_uid = target[0][0]
            extra_updates = {}
            if "sign" in req:
                extra_updates["sign"] = req["sign"]
            if "introduction" in req:
                extra_updates["introduction"] = req["introduction"]

            if extra_updates and not user_cursor.update_user(target_uid, **extra_updates):
                user_cursor.delete_user(target_uid)
                return bool_res()[False]

            if not ensure_notification_table(target_uid):
                user_cursor.delete_user(target_uid)
                return bool_res()[False]
            apply_default_join_targets(target_uid, cfg)
            badges_changed()
            return bool_res()[True]
        except Exception:
            return bool_res()[False]

    @api("/auth/manage/update", methods=["POST"])
    def manage_update_user(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            target_uid = req["change_uid"]
            next_auth = un_optional_managed_auth(req.get("new_auth"))

            operator = verify_manager(uid, pwd)
            if operator is None:
                return bool_res()[False]

            target = resolve_managed_target(operator[4], target_uid, next_auth=next_auth)
            if target is None:
                return bool_res()[False]

            if next_auth == "banned":
                return bool_res()[False]
            if next_auth is not None and target[4] == "banned":
                # 被封禁账号先解封
                return bool_res()[False]
            updates = collect_managed_updates(req, next_auth=next_auth)
            if not updates:
                return bool_res()[False]
            cfg = read_config()
            if "username" in updates and (
                    not isinstance(updates["username"], str)
                    or len(updates["username"]) < int(cfg.get("min_username_length", 4))):
                return bool_res()[False]
            if "password" in updates and not password_allowed(updates["password"], cfg):
                return bool_res()[False]

            if not user_cursor.update_user_with_root_guard(target_uid, **updates):
                return bool_res()[False]
            profile_changed('user', target_uid, *(
                'personal_sign' if field == 'sign' else field
                for field in ('username', 'sign', 'introduction') if field in updates))

            if "password" in updates or next_auth is not None:
                user_cursor.bump_auth_version(target_uid)
                if next_auth is not None:
                    badges_changed()
                if not run_critical_side_effect(
                    "disconnect_user",
                    lambda: instant_contact.disconnect_user(target_uid)
                ):
                    return bool_res()[False]

            if next_auth is not None:
                notify_user(target_uid, "auth.stat.changed", "账号状态已变更", "你的账号状态已更新为 {}。".format(next_auth), sender=uid, meta={"new_auth" : next_auth})
            return bool_res()[True]
        except Exception:
            return bool_res()[False]

    @api("/auth/manage/ban", methods=["POST"])
    def manage_ban_user(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            target_uid = req["change_uid"]
            return bool_res()[perform_managed_ban(uid, pwd, target_uid)]
        except Exception:
            return bool_res()[False]

    @api("/auth/manage/unban", methods=["POST"])
    def manage_unban_user(req):
        """解封：撤销完全封禁处罚"""
        try:
            uid = req["uid"]
            pwd = req["password"]
            target_uid = req["change_uid"]
            return bool_res()[perform_managed_unban(uid, pwd, target_uid)]
        except Exception:
            return bool_res()[False]

    @api("/auth/manage/delete", methods=["POST"])
    def manage_delete_user(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            target_uid = int(req["change_uid"])

            operator = verify_manager(uid, pwd)
            if operator is None:
                return bool_res()[False]

            target = resolve_managed_target(operator[4], target_uid, deleting=True)
            if target is None:
                return bool_res()[False]

            if target[4] == "root" and user_cursor.count_users_with_stat("root") <= 1:
                return bool_res()[False]

            if not user_cursor.delete_user_with_root_guard(target_uid):
                return bool_res()[False]

            badges_changed()
            user_cursor.delete_tokens(target_uid)

            if not run_critical_side_effect(
                "disconnect_deleted_user",
                lambda: instant_contact.disconnect_user(target_uid)
            ):
                return bool_res()[False]
            run_side_effect(
                "clean_deleted_user_state",
                lambda: clean_deleted_user_state(target_uid)
            )
            run_side_effect(
                "delete_user_notification_table",
                lambda: notification_cursor.delete_user_table(target_uid)
            )
            return bool_res()[True]
        except Exception:
            return bool_res()[False]

    @api("/auth/manage/list", methods=['POST'])
    def manage_list_users(req):
        try:
            uid = req["uid"]
            pwd = req["password"]

            if verify_manager(uid, pwd) is None:
                return json.dumps({"success": False, "error": "forbidden"})

            offset = parse_int_setting(req.get("offset", 0), minimum=0)
            limit = parse_int_setting(req.get("limit", 50), minimum=1)
            limit = min(limit, 500)
            raw_query = req.get("query")
            if raw_query is not None and not isinstance(raw_query, str):
                return json.dumps({"success": False, "error": "invalid_request"})
            query = (raw_query or "").strip()
            sort = req.get("sort", "time")
            if sort not in ("time", "name"):
                return json.dumps({"success": False, "error": "invalid_request"})

            total = user_cursor.count_users(query or None)
            rows = user_cursor.list_users(
                limit=limit, offset=offset, query=query or None, sort=sort)

            return json.dumps({
                "users" : [serialize_user_summary(row) for row in rows],
                "offset" : offset,
                "limit" : limit,
                "total" : total,
                "sort" : sort,
                "has_more" : offset + len(rows) < total
            }, ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "unavailable"})
    
    @api("/auth/change_sign", methods=['POST'])
    def change_sign(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        new_sign = req["new_sign"]
        max_sign = read_config().get("max_sign_length", 100)
        if max_sign > 0 and len(str(new_sign)) > max_sign:
            return bool_res()[False]
        user_cursor.change_sign(uid, new_sign)
        profile_changed('user', uid, 'personal_sign')
        return bool_res()[True]
    
    @api("/auth/change_introduction", methods=["POST"])
    def change_introduction(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        new_intro = req["new_introduction"]
        # #16: 校验简介长度
        max_intro = read_config().get("max_introduction_length", 500)
        if max_intro > 0 and len(str(new_intro)) > max_intro:
            return bool_res()[False]
        user_cursor.change_introduction(uid, new_intro)
        profile_changed('user', uid, 'introduction')
        return bool_res()[True]

    @api("/auth/change_public_email", methods=["POST"])
    def change_public_email(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        public = req.get("public_email")
        if not isinstance(public, bool):
            return bool_res()[False]
        user_cursor.set_public_email(uid, public)
        return bool_res()[True]

    @api("/auth/change_privacy", methods=["POST"])
    def change_privacy(req):
        """
        修改隐私开关（已读状态、在线状态）
        """
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        changed = {}
        if "show_read_status" in req:
            value = req.get("show_read_status")
            if not isinstance(value, bool):
                return json.dumps({"success": False, "error": "invalid_request"})
            user_cursor.set_show_read_status(uid, value)
            changed["show_read_status"] = value
        if "show_online_status" in req:
            value = req.get("show_online_status")
            if not isinstance(value, bool):
                return json.dumps({"success": False, "error": "invalid_request"})
            user_cursor.set_show_online_status(uid, value)
            changed["show_online_status"] = value
        if not changed:
            return json.dumps({"success": False, "error": "invalid_request"})
        # 单用户多端同步
        try:
            payload = {"type": "PRIVACY.UPDATED"}
            payload.update(changed)
            instant_contact.push_raw(uid, payload)
        except Exception:
            pass
        # 关闭在线状态
        if changed.get("show_online_status") is False:
            try:
                instant_contact.presence_hidden(uid)
            except Exception:
                pass
        # 重新开启且在线的用户
        if changed.get("show_online_status") is True:
            try:
                instant_contact.presence_shown(uid)
            except Exception:
                pass
        return bool_res()[True]
    
    @api("/auth/change_captcha", methods=['POST'])
    def change_captcha(req):
        uid = req["uid"]
        pwd = req["password"]
        final_stat = req["change_to"]
        if not verify_user(uid, pwd):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None or user_row[4] != 'root':
            return bool_res()[False]
        provider = req.get("captcha_provider")
        if isinstance(provider, str) and provider:
            provider = provider.strip().lower()
            if provider != captcha_service.IMAGE_PROVIDER and not captcha_service.is_third_party(provider):
                return {"error": "invalid_request"}
        else:
            provider = None

        def apply(cfg):
            cfg["captcha"] = final_stat
            if provider is not None:
                cfg["captcha_provider"] = provider
            site_key = req.get("captcha_site_key")
            if isinstance(site_key, str) and site_key:
                cfg["captcha_site_key"] = site_key
            secret = req.get("captcha_secret")
            if isinstance(secret, str) and secret:
                cfg["captcha_secret"] = secret

        update_config(apply)
        return bool_res()[True]

    @api("/auth/change_rate_limits", methods=['POST'])
    def change_rate_limits(req):
        """
        更新端点速率限制配置。
        仅 root 用户可操作。
        
        示例：
        {
            "uid": 0,
            "password": "xxx",
            "rate_limits": {
                "default":        {"requests": 60, "range": 60},
                "/auth/login":    {"requests": 10, "range": 60},
                "/auth/register": {"requests": 5,  "range": 300}
            }
        }
        传入 null 可清空所有速率限制
        """
        uid = req["uid"]
        pwd = req["password"]
        if not verify_user(uid, pwd):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None or user_row[4] != 'root':
            return bool_res()[False]
        if "rate_limits" not in req:
            return bool_res()[False]
        new_limits = req["rate_limits"]
        try:
            parse_limits(new_limits)
        except ValueError:
            return bool_res()[False]
        def change(cfg):
            if new_limits is None:
                cfg.pop("rate_limits", None)
            else:
                cfg["rate_limits"] = new_limits
        update_config(change)
        return bool_res()[True]

    @api("/auth/server_settings/query", methods=['POST'])
    def query_server_settings(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            if verify_root(uid, pwd) is None:
                return json.dumps({"success": False, "error": "forbidden"})
            return json.dumps(serialize_server_settings(read_config(), include_manage=True), ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "forbidden"})

    @api("/auth/server_settings/update", methods=['POST'])
    def update_server_settings(req):
        try:
            uid = req["uid"]
            pwd = req["password"]
            if verify_root(uid, pwd) is None:
                return json.dumps({"success": False, "error": "forbidden"})

            updates = {}

            if "server_name" in req:
                server_name = req["server_name"]
                if not isinstance(server_name, str):
                    return json.dumps({"success": False, "error": "forbidden"})
                server_name = server_name.strip()
                if not server_name:
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["server_name"] = server_name

            if "captcha" in req:
                if not isinstance(req["captcha"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["captcha"] = req["captcha"]

            if "file_last_time" in req:
                updates["file_last_time"] = parse_int_setting(req["file_last_time"], minimum=0)

            if "groups_limit" in req:
                updates["groups_limit"] = parse_int_setting(req["groups_limit"], minimum=1, allow_unlimited=True)

            if "single_group_max_people" in req:
                updates["single_group_max_people"] = parse_int_setting(req["single_group_max_people"], minimum=1, allow_unlimited=True)

            if "default_join_targets" in req:
                targets = normalize_default_join_targets(req["default_join_targets"])
                validate_default_join_targets(targets)
                updates["default_join_targets"] = targets

            if "max_file_size" in req:
                updates["max_file_size"] = parse_int_setting(req["max_file_size"], minimum=0, allow_unlimited=True)

            if "max_avatar_size" in req:
                updates["max_avatar_size"] = parse_int_setting(req["max_avatar_size"], minimum=0, allow_unlimited=True)

            if "user_storage_quota" in req:
                updates["user_storage_quota"] = parse_int_setting(req["user_storage_quota"], minimum=0, allow_unlimited=True)

            if "max_user_storage_quota" in req:
                updates["max_user_storage_quota"] = parse_int_setting(req["max_user_storage_quota"], minimum=0, allow_unlimited=True)

            if "max_sticker_storage_quota" in req:
                updates["max_sticker_storage_quota"] = parse_int_setting(req["max_sticker_storage_quota"], minimum=0, allow_unlimited=True)

            if "max_message_length" in req:
                updates["max_message_length"] = parse_int_setting(req["max_message_length"], minimum=1)

            if "max_request_message_length" in req:
                updates["max_request_message_length"] = parse_int_setting(req["max_request_message_length"], minimum=1)

            if "min_group_name_length" in req:
                updates["min_group_name_length"] = parse_int_setting(req["min_group_name_length"], minimum=1)

            if "max_group_name_length" in req:
                updates["max_group_name_length"] = parse_int_setting(req["max_group_name_length"], minimum=1)

            if "max_sign_length" in req:
                updates["max_sign_length"] = parse_int_setting(req["max_sign_length"], minimum=1, allow_unlimited=True)

            if "max_introduction_length" in req:
                updates["max_introduction_length"] = parse_int_setting(req["max_introduction_length"], minimum=1, allow_unlimited=True)

            if "max_post_content_length" in req:
                updates["max_post_content_length"] = parse_int_setting(req["max_post_content_length"], minimum=1, allow_unlimited=True)

            if "min_username_length" in req:
                updates["min_username_length"] = parse_int_setting(req["min_username_length"], minimum=4)

            if "min_password_length" in req:
                updates["min_password_length"] = parse_int_setting(req["min_password_length"], minimum=1)

            if "max_sticker_packs_per_user" in req:
                updates["max_sticker_packs_per_user"] = parse_int_setting(req["max_sticker_packs_per_user"], minimum=1, allow_unlimited=True)

            if "max_stickers_per_pack" in req:
                updates["max_stickers_per_pack"] = parse_int_setting(req["max_stickers_per_pack"], minimum=1, allow_unlimited=True)

            if "daily_sticker_pack_creation_limit" in req:
                updates["daily_sticker_pack_creation_limit"] = parse_int_setting(req["daily_sticker_pack_creation_limit"], minimum=1, allow_unlimited=True)

            if "max_sticker_size" in req:
                updates["max_sticker_size"] = parse_int_setting(req["max_sticker_size"], minimum=1, allow_unlimited=True)

            if "smtp_host" in req:
                if not isinstance(req["smtp_host"], str):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["smtp_host"] = req["smtp_host"].strip()

            if "smtp_port" in req:
                updates["smtp_port"] = parse_int_setting(req["smtp_port"], minimum=1)

            if "smtp_use_ssl" in req:
                if not isinstance(req["smtp_use_ssl"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["smtp_use_ssl"] = req["smtp_use_ssl"]

            # ---- 外部认证平台相关配置 ----
            if "allow_register" in req:
                if not isinstance(req["allow_register"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["allow_register"] = req["allow_register"]

            if "external_auth_url" in req:
                value = req["external_auth_url"]
                if not isinstance(value, str):
                    return json.dumps({"success": False, "error": "invalid_request"})
                value = value.strip().rstrip("/")
                # 只允许 http(s)，否则客户端 WebView 可能被 javascript: 之类注入
                if value and not (value.startswith("http://") or value.startswith("https://")):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["external_auth_url"] = value

            if "platform_auth_enabled" in req:
                if not isinstance(req["platform_auth_enabled"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["platform_auth_enabled"] = req["platform_auth_enabled"]

            if "platform_auth_issuer" in req:
                value = req["platform_auth_issuer"]
                if not isinstance(value, str):
                    return json.dumps({"success": False, "error": "invalid_request"})
                value = value.strip().rstrip("/")
                if value and not (value.startswith("http://") or value.startswith("https://")):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["platform_auth_issuer"] = value

            if "platform_auth_allow_ips" in req:
                value = req["platform_auth_allow_ips"]
                if not isinstance(value, str):
                    return json.dumps({"success": False, "error": "invalid_request"})
                parts = [item.strip() for item in value.split(",") if item.strip()]
                for spec in parts:
                    try:
                        ipaddress.ip_network(spec, strict=False)
                    except ValueError:
                        return json.dumps({"success": False, "error": "invalid_request"})
                updates["platform_auth_allow_ips"] = ",".join(parts)

            if "platform_auth_shared_token" in req:
                value = req["platform_auth_shared_token"]
                if not isinstance(value, str) or len(value) > 128:
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["platform_auth_shared_token"] = value.strip()

            if "reverse_proxy_enabled" in req:
                if not isinstance(req["reverse_proxy_enabled"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["reverse_proxy_enabled"] = req["reverse_proxy_enabled"]

            if "proxy_count" in req:
                updates["proxy_count"] = parse_int_setting(req["proxy_count"], minimum=0)

            if "trusted_proxy_cidrs" in req:
                value = req["trusted_proxy_cidrs"]
                if not isinstance(value, str):
                    return json.dumps({"success": False, "error": "invalid_request"})
                parts = [item.strip() for item in value.split(",") if item.strip()]
                for spec in parts:
                    try:
                        ipaddress.ip_network(spec, strict=False)
                    except ValueError:
                        return json.dumps({"success": False, "error": "invalid_request"})
                updates["trusted_proxy_cidrs"] = ",".join(parts)

            if "transport_encryption_mode" in req:
                if req["transport_encryption_mode"] not in ("required", "optional"):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["transport_encryption_mode"] = req["transport_encryption_mode"]

            if "plaintext_shared_secret" in req:
                value = req["plaintext_shared_secret"]
                if not isinstance(value, str) or len(value) > 256:
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["plaintext_shared_secret"] = value.strip()

            if "ws_auth_concurrency" in req:
                updates["ws_auth_concurrency"] = parse_int_setting(req["ws_auth_concurrency"], minimum=1)

            if "ws_auth_rate_limit" in req:
                updates["ws_auth_rate_limit"] = parse_int_setting(req["ws_auth_rate_limit"], minimum=0, allow_unlimited=True)

            if "ws_auth_fail_rate_limit" in req:
                updates["ws_auth_fail_rate_limit"] = parse_int_setting(req["ws_auth_fail_rate_limit"], minimum=0, allow_unlimited=True)

            if "ws_auth_anon_fail_rate_limit" in req:
                updates["ws_auth_anon_fail_rate_limit"] = parse_int_setting(req["ws_auth_anon_fail_rate_limit"], minimum=0, allow_unlimited=True)

            if "ws_msg_rate_limit" in req:
                updates["ws_msg_rate_limit"] = parse_int_setting(req["ws_msg_rate_limit"], minimum=0, allow_unlimited=True)

            if "ws_hotpath_merged" in req:
                if not isinstance(req["ws_hotpath_merged"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["ws_hotpath_merged"] = req["ws_hotpath_merged"]

            if "hot_cache_ttl_seconds" in req:
                updates["hot_cache_ttl_seconds"] = parse_int_setting(req["hot_cache_ttl_seconds"], minimum=0, allow_unlimited=True)

            if "jwt_expires_seconds" in req:
                updates["jwt_expires_seconds"] = parse_int_setting(req["jwt_expires_seconds"], minimum=60)

            if "jwt_refresh_expires_seconds" in req:
                updates["jwt_refresh_expires_seconds"] = parse_int_setting(req["jwt_refresh_expires_seconds"], minimum=60)

            if "jwt_max_per_user" in req:
                updates["jwt_max_per_user"] = parse_int_setting(req["jwt_max_per_user"], minimum=0, allow_unlimited=True)

            if "file_download_mode" in req:
                if req["file_download_mode"] not in ("redirect", "proxy"):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["file_download_mode"] = req["file_download_mode"]

            if "media_features" in req:
                if not isinstance(req["media_features"], bool):
                    return json.dumps({"success": False, "error": "invalid_request"})
                updates["media_features"] = req["media_features"]

            if "features" in req:
                try:
                    updates["features"] = merge_features(
                        read_config().get("features"), req["features"]
                    )
                except ValueError:
                    return json.dumps({"success": False, "error": "invalid_request"})

            if not updates:
                return json.dumps({"success": False, "error": "invalid_request"})

            def _apply(current):
                current.update(updates)
            cfg = update_config(_apply)
            # 重新加载 ws
            if "reverse_proxy_enabled" in updates or "proxy_count" in updates:
                apply_proxy_fix(cfg)
            return json.dumps(serialize_server_settings(cfg, include_manage=True), ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "unavailable"})

    @api("/auth/manage/signing_keys/list", methods=["POST"])
    def list_signing_keys(req):
        """
        列出本服 JWT 签名密钥
        """
        try:
            uid = req.get("uid")
            if uid is None or verify_root(uid, req.get("password")) is None:
                return {"error": "forbidden"}
            cfg = read_config()
            return {
                "keys": jwt_key_store.list_keys(),
                "signing_algorithm": jwt_signing_algorithm(cfg),
                "issuer": jwt_issuer(cfg),
                "jwks_uri": jwt_jwks_uri(cfg),
                "retention_days": jwt_key_retention_days(cfg),
            }
        except Exception as error:
            print("[ERR] 读取 JWT 签名密钥失败: {}".format(error))
            return {"error": "unavailable"}

    @api("/auth/manage/signing_keys/rotate", methods=["POST"])
    def rotate_signing_key(req):
        """
        轮换 JWT 签名密钥
        """
        try:
            uid = req.get("uid")
            if uid is None or verify_root(uid, req.get("password")) is None:
                return {"error": "forbidden"}
            algorithm = jwt_keys.normalize_algorithm(
                req.get("algorithm", "RS256"), default=None
            )
            if algorithm not in jwt_keys.ASYMMETRIC_ALGORITHMS:
                return {"error": "invalid_request"}
            activate = req.get("activate", True)
            if not isinstance(activate, bool):
                return {"error": "invalid_request"}
            issuer = req.get("issuer")
            if issuer is not None and (not isinstance(issuer, str) or len(issuer.strip()) > 512):
                return {"error": "invalid_request"}
            previous_algorithm = jwt_signing_algorithm()
            kid = jwt_key_store.rotate(
                algorithm, retention_days=jwt_key_retention_days()
            )
            if activate:
                def apply(cfg):
                    cfg["jwt_signing_algorithm"] = algorithm
                    if isinstance(issuer, str) and issuer.strip():
                        cfg["jwt_issuer"] = issuer.strip()
                update_config(apply)
            return {
                "success": True,
                "kid": kid,
                "algorithm": algorithm,
                "previous_algorithm": previous_algorithm,
                "signing_algorithm": jwt_signing_algorithm(),
                "jwks_uri": jwt_jwks_uri(),
            }
        except Exception as error:
            print("[ERR] 轮换 JWT 签名密钥失败: {}".format(error))
            return {"error": "unavailable"}

    @api("/notification/query_all", methods=['POST'])
    def query_all_notifications(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        # 默认只返回最近 500 条
        try:
            limit = int(req.get("limit", 500))
            offset = int(req.get("offset", 0))
        except (TypeError, ValueError):
            return bool_res()[False]
        limit = max(1, min(limit, 1000))
        offset = max(offset, 0)
        return serialize_notifications(
            notification_cursor.query_all_events(uid, limit=limit, offset=offset))

    @api("/notification/query_before", methods=['POST'])
    def query_notifications_before(req):
        """通知中心翻页"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        try:
            time_stamp = float(req["time_stamp"])
            limit = int(req.get("limit", 50))
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        limit = max(1, min(limit, 200))
        return serialize_notifications(
            notification_cursor.query_events_before(
                uid, time_stamp, limit=limit))

    @api("/notification/query_after", methods=['POST'])
    def query_notifications_after(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        try:
            time_stamp = float(req.get("time_stamp", 0))
        except (TypeError, ValueError):
            return bool_res()[False]
        return serialize_notifications(notification_cursor.query_events_after(uid, time_stamp))

    @api("/notification/delete_before", methods=['POST'])
    def delete_notifications_before(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        try:
            time_stamp = float(req["time_stamp"])
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        locked = _locked_notification_ids(uid)
        rows = notification_cursor.query_events_after(uid, 0)
        targets = [row[0] for row in rows
                   if row[1] <= time_stamp and row[0] not in locked]
        if targets:
            notification_cursor.delete_event_ids(uid, targets)
        return bool_res()[True]

    @api("/notification/delete_ids", methods=['POST'])
    def delete_notifications_by_ids(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        raw_ids = req.get("ids")
        if isinstance(raw_ids, str):
            # 兼容逗号
            raw_ids = [part for part in raw_ids.split(",") if part.strip()]
        if not isinstance(raw_ids, list):
            return bool_res()[False]
        locked = _locked_notification_ids(uid)
        keep = []
        blocked = False
        for item in raw_ids:
            try:
                nid = int(item)
            except (TypeError, ValueError):
                continue
            if nid in locked:
                blocked = True
                continue
            keep.append(nid)
        if keep:
            notification_cursor.delete_event_ids(uid, keep)
        if blocked:
            return {"success": False, "error": "punishment_locked"}
        return bool_res()[True]

    @api("/notification/delete_all", methods=['POST'])
    def delete_all_notifications(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        locked = _locked_notification_ids(uid)
        rows = notification_cursor.query_events_after(uid, 0)
        targets = [row[0] for row in rows if row[0] not in locked]
        if targets:
            notification_cursor.delete_event_ids(uid, targets)
        return bool_res()[True]

    @api("/notification/unread_count", methods=['POST'])
    def notification_unread_count(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        return json.dumps({"count": notification_cursor.unread_count(uid)}, ensure_ascii=False)

    @api("/notification/mark_read", methods=['POST'])
    def notification_mark_read(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        try:
            time_stamp = req.get("time_stamp")
            ids = req.get("ids")
            if time_stamp is not None:
                time_stamp = float(time_stamp)
                changed = notification_cursor.mark_read_until(uid, time_stamp)
            elif ids is not None:
                changed = notification_cursor.mark_read_ids(uid, ids)
            else:
                return json.dumps({"success": False, "error": "invalid_request"})
        except (TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        return json.dumps({"success": True, "changed": changed}, ensure_ascii=False)

    @api("/notification/mark_all_read", methods=['POST'])
    def notification_mark_all_read(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        changed = notification_cursor.mark_all_read(uid)
        return json.dumps({"success": True, "changed": changed}, ensure_ascii=False)

    @api("/notification/list", methods=['POST'])
    def notification_list(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        try:
            offset = max(int(req.get("offset", 0)), 0)
            take = min(max(int(req.get("take", 50)), 1), 100)
        except (TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        rows, total = notification_cursor.list_events_page(uid, offset, take)
        return json.dumps({
            "items": notification_cursor.serialize_rows(rows),
            "total": total,
            "has_more": offset + len(rows) < total,
        }, ensure_ascii=False)

    @api("/auth/mention_candidates", methods=['POST'])
    def mention_candidates(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not check_search_rate(uid, max_per_window=20):
            return json.dumps({"success": False, "error": "rate_limited"})
        raw_keyword = str(req.get("keyword") or "").strip()
        try:
            limit = int(req.get("limit", 200))
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 500))
        params = []
        where = "stat != 'banned'"
        if raw_keyword:
            escaped = (raw_keyword.replace("\\", "\\\\")
                       .replace("%", "\\%").replace("_", "\\_"))
            where += " AND username LIKE ? ESCAPE '\\'"
            params.append("%" + escaped + "%")
        params.append(limit)
        rows = user_cursor.query(
            "SELECT uid, username FROM users WHERE {} ORDER BY username LIMIT ?".format(where),
            tuple(params),
        )
        return json.dumps([
            {"uid": row[0], "username": row[1]} for row in rows if row[0] != uid
        ], ensure_ascii=False)

    @app.route("/info")
    def info():
        settings = serialize_server_settings(read_config())
        settings["capabilities"] = [AUTH_ERRORS_V2, profile_sync.VERSIONS, profile_sync.EVENTS, LOGIN_USERNAME_V1]
        return settings

    @api('/profile/snapshot', methods=['POST'])
    def profile_snapshot(req):
        identity = flask_g.get('auth_identity')
        if identity is None:
            return {'error': 'not_authenticated'}
        if identity['stat'] in _BLOCKED_STATS:
            return {'error': 'forbidden'}
        keys = profile_sync.requested_keys(req)
        if keys is None:
            return {'error': 'invalid_request'}
        items = run_side_effect('profile/snapshot', lambda: profiles.snapshot(keys))
        if items is None:
            return {'error': 'unavailable'}
        return {'items': items}


    @api("/auth/platform/bind", methods=["POST"])
    def platform_bind(req):
        cfg = read_config()
        iss = platform_issuer(cfg)
        if not iss:
            return {"error": "platform_not_configured"}
        if req.get("iss") != iss:
            return {"error": "external_token_invalid"}
        sub = req.get("sub")
        if not isinstance(sub, str) or not sub or len(sub) > 128:
            return {"error": "invalid_request"}

        identifier = req.get("identifier")
        password = req.get("password")
        if not isinstance(password, str) or not password:
            return {"error": "invalid_request"}
        if isinstance(identifier, bool):
            return {"error": "invalid_request"}
        if isinstance(identifier, int):
            uid = identifier
        elif isinstance(identifier, str) and identifier.strip():
            text = identifier.strip()
            if text.isdigit():
                uid = int(text)
            else:
                rows = user_cursor.username_query(text)
                if not rows:
                    return {"error": "auth_failed"}
                uid = rows[0][0]
        else:
            return {"error": "invalid_request"}

        if not user_cursor.verify_user(uid, password):
            return {"error": "auth_failed"}
        row = user_cursor.uid_query(uid)
        if not row:
            return {"error": "auth_failed"}
        if row[0][4] in _BLOCKED_STATS:
            return {"error": "user_banned"}

        existing = user_cursor.get_identity_uid(iss, sub)
        if existing == uid:
            return {"success": True, "uid": uid, "username": row[0][1], "created": False}
        if existing is not None:
            return {"error": "external_already_linked"}
        if not user_cursor.bind_identity(iss, sub, uid):
            return {"error": "external_already_linked"}
        return {"success": True, "uid": uid, "username": row[0][1], "created": True}

    @api("/auth/platform/unbind", methods=["POST"])
    def platform_unbind(req):
        cfg = read_config()
        iss = platform_issuer(cfg)
        if not iss or req.get("iss") != iss:
            return {"error": "external_token_invalid"}
        sub = req.get("sub")
        if not isinstance(sub, str) or not sub:
            return {"error": "invalid_request"}
        uid = user_cursor.get_identity_uid(iss, sub)
        if uid is None:
            return {"success": True}
        if not user_cursor.unbind_identity(uid, iss):
            return {"error": "conflict"}
        return {"success": True}

    @app.route("/auth/platform/status")
    def platform_status():
        cfg = read_config()
        iss = platform_issuer(cfg)
        sub = flask_request.args.get("sub", "")
        if not iss or not sub:
            return {"linked": False}
        uid = user_cursor.get_identity_uid(iss, sub)
        if uid is None:
            return {"linked": False}
        row = user_cursor.uid_query(uid)
        if not row:
            return {"linked": False}
        return {"linked": True, "uid": uid, "username": row[0][1], "stat": row[0][4]}

    def _sticker_item_dict(row):
        return {
            "id": row[0], "pack_id": row[1], "slug": row[2], "name": row[3],
            "file_hash": row[4], "file_type": row[5], "order": row[6],
            "size": row[7], "mode": row[8], "created_at": row[9],
            "download_url" : "/sticker/get/{}".format(row[4]),
        }

    def _sticker_pack_dict(row, include_stickers=True):
        data = {
            "id": row[0], "creator_uid": row[1], "name": row[2],
            "description": row[3], "prefix": row[4], "icon_hash": row[5],
            "created_at": row[6], "updated_at": row[7], "usage_count": row[8],
        }
        if include_stickers:
            data["stickers"] = [_sticker_item_dict(item) for item in sticker_cursor.list_stickers(row[0])]
        return data

    def _sticker_exempt(uid):
        rows = user_cursor.uid_query(uid)
        return bool(rows and rows[0][4] in manager_auths)

    def _read_blob_head(kind, hashes, length=4096):
        """读取 blob 的 (总大小, 头部字节"""
        if not is_valid_file_hash(hashes):
            return None
        target = file.sticker_path(port_api, hashes) if kind == "sticker" else file.file_path(port_api, hashes)
        if os.path.isfile(target):
            try:
                with open(target, "rb") as handle:
                    return os.path.getsize(target), handle.read(length)
            except OSError:
                return None
        if oss_store.is_oss_enabled(port_api):
            return oss_store.head_and_prefix(port_api, kind, hashes, length)
        return None

    def _read_blob_bytes(kind, hashes):
        """完整读取 blob 内容"""
        if not is_valid_file_hash(hashes):
            return None
        target = file.sticker_path(port_api, hashes) if kind == "sticker" else file.file_path(port_api, hashes)
        if os.path.isfile(target):
            try:
                with open(target, "rb") as handle:
                    return handle.read()
            except OSError:
                return None
        if oss_store.is_oss_enabled(port_api):
            return oss_store.download_bytes_from_oss(port_api, kind, hashes)
        return None

    def _blob_type_and_size(kind, hashes):
        """GET blob 类型与大小"""
        head = _read_blob_head(kind, hashes)
        if head is None:
            return None
        size, prefix = head
        file_type = detect_file_type(prefix, "")
        if file_type == "unknown" and prefix.startswith(b"\x1f\x8b") and 0 < size <= 10 * 1024 * 1024:
            content = _read_blob_bytes(kind, hashes)
            if content is not None:
                file_type = detect_file_type(content, "")
        return file_type, size

    @app.route("/sticker/market")
    def sticker_market():
        if sticker_cursor is None:
            return json.dumps({"items": [], "total": 0})
        try:
            offset = max(int(flask_request.args.get("offset", 0)), 0)
            limit = min(max(int(flask_request.args.get("limit", 20)), 1), 50)
        except ValueError:
            return json.dumps({"items": [], "total": 0})
        order = flask_request.args.get("order", "usage")
        rows, total = sticker_cursor.list_packs(offset, limit, flask_request.args.get("query", "").strip(), order)
        return json.dumps({"items": [_sticker_pack_dict(row) for row in rows], "total": total}, ensure_ascii=False)

    @app.route("/sticker/pack/<pack_id>")
    def sticker_pack(pack_id):
        if sticker_cursor is None:
            return json.dumps({"error": "unavailable"}), 404
        row = sticker_cursor.get_pack(pack_id)
        if row is None:
            return json.dumps({"error": "not_found"}), 404
        return json.dumps(_sticker_pack_dict(row), ensure_ascii=False)

    @app.route("/sticker/lookup/<identifier>")
    def sticker_lookup(identifier):
        if sticker_cursor is None or "+" not in identifier:
            return json.dumps({"error": "not_found"}), 404
        prefix, slug = identifier.split("+", 1)
        rows = sticker_cursor.query("""SELECT s.id, s.pack_id, s.slug, s.name, s.file_hash, s.file_type, s.position, s.render_size, s.render_mode, s.created_at
                                       FROM stickers s JOIN sticker_packs p ON p.id = s.pack_id
                                       WHERE p.prefix = ? COLLATE NOCASE AND s.slug = ? AND p.is_deleted = 0""", (prefix, slug))
        if not rows:
            return json.dumps({"error": "not_found"}), 404
        return json.dumps(_sticker_item_dict(rows[0]), ensure_ascii=False)

    @api("/sticker/mine", methods=["POST"], feature=("sticker",))
    def sticker_mine(req):
        uid, password = req.get("uid"), req.get("password")
        if sticker_cursor is None or not verify_user(uid, password):
            return json.dumps({"error": "auth_failed"})
        owned = []
        for row in sticker_cursor.list_owned(uid):
            pack = _sticker_pack_dict(row[2:], include_stickers=True)
            owned.append({"pack_id": row[0], "order": row[1], "pack": pack})
        return json.dumps(owned, ensure_ascii=False)

    @api("/sticker/created", methods=["POST"], feature=("sticker",))
    def sticker_created(req):
        uid, password = req.get("uid"), req.get("password")
        if sticker_cursor is None or not verify_user(uid, password):
            return json.dumps({"error": "auth_failed"})
        rows, total = sticker_cursor.list_packs(0, 100, creator_uid=uid)
        return json.dumps({"items": [_sticker_pack_dict(row) for row in rows], "total": total}, ensure_ascii=False)

    @api("/sticker/pack/create", methods=["POST"], feature=("sticker_ops", "create"))
    def create_sticker_pack(req):
        uid, password = req.get("uid"), req.get("password")
        raw_name, prefix = req.get("name"), req.get("prefix")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        normalized_prefix = normalize_sticker_token(prefix)
        if (sticker_cursor is None or not verify_user(uid, password)
                or not name or normalized_prefix is None):
            return json.dumps({"success": False, "error": "invalid_request"})
        cfg = read_config()
        local_day = datetime.now().date().isoformat()
        pack_id, error = sticker_cursor.create_pack(uid, name, str(req.get("description", "")).strip(), normalized_prefix, local_day, int(cfg.get("max_sticker_packs_per_user", 24)), int(cfg.get("daily_sticker_pack_creation_limit", -1)), _sticker_exempt(uid))
        if error:
            return json.dumps({"success": False, "error": error})
        return json.dumps({"success": True, "pack": _sticker_pack_dict(sticker_cursor.get_pack(pack_id))}, ensure_ascii=False)

    @api("/sticker/item/create", methods=["POST"], feature=("sticker_ops", "create"))
    def create_sticker_item(req):
        uid, password = req.get("uid"), req.get("password")
        pack_id, file_hash = req.get("pack_id"), req.get("file_hash")
        slug = normalize_sticker_token(req.get("slug"))
        raw_name = req.get("name")
        if raw_name is None:
            name = None
        elif isinstance(raw_name, str):
            name = raw_name.strip() or None
        else:
            name = None
        if (sticker_cursor is None or not verify_user(uid, password)
                or not all(isinstance(value, str) and value for value in (pack_id, file_hash))
                or slug is None
                or (raw_name is not None and name is None and raw_name != "")):
            return json.dumps({"success": False, "error": "invalid_request"})
        if isinstance(name, str) and len(name) > 64:
            name = name[:64]
        # 贴图文件现由 sticker.db 独立管理
        sticker_managed = sticker_cursor.has_active_user_sticker(uid, file_hash)
        if not sticker_managed and not file_cursor.has_active_user_file(uid, file_hash):
            return json.dumps({"success": False, "error": "file_not_owned"})
        kind = "sticker" if sticker_managed else "file"
        try:
            type_and_size = _blob_type_and_size(kind, file_hash)
        except OSError:
            type_and_size = None
        if type_and_size is None:
            return json.dumps({"success": False, "error": "file_unavailable"})
        file_type, sticker_size = type_and_size
        if file_type not in IMAGE_TYPES:
            return json.dumps({"success": False, "error": "unsupported_sticker_type"})
        cfg = read_config()
        max_sticker_size = cfg.get("max_sticker_size", 1048576)
        if max_sticker_size != -1 and sticker_size > max_sticker_size:
            return json.dumps({"success": False, "error": "sticker_too_large"})
        sticker_id, error = sticker_cursor.create_sticker(uid, pack_id, slug, name, file_hash, file_type, int(req.get("size", 0)), int(req.get("mode", 0)), int(cfg.get("max_stickers_per_pack", 24)), _sticker_exempt(uid))
        if error:
            return json.dumps({"success": False, "error": error})
        item = sticker_cursor.query("SELECT id, pack_id, slug, name, file_hash, file_type, position, render_size, render_mode, created_at FROM stickers WHERE id = ?", (sticker_id,))[0]
        if file_cursor.file_exists(file_hash):
            file_cursor.add_reference(file_hash, "sticker", sticker_id, uid)
        return json.dumps({"success": True, "sticker": _sticker_item_dict(item)}, ensure_ascii=False)

    @api("/sticker/pack/update", methods=["POST"], feature=("sticker_ops", "create"))
    def update_sticker_pack(req):
        uid, password, pack_id = req.get("uid"), req.get("password"), req.get("pack_id")
        if sticker_cursor is None or not verify_user(uid, password) or not isinstance(pack_id, str) or not sticker_cursor.can_manage_pack(uid, pack_id, _sticker_exempt(uid)):
            return json.dumps({"success": False, "error": "forbidden"})
        name = req.get("name"); prefix = req.get("prefix"); description = req.get("description")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            return json.dumps({"success": False, "error": "invalid_request"})
        normalized_prefix = None
        if prefix is not None:
            normalized_prefix = normalize_sticker_token(prefix)
            if normalized_prefix is None:
                return json.dumps({"success": False, "error": "invalid_request"})
        try:
            sticker_cursor.update_pack(pack_id, name=name.strip() if isinstance(name, str) else None, description=description.strip() if isinstance(description, str) else None, prefix=normalized_prefix)
        except Exception:
            return json.dumps({"success": False, "error": "conflict"})
        return json.dumps({"success": True, "pack": _sticker_pack_dict(sticker_cursor.get_pack(pack_id))}, ensure_ascii=False)

    @api("/sticker/pack/delete", methods=["POST"], feature=("sticker_ops", "create"))
    def delete_sticker_pack(req):
        uid, password, pack_id = req.get("uid"), req.get("password"), req.get("pack_id")
        if sticker_cursor is None or not verify_user(uid, password) or not isinstance(pack_id, str) or not sticker_cursor.can_manage_pack(uid, pack_id, _sticker_exempt(uid)):
            return json.dumps({"success": False, "error": "forbidden"})
        hashes = sticker_cursor.delete_pack(pack_id)
        for sticker_id, file_hash in hashes:
            try:
                if file_cursor.file_exists(file_hash):
                    file_cursor.remove_reference(file_hash, "sticker", sticker_id)
            except Exception:
                pass
        return json.dumps({"success": True})

    @api("/sticker/item/delete", methods=["POST"], feature=("sticker_ops", "create"))
    def delete_sticker_item(req):
        uid, password, pack_id, sticker_id = req.get("uid"), req.get("password"), req.get("pack_id"), req.get("sticker_id")
        if sticker_cursor is None or not verify_user(uid, password) or not all(isinstance(value, str) for value in (pack_id, sticker_id)) or not sticker_cursor.can_manage_pack(uid, pack_id, _sticker_exempt(uid)):
            return json.dumps({"success": False, "error": "forbidden"})
        file_hash = sticker_cursor.delete_sticker(pack_id, sticker_id)
        if file_hash is None:
            return json.dumps({"success": False, "error": "not_found"})
        try:
            if file_cursor.file_exists(file_hash):
                file_cursor.remove_reference(file_hash, "sticker", sticker_id)
        except Exception:
            pass
        return json.dumps({"success": True})

    @api("/sticker/item/reorder", methods=["POST"], feature=("sticker_ops", "create"))
    def reorder_sticker_items(req):
        uid, password, pack_id, ids = req.get("uid"), req.get("password"), req.get("pack_id"), req.get("sticker_ids")
        if sticker_cursor is None or not verify_user(uid, password) or not isinstance(pack_id, str) or not isinstance(ids, list) or not all(isinstance(value, str) for value in ids) or not sticker_cursor.can_manage_pack(uid, pack_id, _sticker_exempt(uid)):
            return json.dumps({"success": False, "error": "forbidden"})
        return json.dumps({"success": sticker_cursor.reorder_stickers(pack_id, ids)})

    @api("/sticker/ownership/reorder", methods=["POST"], feature=("sticker_ops", "create"))
    def reorder_sticker_ownership(req):
        uid, password, ids = req.get("uid"), req.get("password"), req.get("pack_ids")
        if (sticker_cursor is None or not verify_user(uid, password)
                or not isinstance(ids, list)
                or not all(isinstance(value, str) for value in ids)):
            return json.dumps({"success": False, "error": "invalid_request"})
        return json.dumps({"success": sticker_cursor.reorder_owned(uid, ids)})

    @api("/sticker/ownership", methods=["POST"], feature=("sticker_ops", "create"))
    def sticker_ownership(req):
        uid, password, pack_id = req.get("uid"), req.get("password"), req.get("pack_id")
        if sticker_cursor is None or not verify_user(uid, password) or not isinstance(pack_id, str):
            return json.dumps({"success": False, "error": "invalid_request"})
        owned = bool(req.get("owned", True))
        return json.dumps({"success": sticker_cursor.set_owned(uid, pack_id, owned)})

    @api("/forum/create_forum", methods=["POST"], feature=("forum_ops", "create"))
    def create_forum(req):
        uid = req["uid"]
        password = req["password"]
        forum_name = req["forum_name"]
        introduction = req["introduction"]
        request_id = req.get("request_id")
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        with locks['queue']:
            def enqueue(queue):
                if isinstance(request_id, str) and request_id:
                    duplicate = any(
                        isinstance(entry, dict) and entry.get("creater") == uid
                        and entry.get("request_id") == request_id
                        for key, entry in queue.items() if str(key).isdigit()
                    )
                    if duplicate:
                        return None
                qid_value = queue['queue_num'] + 1
                for key in queue:
                    if str(key).isdigit():
                        qid_value = max(qid_value, int(key) + 1)
                queue["queue_num"] = qid_value
                queue[qid_value] = {
                    "creater" : uid, "forumname" : forum_name,
                    "introduction" : introduction, "request_id" : request_id,
                }
                return qid_value
            qid = update_json("res/{}/forum/queue.json".format(port_api), enqueue)
            if qid is None:
                return bool_res()[True]
        notify_user(uid, "forum.review.submitted", "论坛已提交审核",
                    "论坛 {} 已提交审核。".format(forum_name), sender=uid,
                    meta={"qid": qid, "forum_name": forum_name})
        reviewer_rows = user_cursor.query(
            "SELECT uid FROM users WHERE stat IN ('admin', 'root')"
        )
        notify_users([row[0] for row in reviewer_rows if row[0] != uid],
                     "forum.review.pending", "新的论坛审核",
                     "论坛 {} 等待审核。".format(forum_name), sender=uid,
                     meta={"qid": qid, "forum_name": forum_name})
        return bool_res()[True]
        
    @api("/forum/get_approving_forum_list", methods=['POST'], feature=("forum_ops", "moderate"))
    def get_approving_forum_list(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if not user_stat in ["admin", "root"]:
            return json.dumps({"success": False, "error": "forbidden"})
        with locks['queue']:
            return json.dumps(read_json("res/{}/forum/queue.json".format(port_api)), ensure_ascii=False)
    
    @api("/forum/approve_forum", methods=["POST"], feature=("forum_ops", "moderate"))
    def approve_forum(req):
        uid = req["uid"]
        password = req["password"]
        qid = req["qid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not user_stat in ["admin", "root"]:
            return bool_res()[False]
        with locks['queue']:
            def approve(queue):
                if str(qid) not in queue:
                    return None
                chosen = queue[str(qid)]
                chosen_type = chosen.get("type", "create")
                # 论坛名不允许重名（编辑时排除自身）
                name_rows = forum_cursor.query(
                    "SELECT fid FROM forums WHERE forumname = ?",
                    (chosen["forumname"],),
                )
                dup_exists = any(
                    row[0] != chosen.get("fid")
                    for row in name_rows
                )
                if dup_exists:
                    del queue[str(qid)]
                    queue["queue_num"] = max(queue["queue_num"] - 1, 0)
                    return False
                if chosen_type == "edit":
                    edit_fid = chosen["fid"]
                    if not forum_cursor.query_forum_fid(edit_fid):
                        del queue[str(qid)]
                        queue["queue_num"] = max(queue["queue_num"] - 1, 0)
                        return False
                    forum_cursor.execute(
                        "UPDATE forums SET forumname = ?, introduction = ? WHERE fid = ?",
                        (chosen["forumname"], chosen["introduction"], edit_fid),
                    )
                    approved_fid = edit_fid
                else:
                    approved_fid = forum_cursor.create_forum(
                        chosen["forumname"], chosen["creater"], chosen["introduction"]
                    )
                del queue[str(qid)]
                queue["queue_num"] = max(queue["queue_num"] - 1, 0)
                return chosen, chosen_type, approved_fid
            approved = update_json("res/{}/forum/queue.json".format(port_api), approve)
            if not approved:
                return bool_res()[False]
            fchosen, entry_type, fid = approved
        if entry_type == 'edit':
            profile_changed('forum', fid, 'name', 'introduction')
        action_text = "编辑" if entry_type == "edit" else "创建"
        notify_user(fchosen["creater"], "forum.approved", "论坛已通过审核", "你{}的论坛 {} 已通过审核。".format(action_text, fchosen["forumname"]), sender=uid, meta={"fid" : fid, "forum_name" : fchosen["forumname"]})
        return bool_res()[True]

    @api("/forum/reject_forum", methods=["POST"], feature=("forum_ops", "moderate"))
    def reject_forum(req):
        uid = req["uid"]
        password = req["password"]
        qid = req["qid"]
        reason = req.get("reason")
        if not isinstance(reason, str):
            reason = ""
        reason = reason.strip()
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not user_stat in ["admin", "root"]:
            return bool_res()[False]
        with locks['queue']:
            def reject(queue):
                if str(qid) not in queue:
                    return None
                chosen = queue.pop(str(qid))
                queue["queue_num"] = max(queue["queue_num"] - 1, 0)
                return chosen
            fchosen = update_json("res/{}/forum/queue.json".format(port_api), reject)
            if fchosen is None:
                return bool_res()[False]
        reason_suffix = "原因：{}".format(reason) if reason else ""
        action_text = "编辑" if fchosen.get("type", "create") == "edit" else "创建"
        notify_user(fchosen["creater"], "forum.rejected", "论坛未通过审核", "你{}的论坛 {} 未通过审核。{}".format(action_text, fchosen["forumname"], reason_suffix), sender=uid, meta={"qid" : qid, "fid": fchosen.get("fid"), "forum_name" : fchosen["forumname"], "reason" : reason})
        return bool_res()[True]

    @app.route("/forum/get_forum_list")
    def get_forum_list():
        return json.dumps(forum_cursor.query_all_forums(), ensure_ascii=False)

    @app.route("/forum/search")
    def search_forum():
        query_text = flask_request.args.get("query", "").strip()
        if not query_text:
            return json.dumps({"forums": [], "posts": [], "total": 0})
        try:
            fid = flask_request.args.get("fid")
            fid = int(fid) if fid is not None else None
            offset = max(int(flask_request.args.get("offset", 0)), 0)
            limit = min(max(int(flask_request.args.get("limit", 30)), 1), 50)
        except ValueError:
            return json.dumps({"forums": [], "posts": [], "total": 0})
        forums, posts, total = forum_cursor.search(query_text, fid, offset, limit)
        return json.dumps({
            "forums": [{"fid": row[0], "forum_name": row[1], "introduction": row[2], "post_num": row[3]} for row in forums],
            "posts": [{"fid": row[0], "pid": row[1], "title": row[2], "sender_uid": row[3], "content": row[4], "send_time": row[5]} for row in posts],
            "total": total,
        }, ensure_ascii=False)
    
    @api("/forum/send_post", methods=["POST"], feature=("forum_ops", "post"))
    def send_post(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not isinstance(fid, int):
            return bool_res()[False]
        title = req["title"]
        content = req["content"]
        if not isinstance(title, str):
            title = ""
        if not isinstance(content, str):
            content = ""
        if not title.strip() and not content.strip():
            return bool_res()[False]
        raw_attachments = req.get("attachments", req.get("attachment_hashes", []))
        if raw_attachments is None:
            raw_attachments = []
        if not isinstance(raw_attachments, list):
            return bool_res()[False]
        if len(raw_attachments) > read_config().get("max_post_attachments", 20):
            return bool_res()[False]
        attachment_hashes = []
        for item in raw_attachments:
            hashes = item.get("hash") if isinstance(item, dict) else item
            if (not isinstance(hashes, str) or len(hashes) != 64
                    or not all(char in "0123456789abcdefABCDEF" for char in hashes)
                    or hashes in attachment_hashes):
                return bool_res()[False]
            attachment_hashes.append(hashes)
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        block = _content_block(uid, user_stat)
        if block is not None:
            return {"success": False, "error": block}
        if not query_forum(fid):
            return bool_res()[False]
        max_post = read_config().get("max_post_content_length", 20000)
        if max_post > 0 and len(str(content)) > max_post:
            return bool_res()[False]
        attachment_records = []
        for hashes in attachment_hashes:
            metadata = file_cursor.acquire_reference(uid, hashes)
            if metadata is None:
                return bool_res()[False]
            attachment_records.append({
                "hash": hashes,
                "display_name": metadata["file_name"],
            })
        pid = forum_cursor.send_post(fid, uid, title, content, attachment_records)
        if pid is False:
            return bool_res()[False]
        for hashes in attachment_hashes:
            file_cursor.add_reference(hashes, "forum_post", "{}:{}".format(fid, pid), uid)
        forum_info = forum_cursor.query_forum_fid(fid)
        forum_name = forum_info[0][1] if forum_info else str(fid)
        mentioned_uids = resolve_mentioned_uids(
            "{} {}".format(title, content), user_cursor, exclude_uid=uid
        )
        sender_name = user_row[1]
        for mentioned_uid in mentioned_uids:
            notify_user(
                mentioned_uid, "forum.post.mentioned", "你在帖子中被提及",
                "{} 在论坛 {} 的帖子《{}》中提到了你。".format(
                    sender_name, forum_name, title
                ), sender=uid, meta={"fid": fid, "pid": pid}
            )
        return bool_res()[True]


    @app.route("/forum/get_post_list/<fid>")
    def get_post_list(fid : str):
        if not fid.isdigit():
            return {}
        try:
            fid_int = int(fid)
            before_raw = flask_request.args.get("before_pid")
            limit_raw = flask_request.args.get("limit")
            before_pid = int(before_raw) if before_raw not in (None, "") else None
            limit = int(limit_raw) if limit_raw not in (None, "") else 30
        except (TypeError, ValueError):
            return {}
        limit = max(1, min(limit, 100))
        try:
            posts, has_more = forum_cursor.query_posts_page(
                fid_int, before_pid=before_pid, limit=limit)
            try:
                pinned_pid = forum_cursor.get_pinned_pid(fid_int)
            except forum_cursor.dialect.DatabaseError:
                pinned_pid = None
            return json.dumps({
                "post_rows": serialize_post_rows(posts),
                "pinned_pid": pinned_pid,
                "has_more": has_more,
                "next_before_pid": posts[0][1] if posts and has_more else None,
            }, ensure_ascii=False)
        except forum_cursor.dialect.DatabaseError:
            return {}

    @app.route("/forum/get_post/<fid>/<pid>")
    def get_post_detail(fid : str, pid : str):
        if not fid.isdigit() or not pid.isdigit():
            return {}
        rows = forum_cursor.query_post_pid(int(fid), int(pid))
        if not rows:
            return {}
        return json.dumps(serialize_post_rows(rows)[0], ensure_ascii=False)
    
    @api("/forum/remove_forum", methods=["POST"], feature=("forum_ops", "moderate"))
    def remove_forum(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        forum_info = query_forum(fid)
        if not forum_info:
            return bool_res()[False]
        creater = forum_info[0][2]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not (user_stat in ["admin", "root"] or uid == creater):
            return bool_res()[False]
        try:
            avatar.clean_avatar(port_api, fid, "forum")
        except Exception:
            return bool_res()[False]
        attachment_references = forum_cursor.get_file_reference_rows(fid=fid)
        forum_cursor.delete_forum(fid)
        for hashes, source_type, source_id, _ in attachment_references:
            file_cursor.remove_reference(hashes, source_type, source_id)
        return bool_res()[True]
    
    @api("/forum/edit_forum", methods=["POST"], feature=("forum_ops", "moderate"))
    def forum_edit_forum(req):
        """修改论坛信息，论坛创建者或管理员"""
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        forum_info = query_forum(fid)
        if not forum_info:
            return bool_res()[False]
        creater = forum_info[0][2]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not (user_stat in ["admin", "root"] or uid == creater):
            return bool_res()[False]
        forum_name = req.get("forum_name", forum_info[0][1])
        introduction = req.get("introduction", forum_info[0][4] or "")
        with locks['queue']:
            def enqueue(queue):
                qid_value = queue['queue_num'] + 1
                for key in queue:
                    if str(key).isdigit():
                        qid_value = max(qid_value, int(key) + 1)
                queue["queue_num"] = qid_value
                queue[qid_value] = {
                    "type" : "edit", "fid" : fid, "creater" : uid,
                    "forumname" : forum_name, "introduction" : introduction,
                }
                return qid_value
            qid = update_json("res/{}/forum/queue.json".format(port_api), enqueue)
        notify_user(uid, "forum.review.submitted", "论坛编辑已提交审核",
                    "论坛 {} 的编辑已提交审核。".format(forum_name), sender=uid,
                    meta={"qid": qid, "fid": fid, "forum_name": forum_name})
        reviewer_rows = user_cursor.query(
            "SELECT uid FROM users WHERE stat IN ('admin', 'root')"
        )
        notify_users([row[0] for row in reviewer_rows if row[0] != uid],
                     "forum.review.pending", "新的论坛编辑审核",
                     "论坛 {} 的编辑等待审核。".format(forum_name), sender=uid,
                     meta={"qid": qid, "fid": fid, "forum_name": forum_name})
        return bool_res()[True]

    @api("/forum/remove_post", methods=['POST'], feature=("forum_ops", "moderate"))
    def remove_post(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        pid = req["pid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        forum_info = query_forum(fid)
        post_info = query_post(fid, pid)
        if not forum_info or not post_info:
            return bool_res()[False]
        creater = forum_info[0][2]
        creater_post = post_info[0][3] # 好像 3 是 creater
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        forum_role = forum_cursor.get_member_role(fid, uid)
        if not (user_stat in ["admin", "root"] or uid == creater_post or
                (forum_role is not None and forum_role >= 50)):
            return bool_res()[False]
        attachment_references = forum_cursor.get_file_reference_rows(fid=fid, pid=pid)
        forum_cursor.delete_post(fid, pid)
        for hashes, source_type, source_id, _ in attachment_references:
            file_cursor.remove_reference(hashes, source_type, source_id)
        if uid != creater_post:
            notify_user(
                creater_post, "forum.post.deleted", "你的帖子已被删除",
                "你的帖子《{}》已被其他用户删除。".format(post_info[0][2]),
                sender=uid, meta={"fid": fid, "pid": pid}
            )
        return bool_res()[True]

    @api("/forum/pin_post", methods=["POST"], feature=("forum_ops", "moderate"))
    def pin_post(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        pid = req["pid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        forum_info = query_forum(fid)
        if not forum_info:
            return bool_res()[False]
        creater = forum_info[0][2]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not (user_stat in ["admin", "root"] or uid == creater):
            return bool_res()[False]
        post_info = query_post(fid, pid)
        pinned = forum_cursor.pin_post(fid, pid)
        # 自己置顶自己的帖子不通知
        if pinned and post_info:
            author_uid = post_info[0][3]
            if author_uid != uid:
                notify_user(
                    author_uid, "forum.post.pinned", "你的帖子已被置顶",
                    "你的帖子《{}》已被版主置顶。".format(post_info[0][2]),
                    sender=uid, meta={"fid": fid, "pid": pid}
                )
        return bool_res()[pinned]

    @api("/forum/unpin_post", methods=["POST"], feature=("forum_ops", "moderate"))
    def unpin_post(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        forum_info = query_forum(fid)
        if not forum_info:
            return bool_res()[False]
        creater = forum_info[0][2]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not (user_stat in ["admin", "root"] or uid == creater):
            return bool_res()[False]
        return bool_res()[forum_cursor.unpin_post(fid)]

    @api("/forum/members", methods=["POST"], feature=("forum",))
    def forum_member_list(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        forum_info = query_forum(fid)
        if not forum_info:
            return json.dumps({"success": False, "error": "not_found"})
        operator_role = forum_cursor.get_member_role(fid, uid)
        if operator_role is None or operator_role < 50:
            return json.dumps({"success": False, "error": "forbidden"})
        rows = forum_cursor.list_members(fid)
        return json.dumps([list(row) for row in rows])

    @api("/forum/add_member", methods=["POST"], feature=("forum_ops", "moderate"))
    def forum_add_member(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        target_uid = req["target_uid"]
        role = req.get("role", 0)
        try:
            role = int(role)
        except (TypeError, ValueError):
            return bool_res()[False]
        if not verify_user(uid, password):
            return bool_res()[False]
        operator_role = forum_cursor.get_member_role(fid, uid)
        if operator_role is None or operator_role < 50:
            return bool_res()[False]
        if not user_cursor.uid_query(target_uid):
            return bool_res()[False]
        # wyf 不准拉自己
        if target_uid == uid:
            return bool_res()[False]
        # 角色只能授予 0（成员）/50（管理员），且必须低于操作者
        # 100（论坛主）不可授予
        if role not in (0, 50) or role >= operator_role:
            return bool_res()[False]
        existing_role = forum_cursor.get_member_role(fid, target_uid)
        if existing_role is not None:
            # 已是成员
            if existing_role >= operator_role:
                return bool_res()[False]
            return bool_res()[forum_cursor.change_member_role(fid, target_uid, role)]
        return bool_res()[forum_cursor.add_member(fid, target_uid, role)]

    @api("/forum/remove_member", methods=["POST"], feature=("forum_ops", "moderate"))
    def forum_remove_member(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        target_uid = req["target_uid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        operator_role = forum_cursor.get_member_role(fid, uid)
        if operator_role is None or operator_role < 50:
            return bool_res()[False]
        if target_uid == uid:
            return bool_res()[False]
        target_role = forum_cursor.get_member_role(fid, target_uid)
        if target_role is not None and target_role >= operator_role:
            return bool_res()[False]
        return bool_res()[forum_cursor.remove_member(fid, target_uid)]

    @api("/forum/change_member_role", methods=["POST"], feature=("forum_ops", "moderate"))
    def forum_change_member_role(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        target_uid = req["target_uid"]
        new_role = req["new_role"]
        try:
            new_role = int(new_role)
        except (TypeError, ValueError):
            return bool_res()[False]
        if not verify_user(uid, password):
            return bool_res()[False]
        operator_role = forum_cursor.get_member_role(fid, uid)
        if operator_role is None or operator_role < 50:
            return bool_res()[False]
        # 不允许改自己的角色（防止论坛主自我降级后退出，导致论坛无人管理）
        if target_uid == uid:
            return bool_res()[False]
        # 论坛主（100）不可授予/降级：任何操作者都不能设置 100
        if new_role not in (0, 50):
            return bool_res()[False]
        target_role = forum_cursor.get_member_role(fid, target_uid)
        if target_role is not None and target_role >= operator_role:
            return bool_res()[False]
        if new_role >= operator_role:
            return bool_res()[False]
        return bool_res()[forum_cursor.change_member_role(fid, target_uid, new_role)]

    @api("/forum/join", methods=["POST"], feature=("forum",))
    def forum_join(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        if not query_forum(fid):
            return bool_res()[False]
        if forum_cursor.is_member(fid, uid):
            return bool_res()[False]
        return bool_res()[forum_cursor.add_member(fid, uid, 0)]

    @api("/forum/leave", methods=["POST"], feature=("forum",))
    def forum_leave(req):
        uid = req["uid"]
        password = req["password"]
        fid = req["fid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        current_role = forum_cursor.get_member_role(fid, uid)
        if current_role is None:
            return bool_res()[False]
        if current_role >= 100:
            return bool_res()[False]  # owner cannot leave, must delete forum
        return bool_res()[forum_cursor.remove_member(fid, uid)]

    @api("/forum/my_memberships", methods=["POST"], feature=("forum",))
    def forum_my_memberships(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        rows = forum_cursor.query(
            "SELECT fid, role FROM forum_members WHERE uid = ?", (uid,)
        )
        return json.dumps([list(row) for row in rows])

    @api("/forum/comment", methods=["POST"], feature=("forum_ops", "comment"))
    def comment(req):
        uid = req["uid"]
        if not isinstance(uid, int):
            return bool_res()[False]
        password = req["password"]
        fid = req["fid"]
        pid = req["pid"]
        comment : str = req["comment"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        block = _content_block(uid, user_stat)
        if block is not None:
            return {"success": False, "error": block}
        try:
            fid = int(fid)
            pid = int(pid)
        except (TypeError, ValueError):
            return bool_res()[False]
        if not forum_cursor.query_post_pid(fid, pid):
            return bool_res()[False]
        # 评论长度必须校验
        if not isinstance(comment, str):
            return bool_res()[False]
        max_comment_length = read_config().get("max_comment_length", 2000)
        if max_comment_length > 0 and len(comment) > max_comment_length:
            return {"success": False, "error": "comment_too_long"}
        comment_time = forum_cursor.add_comment(fid, pid, uid, comment)
        if comment_time is None:
            return bool_res()[False]

        def send_comment_notifications():
            _sender_row = get_user_row(uid)
            sender_name = _sender_row[1] if _sender_row else ''
            forum_info = forum_cursor.query_forum_fid(fid)
            post_info = forum_cursor.query_post_pid(fid, pid)
            notified_uids = set()
            forum_name = forum_info[0][1] if forum_info else str(fid)
            post_title = post_info[0][2] if post_info else str(pid)
            if post_info:
                post_creater = post_info[0][3]
                if post_creater != uid:
                    notify_user(post_creater, "forum.comment.created", "你的帖子收到新评论", "{} 评论了你的帖子《{}》。".format(sender_name, post_title), sender=uid, meta={"fid" : fid, "pid" : pid, "comment_time" : comment_time})
                    notified_uids.add(post_creater)
            for mentioned_uid in resolve_mentioned_uids(
                comment, user_cursor, exclude_uid=uid
            ):
                if mentioned_uid == uid or mentioned_uid in notified_uids:
                    continue
                notify_user(mentioned_uid, "forum.comment.mentioned", "你在评论中被提及", "{} 在论坛 {} 的评论中提到了你。".format(sender_name, forum_name), sender=uid, meta={"fid" : fid, "pid" : pid, "comment_time" : comment_time})
                notified_uids.add(mentioned_uid)

        run_notification_side_effect("forum.comment", send_comment_notifications)

        return bool_res()[True]

    @app.route("/forum/get_all_comments/<fid>/<pid>")
    def get_all_comments(fid, pid):
        if not fid.isdigit() or not pid.isdigit():
            return {}
        try:
            limit = int(flask_request.args.get("limit", 500))
            offset = int(flask_request.args.get("offset", 0))
        except (TypeError, ValueError):
            return {}
        limit = max(1, min(limit, 500))
        offset = max(0, min(offset, 100000))
        rows = forum_cursor.get_comments(int(fid), int(pid), limit=limit, offset=offset)
        if not rows:
            return {}
        # 保持旧响应结构：{time_stamp: [uid, content]}
        return {str(row[0]): [row[1], row[2]] for row in rows}
    
    @api("/forum/remove_comment", methods=['POST'], feature=("forum_ops", "moderate"))
    def remove_comment(req):
        uid = req["uid"]
        if not isinstance(uid, int):
            return bool_res()[False]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        fid = req["fid"]
        pid = req["pid"]
        time_stamp = req["send_time"]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        try:
            fid = int(fid)
            pid = int(pid)
        except (TypeError, ValueError):
            return bool_res()[False]
        forum_role = forum_cursor.get_member_role(fid, uid)
        removed_creator = forum_cursor.delete_comment(
            fid, pid, time_stamp,
            can_delete=lambda creator: (
                creator == uid
                or user_stat in ['admin', 'root']
                or (forum_role is not None and forum_role >= 50)
            ),
        )
        if removed_creator is None:
            return bool_res()[False]
        if removed_creator != uid:
            notify_user(
                removed_creator, "forum.comment.deleted", "你的评论已被删除",
                "你在帖子中的评论已被其他用户删除。", sender=uid,
                meta={"fid": fid, "pid": pid, "comment_time": time_stamp}
            )
        return bool_res()[True]

    _MAX_TICKET_ATTACHMENTS = 9

    def _parse_attachment_hashes(raw):
        if raw is None:
            return [], None
        if not isinstance(raw, list):
            return [], "invalid_attachments"
        if len(raw) > _MAX_TICKET_ATTACHMENTS:
            return [], "too_many_attachments"
        hashes = []
        for item in raw:
            if not isinstance(item, str):
                return [], "invalid_attachments"
            value = item.strip()
            if len(value) != 64 or not all(
                    ch in "0123456789abcdefABCDEF" for ch in value):
                return [], "invalid_attachments"
            if value in hashes:
                continue
            hashes.append(value)
        return hashes, None

    def _attachment_payload(hashes):
        if not hashes:
            return []
        media = {}
        if file_cursor is not None:
            try:
                media = file_cursor.get_media_many(hashes) or {}
            except Exception as error:
                print("[ERR] 读取附件元数据失败: {}".format(error))
        payload = []
        for value in hashes:
            info = media.get(value) or {}
            payload.append({
                "hash": value,
                "width": info.get("width"),
                "height": info.get("height"),
                "blurhash": info.get("blurhash"),
                "has_thumb": bool(info.get("thumb_width")) or bool(
                    info.get("thumb_is_original")),
            })
        return payload

    def _user_names(uids):
        wanted = {int(u) for u in uids if u}
        if not wanted:
            return {}
        placeholders = ",".join("?" * len(wanted))
        try:
            rows = user_cursor.query(
                "SELECT uid, username FROM users WHERE uid IN ({})".format(
                    placeholders),
                tuple(wanted),
            )
        except Exception as error:
            print("[ERR] 查询工单用户名失败: {}".format(error))
            return {}
        return {int(row[0]): row[1] for row in rows}

    def _ticket_to_dict(row, names=None):
        names = names or {}
        return {
            "id": row[0], "uid": row[1], "type": row[2],
            "target_type": row[3], "target_id": row[4],
            "title": row[5], "content": row[6], "status": row[7],
            "handler_uid": row[8], "reply": row[9],
            "created_at": row[10], "updated_at": row[11],
            "priority": row[12], "assignee_uid": row[13],
            "user_unread": row[14],
            "attachments": _attachment_payload(
                tickets_cursor.load_attachments(row[15]) if tickets_cursor else []
            ),
            "creator_name": names.get(int(row[1])),
            "assignee_name": names.get(int(row[13])) if row[13] else None,
        }

    def _ticket_message_to_dict(row, names=None):
        names = names or {}
        return {
            "id": row[0], "ticket_id": row[1], "sender_uid": row[2],
            "content": row[3], "is_staff": bool(row[4]),
            "created_at": row[5],
            "attachments": _attachment_payload(
                tickets_cursor.load_attachments(row[6]) if tickets_cursor else []
            ),
            "sender_name": names.get(int(row[2])),
        }

    def _tickets_payload(rows):
        uids = []
        for row in rows:
            uids.append(row[1])
            if row[13]:
                uids.append(row[13])
        names = _user_names(uids)
        return [_ticket_to_dict(row, names) for row in rows]

    def _is_manager(uid):
        row = get_user_row(uid)
        return bool(row) and row[4] in ("admin", "root")

    def _notify_ticket_mentions(content, sender_uid, ticket_row,
                                in_reply=False):
        """
        工单正文/回复中的 @提及通知
        """
        if not isinstance(content, str) or "@" not in content:
            return
        mentioned = resolve_mentioned_uids(
            content, user_cursor, exclude_uid=sender_uid
        )
        if not mentioned:
            return
        allowed = set()
        try:
            creator_uid = int(ticket_row[1])
        except (IndexError, TypeError, ValueError):
            creator_uid = None
        if creator_uid is not None and creator_uid != sender_uid:
            allowed.add(creator_uid)
        staff_rows = user_cursor.query(
            "SELECT uid FROM users WHERE stat IN ('admin', 'root')"
        )
        allowed.update(int(r[0]) for r in staff_rows)
        allowed.discard(int(sender_uid))
        targets = [u for u in mentioned if u in allowed]
        if not targets:
            return
        sender_row = get_user_row(sender_uid)
        sender_name = sender_row[1] if sender_row else str(sender_uid)
        title = ticket_row[5] or ""
        where = "的回复中" if in_reply else ""
        for target_uid in targets:
            notify_user(
                target_uid, "ticket.mentioned", "你在工单中被提及",
                "{} 在工单《{}》{}提到了你。".format(
                    sender_name, title, where),
                sender=sender_uid,
                meta={"ticket_id": int(ticket_row[0])},
            )

    @api("/ticket/create", methods=["POST"])
    def ticket_create(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None:
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None or user_row[4] in _BLOCKED_STATS:
            return bool_res()[False]

        ticket_type = req.get("type")
        if ticket_type not in ("report", "consult", "appeal"):
            return {"success": False, "error": "invalid_ticket_type"}

        # 只读封禁
        restriction = (
            punishments_cursor.active_restriction(uid)
            if punishments_cursor is not None else None
        )
        # 而且为了防止你急眼我们有先进的频率限制
        if restriction is not None and restriction[2] in ("ban", "ban_full"):
            if ticket_type != "appeal":
                return {"success": False, "error": "forbidden"}
            if not check_rate_limit(uid, "ticket_appeal_banned", 1, 86400):
                return {"success": False, "error": "rate_limited"}

        if not feature_gate(read_config(), "tickets", ticket_type):
            return {"success": False, "error": "ticket_type_disabled"}

        title = req.get("title")
        content = req.get("content")
        if not isinstance(title, str) or not isinstance(content, str):
            return bool_res()[False]
        title = title.strip()
        content = content.strip()
        if len(content) > 4000:
            return {"success": False, "error": "content_too_long"}

        attachment_hashes, attachment_error = _parse_attachment_hashes(
            req.get("attachments"))
        if attachment_error:
            return {"success": False, "error": attachment_error}
        if not content and not attachment_hashes:
            return {"success": False, "error": "empty_content"}
        for value in attachment_hashes:
            if file_cursor.acquire_reference(uid, value) is None:
                return {"success": False, "error": "invalid_attachments"}

        if len(title) > 120:
            title = title[:120]
        if not title:
            title = content[:40] if content else "附件工单"

        target_type = req.get("target_type")
        if target_type not in (None, "post", "comment", "user", "forum"):
            target_type = None
        target_id = req.get("target_id")

        priority = req.get("priority", "normal")
        if priority not in ("low", "normal", "high", "urgent"):
            priority = "normal"

        ticket_id = tickets_cursor.create(
            uid, ticket_type, title, content,
            target_type=target_type, target_id=target_id, priority=priority,
            attachments=attachment_hashes,
        )
        if not ticket_id:
            return bool_res()[False]

        notify_user(uid, "ticket.created", "工单已提交",
                    "你的工单《{}》已提交，我们会尽快处理。".format(title),
                    sender=uid, meta={"ticket_id": ticket_id,
                                      "ticket_type": ticket_type})
        reviewer_rows = user_cursor.query(
            "SELECT uid FROM users WHERE stat IN ('admin', 'root')"
        )
        notify_users([row[0] for row in reviewer_rows if row[0] != uid],
                     "ticket.pending", "新的工单",
                     "有一张{}工单《{}》等待处理。".format(
                         TICKET_TYPE_LABELS.get(ticket_type, ticket_type), title),
                     sender=uid, meta={"ticket_id": ticket_id,
                                       "ticket_type": ticket_type})
        created_row = tickets_cursor.get(ticket_id)
        if created_row is not None:
            _notify_ticket_mentions(
                "{} {}".format(title, content), uid, created_row)
        return {"success": True, "ticket_id": ticket_id}

    @api("/ticket/list", methods=["POST"])
    def ticket_list(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None:
            return bool_res()[False]
        try:
            offset = max(int(req.get("offset", 0)), 0)
            take = min(max(int(req.get("take", 30)), 1), 100)
        except (TypeError, ValueError):
            return bool_res()[False]
        rows, total = tickets_cursor.list_for_user(uid, offset, take)
        return json.dumps({
            "tickets": _tickets_payload(rows),
            "total": total,
        }, ensure_ascii=False)

    @api("/ticket/detail", methods=["POST"])
    def ticket_detail(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None:
            return bool_res()[False]
        try:
            ticket_id = int(req["ticket_id"])
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        row = tickets_cursor.get(ticket_id)
        # 别人的工单只有管理员能看
        if row is None or (row[1] != uid and not _is_manager(uid)):
            return bool_res()[False]
        messages = tickets_cursor.list_messages(ticket_id)
        names = _user_names(
            [row[1], row[13]] + [item[2] for item in messages]
        )
        payload = _ticket_to_dict(row, names)
        payload["messages"] = [
            _ticket_message_to_dict(item, names) for item in messages
        ]
        # 本人打开即视为读过
        if row[1] == uid and row[14]:
            tickets_cursor.mark_read(ticket_id)
            payload["user_unread"] = 0
        return json.dumps(payload, ensure_ascii=False)

    @api("/ticket/message/send", methods=["POST"])
    def ticket_message_send(req):
        """工单内回话"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None:
            return bool_res()[False]
        try:
            ticket_id = int(req["ticket_id"])
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        content = req.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            return bool_res()[False]
        content = content.strip()
        if len(content) > 4000:
            return bool_res()[False]

        attachment_hashes, attachment_error = _parse_attachment_hashes(
            req.get("attachments"))
        if attachment_error:
            return {"success": False, "error": attachment_error}
        if not content and not attachment_hashes:
            return bool_res()[False]
        for value in attachment_hashes:
            if file_cursor.acquire_reference(uid, value) is None:
                return {"success": False, "error": "invalid_attachments"}

        row = tickets_cursor.get(ticket_id)
        if row is None:
            return bool_res()[False]
        is_staff = _is_manager(uid) and row[1] != uid
        if row[1] != uid and not is_staff:
            return bool_res()[False]

        if not tickets_cursor.add_message(
                ticket_id, uid, content, is_staff,
                attachments=attachment_hashes):
            return bool_res()[False]

        if is_staff:
            notify_user(row[1], "ticket.replied", "工单有新回复",
                        "你的工单《{}》收到一条回复。".format(row[5]),
                        sender=uid, meta={"ticket_id": ticket_id})
        else:
            reviewer_rows = user_cursor.query(
                "SELECT uid FROM users WHERE stat IN ('admin', 'root')"
            )
            notify_users([r[0] for r in reviewer_rows if r[0] != uid],
                         "ticket.pending", "工单有更新",
                         "工单《{}》有新消息，请及时查看。".format(row[5]),
                         sender=uid, meta={"ticket_id": ticket_id})
        _notify_ticket_mentions(content, uid, row, in_reply=True)
        return json.dumps({"success": True}, ensure_ascii=False)

    @api("/ticket/my_count", methods=["POST"])
    def ticket_my_count(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None:
            return bool_res()[False]
        return json.dumps({
            "success": True,
            "unread": tickets_cursor.user_unread_total(uid),
        }, ensure_ascii=False)

    @api("/ticket/queue", methods=["POST"])
    def ticket_queue(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None or not _is_manager(uid):
            return bool_res()[False]
        status = req.get("status")
        if status not in (None, "open", "processing", "resolved", "rejected"):
            return bool_res()[False]
        scope = req.get("scope", "pending")
        if scope not in ("pending", "all"):
            return bool_res()[False]
        try:
            offset = max(int(req.get("offset", 0)), 0)
            take = min(max(int(req.get("take", 30)), 1), 100)
        except (TypeError, ValueError):
            return bool_res()[False]
        sort = req.get("sort", "priority")
        if sort not in ("priority", "time"):
            return bool_res()[False]
        ticket_type = req.get("type")
        if ticket_type not in (None, "report", "consult", "appeal"):
            return bool_res()[False]
        priority_filter = req.get("priority")
        if priority_filter not in (None, "low", "normal", "high", "urgent"):
            return bool_res()[False]
        creator_raw = req.get("creator_uid")
        creator_uid = None
        if creator_raw not in (None, ""):
            try:
                creator_uid = int(creator_raw)
            except (TypeError, ValueError):
                return bool_res()[False]
        rows, total = tickets_cursor.list_queue(
            status, offset, take, include_closed=(scope == "all"),
            sort=sort, ticket_type=ticket_type, priority=priority_filter,
            creator_uid=creator_uid)
        return json.dumps({
            "tickets": _tickets_payload(rows),
            "total": total,
        }, ensure_ascii=False)

    @api("/ticket/pending_count", methods=["POST"])
    def ticket_pending_count(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None or not _is_manager(uid):
            return bool_res()[False]
        return json.dumps(
            {"success": True, "count": tickets_cursor.pending_count()},
            ensure_ascii=False,
        )

    @api("/ticket/staff", methods=["POST"])
    def ticket_staff(req):
        """可被指派为负责人的管理员列表（仅管理员）"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None or not _is_manager(uid):
            return bool_res()[False]
        rows = user_cursor.query(
            "SELECT uid, username FROM users "
            "WHERE stat IN ('admin', 'root') ORDER BY uid ASC"
        )
        return json.dumps({
            "success": True,
            "staff": [
                {"uid": int(row[0]), "username": row[1] or ""}
                for row in rows
            ],
        }, ensure_ascii=False)

    @api("/ticket/handle", methods=["POST"])
    def ticket_handle(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if tickets_cursor is None or not _is_manager(uid):
            return bool_res()[False]
        try:
            ticket_id = int(req["ticket_id"])
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        status = req.get("status")
        if status is not None and status not in ("open", "processing",
                                                 "resolved", "rejected"):
            return {"success": False, "error": "invalid_status"}
        reply = req.get("reply")
        if not isinstance(reply, str):
            reply = None
        if reply is not None:
            reply = reply.strip()[:2000] or None
        priority = req.get("priority")
        if priority is not None and priority not in (
                "low", "normal", "high", "urgent"):
            return {"success": False, "error": "invalid_priority"}
        assignee_raw = req.get("assignee_uid")
        clear_assignee = bool(req.get("clear_assignee"))
        assignee_uid = None
        if assignee_raw is not None and not clear_assignee:
            try:
                assignee_uid = int(assignee_raw)
            except (TypeError, ValueError):
                return {"success": False, "error": "invalid_assignee"}
            # 指派对象必须是管理员
            if not _is_manager(assignee_uid):
                return {"success": False, "error": "invalid_assignee"}

        before_row = tickets_cursor.get(ticket_id)
        previous_assignee = before_row[13] if before_row else None
        ok, reason = tickets_cursor.handle(
            ticket_id, uid, status, reply,
            priority=priority, assignee_uid=assignee_uid,
            clear_assignee=clear_assignee,
        )
        if not ok:
            return {"success": False, "error": reason}

        if reply:
            attachment_hashes, attachment_error = _parse_attachment_hashes(
                req.get("attachments"))
            if attachment_error:
                return {"success": False, "error": attachment_error}
            tickets_cursor.add_message(
                ticket_id, uid, reply, True, attachments=attachment_hashes)

        row = tickets_cursor.get(ticket_id)
        # 指派他人
        if (assignee_uid is not None and assignee_uid != uid
                and assignee_uid != previous_assignee and row is not None):
            operator_name = _user_names([uid]).get(uid) or str(uid)
            notify_user(
                assignee_uid,
                "ticket.assigned",
                "有新工单指派给你",
                "{} 将工单《{}》指派给你处理。".format(
                    operator_name, row[5]),
                sender=uid,
                meta={"ticket_id": ticket_id},
            )
        if reply and row is not None:
            _notify_ticket_mentions(reply, uid, row, in_reply=True)
        if row is not None and row[1] != uid:
            status_text = {
                "processing": "正在处理",
                "resolved": "已处理",
                "rejected": "未通过",
            }.get(status, status or "")
            body = "你的工单《{}》".format(row[5])
            if status:
                body += "状态更新为：{}。".format(status_text)
            if reply:
                body += "说明：{}".format(reply)
            notify_user(row[1], "ticket.handled", "工单状态更新", body,
                        sender=uid, meta={"ticket_id": ticket_id,
                                          "status": status})
        return {"success": True}


    _PUNISHMENT_KIND_LABELS = {
        "warn": "警告",
        "mute": "禁言",
        "ban": "封禁（只读）",
        "ban_full": "完全封禁",
    }
    _PUNISHMENT_NOTICE = {
        "warn": ("你收到一条警告",
                 "处罚类型：警告。理由：{reason}。"
                 "本次警告不限制任何功能，但会留档。"),
        "mute": ("你已被禁言",
                 "处罚类型：禁言。理由：{reason}。"
                 "禁言期间无法发送消息、发帖和评论，仍可提交工单申诉。"),
        "ban": ("你的账号已被封禁为只读",
                "处罚类型：封禁（只读）。理由：{reason}。"
                "你无法发送消息、发帖、加好友或修改资料，"
                "只能提交申诉类工单（限制 1 天仅可提交 1 次）。"),
        "ban_full": ("你的账号已被完全封禁",
                     "处罚类型：完全封禁。理由：{reason}。"
                     "封禁期间无法登录，如认为有误可通过申诉渠道联系管理员。"),
    }

    def _sweep_legacy_ban(uid):
        """
        清理历史遗留 users.stat='banned'
        """
        row = user_cursor.uid_query(uid)
        if not row or row[0][4] != "banned":
            return
        if _active_ban(uid) is not None:
            return
        user_cursor.change_auth(uid, "user")
        badges_changed()
        notify_user(uid, "punishment.expired", "处罚已到期",
                    "你的封禁已到期，账号已恢复正常。")

    @api("/punishment/create", methods=["POST"])
    def punishment_create(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if punishments_cursor is None or not _is_manager(uid):
            return bool_res()[False]
        try:
            target_uid = int(req["target_uid"])
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        kind = req.get("kind")
        if kind not in PUNISHMENT_KINDS:
            return {"success": False, "error": "invalid_kind"}
        reason = req.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            # 理由必填
            return {"success": False, "error": "reason_required"}
        reason = reason.strip()[:500]
        target_row = get_user_row(target_uid)
        if target_row is None:
            return {"success": False, "error": "user_not_found"}
        operator_row = get_user_row(uid)
        operator_stat = operator_row[4] if operator_row else None
        target_stat = target_row[4]
        if target_stat == "root" and operator_stat != "root":
            return {"success": False, "error": "forbidden"}
        if target_stat == "admin" and operator_stat != "root":
            return {"success": False, "error": "forbidden"}
        if uid == target_uid:
            return {"success": False, "error": "cannot_punish_self"}

        duration = req.get("duration_seconds")
        if duration is not None:
            try:
                duration = int(duration)
            except (TypeError, ValueError):
                return {"success": False, "error": "invalid_duration"}
            if duration <= 0:
                duration = None

        punishment_id = punishments_cursor.create(
            target_uid, kind, reason, uid, duration_seconds=duration
        )
        if not punishment_id:
            return bool_res()[False]

        if kind == "ban_full":
            user_cursor.bump_auth_version(target_uid)
            run_critical_side_effect(
                "disconnect_banned_user",
                lambda: instant_contact.disconnect_user(target_uid),
            )

        # 不写 users.stat
        kind_label = _PUNISHMENT_KIND_LABELS.get(kind, kind)
        notice_title, notice_body = _PUNISHMENT_NOTICE.get(
            kind, ("你收到一条处罚", "处罚类型：{kind}。理由：{reason}。"))
        notify_user(target_uid, "punishment.created", notice_title,
                    notice_body.format(kind=kind_label, reason=reason),
                    sender=uid, meta={"punishment_id": punishment_id,
                                      "kind": kind, "kind_label": kind_label,
                                      "reason": reason})
        return {"success": True, "punishment_id": punishment_id}

    @api("/punishment/list", methods=["POST"])
    def punishment_list(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if punishments_cursor is None:
            return bool_res()[False]
        target_uid = req.get("target_uid", uid)
        try:
            target_uid = int(target_uid)
        except (TypeError, ValueError):
            return bool_res()[False]
        if target_uid != uid and not _is_manager(uid):
            return bool_res()[False]
        _sweep_legacy_ban(target_uid)
        rows = punishments_cursor.list_for_user(target_uid)
        now = time.time()
        items = []
        for row in rows:
            active = row[7] is None and (row[6] is None or row[6] > now)
            items.append({
                "id": row[0], "uid": row[1], "kind": row[2], "reason": row[3],
                "issued_by": row[4], "created_at": row[5],
                "expires_at": row[6], "revoked_at": row[7],
                "revoked_by": row[8], "active": active,
            })
        return json.dumps({"punishments": items}, ensure_ascii=False)

    @api("/punishment/revoke", methods=["POST"])
    def punishment_revoke(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if punishments_cursor is None or not _is_manager(uid):
            return bool_res()[False]
        try:
            punishment_id = int(req["punishment_id"])
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        row = punishments_cursor.get(punishment_id)
        if row is None:
            return bool_res()[False]
        target_uid = row[1]
        issuer_uid = row[4]
        if row[7] is not None:
            return {"success": False, "error": "already_revoked"}
        if target_uid == uid:
            return {"success": False, "error": "cannot_revoke_self"}
        operator_row = get_user_row(uid)
        operator_stat = operator_row[4] if operator_row else None
        target_row = get_user_row(target_uid)
        if target_row is not None and target_row[4] in ("admin", "root") and operator_stat != "root":
            return {"success": False, "error": "forbidden"}
        issuer_row = get_user_row(issuer_uid) if issuer_uid else None
        if issuer_row is not None and issuer_row[4] == "root" and operator_stat != "root":
            return {"success": False, "error": "forbidden"}
        punishments_cursor.revoke(punishment_id, uid)

        _sweep_legacy_ban(target_uid)
        notify_user(target_uid, "punishment.revoked", "处罚已解除",
                    "你的一条处罚已被解除。", sender=uid,
                    meta={"punishment_id": punishment_id})
        return bool_res()[True]

    @app.route("/avatar/get_avatar/<typ>/<tid>")
    def get_avatar(typ, tid):
        if not tid.isdigit():
            return 
        if not typ in ["forum", "user", "group"]:
            return 
        return send_file(avatar.get_avatar(port_api, tid, typ))

    @app.route("/avatar/get_default/<typ>")
    def get_default_avatar(typ):
        if not typ in ["forum", "user", "group", "logo"]:
            return
        return send_file(avatar.get_default_avatar(port_api, typ))
    
    @app.route("/avatar/get_logo")
    def get_logo():
        return send_file(avatar.get_default_avatar(port_api, "logo"))
    
    def save_avatar(req, kind, ident):
        # 只有显式协商清除操作才删除
        caps = req.get('capabilities')
        reset = (isinstance(caps, list) and profile_sync.VERSIONS in caps
                 and req.get('reset_to_default') is True)
        pic_b64 = req.get('pic')
        if reset:
            if pic_b64 != '' or type(ident) is not int or ident < 0:
                return bool_res()[False]
        elif not validate_avatar_upload(pic_b64, read_config()):
            return bool_res()[False]
        try:
            if reset:
                avatar.clean_avatar(port_api, ident, kind)
            else:
                avatar.upload_avatar(port_api, ident, pic_b64, kind)
        except Exception:
            return bool_res()[False]
        profile_changed(kind, ident, 'avatar')
        return bool_res()[True]

    def save_default_asset(asset_type, pic_b64):
        saved = avatar.upload_default_avatar(port_api, pic_b64, asset_type)
        if saved:
            profile_changed('logo' if asset_type == 'logo' else 'default', asset_type, 'avatar')
        return bool_res()[saved]

    @api("/avatar/upload_forum_avatar", methods=['POST'], feature=("files", "avatar"))
    def upload_forum_avatar(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        fid = req["fid"]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        forum_info = query_forum(fid)
        if not forum_info:
            return bool_res()[False]
        creater = forum_info[0][2]
        if uid == creater or user_stat in ['admin', 'root']:
            return save_avatar(req, 'forum', fid)
        return bool_res()[False]
        
    @api("/avatar/upload_user_avatar", methods=['POST'], feature=("files", "avatar"))
    def upload_user_avatar(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        return save_avatar(req, 'user', uid)
    
    @api('/avatar/upload_group_avatar', methods=['POST'], feature=("files", "avatar"))
    def upload_group_avatar(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if not group_cursor.is_admin(gid, uid):
            return bool_res()[False]
        return save_avatar(req, 'group', gid)

    @api('/avatar/upload_default_avatar', methods=['POST'], feature=("files", "avatar"))
    def upload_default_avatar(req):
        uid = req["uid"]
        password = req["password"]
        pic_b64 = req["pic"]
        asset_type = req.get("type", req.get("asset_type"))
        if verify_manager(uid, password) is None:
            return bool_res()[False]
        if asset_type not in ["forum", "user", "group", "logo"]:
            return bool_res()[False]
        if not validate_avatar_upload(pic_b64, read_config()):
            return bool_res()[False]
        return save_default_asset(asset_type, pic_b64)
    
    @api('/avatar/upload_logo', methods=['POST'], feature=("files", "avatar"))
    def upload_logo(req):
        uid = req["uid"]
        password = req["password"]
        pic_b64 = req["pic"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not user_stat in ['admin', 'root']:
            return bool_res()[False]
        if not validate_avatar_upload(pic_b64, read_config()):
            return bool_res()[False]
        return save_default_asset('logo', pic_b64)
        
    @api('/file/upload_file', methods=['POST'], feature=("files", "upload"))
    def upload_file(req):
        uid = req["uid"]
        password = req["password"]
        filename = req["filename"]
        file_b64 = req["file_b64"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        cfg = read_config()
        estimated = (len(file_b64) * 3) // 4 if isinstance(file_b64, str) else 0
        quota = cfg.get("user_storage_quota", -1)
        max_quota = cfg.get("max_user_storage_quota", 73400320)
        if quota != -1 or max_quota != -1:
            precheck_used = file_cursor.get_user_storage_used(uid)
            if quota != -1 and precheck_used + estimated > quota:
                return json.dumps({"success": False, "error": "Storage quota exceeded"})
            if max_quota != -1 and precheck_used + estimated > max_quota:
                return json.dumps({"success": False, "error": "Storage quota exceeded"})
        normalized_name, payload = validate_file_upload(filename, file_b64, cfg)
        if normalized_name is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        quota = cfg.get("user_storage_quota", -1)
        max_quota = cfg.get("max_user_storage_quota", 73400320)  # 默认 70MB
        new_hashes = file.sha256(payload)
        with quota_lock(uid):
            if quota != -1 or max_quota != -1:
                if not file_cursor.has_active_user_file(uid, new_hashes):
                    new_size = len(payload)
                    current_usage = file_cursor.get_user_storage_used(uid) + file_cursor.get_user_reserved_storage(uid)
                    if quota != -1 and current_usage + new_size > quota:
                        return json.dumps({"success": False, "error": "Storage quota exceeded"})
                    # 瞬时单用户文件总大小不得超过 max_user_storage_quota（默认 70MB）
                    if max_quota != -1 and current_usage + new_size > max_quota:
                        return json.dumps({"success": False, "error": "Storage quota exceeded"})
            try:
                hashes = file.upload_file(port_api, uid, payload, normalized_name, file_cursor,
                                          cfg.get("file_last_time", 72), known_hash=new_hashes)
            except Exception:
                return json.dumps({"success": False, "error": "upload_failed"})
        return json.dumps({
            "success" : True,
            "result" : bool_res()[True],
            "hash" : hashes,
            "download_url" : "/file/get_file/{}".format(hashes),
            "info_url" : "/file/get_file_info/{}".format(hashes),
            "file" : file_metadata(hashes, uid),
        }, ensure_ascii=False)

    # Experimental: streaming chunked upload (rebased + hardened from Leitarkkk #5).
    @api('/file/chunked_upload', methods=['POST'], feature=("files", "upload"))
    def chunked_upload(req):
        """
        Stream large files in chunks.

        Request params:
        - uid, password, filename
        - chunk_index (0-based), chunk_total
        - chunk_data (base64)
        - file_id (required after first chunk; optionally a lowercase 64-digit
          hex ID on the first request so that request can be retried)
        - expected_hash (optional SHA256 of full file)
        """
        try:
            uid = req["uid"]
            password = req["password"]
            filename = req["filename"]
            chunk_index = req["chunk_index"]
            chunk_total = req["chunk_total"]
            chunk_data = req["chunk_data"]
            file_id = req.get("file_id", None)
            expected_hash = req.get("expected_hash", None)

            if not isinstance(uid, int):
                return json.dumps({"success": False, "error": "Invalid uid"}, ensure_ascii=False)
            if not verify_user(uid, password):
                return json.dumps({"success": False, "error": "Password incorrect"}, ensure_ascii=False)
            user_row = get_user_row(uid)
            if user_row is None:
                return json.dumps({"success": False, "error": "User not found"}, ensure_ascii=False)
            if user_row[4] in _BLOCKED_STATS:
                return json.dumps({"success": False, "error": "User banned"}, ensure_ascii=False)

            cfg = read_config()
            normalized_name = normalize_upload_filename(filename)
            if normalized_name is None:
                return json.dumps({"success": False, "error": "Invalid filename"}, ensure_ascii=False)
            allowed_extensions = read_allowed_file_extensions(cfg)
            if allowed_extensions:
                _, ext = os.path.splitext(normalized_name.lower())
                if not ext or ext not in allowed_extensions:
                    return json.dumps({"success": False, "error": "Extension not allowed"}, ensure_ascii=False)

            limits = (cfg.get("user_storage_quota", -1), cfg.get("max_user_storage_quota", 73400320))
            result = file.chunked_upload_file(
                port_api,
                uid,
                normalized_name,
                chunk_index,
                chunk_total,
                chunk_data,
                file_id,
                file_cursor,
                expected_hash,
                max_file_size=read_upload_limit(cfg, "max_file_size"),
                storage_quota=min((limit for limit in limits if limit >= 0), default=-1),
                quota_guard=quota_lock(uid),
            )

            if result.get("success") and result.get("file_hash"):
                return json.dumps({
                    "success": True,
                    "file_hash": result["file_hash"],
                    "verified": result.get("verified", False),
                    "hash": result["file_hash"],
                    "download_url": "/file/get_file/{}".format(result["file_hash"]),
                    "info_url": "/file/get_file_info/{}".format(result["file_hash"]),
                    "file": file_metadata(result["file_hash"], uid),
                }, ensure_ascii=False)

            return json.dumps(result, ensure_ascii=False)
        except KeyError as e:
            return json.dumps({"success": False, "error": "Missing parameter"}, ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "Server error"}, ensure_ascii=False)

    # 高级的秒传
    @api('/file/instant_upload', methods=['POST'], feature=("files", "upload"))
    def instant_upload(req):
        try:
            uid = req["uid"]
            password = req["password"]
            filename = req["filename"]
            file_hash = req.get("file_hash") or req.get("hash") or ""

            if not isinstance(uid, int):
                return {"success": False, "error": "Invalid uid"}
            if not verify_user(uid, password):
                return {"success": False, "error": "Password incorrect"}
            user_row = get_user_row(uid)
            if user_row is None:
                return {"success": False, "error": "User not found"}
            if user_row[4] == 'banned':
                return {"success": False, "error": "User banned"}

            normalized_name = normalize_upload_filename(filename)
            if normalized_name is None:
                return {"success": False, "error": "Invalid filename"}
            cfg = read_config()
            allowed_extensions = read_allowed_file_extensions(cfg)
            if allowed_extensions:
                _, ext = os.path.splitext(normalized_name.lower())
                if not ext or ext not in allowed_extensions:
                    return {"success": False, "error": "Extension not allowed"}

            if not isinstance(file_hash, str) or len(file_hash) != 64:
                return {"success": False, "error": "Invalid file hash"}
            if not all(c in "0123456789abcdefABCDEF" for c in file_hash):
                return {"success": False, "error": "Invalid file hash"}
            file_hash = file_hash.lower()
            present = os.path.isfile(file.file_path(port_api, file_hash))
            if not present and oss_store.is_oss_enabled(port_api):
                present = oss_store.get_size_from_oss(port_api, "file", file_hash) > 0
            if not file_cursor.file_exists(file_hash) or not present:
                return {"success": True, "instant": False}

            blob_info = file_cursor.get_blob_info(file_hash) or {}
            extension = blob_info.get("extension") or os.path.splitext(normalized_name)[1].lower()
            mime_type = blob_info.get("mime_type")
            new_size = blob_info.get("size") or resolve_file_size(file_hash)
            max_file_size = read_upload_limit(cfg, "max_file_size")
            if max_file_size >= 0 and new_size > max_file_size:
                return {"success": False, "error": "File too large"}

            quota = cfg.get("user_storage_quota", -1)
            max_quota = cfg.get("max_user_storage_quota", 73400320)
            with quota_lock(uid):
                current_usage = file_cursor.get_user_storage_used(uid) + file_cursor.get_user_reserved_storage(uid)
                if new_size and not file_cursor.has_active_user_file(uid, file_hash):
                    if quota != -1 and current_usage + new_size > quota:
                        return {"success": False, "error": "Storage quota exceeded"}
                    if max_quota != -1 and current_usage + new_size > max_quota:
                        return {"success": False, "error": "Storage quota exceeded"}

                ok = file.instant_upload_file(
                    port_api, uid, file_hash, normalized_name, new_size,
                    mime_type, extension, file_cursor,
                )
            if not ok:
                return {"success": True, "instant": False}
            return {
                "success": True,
                "instant": True,
                "file_hash": file_hash,
                "hash": file_hash,
                "download_url": "/file/get_file/{}".format(file_hash),
                "info_url": "/file/get_file_info/{}".format(file_hash),
                "file": file_metadata(file_hash, uid),
            }
        except KeyError:
            return {"success": False, "error": "Missing parameter"}
        except Exception:
            return {"success": False, "error": "Server error"}

    @api('/file/dereference_file', methods=['POST'])
    def dereference_file(req):
        uid = req["uid"]
        password = req["password"]
        hashes = req["hash"]
        if not is_valid_file_hash(hashes) or not verify_user(uid, password):
            return bool_res()[False]
        file_last_time = read_config().get("file_last_time", 72)
        return bool_res()[file.dereference_file(port_api, uid, hashes, file_cursor, file_last_time)]

    @api('/file/get_user_files', methods=['POST'])
    def get_user_files(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        rows = file_cursor.get_user_files(uid)
        result = []
        for row in rows:
            hashes = row[0]
            meta = file_cursor.get_metadata(hashes) or {}
            file_name = row[1] or ""
            uploader_count = int(row[3] or 0)
            content_ref_count = int(row[4] or 0)
            result.append({
                "hash" : hashes,
                "file_name" : file_name,
                "upload_time" : row[2],
                "size" : meta.get("size", 0) or resolve_file_size(hashes),
                "ref_count" : uploader_count + content_ref_count,
                "upload_user_count" : uploader_count,
                "content_ref_count" : content_ref_count,
                "mime_type" : mime_from_name(file_name or row[5] or ""),
                "file_type" : meta.get("file_type", "unknown"),
                "extension" : row[5] or "",
                "download_url" : "/file/get_file/{}".format(hashes),
                "width" : meta.get("width"),
                "height" : meta.get("height"),
                "blurhash" : meta.get("blurhash"),
                "thumb_url" : meta.get("thumb_url"),
            })
        return json.dumps(result, ensure_ascii=False)

    @api('/file/get_storage_info', methods=['POST'])
    def get_storage_info(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        cfg = read_config()
        quota = cfg.get("user_storage_quota", -1)
        used = file_cursor.get_user_storage_used(uid)
        return json.dumps({
            "quota" : quota,
            "used" : used,
            "remaining" : -1 if quota == -1 else max(quota - used, 0)
        }, ensure_ascii=False)

    @api('/file/delete_file', methods=['POST'])
    def delete_file(req):
        uid = req["uid"]
        password = req["password"]
        hashes = req["hash"]
        if not is_valid_file_hash(hashes) or not verify_user(uid, password):
            return bool_res()[False]
        return bool_res()[file.delete_user_file(port_api, uid, hashes, file_cursor)]

    @api('/file/adopt_file', methods=['POST'], feature=("files", "upload"))
    def adopt_file(req):
        """转存"""
        uid = req["uid"]
        password = req["password"]
        hashes = req["hash"]
        if not is_valid_file_hash(hashes) or not verify_user(uid, password):
            return {"success": False, "error": "invalid_request"}
        with quota_lock(uid):
            # 已拥有
            if file_cursor.get_active_user_filename(uid, hashes) is not None:
                info = file_cursor.get_blob_info(hashes) or {}
                size = (int(info.get("size") or 0)
                        or file_cursor.get_file_size(hashes) or 0)
                return json.dumps({"success": True, "hash": hashes, "size": size,
                                   "already_owned": True}, ensure_ascii=False)
            cfg = read_config()
            quota = cfg.get("user_storage_quota", -1)
            max_quota = cfg.get("max_user_storage_quota", 73400320)  # 默认 70MB
            used = file_cursor.get_user_storage_used(uid)
            reserved = file_cursor.get_user_reserved_storage(uid)
            info = file_cursor.get_blob_info(hashes) or {}
            size = int(info.get("size") or 0) or file_cursor.get_file_size(hashes) or 0
            # 转存
            if quota != -1 and used + reserved + max(size, 0) > quota:
                return {"success": False, "error": "quota_exceeded"}
            if max_quota != -1 and used + reserved + max(size, 0) > max_quota:
                return {"success": False, "error": "quota_exceeded"}
            result = file.adopt_user_file(
                port_api, uid, hashes, file_cursor, req.get("file_name"))
        if not result.get("ok"):
            return {"success": False, "error": result.get("error", "unavailable")}
        return json.dumps({"success": True, "hash": hashes, "size": result.get("size", 0)},
                          ensure_ascii=False)

    @api('/file/admin_get_all_files', methods=['POST'])
    def admin_get_all_files(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat not in ['admin', 'root']:
            return json.dumps({"success": False, "error": "forbidden"})
        target_uid = req.get("target_uid")
        rows = file_cursor.get_all_user_files(target_uid)
        result = []
        for row in rows:
            username = ""
            try:
                uq = user_cursor.uid_query(row[0])
                if uq:
                    username = uq[0][1]
            except Exception:
                pass
            hashes = row[1]
            meta = file_cursor.get_metadata(hashes) or {}
            uploader_count = int(row[4] or 0)
            content_ref_count = int(row[5] or 0)
            result.append({
                "uid" : row[0],
                "username" : username,
                "hash" : hashes,
                "file_name" : row[2],
                "upload_time" : row[3],
                "size" : meta.get("size", 0) or resolve_file_size(hashes),
                "ref_count" : uploader_count + content_ref_count,
                "upload_user_count" : uploader_count,
                "content_ref_count" : content_ref_count,
                "sender" : "",
                "mime_type" : mime_from_name(row[2] or row[6] or ""),
                "file_type" : meta.get("file_type", "unknown"),
                "extension" : row[6] or "",
                "download_url" : "/file/get_file/{}".format(hashes),
            })
        return json.dumps(result, ensure_ascii=False)

    @api('/file/admin_get_file_details', methods=['POST'])
    def admin_get_file_details(req):
        """管理员查看单个文件明细"""
        uid = req["uid"]
        password = req["password"]
        hashes = req.get("hash")
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat not in ['admin', 'root']:
            return json.dumps({"success": False, "error": "forbidden"})
        if not is_valid_file_hash(hashes):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not file_cursor.file_exists(hashes):
            return json.dumps({"success": False, "error": "not_found"})

        meta = file_cursor.get_metadata(hashes) or {}
        counts = file_cursor.get_file_counts(hashes)
        uploader_count = counts["upload_user_count"]
        content_ref_count = counts["content_ref_count"]
        reference_limit = 200
        reference_rows = file_cursor.get_live_references(
            hashes, limit=reference_limit)

        username_cache = {}

        def resolve_username(user_uid):
            if user_uid is None:
                return ""
            try:
                key = int(user_uid)
            except (TypeError, ValueError):
                return ""
            if key not in username_cache:
                username = ""
                try:
                    uq = user_cursor.uid_query(key)
                    if uq:
                        username = uq[0][1] or ""
                except Exception:
                    username = ""
                username_cache[key] = username
            return username_cache[key]

        uploaders = [
            {
                "uid" : int(owner_uid),
                "username" : resolve_username(owner_uid),
                "created_at" : created_at,
            }
            for owner_uid, created_at in file_cursor.get_uploaders(hashes)
        ]
        references = [
            {
                "source_type" : source_type,
                "source_id" : str(source_id),
                "referrer_uid" : (int(referrer_uid)
                                  if referrer_uid is not None else None),
                "referrer_username" : resolve_username(referrer_uid),
                "created_at" : created_at,
                "last_referenced_at" : last_referenced_at,
            }
            for source_type, source_id, referrer_uid, created_at, last_referenced_at
            in reference_rows
        ]
        lifecycle = (file_cursor.lifecycle_states([hashes]) or {}).get(hashes) or {}
        file_name = meta.get("file_name") or ""
        extension = meta.get("extension") or ""
        return json.dumps({
            "hash" : hashes,
            "file_name" : file_name,
            "size" : meta.get("size", 0) or resolve_file_size(hashes),
            "mime_type" : mime_from_name(file_name or extension),
            "file_type" : meta.get("file_type", "unknown"),
            "extension" : extension,
            "state" : lifecycle.get("state", "active"),
            "upload_user_count" : uploader_count,
            "content_ref_count" : content_ref_count,
            "ref_count" : uploader_count + content_ref_count,
            "uploaders" : uploaders,
            "references" : references,
            "references_truncated" : content_ref_count > len(references),
            "download_url" : "/file/get_file/{}".format(hashes),
        }, ensure_ascii=False)

    @api('/file/admin_force_delete_file', methods=['POST'])
    def admin_force_delete_file(req):
        uid = req["uid"]
        password = req["password"]
        hashes = req["hash"]
        if not is_valid_file_hash(hashes) or not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat not in ['admin', 'root']:
            return bool_res()[False]
        file.force_delete_file(port_api, hashes, file_cursor)
        return bool_res()[True]

    @app.route('/file/get_file_info/<hashes>')
    def get_file_info(hashes):
        if not is_valid_file_hash(hashes):
            return {}
        metadata = file_metadata(hashes)
        if metadata is None:
            return {}
        uploaders = file_cursor.query(
            "SELECT COUNT(*) FROM file_uploaders WHERE hash = ?", (hashes,)
        )
        metadata["upload_user_count"] = uploaders[0][0] if uploaders else 0
        lifecycle = (file_cursor.lifecycle_states([hashes]) or {}).get(hashes) or {}
        state = lifecycle.get("state", "active")
        metadata["state"] = state
        metadata["deleted_by"] = lifecycle.get("deleted_by")
        metadata["can_adopt"] = state == "active"
        return metadata

    def send_blob(kind, hashes, target_path, download_name, as_attachment, mimetype):
        try:
            return send_file(
                os.path.abspath(target_path),
                download_name=download_name,
                as_attachment=as_attachment,
                mimetype=mimetype,
                max_age=FILE_CACHE_MAX_AGE,
            )
        except FileNotFoundError:
            pass

        if not oss_store.is_oss_enabled(port_api):
            return ("", 404)
        if oss_store.get_download_mode(port_api) == "redirect":
            # 不要传 content_type，响应类型由上传时写入的对象元数据决定
            url = oss_store.presigned_download_url(port_api, kind, hashes, download_name)
            if url:
                return redirect(url, code=307)
        return oss_proxy.stream_file(
            flask_request, port_api, kind, hashes, download_name=download_name,
            mimetype=mimetype, as_attachment=as_attachment, max_age=FILE_CACHE_MAX_AGE,
        )

    @app.route("/file/get_file/<hashes>")
    def get_file(hashes : str):
        if not is_valid_file_hash(hashes):
            return ("", 404)
        if not file_cursor.file_exists(hashes):
            return ("", 404)
        metadata = file_metadata(hashes) or {}
        download_name = metadata.get("file_name") or hashes
        return send_blob(
            "file", hashes, file.file_path(port_api, hashes),
            download_name, True, mime_from_name(download_name),
        )

    @app.route("/file/get_thumbnail/<hashes>")
    def get_thumbnail(hashes : str):
        """缩略图"""
        if not is_valid_file_hash(hashes):
            return ("", 404)
        media = file_cursor.get_media(hashes)
        if media is None or media["status"] != "done":
            return ("", 404)
        if media["thumb_is_original"]:
            # 原图不超过缩略图规格
            return get_file(hashes)
        if not media["thumb_size"]:
            return ("", 404)
        download_name = "{}.thumb.webp".format(hashes)
        return send_blob(
            "thumb", hashes, file.thumb_path(port_api, hashes),
            download_name, False, "image/webp",
        )

    @api('/sticker/upload', methods=['POST'], feature=("sticker_ops", "upload"))
    def upload_sticker(req):
        """
        上传贴图文件（独立于 file 体系）。
        贴图文件存放于 res/<port_api>/sticker/，由 sticker.db 全职管理。
        不遵守 file_last_time 自动删除规则。
        """
        uid = req["uid"]
        password = req["password"]
        filename = req["filename"]
        file_b64 = req["file_b64"]
        if sticker_cursor is None:
            return json.dumps({"success": False, "error": "unavailable"}, ensure_ascii=False)
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"}, ensure_ascii=False)
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "user_not_found"}, ensure_ascii=False)
        if user_row[4] == 'banned':
            return json.dumps({"success": False, "error": "user_banned"}, ensure_ascii=False)
        normalized_name = normalize_upload_filename(filename)
        if normalized_name is None:
            return json.dumps({"success": False, "error": "invalid_filename"}, ensure_ascii=False)
        cfg = read_config()
        max_sticker_size = cfg.get("max_sticker_size", 1048576)
        payload = decode_base64_payload(file_b64, max_sticker_size)
        if payload is None:
            return json.dumps({"success": False, "error": "invalid_base64"}, ensure_ascii=False)
        sticker_type = detect_file_type(payload)
        if sticker_type not in IMAGE_TYPES:
            return json.dumps({"success": False, "error": "unsupported_sticker_type"}, ensure_ascii=False)
        if max_sticker_size != -1 and len(payload) > max_sticker_size:
            return json.dumps({"success": False, "error": "sticker_too_large"}, ensure_ascii=False)
        # 瞬时贴图总大小不得超过 max_sticker_storage_quota（默认 30MB）
        max_sticker_quota = cfg.get("max_sticker_storage_quota", 31457280)
        new_hashes = file.sha256(payload)
        try:
            hashes = file.upload_sticker(port_api, uid, payload, normalized_name, sticker_cursor,
                                        known_hash=new_hashes, quota=max_sticker_quota, detected_type=sticker_type)
        except StickerQuotaExceeded:
            return json.dumps({"success": False, "error": "sticker_storage_quota_exceeded"}, ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "upload_failed"}, ensure_ascii=False)
        info = sticker_cursor.get_sticker_file_info(hashes)
        return json.dumps({
            "success" : True,
            "hash" : hashes,
            "download_url" : "/sticker/get/{}".format(hashes),
            "sticker" : {
                "hash" : hashes,
                "file_name" : normalized_name,
                "file_type" : (info or {}).get("mime_type") or "unknown",
                "size" : (info or {}).get("size") or len(payload),
                "download_url" : "/sticker/get/{}".format(hashes),
            },
        }, ensure_ascii=False)

    @app.route("/sticker/get/<hashes>")
    def get_sticker(hashes : str):
        if not is_valid_file_hash(hashes):
            return ("", 404)
        if sticker_cursor is None:
            return ("", 404)
        info = sticker_cursor.get_sticker_file_info(hashes)
        if info is None:
            return ("", 404)
        target_path = file.sticker_path(port_api, hashes)
        download_name = info.get("file_name") or (hashes + ".png")
        ext = os.path.splitext(download_name)[1].lower()
        mimetype_map = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".bmp": "image/bmp", ".svg": "image/svg+xml",
            ".tgs": "application/octet-stream",
        }
        return send_blob(
            "sticker", hashes, target_path, download_name, True, mimetype_map.get(ext),
        )

    @api("/announcement/upload_announcement", methods=['POST'], feature=("announcement",))
    def upload_announcement(req):
        uid = req["uid"]
        password = req["password"]
        content = req["content"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not user_stat in ['admin', 'root']:
            return bool_res()[False]
        time_stamp = announcements.upload_announcement(port_api, uid, content, locks['announcement'])
        notify_users(all_user_ids(), "announcement.created", "收到新公告", content, sender=uid, meta={"time_stamp" : time_stamp})
        return bool_res()[True]
    
    @api("/announcement/edit_announcement", methods=['POST'], feature=("announcement",))
    def edit_announcement(req):
        uid = req["uid"]
        password = req["password"]
        time_stamp = req["time_stamp"]
        content = req["content"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not user_stat in ['admin', 'root']:
            return bool_res()[False]
        succeeded = announcements.edit_announcement(port_api, time_stamp, content, locks['announcement'])
        if succeeded:
            notify_users(all_user_ids(), "announcement.edited", "公告已更新", content, sender=uid, meta={"time_stamp" : time_stamp})
        return bool_res()[succeeded] 
    
    @api("/announcement/delete_announcement", methods=['POST'], feature=("announcement",))
    def delete_announcement(req):
        uid = req["uid"]
        password = req["password"]
        time_stamp = req["time_stamp"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if not user_stat in ['admin', 'root']:
            return bool_res()[False]
        succeeded = announcements.delete_announcement(port_api, time_stamp, locks['announcement'])
        if succeeded:
            notify_users(all_user_ids(), "announcement.deleted", "公告已删除", "编号为 {} 的公告已被删除。".format(time_stamp), sender=uid, meta={"time_stamp" : time_stamp})
        return bool_res()[succeeded]
    
    @app.route("/announcement/query_all")
    def query_all():
        if not feature_gate(read_config(), "announcement"):
            return {}
        return announcements.query_all(port_api, locks['announcement'])
    
    @app.route("/announcement/query_single/<time_stamp>")
    def query_single(time_stamp : str):
        if not feature_gate(read_config(), "announcement"):
            return {}
        return announcements.query_single(port_api, time_stamp, locks['announcement'])
 

    @api("/group/create_group", methods=['POST'], feature=("chat", "group_create"))
    def create_group(req):
        uid = req["uid"]
        password = req["password"]
        groupname = req["groupname"]
        introduction = req.get("introduction", "")
        enter_hint = req.get("enter_hint", "")
        allow_direct_join = req.get("allow_direct_join")
        require_review = req.get("require_review")
        # None 表示老客户端没传，交给 create_group 推断 join_policy；
        # 传了则归一化字符串布尔，避免 bool("false") 为真。
        if allow_direct_join is not None:
            allow_direct_join = parse_bool_flag(allow_direct_join)
        if require_review is not None:
            require_review = parse_bool_flag(require_review)
        join_policy = req.get("join_policy")
        searchable = parse_bool_flag(req.get("searchable", True))
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if join_policy is not None and join_policy not in JOIN_POLICIES:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        cfg = read_config()
        min_len = cfg.get("min_group_name_length", 1)
        max_len = cfg.get("max_group_name_length", 50)
        if not isinstance(groupname, str) or not (min_len <= len(groupname.strip()) <= max_len):
            return json.dumps({"success": False, "error": "invalid_request"})
        gid = group_cursor.create_group(uid, groupname, enter_hint, introduction,
                                        allow_direct_join=allow_direct_join,
                                        require_review=require_review,
                                        join_policy=join_policy,
                                        searchable=searchable)
        if gid:
            return json.dumps({"gid": gid})
        return json.dumps({"success": False, "error": "unavailable"})
    
    @app.route("/group/group_info/<gid>")
    def group_info(gid : str):
        if not gid.isdigit():
            return {}
        qry = group_cursor.query_gid(gid)
        if len(qry) < 1:
            return {}
        row = list(qry[0])
        row[3] = "[]"
        row[4] = "[]"
        return json.dumps(row, ensure_ascii=False)

    @app.route("/group/groupname_search/<groupname>")
    def groupname_search(groupname : str):
        """[deprecated] 明文群名搜索：保留旧结构以兼容老客户端，成员/管理员已清空。"""
        return json.dumps(group_cursor.groupname_search(groupname), ensure_ascii=False)

    @api("/user/search", methods=['POST'], feature=("search", "user"))
    def user_search(req):
        """按用户名搜索用户"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not check_search_rate(uid):
            return json.dumps({"success": False, "error": "rate_limited"})

        raw_keyword = str(req.get("keyword") or "").strip()
        # U114514
        uid_token = raw_keyword
        explicit_uid = False
        if len(raw_keyword) > 1 and raw_keyword[0] in ("U", "u"):
            candidate = raw_keyword[1:]
            if candidate.isascii() and candidate.isdigit() and len(candidate) <= 18:
                uid_token = candidate
                explicit_uid = True

        target_uid = None
        if uid_token.isascii() and uid_token.isdigit() and len(uid_token) <= 18:
            target_uid = int(uid_token)

        keyword, limit, _offset, err = normalize_search_request(
            uid_token if target_uid is not None else raw_keyword,
            0 if target_uid is not None else read_config().get("min_search_length", 2),
            req.get("limit", 20),
        )
        if err:
            return json.dumps({"success": False, "error": err})

        if target_uid is not None:
            # 按 UID 查找不排除自己
            hit = user_cursor.lookup_by_uid(target_uid)
            if hit is not None:
                return json.dumps([hit], ensure_ascii=False)
            # 带 U 前缀
            if explicit_uid:
                return json.dumps([], ensure_ascii=False)

        results = user_cursor.search_users(keyword, limit=limit, exclude_uid=uid)
        return json.dumps(results, ensure_ascii=False)

    @api("/group/search", methods=['POST'], feature=("search", "group"))
    def group_search(req):
        """按群名搜索群组（分页）
        纯数字或 `G<gid>` 关键词按 GID 精确查找
        """
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not check_search_rate(uid):
            return json.dumps({"success": False, "error": "rate_limited"})

        raw_keyword = str(req.get("keyword") or "").strip()
        gid_token = raw_keyword
        explicit_gid = False
        if len(raw_keyword) > 1 and raw_keyword[0] in ("G", "g"):
            candidate = raw_keyword[1:]
            if candidate.isascii() and candidate.isdigit() and len(candidate) <= 18:
                gid_token = candidate
                explicit_gid = True

        gid = None
        if gid_token.isascii() and gid_token.isdigit() and len(gid_token) <= 18:
            gid = int(gid_token)

        keyword, limit, offset, err = normalize_search_request(
            gid_token if gid is not None else raw_keyword,
            0 if gid is not None else read_config().get("min_search_length", 2),
            req.get("limit", 20), req.get("offset", 0),
        )
        if err:
            return json.dumps({"success": False, "error": err})
        if gid is not None and offset == 0:
            hit = group_cursor.lookup_by_gid(gid)
            if hit is not None:
                return json.dumps(
                    {"success": True, "groups": [hit], "has_more": False},
                    ensure_ascii=False,
                )
            # 带 G
            if explicit_gid:
                return json.dumps(
                    {"success": True, "groups": [], "has_more": False},
                    ensure_ascii=False,
                )

        groups, has_more = group_cursor.search_public(keyword, limit=limit, offset=offset)
        return json.dumps(
            {"success": True, "groups": groups, "has_more": has_more},
            ensure_ascii=False,
        )

    @api("/group/preview", methods=['POST'])
    def group_preview(req):
        """群组预览：任意登录用户可查看（加入前预览）。enter_hint 仅成员可见。"""
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        if user_row[4] == 'banned':
            return json.dumps({"success": False, "error": "banned"})
        settings = group_cursor.get_group_settings(gid)
        if not settings:
            return json.dumps({"success": False, "error": "not_found"})
        member_count = group_cursor.count_members(gid)
        preview_members = group_cursor.get_preview_members(gid, limit=10)
        name_map = {}
        nicknames = group_cursor.get_member_nicknames(gid)
        if preview_members:
            placeholders = ",".join("?" * len(preview_members))
            rows = user_cursor.query(
                "SELECT uid, username FROM users WHERE uid IN ({})".format(placeholders),
                tuple(p[0] for p in preview_members),
            )
            name_map = {r[0]: r[1] for r in rows}
        members = []
        for muid, role in preview_members:
            role_name = "owner" if role == 2 else ("admin" if role == 1 else "member")
            members.append({
                "uid": muid,
                "username": name_map.get(muid, "User {}".format(muid)),
                "nickname": nicknames.get(int(muid), ""),
                "role": role_name,
            })
        is_member = group_cursor.is_member(gid, uid)
        result = {
            "gid": settings["gid"],
            "groupname": settings["groupname"],
            "introduction": settings["introduction"],
            "member_count": member_count,
            "is_member": is_member,
            "allow_direct_join": settings["allow_direct_join"],
            "require_review": settings["require_review"],
            "public_messages": settings["public_messages"],
            "essence_enabled": settings["essence_enabled"],
            # 加入策略与可搜索性
            "join_policy": settings["join_policy"],
            "searchable": settings["searchable"],
            "members": members,
        }
        if is_member:
            result["enter_hint"] = settings.get("enter_hint", "")
        return json.dumps(result, ensure_ascii=False)

    @api("/group/add_admin", methods=['POST'], feature=("chat", "group_manage"))
    def add_admin(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        gid = req["gid"]
        added = req["added"]
        stat = group_cursor.is_admin(gid, uid)
        if stat != 2:
            return bool_res()[False]
        succeeded = group_cursor.add_admin(gid, added)
        if succeeded:
            run_notification_side_effect(
                "group.admin.added",
                lambda: notify_user(added, "group.admin.added", "你已成为群管理员",
                    "你已被 {} 设置为群 {} 的管理员。".format(format_user_display(uid), group_cursor.query_gid(gid)[0][2] if group_cursor.query_gid(gid) else str(gid)),
                    sender=uid, meta={"gid" : gid})
            )
        return bool_res()[succeeded]
    
    # @api("/group/invite_member", methods=['POST'])
    # def invite_member(req):
    #     uid = req['uid']
    #     password = req['password']
    #     if not verify_user(uid, password):
    #         return bool_res()[False]
    # TODO 这里应该有好友检查
    #     gid = req['gid']
    #     added = req['added']
    #     if not user_cursor.uid_query(added):
    #         return bool_res()[False]
    #     return bool_res()[group_cursor.add_member(gid, added)]

    @api("/group/add_essence", methods=['POST'], feature=("chat", "group_manage"))
    def add_essence(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        mid = req["mid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        stat = group_cursor.is_admin(gid, uid);
        if stat < 1:
            return bool_res()[False]
        if not group_cursor.get_essence_enabled(gid):
            return bool_res()[False]
        message = messages_cursor.get_message(mid)
        if (message is None or message.get("group_id") != gid
                or message.get("deleted")):
            return bool_res()[False]
        succeed = group_cursor.add_essence(gid, mid)
        if not succeed:
            return bool_res()[False]
        sender = message["sender_uid"]
        group_info = group_cursor.query_gid(gid)
        if group_info:
            group_info = group_info[0]
            group_name = group_info[2]
            target_uids = group_cursor.get_member_uids(gid)
        else:
            return bool_res()[False]
        if succeed: 
            notify_users(target_uids, "group.essence.add", "{} 的消息被设定精华".format(group_name), "管理员 {} 将用户 {} 的消息设为精华".format(uid, sender), sender=uid, meta={"gid" : gid}, ephemeral=True)

        return bool_res()[succeed]

    @api("/group/remove_essence", methods=['POST'], feature=("chat", "group_manage"))
    def remove_essence(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        mid = req["mid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        stat = group_cursor.is_admin(gid, uid);
        if stat < 1:
            return bool_res()[False]
        if not group_cursor.get_essence_enabled(gid):
            return bool_res()[False]
        message = messages_cursor.get_message(mid)
        if message is None or message.get("group_id") != gid:
            return bool_res()[False]
        sender = message["sender_uid"]
        succeed = group_cursor.remove_essence(gid, mid)
        if not succeed:
            return bool_res()[False]
        group_info = group_cursor.query_gid(gid)
        if group_info:
            group_info = group_info[0]
            group_name = group_info[2]
            target_uids = group_cursor.get_member_uids(gid)
        else:
            return bool_res()[False]
        if succeed: 
            notify_users(target_uids, "group.essence.remove", "{} 的消息被移除精华".format(group_name), "管理员 {} 将用户 {} 的消息移除精华".format(uid, sender), sender=uid, meta={"gid" : gid}, ephemeral=True)
        return bool_res()[succeed]

    @api("/group/query_essence", methods=['POST'])
    def query_essence(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not group_cursor.is_member(gid, uid):
            return json.dumps({"success": False, "error": "not_group_member"})
        mids = group_cursor.query_essence(gid)
        # 惰性清理：修复本次改动前遗留的「已撤回但仍被标为精华」记录
        stale = messages_cursor.recalled_mids(mids)
        if stale:
            group_cursor.remove_essence_many(gid, stale)
            mids = [m for m in mids if m not in stale]
        messages = []
        if mids:
            records_map = messages_cursor.get_messages_by_mids(mids)
            try:
                gid_int = int(gid)
            except (TypeError, ValueError):
                gid_int = gid
            selected = []
            for mid in mids:
                try:
                    record = records_map.get(int(mid))
                except (TypeError, ValueError):
                    continue
                if record is not None and record.get("group_id") == gid_int:
                    selected.append(record)
            if selected:
                selected = enrich_message_files(selected)
                for record in selected:
                    suid = record.get("sender_uid")
                    record["sender_name"] = (
                        group_sender_display_name(gid_int, suid)
                        if suid is not None else None
                    )
                messages = selected
        return json.dumps({
            "essence": mids,
            "essence_enabled": group_cursor.get_essence_enabled(gid),
            "messages": messages,
        }, ensure_ascii=False)

    @api("/group/remove_member", methods=['POST'], feature=("chat", "group_manage"))
    def remove_member(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        removed = req["removed"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        oper = group_cursor.is_admin(gid, uid)
        oped = group_cursor.is_admin(gid, removed)
        if not oper > oped:
            return bool_res()[False]
        succeeded = group_cursor.remove_member(gid, removed)
        if succeeded:
            run_notification_side_effect(
                "group.member.removed",
                lambda: notify_user(removed, "group.member.removed", "你已被移出群聊",
                    "你已被 {} 移出群 {}。".format(format_user_display(uid), group_cursor.query_gid(gid)[0][2] if group_cursor.query_gid(gid) else str(gid)),
                    sender=uid, meta={"gid" : gid})
            )
        return bool_res()[succeeded]

    @api("/group/leave", methods=['POST'])
    def group_leave(req):
        """ 成员/管理员 主动退群"""
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        if not group_cursor.is_member(gid, uid):
            return bool_res()[False]
        # 群主不可
        if group_cursor.is_admin(gid, uid) == 2:
            return bool_res()[False]
        succeeded = group_cursor.remove_member(gid, uid)
        if succeeded:
            run_notification_side_effect(
                "group.left",
                lambda: notify_user(
                    uid, "group.left", "已退出群聊", "你已退出群聊。",
                    sender=uid, meta={"gid": gid}
                )
            )
        return bool_res()[succeeded]

    @api("/group/remove_admin", methods=['POST'], feature=("chat", "group_manage"))
    def remove_admin(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        removed = req["removed"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        if not group_cursor.is_admin(gid, uid) == 2:
            return bool_res()[False]
        succeeded = group_cursor.remove_admin(gid, removed)
        if succeeded:
            run_notification_side_effect(
                "group.admin.removed",
                lambda: notify_user(removed, "group.admin.removed", "你的管理员权限已被移除",
                    "{} 移除了你在群 {} 的管理员权限。".format(format_user_display(uid), group_cursor.query_gid(gid)[0][2] if group_cursor.query_gid(gid) else str(gid)),
                    sender=uid, meta={"gid" : gid})
            )
        return bool_res()[succeeded]

    @api("/group/delete_group", methods=['POST'], feature=("chat", "group_manage"))
    def delete_group(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        if not group_cursor.is_admin(gid, uid) == 2:
            return bool_res()[False]
        group_info = group_cursor.query_gid(gid)
        if group_info:
            group_info = group_info[0]
            group_name = group_info[2]
            target_uids = group_cursor.get_member_uids(gid)
        else:
            group_name = str(gid)
            target_uids = []
        try:
            avatar.clean_avatar(port_api, gid, "group")
        except Exception:
            return bool_res()[False]
        group_cursor.delete_group(gid)
        notify_users([target_uid for target_uid in target_uids if target_uid != uid], "group.deleted", "群聊已解散",
            "群 {} 已被 {} 解散。".format(group_name, format_user_display(uid)), sender=uid, meta={"gid" : gid})
        return bool_res()[True]

    @api("/group/transfer_owner", methods=['POST'], feature=("chat", "group_manage"))
    def transfer_owner(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        new_owner = req["new_owner"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        if not group_cursor.is_admin(gid, uid) == 2:
            return bool_res()[False]
        succeeded = group_cursor.transfer_owner(gid, uid, new_owner)
        if succeeded:
            run_notification_side_effect("group.owner.transferred",
                lambda: notify_user(new_owner, "group.owner.transferred", "你已成为群主",
                    "{} 已将群 {} 的群主转让给你。".format(format_user_display(uid), group_cursor.query_gid(gid)[0][2] if group_cursor.query_gid(gid) else str(gid)),
                    sender=uid, meta={"gid": gid}))
        return bool_res()[succeeded]

    @api("/group/settings", methods=['POST'])
    def group_settings(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        if not group_cursor.is_member(gid, uid):
            return json.dumps({"success": False, "error": "not_group_member"})
        return json.dumps(group_cursor.get_group_settings(gid), ensure_ascii=False)

    @api("/group/update_settings", methods=['POST'], feature=("chat", "group_manage"))
    def update_group_settings(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return bool_res()[False]
        role = group_cursor.is_admin(gid, uid)
        if role < 1:
            # 群主可改全部设置；管理员只能改群名
            return bool_res()[False]
        updates = {}
        for key in ("groupname", "enter_hint", "introduction",
                     "allow_direct_join", "require_review", "essence_enabled",
                     "public_messages", "searchable", "join_policy",
                     "edit_messages"):
            if key in req:
                updates[key] = req[key]
        if role != 2 and set(updates) - {"groupname"}:
            return bool_res()[False]
        if "join_policy" in updates and updates["join_policy"] not in JOIN_POLICIES:
            return bool_res()[False]
        if "groupname" in updates:
            cfg = read_config()
            min_len = cfg.get("min_group_name_length", 1)
            max_len = cfg.get("max_group_name_length", 50)
            gn = updates["groupname"]
            if not isinstance(gn, str) or not (min_len <= len(gn.strip()) <= max_len):
                return bool_res()[False]
        if not updates:
            return bool_res()[False]
        saved = group_cursor.update_settings(gid, **updates)
        if saved:
            profile_changed('group', gid, *(
                'name' if field == 'groupname' else field
                for field in ('groupname', 'introduction') if field in updates))
        return bool_res()[saved]

    @api("/group/pin_message", methods=['POST'], feature=("chat", "group_manage"))
    def pin_message(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        if user_row[4] == 'banned':
            return bool_res()[False]
        gid = req["gid"]
        mid = req["mid"]
        if group_cursor.is_admin(gid, uid) < 1:
            return bool_res()[False]
        msg = messages_cursor.get_message(mid)
        if msg is None or msg.get("group_id") != gid or msg.get("deleted"):
            return bool_res()[False]
        if messages_cursor.is_message_pinned(mid, gid):
            return bool_res()[False]
        pin_id = messages_cursor.pin_message(mid, gid, uid)
        if pin_id:
            group_name = group_cursor.query_gid(gid)[0][2] if group_cursor.query_gid(gid) else str(gid)
            member_uids = group_cursor.get_member_uids(gid)
            notify_users(member_uids, "messages.pinned",
                "消息已置顶",
                "{} 在群 {} 中置顶了一条消息。".format(format_user_display(uid), group_name),
                sender=uid, meta={"gid": gid, "mid": mid, "pin_id": pin_id}, ephemeral=True)
        return bool_res()[bool(pin_id)]

    @api("/group/unpin_message", methods=['POST'], feature=("chat", "group_manage"))
    def unpin_message(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        if user_row[4] == 'banned':
            return bool_res()[False]
        gid = req["gid"]
        pin_id = req["pin_id"]
        if group_cursor.is_admin(gid, uid) < 1:
            return bool_res()[False]
        succeeded = messages_cursor.unpin_message(pin_id, gid)
        if succeeded:
            member_uids = group_cursor.get_member_uids(gid)
            notify_users(member_uids, "messages.unpinned",
                "消息置顶已取消",
                "{} 取消了群中的一条消息置顶。".format(format_user_display(uid)),
                sender=uid, meta={"gid": gid, "pin_id": pin_id}, ephemeral=True)
        return bool_res()[succeeded]

    @api("/group/pinned_messages", methods=['POST'])
    def pinned_messages(req):
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        if user_row[4] == 'banned':
            return json.dumps({"success": False, "error": "banned"})
        gid = req["gid"]
        if not group_cursor.is_member(gid, uid):
            return json.dumps({"success": False, "error": "not_group_member"})
        pins = messages_cursor.get_pinned_messages(gid)
        results = []
        for row in pins:
            pin_id, mid, gid_val, pinned_by_uid, created_at = row
            msg = messages_cursor.get_message(mid)
            results.append({
                "pin_id": pin_id,
                "message_id": mid,
                "group_id": gid_val,
                "pinned_by_uid": pinned_by_uid,
                "created_at": created_at,
                "message": msg,
            })
        return json.dumps(results, ensure_ascii=False)

    @api("/group/members", methods=['POST'])
    def group_members(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        if not group_cursor.is_member(gid, uid):
            return json.dumps({"success": False, "error": "not_group_member"})
        member_uids = group_cursor.get_member_uids(gid)
        admin_uids = group_cursor.get_admin_uids(gid)
        settings = group_cursor.get_group_settings(gid)
        nicknames = group_cursor.get_member_nicknames(gid)
        members = []
        if member_uids:
            placeholders = ",".join("?" * len(member_uids))
            rows = user_cursor.query(
                "SELECT uid, username FROM users WHERE uid IN ({})".format(placeholders),
                tuple(member_uids)
            )
            name_map = {r[0]: r[1] for r in rows}
            for muid in member_uids:
                role = "owner" if muid == settings.get("creater") else ("admin" if muid in admin_uids else "member")
                members.append({
                    "uid": muid,
                    "username": name_map.get(muid, "User {}".format(muid)),
                    "nickname": nicknames.get(int(muid), ""),
                    "role": role,
                })
        return json.dumps({"members": members, "settings": settings}, ensure_ascii=False)

    @api("/group/set_nickname", methods=['POST'], feature=("chat", "group_chat"))
    def set_group_nickname(req):
        """修改群内昵称"""
        try:
            uid = req["uid"]
            password = req["password"]
            gid = int(req["gid"])
            raw_target = req.get("target_uid", uid)
            if isinstance(raw_target, bool):
                raise ValueError
            target_uid = int(raw_target)
        except (KeyError, TypeError, ValueError):
            return bool_res()[False]
        if not verify_user(uid, password):
            return bool_res()[False]
        user_row = get_user_row(uid)
        if user_row is None:
            return bool_res()[False]
        if user_row[4] in _BLOCKED_STATS:
            return bool_res()[False]
        nickname = req.get("nickname", "")
        if not isinstance(nickname, str):
            return bool_res()[False]
        clean = nickname.strip()
        if len(clean) > MAX_GROUP_NICKNAME_LENGTH or any(
                ch in clean for ch in "\r\n\t"):
            return bool_res()[False]
        if not group_cursor.is_member(gid, uid):
            return bool_res()[False]
        if not group_cursor.is_member(gid, target_uid):
            return bool_res()[False]
        if target_uid != uid:
            actor_role = group_cursor.is_admin(gid, uid)
            target_role = group_cursor.is_admin(gid, target_uid)
            if not can_edit_nickname(actor_role, target_role):
                return bool_res()[False]
        return bool_res()[group_cursor.set_member_nickname(gid, target_uid, clean)]

    @api("/group/join", methods=['POST'], feature=("chat", "group_join"))
    def join_group(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        settings = group_cursor.get_group_settings(gid)
        if not settings:
            return json.dumps({"success": False, "error": "not_found"})
        if group_cursor.is_member(gid, uid):
            return json.dumps({"success": False, "error": "conflict"})
        max_len = read_config().get("max_request_message_length", 200)
        request_message = str(req.get("message", "") or "").strip()
        if max_len > 0 and len(request_message) > max_len:
            return json.dumps({"success": False, "error": "request_message_too_long"})
        # 加入策略
        policy = settings["join_policy"]
        if policy == "open":
            succeeded = group_cursor.add_member(gid, uid)
            if succeeded:
                return json.dumps({"pending": False})
            return json.dumps({"success": False, "error": "unavailable"})
        if policy == "approval":
            members = group_cursor.get_member_uids(gid)
            cfg = read_config()
            limit = cfg.get("single_group_max_people", 200)
            if limit != -1 and len(members) >= limit:
                return json.dumps({"success": False, "error": "conflict"})
            joined = group_cursor.request_join(gid, uid, message=request_message)
            rid, request_created = joined if isinstance(joined, tuple) else (joined, True)
            if request_created:
                reviewers = [settings["creater"]] + group_cursor.get_admin_uids(gid)
                run_notification_side_effect("group.join.request",
                    lambda: notify_users(reviewers, "group.join.request",
                        "新的入群申请", "{} 申请加入群 {}。".format(format_user_display(uid), settings["groupname"]),
                        sender=uid, meta={"gid": gid, "rid": rid, "message": request_message}))
            return json.dumps({"rid": rid, "pending": True})
        return json.dumps({"success": False, "error": "forbidden"})

    @api("/group/invite", methods=['POST'], feature=("chat", "group_join"))
    def invite_to_group(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        invited_uid = req["invited_uid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        if not group_cursor.is_member(gid, uid):
            return json.dumps({"success": False, "error": "not_group_member"})
        if not user_cursor.uid_query(invited_uid):
            return json.dumps({"success": False, "error": "not_found"})
        if not user_cursor.is_friend(uid, invited_uid):
            return json.dumps({"success": False, "error": "not_friends"})
        if group_cursor.is_member(gid, invited_uid):
            return json.dumps({"success": False, "error": "conflict"})
        settings = group_cursor.get_group_settings(gid)
        max_len = read_config().get("max_request_message_length", 200)
        invite_message = str(req.get("message", "") or "").strip()
        if max_len > 0 and len(invite_message) > max_len:
            return json.dumps({"success": False, "error": "request_message_too_long"})
        is_admin = group_cursor.is_admin(gid, uid) >= 1
        policy = settings["join_policy"]
        # 仅管理员邀请
        if policy == "admin_invite" and not is_admin:
            return json.dumps({"success": False, "error": "forbidden"})
        # 审批加入
        if policy == "approval" and not is_admin:
            joined = group_cursor.request_join(
                gid, invited_uid, inviter_uid=uid, message=invite_message)
            rid, request_created = joined if isinstance(joined, tuple) else (joined, True)
            if request_created:
                reviewers = [settings["creater"]] + group_cursor.get_admin_uids(gid)
                run_notification_side_effect("group.join.request",
                    lambda: notify_users(reviewers, "group.join.request",
                        "新的入群申请", "{} 邀请 {} 加入群 {}，等待审核。".format(format_user_display(uid), format_user_display(invited_uid), settings["groupname"]),
                        sender=uid, meta={"gid": gid, "rid": rid, "message": invite_message}))
                run_notification_side_effect("group.invited.pending",
                    lambda: notify_user(invited_uid, "group.invited", "你已被邀请加入群聊",
                        "{} 邀请你加入群 {}（需审核）。".format(format_user_display(uid), settings["groupname"]),
                        sender=uid, meta={"gid": gid, "rid": rid}))
            return json.dumps({"rid": rid, "pending": True})
        # open / invite / admin_invite(管理员) / approval(管理员)
        succeeded = group_cursor.add_member(gid, invited_uid)
        if succeeded:
            run_notification_side_effect("group.invited",
                lambda: notify_user(invited_uid, "group.invited", "你已被邀请加入群聊",
                    "{} 邀请你加入群 {}。".format(format_user_display(uid), settings["groupname"]),
                    sender=uid, meta={"gid": gid}))
            return json.dumps({"pending": False})
        return json.dumps({"success": False, "error": "unavailable"})

    @api("/group/join_requests", methods=['POST'], feature=("chat", "group_join"))
    def join_requests(req):
        uid = req["uid"]
        password = req["password"]
        gid = req["gid"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        if not group_cursor.is_admin(gid, uid):
            return json.dumps({"success": False, "error": "forbidden"})
        requests = group_cursor.get_join_requests(gid)
        if requests:
            uids = list(set(r["uid"] for r in requests) | set(r["inviter_uid"] for r in requests if r["inviter_uid"]))
            if uids:
                placeholders = ",".join("?" * len(uids))
                rows = user_cursor.query(
                    "SELECT uid, username FROM users WHERE uid IN ({})".format(placeholders),
                    tuple(uids)
                )
                name_map = {r[0]: r[1] for r in rows}
                for req_item in requests:
                    req_item["username"] = name_map.get(req_item["uid"], "User {}".format(req_item["uid"]))
                    if req_item["inviter_uid"]:
                        req_item["inviter_name"] = name_map.get(req_item["inviter_uid"], "")
        return json.dumps(requests, ensure_ascii=False)

    @api("/group/handle_join_request", methods=['POST'], feature=("chat", "group_join"))
    def handle_join_request(req):
        try:
            uid = req["uid"]
            password = req["password"]
            rid = int(req["rid"])
            approved = parse_bool_flag(req.get("approved", False))
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})

        def clear_pending_notifications():
            try:
                notification_cursor.delete_join_request_notifications(rid)
            except Exception as e:
                print("[WARN] 清理入群申请通知失败(rid={}): {}".format(rid, e))

        req_info = group_cursor.query(
            "SELECT gid, uid, status FROM join_requests WHERE rid = ?", (rid,)
        )
        if not req_info:
            clear_pending_notifications()
            return json.dumps({"success": False, "error": "not_found"})
        gid, req_uid, status = req_info[0][0], req_info[0][1], req_info[0][2]
        if not group_cursor.is_admin(gid, uid):
            return json.dumps({"success": False, "error": "forbidden"})
        if status != 'pending':
            clear_pending_notifications()
            return json.dumps({
                "success": False, "error": "already_handled", "status": status,
            })
        succeeded = group_cursor.handle_join_request(rid, approved)
        if not succeeded:
            # 并发场景：另一群管抢先处理 / 用户已在群 / 人数上限 / 群已解散
            recheck = group_cursor.query(
                "SELECT status FROM join_requests WHERE rid = ?", (rid,)
            )
            if not recheck:
                clear_pending_notifications()
                return json.dumps({"success": False, "error": "not_found"})
            if recheck[0][0] != 'pending':
                clear_pending_notifications()
                return json.dumps({
                    "success": False,
                    "error": "already_handled",
                    "status": recheck[0][0],
                })
            return json.dumps({"success": False, "error": "unavailable"})
        settings = group_cursor.get_group_settings(gid) or {}
        # 清理其他群管待处理的入群申请通知，避免残留可点击按钮
        clear_pending_notifications()
        reviewers = []
        if settings.get("creater") is not None:
            reviewers = [settings["creater"]] + group_cursor.get_admin_uids(gid)
        if reviewers:
            run_notification_side_effect("group.join.resolved",
                lambda: notify_users(reviewers, "group.join.resolved",
                    "入群申请已处理",
                    "该入群申请已被 {} 处理。".format(format_user_display(uid)),
                    sender=uid,
                    meta={
                        "gid": gid,
                        "rid": rid,
                        "status": "approved" if approved else "rejected",
                    },
                    ephemeral=True))
        if approved:
            run_notification_side_effect("group.join.approved",
                lambda: notify_user(req_uid, "group.join.approved",
                    "入群申请已通过",
                    "你加入群 {} 的申请已通过。".format(
                        settings.get("groupname", str(gid))),
                    sender=uid, meta={"gid": gid}))
        return json.dumps({
            "success": True,
            "status": "approved" if approved else "rejected",
        }, ensure_ascii=False)

    @api("/friend/list", methods=['POST'])
    def friend_list(req):
        """好友列表返回"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        rows = user_cursor.query(
            "SELECT user1, user2, adder FROM friendship WHERE relationship = 'friend' AND (user1 = ? OR user2 = ?)",
            (uid, uid)
        )
        friend_uids = []
        for row in rows:
            friend_uid = row[0] if row[1] == uid else row[1]
            friend_uids.append(friend_uid)
        return json.dumps(friend_uids)

    @api("/message/send", methods=['POST'])
    def send_message(req):
        """API 统一发送消息（文本和文件）。返回 {mid, status:'sent'}。"""
        try:
            uid = req["uid"]
            password = req["password"]
            recipient = str(req["recipient"])
            content = str(req["content"])
            content_type = str(req.get("content_type", "plain"))
            client_mid = req.get("client_mid")
            quote = int(req.get("quote", -1))
            forwarded = int(req.get("forwarded", -1))
            duration = req.get("duration_ms")
            try:
                duration = int(duration) if duration is not None else None
            except (TypeError, ValueError):
                duration = None
            if quote < -1 or forwarded < -1 or (quote >= 0 and forwarded >= 0):
                return json.dumps({"success": False, "error": "invalid_request"})
            if forwarded >= 0 and not feature_gate(
                    read_config(), "chat", "forward"):
                return json.dumps({
                    "success": False, "error": "feature_disabled_chat_forward",
                })
            if content_type not in ("plain", "file"):
                return json.dumps({"success": False, "error": "invalid_request"})
            file_hash = None
            if content_type == "file":
                file_hash = str(req.get("file_hash") or content)
                if (len(file_hash) != 64
                        or not all(char in "0123456789abcdefABCDEF" for char in file_hash)):
                    return json.dumps({"success": False, "error": "invalid_request"})
                content = file_hash

            if not verify_user(uid, password):
                return json.dumps({"success": False, "error": "auth_failed"})
            user_row = get_user_row(uid)
            if user_row is None:
                return json.dumps({"success": False, "error": "invalid_request"})
            user_stat = user_row[4]
            block = _content_block(uid, user_stat)
            if block is not None:
                return json.dumps({"success": False, "error": block})
            file_record = None

            target_uid = 0
            group_id = None
            if recipient.startswith('U'):
                target_uid = int(recipient[1:])
            elif recipient.startswith('G'):
                group_id = int(recipient[1:])
            else:
                return json.dumps({"success": False, "error": "invalid_request"})

            if group_id is not None:
                if not feature_gate(read_config(), "chat", "group_chat"):
                    return {"error": "feature_disabled_group_chat"}
            elif not feature_gate(read_config(), "chat", "private_chat"):
                return {"error": "feature_disabled_private_chat"}

            source_message = None
            if forwarded >= 0:
                if not messages_cursor.verify_quote(
                        forwarded, uid, target_uid, group_id):
                    return json.dumps({"success": False, "error": "invalid_quote"})
                source_message = messages_cursor.get_message(forwarded)
                if source_message is None:
                    return json.dumps({"success": False, "error": "not_found"})
                content_type = source_message["content_type"]
                content = source_message["content"]
                file_hash = source_message["file_hash"]
                if source_message.get("duration") is not None:
                    duration = source_message["duration"]

            existing = messages_cursor.get_by_client_mid(uid, client_mid)
            if existing is not None:
                if not messages_cursor.request_matches(
                        existing["mid"], uid, target_uid, content, content_type,
                        file_hash=file_hash, quote=quote, group_id=group_id,
                        forwarded=forwarded, duration=duration):
                    return json.dumps({
                        "success": False, "error": "client_mid_conflict"
                    })
                existing["quote_preview"] = (
                    messages_cursor.get_quote_preview(existing["quote"], existing)
                    if existing["quote"] >= 0 else None
                )
                existing["forward_preview"] = (
                    messages_cursor.get_quote_preview(existing["forwarded"], existing)
                    if existing["forwarded"] >= 0 else None
                )
                enrich_message_files([existing])
                return json.dumps({
                    "mid": existing["mid"], "client_mid": client_mid,
                    "status": "sent", "message": existing,
                }, ensure_ascii=False)

            if group_id is not None and not group_cursor.is_member(group_id, uid):
                return json.dumps({"success": False, "error": "not_group_member"})
            if group_id is None and not user_cursor.is_friend(uid, target_uid):
                return json.dumps({"success": False, "error": "not_friends"})

            if content_type == "plain" and len(content) > read_config().get("max_message_length", 10000):
                return json.dumps({"success": False, "error": "message_too_long"})

            if quote >= 0:
                if not messages_cursor.verify_quote(quote, uid, target_uid, group_id):
                    return json.dumps({"success": False, "error": "invalid_quote"})
                if group_id is not None and not group_cursor.is_member(group_id, uid):
                    return json.dumps({"success": False, "error": "not_group_member"})

            if file_hash:
                if forwarded >= 0:
                    file_record = file_cursor.acquire_forward_reference(file_hash)
                    if file_record is not None:
                        file_record["file_name"] = (
                            source_message.get("file_name")
                            or file_record["file_name"]
                        )
                else:
                    file_record = file_cursor.acquire_reference(uid, file_hash)
                if file_record is None:
                    return json.dumps({"success": False, "error": "file_unavailable"})

            group_members = group_cursor.get_member_uids(group_id) if group_id is not None else []
            mentioned_uids = (
                resolve_mentioned_uids(
                    content, user_cursor,
                    group_members if group_id is not None else [target_uid],
                    exclude_uid=uid,
                    expand_everyone=(
                        group_id is not None
                        and group_cursor.is_admin(group_id, uid) >= 1
                    ),
                ) if content_type == "plain" else []
            )
            msg_record = messages_cursor.add_message(
                uid, target_uid, content,
                content_type=content_type, file_hash=file_hash,
                quote=quote, group_id=group_id, client_mid=client_mid,
                file_name=file_record["file_name"] if file_record else None,
                forwarded=forwarded, duration=duration, mentioned_uids=mentioned_uids,
                add_file_reference=file_cursor.add_reference if file_hash else None,
                remove_file_reference=file_cursor.remove_reference if file_hash else None,
            )

            if msg_record.get("duplicate"):
                if not messages_cursor.request_matches(
                        msg_record["mid"], uid, target_uid, content, content_type,
                        file_hash=file_hash, quote=quote, group_id=group_id,
                        forwarded=forwarded, duration=duration):
                    return json.dumps({
                        "success": False, "error": "client_mid_conflict"
                    })
                existing = messages_cursor.get_message(msg_record["mid"])
                if existing:
                    existing["quote_preview"] = (
                        messages_cursor.get_quote_preview(existing["quote"], existing)
                        if existing["quote"] >= 0 else None
                    )
                    existing["forward_preview"] = (
                        messages_cursor.get_quote_preview(
                            existing["forwarded"], existing
                        ) if existing["forwarded"] >= 0 else None
                    )
                    enrich_message_files([existing])
                return json.dumps({
                    "mid": msg_record["mid"], "client_mid": client_mid,
                    "status": "sent", "message": existing,
                }, ensure_ascii=False)

            notif = build_notification(
                "message.{}".format(content_type),
                str(msg_record["send_time"]),
                content,
                sender="G{}U{}".format(group_id, uid) if group_id else "U{}".format(uid),
                meta={"quote": quote}
            )
            notif["mid"] = msg_record["mid"]
            notif["client_mid"] = client_mid
            notif["quote"] = quote
            notif["mentioned_uids"] = mentioned_uids
            notif["quote_preview"] = (
                messages_cursor.get_quote_preview(quote, msg_record) if quote >= 0 else None
            )
            notif["forwarded"] = forwarded
            notif["forward_preview"] = (
                messages_cursor.get_quote_preview(forwarded, msg_record)
                if forwarded >= 0 else None
            )
            if group_id:
                notif["group_id"] = group_id
                notif["room_id"] = "G{}".format(group_id)
                sender_name = group_sender_display_name(group_id, uid)
                if sender_name:
                    notif["sender_name"] = sender_name
            if file_hash:
                notif["file_hash"] = file_hash
                notif["file"] = file_metadata(file_hash, uid)
            if duration is not None:
                notif["duration"] = duration

            if group_id:
                notif["room_seq"] = msg_record.get("room_seq")
                instant_contact.push_group_message(group_members, uid, notif)
            else:
                recv_notif = dict(notif)
                recv_notif["room_id"] = "U{}".format(uid)
                recv_notif["room_seq"] = msg_record.get("room_seq")
                recv_notif["mentions_me"] = target_uid in mentioned_uids
                recv_notif["should_alert"] = should_alert(
                    messages_cursor, target_uid, recv_notif["room_id"], mentioned_uids
                )
                sender_notif = dict(notif)
                sender_notif["room_id"] = "U{}".format(target_uid)
                sender_notif["room_seq"] = msg_record.get("room_seq")
                sender_notif["mentions_me"] = False
                sender_notif["should_alert"] = False
                instant_contact.push_message(target_uid, recv_notif)
                instant_contact.push_message(uid, sender_notif)
                # 发送即已读
                instant_contact.emit_private_read_receipt(
                    uid, target_uid, messages_cursor.room_key_of(uid, target_uid),
                    msg_record["mid"], msg_record.get("room_seq") or 0)

            response_message = dict(msg_record)
            response_message["mentioned_uids"] = mentioned_uids
            if group_id:
                sender_name = group_sender_display_name(group_id, uid)
                if sender_name:
                    response_message["sender_name"] = sender_name
            response_message["quote_preview"] = notif["quote_preview"]
            response_message["forward_preview"] = notif["forward_preview"]
            enrich_message_files([response_message])
            return json.dumps({
                "mid": msg_record["mid"], "client_mid": client_mid,
                "status": "sent", "message": response_message,
            }, ensure_ascii=False)
        except FileReferenceUnavailable:
            return json.dumps({"success": False, "error": "file_unavailable"})
        except Exception:
            return json.dumps({"success": False, "error": "unavailable"})

    @api("/message/redirect", methods=['POST'], feature=("chat", "forward"))
    def redirect_messages(req):
        """
        合并转发
        把同一房间内最多 100 条消息结为一条（支持文本、文件与转发快照）
        """
        try:
            uid = req["uid"]
            password = req["password"]
            recipient = str(req["recipient"])
            mids = req.get("mids") or []
            client_mid = req.get("client_mid")

            if not isinstance(mids, list):
                return json.dumps({"success": False, "error": "invalid_request"})
            mids = sorted({int(m) for m in mids if str(m).isdigit()})
            if not mids:
                return json.dumps({"success": False, "error": "invalid_request"})
            if len(mids) > 100:
                return json.dumps({"success": False, "error": "invalid_request"})

            if not verify_user(uid, password):
                return json.dumps({"success": False, "error": "auth_failed"})
            user_row = get_user_row(uid)
            if user_row is None or user_row[4] == 'banned':
                return json.dumps({"success": False, "error": "banned"})

            if recipient.startswith('U'):
                target_uid = int(recipient[1:])
                group_id = None
            elif recipient.startswith('G'):
                target_uid = 0
                group_id = int(recipient[1:])
            else:
                return json.dumps({"success": False, "error": "invalid_request"})

            if group_id is not None:
                if not feature_gate(read_config(), "chat", "group_chat"):
                    return {"error": "feature_disabled_group_chat"}
            elif not feature_gate(read_config(), "chat", "private_chat"):
                return {"error": "feature_disabled_private_chat"}

            records = messages_cursor.get_messages_by_mids(mids)
            selected = [records[m] for m in mids if m in records]
            if len(selected) != len(mids):
                return json.dumps({"success": False, "error": "invalid_request"})

            room_keys = {r["room_key"] for r in selected}
            if len(room_keys) != 1:
                return json.dumps({"success": False, "error": "invalid_request"})
            if any(r["deleted"] or r["content_type"] == "event" for r in selected):
                return json.dumps({"success": False, "error": "invalid_request"})

            source = selected[0]
            src_group = source["group_id"]
            # 校验调用者可读源房间
            if src_group is not None:
                if not group_cursor.is_member(src_group, uid):
                    return json.dumps({"success": False, "error": "not_group_member"})
            else:
                src_pair = {source["sender_uid"], source["receiver_uid"]}
                if uid not in src_pair:
                    return json.dumps({"success": False, "error": "not_group_member"})

            # 校验调用者可写目标房间
            if group_id is not None:
                if not group_cursor.is_member(group_id, uid):
                    return json.dumps({"success": False, "error": "not_group_member"})
            else:
                if not user_cursor.is_friend(uid, target_uid):
                    return json.dumps({"success": False, "error": "not_friends"})

            group_name = ""
            if src_group is not None:
                settings = group_cursor.get_group_settings(src_group)
                group_name = settings.get("groupname", "") or ""

            snapshot = messages_cursor.build_redirect_snapshot(
                uid, mids, group_name=group_name
            )
            _name_cache = {}
            for entry in snapshot.get("messages", []):
                entry_uid = entry.get("sender_uid")
                if entry_uid is None:
                    continue
                if entry_uid not in _name_cache:
                    _name_cache[entry_uid] = (
                        group_sender_display_name(src_group, entry_uid)
                        if src_group is not None else get_username(entry_uid)
                    ) or ""
                sender_name = _name_cache[entry_uid]
                if sender_name:
                    entry["sender_name"] = sender_name
            snapshot_content = json.dumps(snapshot, ensure_ascii=False)

            existing = messages_cursor.get_by_client_mid(uid, client_mid) \
                if client_mid else None
            if existing is not None:
                return json.dumps({
                    "mid": existing["mid"], "client_mid": client_mid,
                    "status": "sent", "message": existing,
                }, ensure_ascii=False)

            msg_record = messages_cursor.add_message(
                uid, target_uid, snapshot_content,
                content_type='redirect', group_id=group_id,
                client_mid=client_mid,
                forwarded=selected[-1]["mid"] if selected else -1,
            )
            if msg_record.get("duplicate"):
                existing = messages_cursor.get_message(msg_record["mid"])
                return json.dumps({
                    "mid": msg_record["mid"], "client_mid": client_mid,
                    "status": "sent", "message": existing,
                }, ensure_ascii=False)

            # 推送
            notif = build_notification(
                "message.redirect", str(msg_record["send_time"]),
                snapshot_content,
                sender="G{}U{}".format(group_id, uid) if group_id else "U{}".format(uid),
                meta={"quote": -1},
            )
            notif["mid"] = msg_record["mid"]
            notif["client_mid"] = client_mid
            notif["content_type"] = "redirect"
            notif["quote"] = -1
            notif["forwarded"] = msg_record["forwarded"]
            notif["mentioned_uids"] = []

            if group_id:
                notif["room_seq"] = msg_record.get("room_seq")
                sender_name = group_sender_display_name(group_id, uid)
                if sender_name:
                    notif["sender_name"] = sender_name
                instant_contact.push_group_message(
                    group_cursor.get_member_uids(group_id), uid, notif, respect_preferences=False)
            else:
                recv_notif = dict(notif)
                recv_notif["room_id"] = "U{}".format(uid)
                recv_notif["room_seq"] = msg_record.get("room_seq")
                recv_notif["mentions_me"] = False
                recv_notif["should_alert"] = True
                sender_notif = dict(notif)
                sender_notif["room_id"] = "U{}".format(target_uid)
                sender_notif["room_seq"] = msg_record.get("room_seq")
                sender_notif["mentions_me"] = False
                sender_notif["should_alert"] = False
                instant_contact.push_message(target_uid, recv_notif)
                instant_contact.push_message(uid, sender_notif)
                instant_contact.emit_private_read_receipt(
                    uid, target_uid, messages_cursor.room_key_of(uid, target_uid),
                    msg_record["mid"], msg_record.get("room_seq") or 0)

            response_message = dict(msg_record)
            response_message["content_type"] = "redirect"
            return json.dumps({
                "mid": msg_record["mid"], "client_mid": client_mid,
                "status": "sent", "message": response_message,
            }, ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "unavailable"})

    @api("/message/forward", methods=['POST'], feature=("chat", "forward"))
    def forward_message(req):
        """
        单条转发
        """
        try:
            uid = req["uid"]
            password = req["password"]
            recipient = str(req["recipient"])
            client_mid = req.get("client_mid")
            try:
                source_mid = int(req["mid"])
            except (TypeError, ValueError):
                return json.dumps({"success": False, "error": "invalid_request"})
            if source_mid < 0:
                return json.dumps({"success": False, "error": "invalid_request"})

            if not verify_user(uid, password):
                return json.dumps({"success": False, "error": "auth_failed"})
            user_row = get_user_row(uid)
            if user_row is None or user_row[4] in _BLOCKED_STATS:
                return json.dumps({"success": False, "error": "banned"})

            if recipient.startswith('U'):
                target_uid = int(recipient[1:])
                group_id = None
            elif recipient.startswith('G'):
                target_uid = 0
                group_id = int(recipient[1:])
            else:
                return json.dumps({"success": False, "error": "invalid_request"})

            if group_id is not None:
                if not feature_gate(read_config(), "chat", "group_chat"):
                    return {"error": "feature_disabled_group_chat"}
            elif not feature_gate(read_config(), "chat", "private_chat"):
                return {"error": "feature_disabled_private_chat"}

            source = messages_cursor.get_message(source_mid)
            if (source is None or source.get("deleted")
                    or source.get("content_type") == "event"):
                return json.dumps({"success": False, "error": "not_found"})

            # 来源会话
            src_group = source.get("group_id")
            if src_group is not None:
                if not group_cursor.is_member(src_group, uid):
                    return json.dumps({"success": False, "error": "not_group_member"})
            else:
                if uid not in {source["sender_uid"], source["receiver_uid"]}:
                    return json.dumps({"success": False, "error": "not_group_member"})

            # 目标会话
            if group_id is not None:
                if not group_cursor.is_member(group_id, uid):
                    return json.dumps({"success": False, "error": "not_group_member"})
            else:
                if not user_cursor.is_friend(uid, target_uid):
                    return json.dumps({"success": False, "error": "not_friends"})

            source_sender_name = (
                group_sender_display_name(src_group, source["sender_uid"])
                if src_group is not None else (get_username(source["sender_uid"]) or "")
            ) or ""
            source_group_name = ""
            if src_group is not None:
                settings = group_cursor.get_group_settings(src_group) or {}
                source_group_name = settings.get("groupname", "") or ""
            snapshot = messages_cursor.build_forward_snapshot(
                uid, source,
                sender_name=source_sender_name,
                group_name=source_group_name,
            )
            snapshot_content = json.dumps(snapshot, ensure_ascii=False)

            existing = messages_cursor.get_by_client_mid(uid, client_mid) \
                if client_mid else None
            if existing is not None:
                existing["forward_preview"] = None
                return json.dumps({
                    "mid": existing["mid"], "client_mid": client_mid,
                    "status": "sent", "message": existing,
                }, ensure_ascii=False)

            msg_record = messages_cursor.add_message(
                uid, target_uid, snapshot_content,
                content_type='forward', group_id=group_id,
                client_mid=client_mid, forwarded=source_mid,
            )
            if msg_record.get("duplicate"):
                existing = messages_cursor.get_message(msg_record["mid"])
                if existing is not None:
                    existing["forward_preview"] = None
                return json.dumps({
                    "mid": msg_record["mid"], "client_mid": client_mid,
                    "status": "sent", "message": existing,
                }, ensure_ascii=False)

            notif = build_notification(
                "message.forward", str(msg_record["send_time"]),
                snapshot_content,
                sender="G{}U{}".format(group_id, uid) if group_id else "U{}".format(uid),
                meta={"quote": -1},
            )
            notif["mid"] = msg_record["mid"]
            notif["client_mid"] = client_mid
            notif["content_type"] = "forward"
            notif["quote"] = -1
            notif["forwarded"] = source_mid
            notif["forward_preview"] = None
            notif["mentioned_uids"] = []

            if group_id:
                notif["room_seq"] = msg_record.get("room_seq")
                sender_name = group_sender_display_name(group_id, uid)
                if sender_name:
                    notif["sender_name"] = sender_name
                instant_contact.push_group_message(
                    group_cursor.get_member_uids(group_id), uid, notif,
                    respect_preferences=False)
            else:
                recv_notif = dict(notif)
                recv_notif["room_id"] = "U{}".format(uid)
                recv_notif["room_seq"] = msg_record.get("room_seq")
                recv_notif["mentions_me"] = False
                recv_notif["should_alert"] = True
                sender_notif = dict(notif)
                sender_notif["room_id"] = "U{}".format(target_uid)
                sender_notif["room_seq"] = msg_record.get("room_seq")
                sender_notif["mentions_me"] = False
                sender_notif["should_alert"] = False
                instant_contact.push_message(target_uid, recv_notif)
                instant_contact.push_message(uid, sender_notif)
                instant_contact.emit_private_read_receipt(
                    uid, target_uid,
                    messages_cursor.room_key_of(uid, target_uid),
                    msg_record["mid"], msg_record.get("room_seq") or 0)

            response_message = dict(msg_record)
            response_message["content_type"] = "forward"
            response_message["forward_preview"] = None
            return json.dumps({
                "mid": msg_record["mid"], "client_mid": client_mid,
                "status": "sent", "message": response_message,
            }, ensure_ascii=False)
        except Exception:
            return json.dumps({"success": False, "error": "unavailable"})

    @api("/chat/list", methods=['POST'])
    def chat_list(req):
        """返回所有聊天会话及最后一条消息和对方资料"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            print("[WARN] chat_list: verify_user failed for uid={}".format(uid))
            return json.dumps({"error": "auth_failed"}, ensure_ascii=False)
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})

        try:
            chat_rows = messages_cursor.get_chat_list(uid)
        except Exception as e:
            print("[WARN] chat_list: get_chat_list failed for uid={}: {}".format(uid, e))
            chat_rows = []
        partner_map = {}
        for c in chat_rows:
            partner_map[c["partner_uid"]] = c

        friend_uids = set()
        friend_rows = user_cursor.query(
            """SELECT CASE WHEN user1 = ? THEN user2 ELSE user1 END
               FROM friendship WHERE relationship = 'friend' AND (user1 = ? OR user2 = ?)""",
            (uid, uid, uid)
        )
        for r in friend_rows:
            fuid = r[0]
            friend_uids.add(fuid)
            if fuid not in partner_map:
                partner_map[fuid] = {
                    "partner_uid": fuid,
                    "group_id": None,
                    "last_mid": None, "last_sender_uid": None,
                    "last_content": None, "last_content_type": None, "last_time": None,
                }

        group_rows = group_cursor.get_user_group_rows(uid)
        group_ids = [row[0] for row in group_rows]
        last_msgs = messages_cursor.get_group_last_messages(group_ids) if group_ids else {}
        for row in group_rows:
            gid = row[0]
            groupname = row[2]
            last = last_msgs.get(gid)
            partner_map[-gid] = {
                "partner_uid": gid,
                "group_id": gid,
                "groupname": groupname,
                "last_mid": last["mid"] if last else None,
                "last_sender_uid": last["sender_uid"] if last else None,
                "last_content": last["content"] if last else None,
                "last_content_type": last["content_type"] if last else None,
                "last_time": last["send_time"] if last else None,
                "last_seq": last.get("last_seq") if last else None,
                "last_deleted": bool(last.get("deleted")) if last else False,
                "last_deleted_at": last.get("deleted_at") if last else None,
                "last_file_name": last.get("file_name") if last else None,
            }

        direct_puids = [k for k in partner_map.keys() if k >= 0]
        username_map = {}
        if direct_puids:
            placeholders = ",".join("?" * len(direct_puids))
            uname_rows = user_cursor.query(
                "SELECT uid, username FROM users WHERE uid IN ({})".format(placeholders),
                tuple(direct_puids)
            )
            username_map = {r[0]: r[1] for r in uname_rows}

        preferences = messages_cursor.get_room_preferences(uid)
        result = []
        for key, chat in partner_map.items():
            if key < 0:
                gid = chat["group_id"]
                room_id = "G{}".format(gid)
                pref = preferences.get(room_id)
                result.append({
                    "room_id": room_id,
                    "room_type": "group",
                    "partner_uid": gid,
                    "username": chat.get("groupname", "Group {}".format(gid)),
                    "avatar": "/avatar/get_avatar/group/{}".format(gid),
                    "last_content": chat.get("last_content"),
                    "last_content_type": chat.get("last_content_type"),
                    "last_time": chat.get("last_time"),
                    "last_sender_uid": chat.get("last_sender_uid"),
                    "last_mid": chat.get("last_mid"),
                    "last_seq": chat.get("last_seq"),
                    "last_deleted": bool(chat.get("last_deleted", False)),
                    "last_deleted_at": chat.get("last_deleted_at"),
                    "last_file": (
                        with_display_file_name(
                            file_metadata(chat.get("last_content"), chat.get("last_sender_uid")),
                            chat.get("last_file_name"),
                        )
                        if chat.get("last_content_type") == "file"
                        and not chat.get("last_deleted") else None
                    ),
                    "is_friend": False,
                    "is_pinned": pref.get("is_pinned") if pref else None,
                    "notify_level": pref.get("notify_level") if pref else None,
                    "alias": pref.get("alias") if pref else None,
                    "description": pref.get("description") if pref else None,
                })
            else:
                room_id = "U{}".format(key)
                pref = preferences.get(room_id)
                result.append({
                    "room_id": room_id,
                    "room_type": "direct",
                    "partner_uid": key,
                    "username": username_map.get(key, "User {}".format(key)),
                    "avatar": "/avatar/get_avatar/user/{}".format(key),
                    "last_content": chat.get("last_content"),
                    "last_content_type": chat.get("last_content_type"),
                    "last_time": chat.get("last_time"),
                    "last_sender_uid": chat.get("last_sender_uid"),
                    "last_mid": chat.get("last_mid"),
                    "last_seq": chat.get("last_seq"),
                    "last_deleted": bool(chat.get("last_deleted", False)),
                    "last_deleted_at": chat.get("last_deleted_at"),
                    "last_file": (
                        with_display_file_name(
                            file_metadata(chat.get("last_content"), chat.get("last_sender_uid")),
                            chat.get("last_file_name"),
                        )
                        if chat.get("last_content_type") == "file"
                        and not chat.get("last_deleted") else None
                    ),
                    "is_friend": key in friend_uids,
                    "is_pinned": pref.get("is_pinned") if pref else None,
                    "notify_level": pref.get("notify_level") if pref else None,
                    "alias": pref.get("alias") if pref else None,
                    "description": pref.get("description") if pref else None,
                })

        result.sort(key=lambda x: x.get("last_time") or 0, reverse=True)

        # 服务端未读
        def _room_key_for(item):
            if item["room_type"] == "group":
                return messages_cursor.room_key_of(uid, 0, group_id=item["partner_uid"])
            return messages_cursor.room_key_of(uid, item["partner_uid"])

        room_keys = [_room_key_for(item) for item in result]
        try:
            messages_cursor.init_read_watermarks(uid, room_keys)
            notify_level_map = {
                _room_key_for(item): int(item.get("notify_level") or 0)
                for item in result
            }
            unread_map = messages_cursor.bulk_unread_counts(
                uid, room_keys, notify_level_map)
        except Exception as e:
            print("[WARN] chat_list: unread count failed for uid={}: {}".format(uid, e))
            unread_map = {}
        for item in result:
            item["unread_count"] = unread_map.get(_room_key_for(item), 0)

        # 可选分页：默认全量
        try:
            limit = int(req.get("limit", 0) or 0)
            offset = int(req.get("offset", 0) or 0)
        except (TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if offset < 0 or limit < 0:
            return json.dumps({"success": False, "error": "invalid_request"})
        if offset > 0:
            result = result[offset:]
        if limit > 0:
            result = result[:limit]
        return json.dumps(result, ensure_ascii=False)

    @api("/chat/preferences/update", methods=['POST'])
    def update_chat_preference(req):
        uid = req["uid"]
        password = req["password"]
        room_id = str(req.get("room_id", ""))
        if not verify_user(uid, password):
            return bool_res()[False]
        if len(room_id) < 2:
            return bool_res()[False]
        try:
            target_id = int(room_id[1:])
        except (TypeError, ValueError):
            return bool_res()[False]
        if room_id.startswith("U"):
            allowed = user_cursor.is_friend(uid, target_id)
        elif room_id.startswith("G"):
            allowed = group_cursor.is_member(target_id, uid)
        else:
            allowed = False
        if not allowed:
            return bool_res()[False]
        is_pinned = req.get("is_pinned") if "is_pinned" in req else None
        notify_level = req.get("notify_level") if "notify_level" in req else None
        alias = req.get("alias") if "alias" in req else None
        description = req.get("description") if "description" in req else None
        if is_pinned is not None and not isinstance(is_pinned, bool):
            return bool_res()[False]
        if notify_level is not None:
            try:
                notify_level = int(notify_level)
            except (TypeError, ValueError):
                return bool_res()[False]
        if alias is not None and (not isinstance(alias, str) or len(alias) > 100):
            return bool_res()[False]
        if description is not None and (not isinstance(description, str) or len(description) > 1000):
            return bool_res()[False]
        updated = messages_cursor.update_room_preference(
            uid, room_id, is_pinned=is_pinned, notify_level=notify_level,
            alias=alias, description=description
        )
        if updated:
            # 单用户多端同步：偏好变更静默推给该用户所有在线端（含发起端，应用幂等）
            try:
                current = messages_cursor.get_room_preference(uid, room_id)
                instant_contact.push_raw(uid, {
                    "type": "PREFERENCES.UPDATED",
                    "scope": "room",
                    "room_id": room_id,
                    "is_pinned": current["is_pinned"],
                    "notify_level": current["notify_level"],
                    "alias": current["alias"],
                    "description": current["description"],
                })
            except Exception:
                pass
        return bool_res()[updated]

    @api("/message/recall", methods=['POST'], feature=("chat", "recall_message"))
    def recall_message(req):
        try:
            uid = int(req["uid"])
            password = req["password"]
            mid = int(req["mid"])
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        operator = get_user_row(uid)
        message = messages_cursor.get_message(mid, include_recalled_original=True)
        if operator is None or message is None:
            return json.dumps({"success": False, "error": "not_found"})
        if message["deleted"]:
            return json.dumps({"success": False, "error": "already_recalled"})

        group_role = (group_cursor.is_admin(message["group_id"], uid)
                      if message["group_id"] is not None else 0)
        allowed = can_recall_message(uid, operator[4], message, group_role)
        if not allowed:
            return json.dumps({"success": False, "error": "forbidden"})
        if not messages_cursor.recall_message(mid, uid):
            return json.dumps({"success": False, "error": "already_recalled"})
        if message.get("file_hash"):
            file_cursor.remove_reference(message["file_hash"], "message", mid)
        # 撤回的若是群置顶/精华消息，同步清理
        if message.get("group_id") is not None:
            messages_cursor.unpin_message_by_mid(mid, message["group_id"])
            group_cursor.remove_essence(message["group_id"], mid)

        recalled = messages_cursor.get_message(mid)
        event = {
            "event": "message.recalled",
            "title": str(recalled["deleted_at"]),
            "content": None,
            "sender": uid,
            "mid": mid,
            "deleted": True,
            "deleted_at": recalled["deleted_at"],
            "deleted_by": uid,
            "group_id": recalled["group_id"],
            "room_seq": recalled.get("room_seq"),
            "room_id": (
                "G{}".format(recalled["group_id"])
                if recalled["group_id"] is not None
                else None
            ),
        }
        if recalled["group_id"] is not None:
            instant_contact.push_group_recall(group_cursor.get_member_uids(recalled["group_id"]), event)
        else:
            recipients = {recalled["sender_uid"], recalled["receiver_uid"]}
            for recipient in recipients:
                other_uid = (recalled["receiver_uid"]
                             if recipient == recalled["sender_uid"]
                             else recalled["sender_uid"])
                direct_event = dict(event)
                direct_event["room_id"] = "U{}".format(other_uid)
                instant_contact.push_recall(recipient, direct_event)
        return json.dumps({
            "success": True,
            "message": recalled,
        }, ensure_ascii=False)

    @api("/message/edit", methods=['POST'], feature=("chat", "edit_message"))
    def edit_message(req):
        """
        编辑自己发出的文本消息
        """
        cfg = read_config()
        try:
            uid = int(req["uid"])
            password = req["password"]
            mid = int(req["mid"])
            content = req["content"]
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not isinstance(content, str):
            return json.dumps({"success": False, "error": "invalid_request"})
        body = content.strip()
        if not body:
            return json.dumps({"success": False, "error": "invalid_request"})
        if len(body) > int(cfg.get("max_message_length", 10000)):
            return json.dumps({"success": False, "error": "message_too_long"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})

        message = messages_cursor.get_message(mid)
        if message is None or message.get("deleted"):
            return json.dumps({"success": False, "error": "not_found"})
        if int(message["sender_uid"]) != uid:
            return json.dumps({"success": False, "error": "edit_forbidden"})
        if message.get("content_type") != "plain":
            return json.dumps({"success": False, "error": "not_editable"})

        group_id = message.get("group_id")
        if group_id is not None:
            if not group_cursor.is_member(group_id, uid):
                return json.dumps({"success": False, "error": "not_group_member"})
            settings = group_cursor.get_group_settings(group_id)
            if not settings.get("edit_messages", True):
                return json.dumps({"success": False, "error": "edit_disabled"})

        edited_at = time.time()
        if not messages_cursor.edit_message(mid, uid, body, edited_at):
            return json.dumps({"success": False, "error": "not_editable"})

        updated = messages_cursor.get_message(mid)
        event = dict(updated)
        event["room_id"] = (
            "G{}".format(group_id) if group_id is not None
            else "U{}".format(updated["receiver_uid"]
                              if updated["sender_uid"] == uid
                              else updated["sender_uid"])
        )
        if group_id is not None:
            instant_contact.push_group_edit(
                group_cursor.get_member_uids(group_id), event)
        else:
            for recipient in {updated["sender_uid"], updated["receiver_uid"]}:
                direct = dict(event)
                direct["room_id"] = "U{}".format(
                    updated["receiver_uid"]
                    if recipient == updated["sender_uid"]
                    else updated["sender_uid"])
                instant_contact.push_edit(recipient, direct)
        return json.dumps({"success": True, "message": updated},
                          ensure_ascii=False)

    @api("/message/recalled_original", methods=['POST'], feature=("chat", "recall_message"))
    def recalled_message_original(req):
        try:
            uid = int(req["uid"])
            password = req["password"]
            mid = int(req["mid"])
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if verify_root(uid, password) is None:
            return json.dumps({"success": False, "error": "forbidden"})
        message = messages_cursor.get_message(mid, include_recalled_original=True)
        if message is None or not message["deleted"]:
            return json.dumps({"success": False, "error": "not_found"})
        message["quote_preview"] = (
            messages_cursor.get_quote_preview(message["quote"], message)
            if message["quote"] >= 0 else None
        )
        if message.get("file_hash"):
            message["file"] = with_display_file_name(
                file_metadata(message["file_hash"], message["sender_uid"]),
                message.get("file_name"),
            )
        return json.dumps({"success": True, "message": message}, ensure_ascii=False)

    @api("/message/history", methods=['POST'])
    def message_history(req):
        """获取历史消息"""
        uid = req["uid"]
        password = req["password"]
        try:
            has_target = req.get("target_uid") is not None
            target_uid = int(req.get("target_uid", 0)) if has_target else 0
            group_id = req.get("group_id")
            before_mid = int(req.get("before_mid", 0))
            after_mid = int(req.get("after_mid", 0))
            around_mid = int(req.get("around_mid", 0))
            limit = max(1, min(int(req.get("limit", 50)), 200))
            if group_id is not None:
                group_id = int(group_id)
            capabilities = req.get("capabilities")
            include_events = (
                isinstance(capabilities, list)
                and "event_stream_v1" in capabilities
            )
        except (ValueError, TypeError):
            return json.dumps({"success": False, "error": "invalid_request"})

        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        user_stat = user_row[4]
        if user_stat in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})

        if group_id is not None:
            if not group_cursor.is_member(group_id, uid):
                settings = group_cursor.get_group_settings(group_id)
                if not settings or not settings.get("public_messages"):
                    return json.dumps({"success": False, "error": "not_group_member"})
                limit = min(limit, 50)
        elif has_target:
            if not user_cursor.is_friend(uid, target_uid):
                return json.dumps({"success": False, "error": "not_friends"})
        else:
            return json.dumps({"success": False, "error": "not_friends"})

        rows = messages_cursor.query_history(uid, target_uid,
            before_mid=before_mid, limit=limit, group_id=group_id,
            after_mid=after_mid, around_mid=around_mid,
            include_events=include_events)
        records = messages_cursor.serialize_rows(rows)
        if include_events and 'edit_snapshot_v1' in capabilities:
            messages_cursor.attach_edit_snapshots(
                messages_cursor.room_key_of(uid, target_uid, group_id), records)
        if group_id is not None:
            apply_group_sender_names(records, group_id)
        return enrich_message_files(records)

    @api("/message/search", methods=['POST'], feature=("search", "message"))
    def message_search(req):
        """
        在单个会话内按关键词搜索历史消息
        """
        uid = req["uid"]
        password = req["password"]
        try:
            has_target = req.get("target_uid") is not None
            target_uid = int(req.get("target_uid", 0)) if has_target else 0
            group_id = req.get("group_id")
            before_mid = int(req.get("before_mid", 0))
            if group_id is not None:
                group_id = int(group_id)
        except (ValueError, TypeError):
            return json.dumps({"success": False, "error": "invalid_request"})

        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None:
            return json.dumps({"success": False, "error": "invalid_request"})
        if user_row[4] in _BLOCKED_STATS:
            return json.dumps({"success": False, "error": "banned"})
        if not check_search_rate(uid):
            return json.dumps({"success": False, "error": "rate_limited"})

        keyword, limit, _offset, err = normalize_search_request(
            req.get("keyword"), read_config().get("min_search_length", 2),
            req.get("limit", 20),
        )
        if err:
            return json.dumps({"success": False, "error": err})

        if group_id is not None:
            if not group_cursor.is_member(group_id, uid):
                settings = group_cursor.get_group_settings(group_id)
                if not settings or not settings.get("public_messages"):
                    return json.dumps({"success": False, "error": "not_group_member"})
                limit = min(limit, 50)
        elif has_target:
            if not user_cursor.is_friend(uid, target_uid):
                return json.dumps({"success": False, "error": "not_friends"})
        else:
            return json.dumps({"success": False, "error": "not_friends"})

        before_mid = max(0, before_mid)
        rows = messages_cursor.search_room_messages(
            uid, target_uid, keyword,
            before_mid=before_mid, limit=limit, group_id=group_id,
        )
        records = enrich_message_files(messages_cursor.serialize_rows(rows))
        sender_uids = sorted({
            record.get("sender_uid") for record in records
            if record.get("sender_uid") is not None
        })
        if sender_uids:
            placeholders = ",".join("?" * len(sender_uids))
            name_rows = user_cursor.query(
                "SELECT uid, username FROM users WHERE uid IN ({})".format(
                    placeholders),
                tuple(sender_uids),
            )
            name_map = {row[0]: row[1] for row in name_rows}
            nicknames = (
                group_cursor.get_member_nicknames(group_id)
                if group_id is not None else {}
            )
            for record in records:
                suid = record.get("sender_uid")
                nickname = nicknames.get(int(suid)) if suid is not None else None
                record["sender_name"] = nickname or name_map.get(suid)
        return json.dumps({
            "success": True,
            "messages": records,
            "has_more": len(records) >= limit,
        }, ensure_ascii=False)

    @api("/message/sync", methods=['POST'])
    def message_sync(req):
        """
        增量同步某房间消息（含缺口）
        """
        try:
            uid = int(req["uid"])
            password = req["password"]
            room_id = str(req["room_id"])
            last_seq = int(req.get("last_seq", 0))
            last_mid = int(req.get("last_mid", 0))
            limit = max(1, min(int(req.get("limit", 100)), SYNC_MAX_LIMIT))
            capabilities = req.get("capabilities")
            include_events = (
                isinstance(capabilities, list)
                and "event_stream_v1" in capabilities
            )
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        user_row = get_user_row(uid)
        if user_row is None or user_row[4] == 'banned':
            return json.dumps({"success": False, "error": "banned"})

        if room_id.startswith('G'):
            gid = int(room_id[1:])
            if not group_cursor.is_member(gid, uid):
                return json.dumps({"success": False, "error": "not_group_member"})
            room_key = messages_cursor.room_key_of(uid, 0, group_id=gid)
        elif room_id.startswith('U'):
            target_uid = int(room_id[1:])
            if not user_cursor.is_friend(uid, target_uid):
                return json.dumps({"success": False, "error": "not_friends"})
            room_key = messages_cursor.room_key_of(uid, target_uid)
        else:
            return json.dumps({"success": False, "error": "invalid_request"})

        try:
            missing_sequences = parse_sync_missing_sequences(req)
            if missing_sequences is None:
                return json.dumps({"success": False, "error": "invalid_request"})

            after_seq = last_seq
            if after_seq < 0 or last_mid < 0:
                return json.dumps({"success": False, "error": "invalid_request"})
            if after_seq <= 0 and last_mid > 0:
                after_seq = messages_cursor.sync_after_seq_for_mid(room_key, last_mid)
                if after_seq is None:
                    return json.dumps({"success": False, "error": "not_found"})

            incremental_records = messages_cursor.query_sync(
                room_key,
                after_seq=after_seq,
                limit=limit + 1,
                include_events=include_events,
            )
            has_more = len(incremental_records) > limit
            records = incremental_records[:limit]
            if missing_sequences:
                missing_records = messages_cursor.query_missing_sequences(
                    room_key, missing_sequences, include_events=include_events)
                by_mid = {r["mid"]: r for r in records}
                for r in missing_records:
                    if r["mid"] not in by_mid:
                        records.append(r)
                        by_mid[r["mid"]] = r
                records.sort(key=lambda r: (r.get("room_seq") or 0, r.get("mid") or 0))

            if include_events and 'edit_snapshot_v1' in capabilities:
                messages_cursor.attach_edit_snapshots(room_key, records)
            if room_id.startswith('G'):
                apply_group_sender_names(records, int(room_id[1:]))
            current_seq = messages_cursor.current_room_seq(room_key)
            return json.dumps({
                "messages": enrich_message_files(records),
                "current_seq": current_seq,
                "has_more": has_more,
            }, ensure_ascii=False)
        except Exception as e:
            print("[WARN] message_sync failed: {}".format(e))
            return json.dumps({"success": False, "error": "unavailable"})

    @api("/message/read_receipt", methods=['POST'], feature=("chat", "read_receipt"))
    def read_receipt(req):
        """按需查询某条消息的已读情况
        """
        try:
            uid = int(req["uid"])
            password = req["password"]
            room_id = str(req["room_id"])
            mid = int(req["mid"])
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if len(room_id) < 2:
            return json.dumps({"success": False, "error": "invalid_request"})
        try:
            target_id = int(room_id[1:])
        except (TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})

        if room_id.startswith('U'):
            if not user_cursor.is_friend(uid, target_id):
                return json.dumps({"success": False, "error": "forbidden"})
            room_key = messages_cursor.room_key_of(uid, target_id)
            cursor = messages_cursor.sync_cursor_for_mid(room_key, mid)
            if cursor is None or cursor[0] is None:
                return json.dumps({"success": False, "error": "not_found"})
            peer_flag = user_cursor.get_show_status_flags([target_id]) \
                .get(target_id, {}).get("show_read_status", True)
            if not peer_flag:
                return json.dumps({
                    "success": True, "room_id": room_id, "mid": mid, "hidden": True,
                }, ensure_ascii=False)
            state = messages_cursor.get_read_state(target_id, room_key)
            peer_mid = state["last_read_mid"] if state else 0
            genuine_seq = state["genuine_seq"] if state else 0
            return json.dumps({
                "success": True,
                "room_id": room_id,
                "mid": mid,
                "hidden": False,
                "read": genuine_seq >= cursor[0],
                "reader_last_seq": genuine_seq,
                "reader_last_mid": peer_mid,
            }, ensure_ascii=False)

        if room_id.startswith('G'):
            gid = target_id
            if not group_cursor.is_member(gid, uid):
                return json.dumps({"success": False, "error": "forbidden"})
            room_key = messages_cursor.room_key_of(0, 0, group_id=gid)
            cursor = messages_cursor.sync_cursor_for_mid(room_key, mid)
            if cursor is None or cursor[0] is None:
                return json.dumps({"success": False, "error": "not_found"})
            message = messages_cursor.get_message(mid, include_recalled_original=True)
            sender_uid = message.get("sender_uid") if message else None
            members = set(group_cursor.get_member_uids(gid))
            candidates = [
                s["uid"] for s in messages_cursor.read_states_for_room(room_key, cursor[0])
                if s["uid"] in members and s["uid"] != sender_uid
            ]
            flags = user_cursor.get_show_status_flags(candidates)
            readers_uids = [
                u for u in candidates
                if flags.get(u, {}).get("show_read_status", True)
            ]
            readers = []
            if readers_uids:
                # 名单上限
                capped = readers_uids[:200]
                placeholders = ",".join("?" * len(capped))
                name_rows = user_cursor.query(
                    "SELECT uid, username FROM users WHERE uid IN ({})".format(
                        placeholders),
                    tuple(capped),
                )
                name_map = {row[0]: row[1] for row in name_rows}
                readers = [
                    {"uid": u, "name": name_map.get(u, "")}
                    for u in capped
                ]
            return json.dumps({
                "success": True,
                "room_id": room_id,
                "mid": mid,
                "hidden": False,
                "read_count": len(readers_uids),
                "readers": readers,
            }, ensure_ascii=False)

        return json.dumps({"success": False, "error": "invalid_request"})

    @api("/friend/presence", methods=['POST'], feature=("presence",))
    def friend_presence(req):
        """批量查询好友在线状态
        """
        try:
            uid = int(req["uid"])
            password = req["password"]
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not check_rate_limit(uid, "friend_presence", 30):
            return json.dumps({"success": False, "error": "rate_limited"})
        try:
            friends = set(user_cursor.list_friend_uids(uid))
        except Exception:
            friends = set()
        raw = req.get("uids")
        if raw is None:
            targets = friends
        elif isinstance(raw, list):
            try:
                targets = {int(u) for u in raw} & friends
            except (TypeError, ValueError):
                return json.dumps({"success": False, "error": "invalid_request"})
        else:
            return json.dumps({"success": False, "error": "invalid_request"})
        targets = list(targets)
        flags = user_cursor.get_show_status_flags(targets)
        online = set(instant_contact.filter_online(targets))
        presence = {
            str(u): ("online" if u in online else "offline")
            for u in targets
            if flags.get(u, {}).get("show_online_status", True)
        }
        return json.dumps({
            "success": True,
            "presence": presence,
            "ts": int(time.time() * 1000),
        }, ensure_ascii=False)

    @api("/friend/add_friend", methods=['POST'], feature=("chat", "friend_request"))
    def add_friend(req):
        uid = req["uid"]
        password = req["password"]
        added = req["added"]
        req_word = str(req.get("req_word", "") or "").strip()
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not user_cursor.uid_query(added):
            return json.dumps({"success": False, "error": "not_found"})
        max_len = read_config().get("max_request_message_length", 200)
        if max_len > 0 and len(req_word) > max_len:
            return json.dumps({"success": False, "error": "request_message_too_long"})
        result = user_cursor.pending_friend(uid, added, uid, message=req_word)
        if result == 'blocked':
            return json.dumps({"success": False, "error": "friend_blocked"})
        if result in ('created', 'flipped'):
            if result == 'flipped':
                # 对方已有一条旧申请通知，翻转后它不再可处理，先清掉再发新的
                try:
                    notification_cursor.delete_events_by_sender(added, "friend.request", uid)
                except Exception as e:
                    print("[WARN] add_friend 清理旧申请通知失败: {}".format(e))
            notify_user(added, "friend.request", "新的好友申请",
                        "{} 请求添加你为好友。".format(format_user_display(uid)),
                        sender=uid, meta={"message": req_word})
        # 'updated' 不重发通知；'created'/'flipped' 返回成功；None（已是好友）返回失败
        return bool_res()[result is not None]

    @api("/friend/requests", methods=['POST'])
    def friend_requests(req):
        """查看发给当前用户的待处理好友申请（含最新留言）"""
        uid = req["uid"]
        password = req["password"]
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        requests = user_cursor.list_pending_requests(uid)
        if requests:
            uids = [item["uid"] for item in requests]
            placeholders = ",".join("?" * len(uids))
            rows = user_cursor.query(
                "SELECT uid, username, sign FROM users WHERE uid IN ({})".format(placeholders),
                tuple(uids),
            )
            info_map = {r[0]: (r[1], r[2] or "") for r in rows}
            for item in requests:
                username, sign = info_map.get(item["uid"], ("User {}".format(item["uid"]), ""))
                item["username"] = username
                item["sign"] = sign
        return json.dumps(requests, ensure_ascii=False)

    @api("/friend/block", methods=['POST'], feature=("friend", "block"))
    def block_friend(req):
        """拉黑用户"""
        uid = req["uid"]
        password = req["password"]
        target = req.get("target")
        if not verify_user(uid, password):
            return bool_res()[False]
        if target is None or not user_cursor.uid_query(target):
            return bool_res()[False]
        if not user_cursor.set_blocked(uid, target, uid):
            return bool_res()[False]
        # 双方可能残留的好友申请通知都不可再处理
        try:
            notification_cursor.delete_events_by_sender(uid, "friend.request", target)
            notification_cursor.delete_events_by_sender(target, "friend.request", uid)
        except Exception as e:
            print("[WARN] block 清理申请通知失败: {}".format(e))
        return bool_res()[True]

    @api("/friend/unblock", methods=['POST'], feature=("friend", "block"))
    def unblock_friend(req):
        """解除拉黑"""
        uid = req["uid"]
        password = req["password"]
        target = req.get("target")
        if not verify_user(uid, password):
            return bool_res()[False]
        if target is None or not user_cursor.uid_query(target):
            return bool_res()[False]
        if not user_cursor.unset_blocked(uid, target, uid):
            return bool_res()[False]
        return bool_res()[True]

    @api("/friend/relationship", methods=['POST'])
    def friend_relationship(req):
        """查询我与目标的当前关系
        """
        try:
            uid = int(req["uid"])
            password = req["password"]
            target = int(req["target"])
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if uid == target or not user_cursor.uid_query(target):
            return json.dumps({"success": False, "error": "invalid_request"})

        relationship = 'none'
        blocked_by_me = False
        blocked_by_peer = False
        rows = user_cursor.query_relationship(uid, target)
        if rows:
            row = rows[0]
            # row: (user1, user2, relationship, adder, blocked_by_user1, blocked_by_user2)
            relationship = row[2]
            lo = row[0]
            blocked1 = bool(row[4])
            blocked2 = bool(row[5])
            blocked_by_me = blocked1 if uid == lo else blocked2
            blocked_by_peer = blocked2 if uid == lo else blocked1
        return json.dumps({
            "success": True,
            "relationship": relationship,
            "is_friend": relationship == "friend",
            "blocked_by_me": blocked_by_me,
            "blocked_by_peer": blocked_by_peer,
        }, ensure_ascii=False)

    @api("/friend/blocked", methods=['POST'], feature=("friend", "block"))
    def blocked_list(req):
        """我拉黑的人"""
        try:
            uid = int(req["uid"])
            password = req["password"]
        except (KeyError, TypeError, ValueError):
            return json.dumps({"success": False, "error": "invalid_request"})
        if not verify_user(uid, password):
            return json.dumps({"success": False, "error": "auth_failed"})
        if not check_rate_limit(uid, "friend_blocked", 30):
            return json.dumps({"success": False, "error": "rate_limited"})
        return json.dumps({
            "success": True,
            "blocked": user_cursor.list_blocked_by(uid),
        }, ensure_ascii=False)

    FRIEND_ACCEPTED_GREETING = "已通过好友申请，现在可以开始 TouchFish 聊天了。"

    def send_friend_accepted_greeting(accepter_uid, requester_uid):
        if messages_cursor is None:
            return
        row = user_cursor.uid_query(accepter_uid)
        if row is None or _content_block(accepter_uid, row[0][4]) is not None:
            # 禁言/封禁用户不替他们"发出"问候
            return
        content = FRIEND_ACCEPTED_GREETING
        try:
            record = messages_cursor.add_message(
                accepter_uid, requester_uid, content, content_type="plain",
            )
            if record.get("duplicate"):
                return
            notif = build_notification(
                "message.plain", str(record["send_time"]), content,
                sender="U{}".format(accepter_uid), meta={"quote": -1},
            )
            notif["mid"] = record["mid"]
            notif["client_mid"] = record.get("client_mid")
            notif["quote"] = -1
            notif["mentioned_uids"] = []
            notif["quote_preview"] = None
            notif["forwarded"] = -1
            notif["forward_preview"] = None

            recv_notif = dict(notif)
            recv_notif["room_id"] = "U{}".format(accepter_uid)
            recv_notif["room_seq"] = record.get("room_seq")
            recv_notif["mentions_me"] = False
            recv_notif["should_alert"] = should_alert(
                messages_cursor, requester_uid, recv_notif["room_id"], []
            )
            sender_notif = dict(notif)
            sender_notif["room_id"] = "U{}".format(requester_uid)
            sender_notif["room_seq"] = record.get("room_seq")
            sender_notif["mentions_me"] = False
            sender_notif["should_alert"] = False
            instant_contact.push_message(requester_uid, recv_notif)
            instant_contact.push_message(accepter_uid, sender_notif)
        except Exception as e:
            print("[WARN] 好友通过消息失败: {}".format(e))

    @api("/friend/deal_ship", methods=['POST'])
    def deal_ship(req):
        uid = req["uid"]
        password = req["password"]
        dealt = req["dealt"]
        stat = req["stat"]
        if not verify_user(uid, password):
            return bool_res()[False]
        if stat not in ("allow", "reject"):
            return bool_res()[False]
        relationship = user_cursor.query_relationship(uid, dealt)
        if not relationship:
            return bool_res()[False]
        rel = relationship[0]
        # rel: (user1, user2, relationship, adder, blocked_by_user1, blocked_by_user2)
        if rel[3] != dealt:
            return bool_res()[False]
        # 只有申请接收方（非添加方）可以处理
        receiver = rel[1] if rel[3] == rel[0] else rel[0]
        if uid != receiver:
            return bool_res()[False]
        # 仅 pending 状态可处理
        if rel[2] != 'pending':
            return bool_res()[False]
        if stat == "allow":
            succeeded = user_cursor.change_relationship(uid, dealt, 'friend', expect=['pending'])
            if succeeded:
                notify_user(dealt, "friend.accepted", "好友申请已通过",
                            "{} 已通过你的好友申请。".format(format_user_display(uid)), sender=uid)
                send_friend_accepted_greeting(uid, dealt)
        else:
            succeeded = user_cursor.delete_relationship(uid, dealt, expect=['pending'])
        # 申请已处理
        if succeeded:
            try:
                notification_cursor.delete_events_by_sender(uid, "friend.request", dealt)
            except Exception as e:
                print("[WARN] deal_ship 清理 friend.request 通知失败: {}".format(e))
        return bool_res()[succeeded]
    
    return app

# pri, pub, pri_pem, pub_pem, has = generate_rsa_keys()
# with open("res/7001/secret/pub.pem", "wb") as file:
#     file.write(pub_pem)
# usr_obj = UserDb("res/7001/db/user.db", 7001, 1145)
# app = main(7001, 1145, pub_pem, pri, usr_obj)
