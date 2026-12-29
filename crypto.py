from __future__ import annotations
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from argon2.exceptions import VerifyMismatchError
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, NoEncryption, PrivateFormat
import hashlib  
import base64
import os
import json
import functools
import sqlite3
import time
from contextlib import closing
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from flask import make_response, request
from json_store import restrict_private_file
from error_codes import legacy_failure_body, normalize_error

def load_pri(path : str):
    """
    返回私钥对象
    """
    with open(path, "rb") as key_file:
        restrict_private_file(key_file)
        private_key = serialization.load_pem_private_key(
            key_file.read(),
            password=None,
            backend=default_backend()
        )
    return private_key

def load_pub(path : str):
    """
    返回公钥对象
    """
    with open(path, "rb") as key_file:
        public_key = serialization.load_pem_public_key(
            key_file.read(),
            backend=default_backend()
        )
    
    return public_key

_HTTP_PREFIX = b'TFHTTP2:'
_WINDOW = 300


def _claim_request(db_path, key, timestamp):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        now = int(time.time())
        if abs(now - timestamp) > _WINDOW:
            raise ValueError('Invalid envelope')
        db.execute('CREATE TABLE IF NOT EXISTS seen (id BLOB PRIMARY KEY, expires INTEGER NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS expiry ON seen(expires)')
        db.execute('DELETE FROM seen WHERE expires < ?', (now,))
        inserted = db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?)',
                              (hashlib.sha256(key).digest(), timestamp + _WINDOW))
        if not inserted.rowcount:
            raise ValueError('Invalid envelope')


def open_http(data, pri, db_path):
    if 'v' not in data:
        key, _, content = deal_req_data(data, pri)
        return key, content, False
    if type(data['v']) is not int or data['v'] != 2 or type(data.get('ts')) is not int:
        raise ValueError('Invalid envelope')
    timestamp = data['ts']
    wrapped = decrypt(pri, base64.b64decode(data['key'], validate=True))
    if len(wrapped) != len(_HTTP_PREFIX) + 32 or not wrapped.startswith(_HTTP_PREFIX):
        raise ValueError('Invalid envelope')
    key = wrapped[len(_HTTP_PREFIX):]
    iv = base64.b64decode(data['iv'], validate=True)
    if len(iv) != 12 or iv[0] >= 128:
        raise ValueError('Invalid envelope')
    aad = f'TFHTTP2:{request.method}:{request.path}:{timestamp}'.encode()
    ciphertext = base64.b64decode(data['content'], validate=True)
    content = json.loads(AESGCM(key).decrypt(iv, ciphertext, aad))
    if not isinstance(content, dict):
        raise ValueError('Invalid envelope')
    _claim_request(db_path, key, timestamp)
    return key, content, True


def seal_http(payload, key, v2, status):
    if v2:
        iv = bytearray(os.urandom(12))
        iv[0] |= 128  # disjoint from client nonces
        ciphertext = AESGCM(key).encrypt(bytes(iv), payload, f'TFHTTP2:response:{status}'.encode())
    else:
        iv, ciphertext = aes_encrypt(payload, key)
    body = {'iv': base64.b64encode(iv).decode(), 'content': base64.b64encode(ciphertext).decode()}
    if v2:
        body['v'] = 2
    return body


def return_app_route(app, pri, auth_resolver=None, feature_checker=None, plaintext_checker=None,
                     replay_db='http_replay.sqlite3'):
    """
    app 是一个 flask 对象
    这个装饰器的目的是为了重载 app.route 方法，使其默认支持加密
    两个参数 app 和 key，key 是 cryptography 私钥对象

    auth_resolver: 可选的身份解析回调，签名 resolver(content) -> (ok, result)
        ok=True: result = (identity dict, legacy bool)，identity 至少包含 uid
        ok=False: result = 错误响应（dict 或 str）

    feature_checker: 可选的功能开关回调，签名 checker(path_tuple) -> bool。
        路由可用 @api(path, feature=("forum",)) 声明所属功能；关闭时直接
        返回 {"error": "feature_disabled_<path>"}
    """
    def res(*args, feature=None, resolve_identity=True, **kwargs):
        """
        和 @app.route 一样，传入 path 与 methods
        """
        def decorator(func):
            @functools.wraps(func)
            def wrapper(*wrapper_args, **wrapper_kwargs):
                req_data = request.get_json(cache=False)
                is_plaintext = (
                    plaintext_checker is not None
                    and request.headers.get("X-TF-Plaintext") == "1"
                    and plaintext_checker(request)
                )
                try:
                    if is_plaintext:
                        if not isinstance(req_data, dict):
                            raise ValueError("Expected a request object")
                        aes_key = None
                        content = req_data
                    else:
                        try:
                            aes_key, content, v2 = open_http(req_data, pri, replay_db)
                        except sqlite3.Error:
                            app.logger.error('HTTP replay store unavailable')
                            return 'Service unavailable', 503
                        except Exception:
                            if isinstance(req_data, dict) and 'v' in req_data:
                                return 'Invalid envelope', 400
                            raise
                    del req_data
                    detailed = content.get("detail_error") is True
                    if (feature is not None and feature_checker is not None
                            and not feature_checker(feature)):
                        ret = {"error": "feature_disabled_" + "_".join(feature)}
                    elif resolve_identity and auth_resolver is not None:
                        ok, identity = auth_resolver(content)
                        if not ok:
                            ret = identity
                        else:
                            if identity is not None:
                                content["uid"] = identity["uid"]
                                content.setdefault("password", "")
                            ret = func(content, *wrapper_args, **wrapper_kwargs)
                    else:
                        ret = func(content, *wrapper_args, **wrapper_kwargs)
                    ret_status = 200
                    if isinstance(ret, tuple) and len(ret) == 2 and isinstance(ret[1], int):
                        ret, tuple_status = ret
                        if detailed:
                            ret_status = tuple_status
                    if isinstance(ret, str) and not ret.lstrip().startswith("["):
                        try:
                            ret = json.loads(ret)
                        except (TypeError, json.JSONDecodeError):
                            pass
                    ret, normalized_status = normalize_error(ret, detailed)
                    if detailed:
                        ret_status = normalized_status
                    else:
                        ret = legacy_failure_body(ret)
                    if not isinstance(ret, str):
                        ret = json.dumps(ret, ensure_ascii=False, separators=(",", ":"))
                    if is_plaintext:
                        resp = make_response(ret, ret_status)
                        resp.mimetype = "application/json"
                        resp.headers["X-TF-Plaintext"] = "1"
                        return resp
                    payload = ret.encode("utf-8", errors="backslashreplace")
                    return seal_http(payload, aes_key, v2, ret_status), ret_status
                except Exception as error:
                    # Handler exceptions may include credentials or decoded user input.
                    app.logger.debug("Encrypted request failed (%s)", type(error).__name__)
                    return "Wrong Requests!"

            return app.route(*args, **kwargs)(wrapper)

        return decorator

    return res


