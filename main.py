import argparse
from contextlib import ExitStack
import getpass
from pathlib import Path
import shutil
import json
import asyncio
from argon2 import PasswordHasher
from channel import InstantConnect
from captcha.image import ImageCaptcha
import threading
import web
from json_store import atomic_output, read_json, update_json, write_json
import db
from db.dialect import SQLiteDialect, MySQLDialect, PostgreSQLDialect
import avatar
import jwt_keys
from file import (init, ensure_storage_dirs, collect_expired, sweep_stale_chunk_uploads,
                  sweep_orphan_media, start_media_worker, set_media_notifier)
import logging
from crypto import generate_rsa_keys, load_pub, load_pri
from proxy_trust import DEFAULT_TRUSTED_PROXY_CIDRS, emit_proxy_security_warnings
import time
import os
import sys

ASCII_LOGO = """
####### #######    #     # #######   ##  #####                                     ##   
   #    #          #     # #        #   #     # ###### #####  #    # ###### #####    #  
   #    #          #     # #       #    #       #      #    # #    # #      #    #    # 
   #    #####      #     # ######  #     #####  #####  #    # #    # #####  #    #    # 
   #    #           #   #        # #          # #      #####  #    # #      #####     # 
   #    #            # #   #     #  #   #     # #      #   #   #  #  #      #   #    #  
   #    #             #     #####    ##  #####  ###### #    #   ##   ###### #    # ##   
"""

COLORS = \
{
	"black": 0,
	"red": 1,
	"green": 2,
	"yellow": 3,
	"blue": 4,
	"magenta": 5,
	"cyan": 6,
	"white": 7
}

# 染色函数

def dye(text, color_code):
	if color_code:
		return "\033[0m\033[1;3{}m{}\033[8;30m\033[0m".format(COLORS[color_code], text)
	return text

def prt(plain, color=None):
	print(dye(plain, color))

PORT_API = None
PORT_TCP = None
PUB_KEY = None
PRI_KEY = None
FLASK_APP = None
FLASK_THREAD = None
TCP_THREAD = None
INSTANT_CONTACT = None
IMGCAPTCHA = None
JWT_KEY_STORE = None
HASHER = None
ENABLE_DEBUG = False
ENABLE_WERKZEUG_LOG = False
USE_DEV_SERVER = False
WAITRESS_THREADS = 4
WAITRESS_CONNECTION_LIMIT = 1000
BIND_HOST = "0.0.0.0"

# Sql 游标
# 节省资源，一个游标用到天荒地老

FORUM_CURSOR = None
USER_CURSOR = None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="TouchFish V5 server")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--create-new-config", action="store_true", help="创建新的服务器配置")
    mode_group.add_argument("--use-config", help="使用指定编号的服务器配置")
    parser.add_argument("--start-api", action="store_true", help="直接启动内置 API 服务器")
    parser.add_argument("--dev-server", action="store_true", help="使用 Flask 开发服务器而非 waitress（仅调试用）")
    parser.add_argument("--debug", action="store_true", help="启动内置 API 服务器时启用 Flask debug（仅 --dev-server 有效）")
    parser.add_argument("--log", action="store_true", help="启动内置 API 服务器时输出 Werkzeug 日志（仅 --dev-server 有效）")
    parser.add_argument("--waitress-threads", type=int, default=16, help="waitress 工作线程数（默认 16，仅 waitress 有效）")
    parser.add_argument("--waitress-connection-limit", type=int, default=1000, help="waitress 最大并发连接数（默认 1000，仅 waitress 有效）")
    parser.add_argument("--bind", dest="bind_host", default=None,
                        help="API 服务器监听地址（默认取配置里的 bind_host，缺省 0.0.0.0）。"
                             "只想被反代访问时填 127.0.0.1。")
    args = parser.parse_args(argv)
    args.cli_mode = len(sys.argv) > 1 if argv is None else len(argv) > 0
    return args


def normalize_working_directory():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))


def _server_ports(raw_api, raw_tcp):
    values = tuple(int(str(raw).strip()) for raw in (raw_api, raw_tcp))
    if any(port < 0 or port > 65535 for port in values) or values[0] == values[1]:
        raise ValueError("请为 HTTP 和 WebSocket 指定不同的有效端口。")
    return tuple(str(port) for port in values)


def _check_port_availability(config, ports):
    if not isinstance(config, dict):
        raise ValueError("server_config.json 格式有误。")
    for existing in config.values():
        if any(str(int(value)) in ports for value in existing):
            raise ValueError("端口已有服务器配置，请选用已有配置或其他端口。")


def _create_initial_root(users):
    username = input("输入 root 用户的用户名：")
    ask_password = getpass.getpass if sys.stdin.isatty() else input
    password = ask_password("输入 root 用户的密码：")
    if not password or not users.user_create(username, password, time.time(), stat="root", only_if_empty=True):
        if users.query("SELECT 1 FROM users WHERE stat = 'root' LIMIT 1"):
            return  # Another process initialized the same external database first.
        raise ValueError("初始 root 账号创建失败，请检查用户名、密码和数据库状态。")


def create_new_server():
    global PORT_API, PORT_TCP
    PORT_API, PORT_TCP = _server_ports(
        input("请输入新服务器的 API 端口号（0~65535且不受防火墙阻挡）："),
        input("请输入新服务器的 TCP 端口号（0~65535且不受防火墙阻挡且不与上者重复）："),
    )
    ports = (PORT_API, PORT_TCP)
    manifest = "server_config.json"
    try:
        existing = read_json(manifest)
    except FileNotFoundError:
        existing = {}
    _check_port_availability(existing, ports)

    instance = Path("res") / PORT_API
    instance.parent.mkdir(exist_ok=True)
    try:
        instance.mkdir(mode=0o700)
    except FileExistsError as error:
        raise ValueError(f"实例目录 {instance} 已存在，请检查该目录或使用已有配置。") from error
    identity = instance.stat()

    def add_server(config):
        _check_port_availability(config, ports)
        next_id = max((int(key) for key in config if str(key).isdigit()), default=-1) + 1
        config[str(next_id)] = list(ports)

    try:
        with ExitStack() as databases:
            _initialize_new_instance(databases)
        update_json(manifest, add_server, default=dict)
    except BaseException:
        try:
            committed = read_json(manifest)
        except FileNotFoundError:
            committed = {}
        if list(ports) not in committed.values() and os.path.samestat(identity, instance.lstat()):
            shutil.rmtree(instance)
        raise


def _initialize_new_instance(databases):
    hasher = PasswordHasher(
        time_cost=1, memory_cost=4096, parallelism=2, hash_len=24, salt_len=16)
    _, _, pri_pem, pub_pem, has = generate_rsa_keys()
    prt("你的 RSA 公钥 SHA256 哈希值：{}，为防止中间人攻击导致的危险，请务必将其公布于受信任处以让使用者校对！".format(has), "yellow")
    if not os.path.exists("res/{}/secret".format(PORT_API)):
        os.makedirs("res/{}/secret".format(PORT_API), mode=0o700)

    if not os.path.exists("res/{}/captcha".format(PORT_API)):
        os.makedirs("res/{}/captcha".format(PORT_API))
    
    with atomic_output("res/{}/secret/pri.pem".format(PORT_API), "wb") as file:
        file.write(pri_pem)
    with atomic_output("res/{}/secret/pub.pem".format(PORT_API), "wb") as file:
        file.write(pub_pem)

    print("创建数据库与配置文件……")
    if not os.path.exists("res/{}/db".format(PORT_API)):
        os.makedirs("res/{}/db".format(PORT_API))

    if not os.path.exists("res/{}/forum".format(PORT_API)):
        os.makedirs("res/{}/forum".format(PORT_API))

    if not os.path.exists("res/{}/sticker".format(PORT_API)):
        os.makedirs("res/{}/sticker".format(PORT_API))

    cfg = {
        "server_name" : "TouchFish",
        "port_api" : PORT_API,
        "port_tcp" : PORT_TCP,
        "email_activate" : "",
        "captcha" : False,
        "captcha_provider" : "image",
        "captcha_site_key" : "",
        "captcha_secret" : "",
        "email_password" : "",
        "smtp_host" : "",
        "smtp_port" : 465,
        "smtp_use_ssl" : True,
        "reverse_proxy_enabled" : False,
        "proxy_count" : 1,
        "trusted_proxy_cidrs" : DEFAULT_TRUSTED_PROXY_CIDRS,
        "transport_encryption_mode" : "required",
        "plaintext_shared_secret" : "",
        "ws_auth_concurrency" : 16,
        "ws_auth_rate_limit" : 60,
        "ws_auth_fail_rate_limit" : 10,
        "ws_auth_anon_fail_rate_limit" : 30,
        "ws_msg_rate_limit" : 10,
        "ws_hotpath_merged" : True,
        "file_last_time" : 72,
        "file_download_mode" : "redirect",
        "media_features" : True,
        "groups_limit" : 30,
        "single_group_max_people" : 200,
        "default_join_targets" : [],
        "rate_limits" : {
            "default" : {"requests": 60, "range": 60},
            # 多房间客户端太 TM 容易 429 了
            "/message/sync" : {"requests": 600, "range": 60},
            # 外部认证平台是服务端到服务端调用，且被 IP 白名单限制，
            # 因此给更宽松的独立配额；要收紧就改这里的数字。
            "/auth/platform/bind" : {"requests": 300, "range": 60},
            "/auth/platform/unbind" : {"requests": 300, "range": 60},
            "/auth/platform/status" : {"requests": 600, "range": 60}
        },
        "max_file_size" : 73400320,
        "user_storage_quota" : 73400320,
        "max_user_storage_quota" : 73400320,
        "max_sticker_storage_quota" : 31457280,
        "legacy_auth_enabled" : True,
        "jwt_expires_seconds" : 3600,
        "jwt_refresh_expires_seconds" : 604800,
        "jwt_max_per_user" : 5,
        "jwt_signing_algorithm" : "HS256",
        "jwt_issuer" : "",
        "jwt_audience" : "",
        "jwt_key_retention_days" : 30,
        "jwt_rsa_key_size" : 2048,
        "jwt_jwks_enabled" : True,
        "jwt_discovery_enabled" : True,
        "jwt_public_base_url" : "",
        "jwt_external_issuers" : [],
        "allow_register" : True,
        "external_auth_url" : "",
        "platform_auth_enabled" : False,
        "platform_auth_issuer" : "",
        "platform_auth_allow_ips" : "127.0.0.1,::1",
        "platform_auth_shared_token" : ""
    }
    write_json("res/{}/config.json".format(PORT_API), cfg)
    write_json("res/{}/captcha/captcha.json".format(PORT_API), {})
    write_json("res/{}/activate.json".format(PORT_API), {})
    write_json("res/{}/forum/queue.json".format(PORT_API), {"queue_num": 0})
    write_json("res/{}/forum/comments.json".format(PORT_API), {})
    write_json("res/{}/announcement.json".format(PORT_API), {})

    avatar.init(PORT_API)
    users = databases.enter_context(db.UserDb(hasher, "res/{}/db/user.db".format(PORT_API), PORT_API, PORT_TCP))
    users.create_user_table()
    users.create_friend_table()
    print("[INFO] user.db 创建完毕！")
    forums = databases.enter_context(db.ForumDb('res/{}/db/forum.db'.format(PORT_API), PORT_API, PORT_TCP))
    forums.create_forum_table()
    print("[INFO] forum.db 创建完毕！")
    init(PORT_API)
    print("[INFO] file.db 创建完毕！")
    databases.enter_context(db.NotificationsDb("res/{}/db/notification.db".format(PORT_API), PORT_API))
    print("[INFO] notification.db 创建完毕")
    databases.enter_context(db.TicketsDb("res/{}/db/ticket.db".format(PORT_API), PORT_API))
    print("[INFO] ticket.db 创建完毕")
    databases.enter_context(db.PunishmentsDb("res/{}/db/punishment.db".format(PORT_API), PORT_API))
    print("[INFO] punishment.db 创建完毕")
    groups = databases.enter_context(db.GroupDb("res/{}/db/group.db".format(PORT_API), PORT_API))
    groups.create_group_table()
    print("[INFO] group.db 创建完毕")
    

    _create_initial_root(users)
    advanced_setup(cfg)