def deal_req_data(data : dict, pri):
    """
    data 是所传数据，pri 是加密的
    """
    encrypted_key = base64.b64decode(data["key"])
    iv = base64.b64decode(data["iv"])
    if len(iv) != 16 or len(encrypted_key) != (pri.key_size + 7) // 8:
        raise ValueError("Invalid request envelope")
    ciphertext = base64.b64decode(data["content"])
    if not ciphertext or len(ciphertext) % 16:
        raise ValueError("Invalid request envelope")
    key = decrypt(pri, encrypted_key)
    content = json.loads(aes_decrypt(iv, ciphertext, key))
    if not isinstance(content, dict):
        raise ValueError("Expected a request object")
    return key, iv, content


def sha256(data : str | bytes) -> str:
    if isinstance(data, str):
        data = bytes(data, encoding="utf-8")

    sha256_hash = hashlib.sha256()
    sha256_hash.update(data)

    return sha256_hash.hexdigest()

def aes_encrypt(plain : str | bytes, key : bytes) -> bytes:
    if isinstance(plain, str):
        plain = bytes(plain, encoding="utf-8")
    iv = os.urandom(16)
    cipher = Cipher(
        algorithms.AES(key),
        modes.CBC(iv),
        backend=default_backend()
    )
    padder = sym_padding.PKCS7(128).padder()
    padded_data = padder.update(plain) + padder.finalize()

    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded_data) + encryptor.finalize()
    return iv, ciphertext

def aes_decrypt(iv : bytes, ciphertext : str | bytes, key : bytes) -> bytes:
    if isinstance(ciphertext, str):
        ciphertext = bytes(ciphertext, encoding="utf-8")
    cipher = Cipher(
        algorithms.AES(key),
        modes.CBC(iv),
        backend=default_backend()
    )

    decryptor = cipher.decryptor()
    padded_plain = decryptor.update(ciphertext) + decryptor.finalize()

    unpadder = sym_padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded_plain) + unpadder.finalize()

    return plaintext

def generate_aes_key():
    return os.urandom(32)

def generate_rsa_keys() -> tuple:
    """
    返回格式：(pri_key, pub_key, pub_pem, pri_pem, hash of pub_pem)
    """
    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048
    )

    public_key = private_key.public_key()
    public_pem = public_key.public_bytes(
        encoding=Encoding.PEM,
        format=PublicFormat.SubjectPublicKeyInfo
    )
    private_pem = private_key.private_bytes(
        encoding=Encoding.PEM,
        format=PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=NoEncryption()
    )
    return private_key, public_key, private_pem, public_pem, sha256(public_pem)

def decrypt(pri, secret : str | bytes) -> bytes:
    if isinstance(secret, str):
        secret = bytes(secret, encoding='utf-8') 
    plain = pri.decrypt(
        secret,
        padding.OAEP(
            mgf = padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label = None
        )
    ) 
    return plain

def encrypt(pub, plain : str | bytes) -> bytes:
    if isinstance(plain, str):
        plain = bytes(plain, encoding='utf-8')
    secret = pub.encrypt(
        plain,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None
        )
    )
    return secret

def pwd_verify(hasher, hash_str : str, pwd : str):
    try:
        if hasher.verify(hash_str, pwd):
            return True
    except VerifyMismatchError:
        return False
    return False