def _ask_bool(prompt, default=False):
    """询问 y/n，回车使用默认值"""
    while True:
        ans = input("{}（y/n，默认 {}）：".format(prompt, "y" if default else "n")).strip().lower()
        if ans == "":
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        print("请输入 y 或 n。")

def _ask_int(prompt, default):
    """询问整数，回车或输入无效时使用默认值"""
    raw = input("{}（默认 {}）：".format(prompt, default)).strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print("输入无效，使用默认值 {}。".format(default))
        return default

def advanced_setup(cfg):
    """
    初始化完成后的高级配置：邮箱验证服务（SMTP）、反向代理、数据库后端、OSS2 文件存储
    """
    prt("服务器初始化完成！", "green")
    if not _ask_bool("是否进行高级配置？", False):
        prt("未进行高级配置，可稍后在服务器设置中修改。", "yellow")
        return
    changed = False

    # 文件存储后端：本地存储 或 阿里云 OSS2
    current_backend = cfg.get("storage_backend", "local")
    if _ask_bool("是否配置 OSS2（阿里云对象存储）文件存储？当前：{}".format(
            "OSS2" if current_backend == "oss2" else "本地存储"), current_backend == "oss2"):
        prt("注意：启用 OSS2 后，失效（过期）的文件 tfs 会尝试删除，但不一定有权限。建议设置生命周期。数据库中的文件信息会被清理！", "yellow")
        prt("请提供阿里云 OSS2 凭据：", "yellow")
        cfg["storage_backend"] = "oss2"
        cfg["oss2_authid"] = input("AccessKey ID（authid）：").strip()
        cfg["oss2_authkey"] = input("AccessKey Secret（authkey）：").strip()
        cfg["oss2_endpoint"] = input("Endpoint（如 oss-cn-hangzhou.aliyuncs.com）：").strip()
        cfg["oss2_bucket"] = input("Bucket 名称（bucket_name）：").strip()
        if not all([cfg.get("oss2_authid"), cfg.get("oss2_authkey"),
                    cfg.get("oss2_endpoint"), cfg.get("oss2_bucket")]):
            prt("OSS2 配置不完整，已回退到本地存储。", "yellow")
            cfg["storage_backend"] = "local"
            cfg.pop("oss2_authid", None)
            cfg.pop("oss2_authkey", None)
            cfg.pop("oss2_endpoint", None)
            cfg.pop("oss2_bucket", None)
        else:
            # 默认 3 天（72 小时）后自动删除失效文件
            cfg["file_last_time"] = 72
            changed = True
    else:
        if current_backend == "oss2":
            cfg["storage_backend"] = "local"
            cfg.pop("oss2_authid", None)
            cfg.pop("oss2_authkey", None)
            cfg.pop("oss2_endpoint", None)
            cfg.pop("oss2_bucket", None)
            changed = True

    if _ask_bool("是否配置邮箱验证服务？", False):
        cfg["smtp_host"] = input("SMTP 服务器地址（留空按邮箱域名自动检测，如 smtp.gmail.com）：").strip()
        cfg["smtp_port"] = _ask_int("SMTP 端口（465=SSL 直连，587=STARTTLS）", cfg["smtp_port"])
        cfg["smtp_use_ssl"] = _ask_bool("使用 SSL 直连？(y=SSL，n=STARTTLS)", True)
        cfg["email_activate"] = input("发件邮箱地址：").strip()
        cfg["email_password"] = input("邮箱密码或授权码：").strip()
        changed = True

    if _ask_bool("服务器是否运行在反向代理（如 Nginx）后方？", False):
        cfg["reverse_proxy_enabled"] = True
        cfg["proxy_count"] = _ask_int("信任的代理层数", cfg["proxy_count"])
        changed = True

    if _ask_bool("是否配置数据库后端？（默认使用 SQLite）", False):
        print("可用的数据库后端：")
        print("  1. SQLite（默认，单文件，推荐内网部署）")
        print("  2. MySQL（适合中等规模，需先安装 MySQL 8.0+ 服务器）[EXPERIMENTAL 实验性]")
        print("  3. PostgreSQL（适合大规模，需先安装 PostgreSQL 服务器）[EXPERIMENTAL 实验性]")
        print("注意：MySQL/PostgreSQL 目前为实验性支持，不保证稳定性。可能造成数据丢失/崩溃，请谨慎使用！")
        choice = input("请选择 [1/2/3]（默认 1）：").strip()
        if choice == "2":
            cfg["db_backend"] = "mysql"
            cfg["db_host"] = input("MySQL 主机地址 [localhost]：").strip() or "localhost"
            cfg["db_port"] = _ask_int("MySQL 端口", 3306)
            cfg["db_user"] = input("MySQL 用户名：").strip()
            cfg["db_password"] = input("MySQL 密码：")
            cfg["db_name"] = input("MySQL 数据库名 [touchfish_v5]：").strip() or "touchfish_v5"
            changed = True
        elif choice == "3":
            cfg["db_backend"] = "postgresql"
            cfg["db_host"] = input("PostgreSQL 主机地址 [localhost]：").strip() or "localhost"
            cfg["db_port"] = _ask_int("PostgreSQL 端口", 5432)
            cfg["db_user"] = input("PostgreSQL 用户名：").strip()
            cfg["db_password"] = input("PostgreSQL 密码：")
            cfg["db_name"] = input("PostgreSQL 数据库名 [touchfish_v5]：").strip() or "touchfish_v5"
            changed = True
        else:
            cfg["db_backend"] = "sqlite"

    if changed:
        _database_settings(cfg)
        write_json("res/{}/config.json".format(PORT_API), cfg)
        prt("高级配置已保存到 res/{}/config.json".format(PORT_API), "green")
    else:
        prt("未进行高级配置，可稍后在服务器设置中修改。", "yellow")

def _database_settings(config):
    backend = config.get("db_backend", "sqlite")
    if backend == "sqlite":
        return SQLiteDialect(), None
    if backend not in ("mysql", "postgresql"):
        raise ValueError("不支持的 db_backend，请检查实例配置。")
    if (not isinstance(config.get("db_user"), str) or not config["db_user"].strip()
            or not isinstance(config.get("db_password"), str)):
        raise ValueError("远程数据库配置需要 db_user 和 db_password，无密码时可填写空字符串。")
    dialect, default_port = ((MySQLDialect(), 3306) if backend == "mysql"
                             else (PostgreSQLDialect(), 5432))
    port = config.get("db_port", default_port)
    if type(port) not in (int, str) or not 0 < int(port) <= 65535:
        raise ValueError("远程数据库端口无效。")
    return dialect, {
        "host": config.get("db_host", "localhost"), "port": int(port),
        "user": config["db_user"], "password": config["db_password"],
        "database": config.get("db_name", "touchfish_v5"),
    }


def _validate_bind_host(value, source):
    """校验监听地址"""
    import ipaddress
    if not isinstance(value, str) or not value.strip():
        raise ValueError("{} 必须是 IP 地址字符串。".format(source))
    text = value.strip()
    try:
        ipaddress.ip_address(text)
    except ValueError:
        raise ValueError(
            "{} = {!r} 不是合法的 IP 地址。"
            "常用取值：0.0.0.0（全网，默认）、127.0.0.1（仅本机/反代）、::（IPv6 全网）。".format(source, text)
        )
    return text


def _resolve_bind_host(config, config_path, override=None):
    current = config.get("bind_host")
    if not isinstance(current, str) or not current.strip():
        current = "0.0.0.0"
        try:
            update_json(config_path, lambda cfg: cfg.setdefault("bind_host", "0.0.0.0"))
            config["bind_host"] = current
            prt("已修复旧版配置为 bind_host=0.0.0.0！", "yellow")
        except Exception as exc:  # noqa: BLE001 - 迁移失败不应阻止启动
            prt("[WARN] bind_host 写入配置失败，本次按 0.0.0.0 启动: {}".format(exc), "yellow")
    host = _validate_bind_host(current, "bind_host")
    if override is not None:
        host = _validate_bind_host(override, "--bind")
    return host


def _ensure_message_sync_rate_limit(config, config_path):
    """温馨加入 sync API 独立限流"""
    limits = config.get("rate_limits")
    if not isinstance(limits, dict) or not limits or "/message/sync" in limits:
        return
    rule = {"requests": 600, "range": 60}
    try:
        update_json(config_path, lambda cfg: _set_message_sync_limit(cfg, rule))
        limits["/message/sync"] = rule
        prt("已修改服务器配置补充 /message/sync 默认限流配额更新（更新为 600/min）！", "yellow")
    except Exception as exc:  # noqa: BLE001 - 迁移失败不应阻止启动
        prt("[WARN] /message/sync 限流配额写入失败: {}".format(exc), "yellow")


def _set_message_sync_limit(cfg, rule):
    current = cfg.get("rate_limits")
    if isinstance(current, dict) and current:
        current.setdefault("/message/sync", rule)
    return cfg


def flask_thread():
    if USE_DEV_SERVER:
        FLASK_APP.run(host=BIND_HOST, port=PORT_API, debug=ENABLE_DEBUG, use_reloader=False, threaded=True)
    else:
        from waitress import serve as waitress_serve
        waitress_serve(FLASK_APP, host=BIND_HOST, port=PORT_API,
                       threads=WAITRESS_THREADS, connection_limit=WAITRESS_CONNECTION_LIMIT)

def tcp_thread():
    asyncio.run(INSTANT_CONTACT.main())

def main(args=None):
    global IMGCAPTCHA
    global FLASK_THREAD
    global INSTANT_CONTACT
    global PORT_API
    global PORT_TCP
    global PUB_KEY
    global BIND_HOST
    global HASHER
    global PRI_KEY
    global USER_CURSOR
    global FLASK_APP
    global ENABLE_DEBUG
    global ENABLE_WERKZEUG_LOG
    global USE_DEV_SERVER
    global WAITRESS_THREADS
    global WAITRESS_CONNECTION_LIMIT
    global FORUM_CURSOR
    global FILE_CURSOR
    global NOTIFICATION_CURSOR
    global GROUP_CURSOR
    global MESSAGES_CURSOR
    global JWT_KEY_STORE

    if args is None:
        args = parse_args([])

    normalize_working_directory()
    IMGCAPTCHA = ImageCaptcha()
    HASHER = PasswordHasher(
        time_cost=1,
        memory_cost=4096,
        parallelism=2,
        hash_len=24,
        salt_len=16
    )
    ENABLE_DEBUG = args.debug
    ENABLE_WERKZEUG_LOG = args.log
    USE_DEV_SERVER = args.dev_server
    WAITRESS_THREADS = args.waitress_threads
    WAITRESS_CONNECTION_LIMIT = args.waitress_connection_limit
    print(ASCII_LOGO)
    prt("欢迎来到 TouchFish V5 服务器！", "green")
    chosen = None
    server_lst = None
    cnt = 0
    try:
        with open("server_config.json", encoding="utf-8") as file:
            server_lst = json.load(file)
        if not isinstance(server_lst, dict):
            raise ValueError("server_config.json 必须包含服务器配置对象")
        cnt = len(server_lst.keys())
        for keys in server_lst.keys():
            print("[{}] API_PORT: {}, TCP_PORT : {}".format(keys, server_lst[keys][0], server_lst[keys][1]))
        print("[{}] 创建新的服务器".format(cnt))
    except FileNotFoundError as error:
        if args.use_config is not None:
            raise ValueError("配置 {} 不存在，请先创建服务器配置。".format(args.use_config)) from error
        prt("未找到初始服务器配置！", "red")
        create_new_server()
        chosen = -1
    
    if chosen is None:
        if args.create_new_config:
            create_new_server()
            chosen = -1
        elif args.use_config is not None:
            chosen = str(args.use_config)
            if chosen not in server_lst:
                raise ValueError("配置 {} 不存在，请检查 --use-config 参数。".format(chosen))
            PORT_API, PORT_TCP = server_lst[chosen]
        elif args.cli_mode:
            raise ValueError("命令行模式下请使用 --use-config 指定配置，或使用 --create-new-config 创建新配置。")

    if chosen is None:
        chosen = input("选择配置：")
        if chosen == str(cnt):
            create_new_server()
        else:
            PORT_API, PORT_TCP = server_lst[chosen]

    PORT_API = int(PORT_API)
    PORT_TCP = int(PORT_TCP)
    if not (0 <= PORT_API <= 65535 and 0 <= PORT_TCP <= 65535):
        prt("端口不符合要求！", "red")
        sys.exit(1)
    print("服务器在 PORT_API={}, PORT_TCP={} 上部署。".format(PORT_API, PORT_TCP))

    config_path = Path("res") / str(PORT_API) / "config.json"
    server_cfg = read_json(config_path)
    if not isinstance(server_cfg, dict):
        raise ValueError(f"{config_path} 必须包含服务器配置对象。")
    _ensure_message_sync_rate_limit(server_cfg, config_path)
    BIND_HOST = _resolve_bind_host(
        server_cfg, config_path, getattr(args, "bind_host", None)
    )
    print("API 监听地址：{}".format(BIND_HOST))
    dialect, db_dsn = _database_settings(server_cfg)

    ensure_storage_dirs(PORT_API)
    avatar.init(PORT_API)

    PUB_KEY = load_pub("res/{}/secret/pub.pem".format(PORT_API))
    PRI_KEY = load_pri("res/{}/secret/pri.pem".format(PORT_API))
    if PUB_KEY.public_numbers() != PRI_KEY.public_key().public_numbers():
        raise ValueError("请求信封公钥和私钥不匹配，请恢复匹配的密钥备份。")
    pub_pem = Path("res/{}/secret/pub.pem".format(PORT_API)).read_bytes()

    # JWT 签名密钥环
    # 构造时只建目录、不生成密钥
    JWT_KEY_STORE = jwt_keys.KeyStore(
        "res/{}/secret".format(PORT_API),
        rsa_key_size=jwt_keys.normalize_rsa_key_size(
            server_cfg.get("jwt_rsa_key_size", 2048)
        ),
    )

    if db_dsn is not None:
        USER_CURSOR = db.UserDb(HASHER, db_dsn, PORT_API, PORT_TCP, dialect=dialect)
        USER_CURSOR.create_user_table()
        USER_CURSOR.create_friend_table()
        FORUM_CURSOR = db.ForumDb(db_dsn, PORT_API, PORT_TCP, dialect=dialect)
        FORUM_CURSOR.create_forum_table()
        FILE_CURSOR = db.FileDb(db_dsn, PORT_API, dialect=dialect)
        FILE_CURSOR.create_file_db()
        STICKER_CURSOR = db.StickerDb(db_dsn, PORT_API, dialect=dialect)
        NOTIFICATION_CURSOR = db.NotificationsDb(db_dsn, PORT_API, dialect=dialect)
        MESSAGES_CURSOR = db.MessagesDb(db_dsn, PORT_API, dialect=dialect)
        GROUP_CURSOR = db.GroupDb(db_dsn, PORT_API, dialect=dialect)
        TICKETS_CURSOR = db.TicketsDb(db_dsn, PORT_API, dialect=dialect)
        PUNISHMENTS_CURSOR = db.PunishmentsDb(db_dsn, PORT_API, dialect=dialect)
    else:
        USER_CURSOR = db.UserDb(HASHER, "res/{}/db/user.db".format(PORT_API), PORT_API, PORT_TCP)
        USER_CURSOR.create_user_table()
        USER_CURSOR.create_friend_table()
        FORUM_CURSOR = db.ForumDb("res/{}/db/forum.db".format(PORT_API), PORT_API, PORT_TCP)
        FORUM_CURSOR.create_forum_table()
        FILE_CURSOR = db.FileDb("res/{}/file/file.db".format(PORT_API), PORT_API)
        FILE_CURSOR.create_file_db()
        STICKER_CURSOR = db.StickerDb("res/{}/db/sticker.db".format(PORT_API), PORT_API)
        NOTIFICATION_CURSOR = db.NotificationsDb("res/{}/db/notification.db".format(PORT_API), PORT_API)
        MESSAGES_CURSOR = db.MessagesDb("res/{}/db/messages.db".format(PORT_API), PORT_API)
        GROUP_CURSOR = db.GroupDb("res/{}/db/group.db".format(PORT_API), PORT_API)
        TICKETS_CURSOR = db.TicketsDb("res/{}/db/ticket.db".format(PORT_API), PORT_API)
        PUNISHMENTS_CURSOR = db.PunishmentsDb(
            "res/{}/db/punishment.db".format(PORT_API), PORT_API
        )
    if db_dsn is not None and USER_CURSOR.count_users() == 0:
        prt("外部数据库中尚无用户，请创建 root 账户。", "yellow")
        _create_initial_root(USER_CURSOR)
        prt("root 账户已就绪。", "green")

    FILE_CURSOR.reconcile_references(
        MESSAGES_CURSOR.get_file_reference_rows() +
        FORUM_CURSOR.get_file_reference_rows(),
        # Ignore recent references that may still belong to an in-flight write.
        stale_message_reference_cutoff=time.time() - 3600,
    )
    # 回填旧数据
    try:
        backfilled = FILE_CURSOR.backfill_missing_sizes()
        if backfilled > 0:
            prt("已回填 {} 条旧文件的存储大小记录。".format(backfilled), "yellow")
    except Exception as e:
        prt("[WARN] 文件大小回填失败: {}".format(e), "yellow")
    def file_auto_collecter():
        last_config_read = 0.0
        expiry = 72
        ref_expiry = -1
        config_ttl = 300
        last_oss_cleanup = 0.0
        while True:
            try:
                now = time.time()
                if now - last_config_read > config_ttl:
                    with open("res/{}/config.json".format(PORT_API), "r", encoding="utf-8") as handle:
                        cfg = json.load(handle)
                    expiry = cfg.get("file_last_time", 72)
                    ref_expiry = cfg.get("file_ref_last_time", -1)
                    last_config_read = now
                collect_expired(PORT_API, STICKER_CURSOR, FILE_CURSOR, expiry, ref_expiry)
                # 清理 OSS2 模式下载遗留的 .oss_ 临时文件、超时分块任务与无主缩略图（每 10 分钟一次）
                if now - last_oss_cleanup > 600:
                    import oss_store
                    oss_store.cleanup_temp_files(PORT_API, "file")
                    oss_store.cleanup_temp_files(PORT_API, "sticker")
                    sweep_stale_chunk_uploads(PORT_API, FILE_CURSOR)
                    sweep_orphan_media(PORT_API, FILE_CURSOR)
                    last_oss_cleanup = now
            except Exception as error:
                print("[WARN] 文件回收失败: {}".format(error))
            time.sleep(60)
    threading.Thread(target=file_auto_collecter, name="tfv5-file-gc", daemon=True).start()
    INSTANT_CONTACT = InstantConnect(
        PORT_API, PORT_TCP, NOTIFICATION_CURSOR, USER_CURSOR,
        MESSAGES_CURSOR, GROUP_CURSOR, FILE_CURSOR,
        jwt_key_store=JWT_KEY_STORE,
        # WS 是发消息主路径，禁言/封禁必须在这里也查得到
        punishments_cursor=PUNISHMENTS_CURSOR,
    )

    # 媒体推送
    media_push_buffer = {}
    media_push_lock = threading.Lock()
    media_push_timer = [None]
    MEDIA_PUSH_WINDOW = 0.5
    MEDIA_PUSH_BATCH_LIMIT = 50
    MEDIA_PUSH_GROUP_ONLINE_LIMIT = 100

    def _media_push_recipients(hashes):
        """所有者 + 引用该文件的会话在线成员（不过可能会因为计算量过“小”而 downgrade 到 gpt-4o）"""
        recipients = set()
        try:
            for (owner_uid,) in FILE_CURSOR.query(
                    "SELECT uid FROM file_uploaders WHERE hash = ?", (hashes,)):
                recipients.add(int(owner_uid))
        except Exception:
            pass
        try:
            refs = FILE_CURSOR.query(
                "SELECT source_id FROM file_references WHERE hash = ? AND source_type = 'message'",
                (hashes,))
        except Exception:
            refs = []
        groups = set()
        for (source_id,) in refs:
            try:
                message = MESSAGES_CURSOR.get_message(int(source_id))
            except Exception:
                continue
            if message is None or message.get("deleted"):
                continue
            if message.get("group_id"):
                groups.add(int(message["group_id"]))
            elif message.get("receiver_uid"):
                recipients.add(int(message["receiver_uid"]))
        for gid in groups:
            try:
                members = GROUP_CURSOR.get_member_uids(gid) or []
            except Exception:
                continue
            online = INSTANT_CONTACT.filter_online(members)
            if len(online) > MEDIA_PUSH_GROUP_ONLINE_LIMIT:
                continue
            recipients.update(online)
        return INSTANT_CONTACT.filter_online(recipients)

    def _flush_media_pushes():
        with media_push_lock:
            pending = media_push_buffer.copy()
            media_push_buffer.clear()
            media_push_timer[0] = None
        for uid, items in pending.items():
            try:
                INSTANT_CONTACT.push_raw(uid, {"type": "FILE.MEDIA_READY", "items": list(items.values())})
            except Exception:
                pass

    def _media_ready_notifier(port_api, hashes):
        """生成完成回调并入缓冲并延迟下发。"""
        try:
            media = FILE_CURSOR.get_media(hashes)
        except Exception:
            return
        if media is None or media["status"] != "done":
            return
        item = {
            "hash": hashes,
            "width": media["width"],
            "height": media["height"],
            "blurhash": media["blurhash"],
            "has_thumb": media["thumb_size"] is not None or media["thumb_is_original"],
            "thumb_url": "/file/get_thumbnail/{}".format(hashes),
        }
        recipients = _media_push_recipients(hashes)
        if not recipients:
            return
        flush_now = False
        with media_push_lock:
            for uid in recipients:
                bucket = media_push_buffer.setdefault(uid, {})
                bucket[hashes] = item
                if len(bucket) >= MEDIA_PUSH_BATCH_LIMIT:
                    flush_now = True
            if media_push_timer[0] is None and not flush_now:
                timer = threading.Timer(MEDIA_PUSH_WINDOW, _flush_media_pushes)
                timer.daemon = True
                media_push_timer[0] = timer
                timer.start()
        if flush_now:
            _flush_media_pushes()

    try:
        cfg_path = "res/{}/config.json".format(PORT_API)
        with open(cfg_path, "r", encoding="utf-8") as handle:
            media_cfg = json.load(handle)
        if media_cfg.get("media_features", True) and "media_features_since" not in media_cfg:
            update_json(cfg_path, lambda current: current.setdefault("media_features_since", time.time()))
            prt("已记录媒体功能启用时间：存量文件不参与自动补齐。", "green")
    except Exception as e:
        prt("[WARN] 媒体功能时间戳写入失败: {}".format(e), "yellow")
    set_media_notifier(_media_ready_notifier)
    start_media_worker(PORT_API, FILE_CURSOR)

    FLASK_APP = web.main(
        PORT_API, PORT_TCP, pub_pem, PRI_KEY, IMGCAPTCHA, USER_CURSOR, FORUM_CURSOR,
        FILE_CURSOR, NOTIFICATION_CURSOR, MESSAGES_CURSOR, GROUP_CURSOR,
        INSTANT_CONTACT, STICKER_CURSOR,
        tickets_cursor=TICKETS_CURSOR, punishments_cursor=PUNISHMENTS_CURSOR,
        jwt_key_store=JWT_KEY_STORE,
    )
    emit_proxy_security_warnings(server_cfg, BIND_HOST, lambda msg: prt(msg, "yellow"))
    start_api = args.start_api
    if not args.cli_mode:
        prt("注意：生产环境内不适合显式启动 api 服务器！", "yellow")
        stat = input("是否直接显式启动 api 服务器？[y/N]:")
        start_api = (stat == 'Y' or stat == 'y')

    if start_api:
        if USE_DEV_SERVER:
            prt("使用 Flask 开发服务器（仅适用于调试）", "yellow")
            log = logging.getLogger("werkzeug")
            log.disabled = not ENABLE_WERKZEUG_LOG
        else:
            prt("使用内置高性能 waitress 服务器", "green")
        FLASK_THREAD = threading.Thread(target=flask_thread, name="tfv5-api-server")
    print("启动 TCP 服务器")


if __name__ == '__main__':
    try:
        main(parse_args())
        if FLASK_THREAD:
            FLASK_THREAD.start()
        if INSTANT_CONTACT:
            # TCP_THREAD = threading.Thread(target=tcp_thread, name="tfv5-tcp-server")
            # TCP_THREAD.start()
            asyncio.run(INSTANT_CONTACT.main())
    except Exception as e:
        for name in ('FILE_CURSOR', 'USER_CURSOR', 'FORUM_CURSOR', 'GROUP_CURSOR',
                      'NOTIFICATION_CURSOR', 'MESSAGES_CURSOR'):
            obj = globals().get(name)
            if obj is not None:
                try: obj.conn.close()
                except Exception: pass
        prt(e, "red")
        prt("运行或操作错误，程序终止", "red")
        raise SystemExit(1)
