import ipaddress
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from argon2 import PasswordHasher

import crypto
from db.user import UserDb
from proxy_trust import (
    emit_proxy_security_warnings,
    is_plaintext_allowed,
    parse_trusted_proxy_cidrs,
    resolve_forwarded_ip,
)
import web


def _make_test_app(tmp_path: Path, cfg_override: dict):
    port = 17901
    res_dir = tmp_path / "res" / str(port)
    (res_dir / "secret").mkdir(parents=True)
    (res_dir / "db").mkdir(parents=True)
    (res_dir / "forum").mkdir(parents=True)
    (res_dir / "sticker").mkdir(parents=True)
    (res_dir / "file").mkdir(parents=True)

    _, _, pri_pem, pub_pem, _ = crypto.generate_rsa_keys()
    pri_key = crypto.load_pri(str(res_dir / "secret" / "pri.pem")) if False else None
    (res_dir / "secret" / "pri.pem").write_bytes(pri_pem)
    (res_dir / "secret" / "pub.pem").write_bytes(pub_pem)
    pri_key = crypto.load_pri(str(res_dir / "secret" / "pri.pem"))
    pub_key = crypto.load_pub(str(res_dir / "secret" / "pub.pem"))

    cfg = {
        "server_name": "Test",
        "port_api": str(port),
        "port_tcp": str(port + 1),
        "reverse_proxy_enabled": False,
        "proxy_count": 1,
        "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
        "transport_encryption_mode": "required",
        "plaintext_shared_secret": "",
        "rate_limits": {},
    }
    cfg.update(cfg_override)
    (res_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    hasher = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, hash_len=16, salt_len=16)
    udb = UserDb(hasher, str(res_dir / "db" / "user.db"), port, port + 1)
    udb.create_user_table()
    udb.create_friend_table()
    udb.user_create("alice", "Password123!", 1000.0)

    instant = MagicMock()
    app = web.main(
        port, port + 1, pub_pem, pri_key, MagicMock(),
        udb, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(),
        instant, MagicMock(),
    )
    return app, pub_key, udb


def test_proxy_trust_xff_spoofing_and_short_list_fallback():
    nets = parse_trusted_proxy_cidrs("10.0.0.0/8,127.0.0.1/32")
    # Untrusted peer CANNOT spoof X-Forwarded-For
    assert resolve_forwarded_ip(
        "203.0.113.5", "198.51.100.1",
        reverse_proxy_enabled=True, proxy_count=1, trusted_networks=nets,
    ) == "203.0.113.5"
    # Trusted peer with valid XFF resolves properly
    assert resolve_forwarded_ip(
        "10.0.0.2", "198.51.100.9, 10.0.0.5",
        reverse_proxy_enabled=True, proxy_count=2, trusted_networks=nets,
    ) == "198.51.100.9"
    # Fewer XFF entries than proxy_count safely falls back to peer_ip (no IndexError)
    assert resolve_forwarded_ip(
        "10.0.0.2", "198.51.100.9",
        reverse_proxy_enabled=True, proxy_count=3, trusted_networks=nets,
    ) == "10.0.0.2"


def test_plaintext_allowed_requires_optional_trusted_cidr_and_secret_for_non_loopback():
    # required mode rejects even loopback
    assert not is_plaintext_allowed("127.0.0.1", {}, {"transport_encryption_mode": "required"})
    # optional + loopback without secret is allowed
    assert is_plaintext_allowed("127.0.0.1", {}, {
        "transport_encryption_mode": "optional",
        "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
    })
    # optional + untrusted direct IP rejected
    assert not is_plaintext_allowed("203.0.113.8", {}, {
        "transport_encryption_mode": "optional",
        "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
    })
    # Non-loopback CIDR WITHOUT plaintext_shared_secret MUST be rejected (Condition 5)
    assert not is_plaintext_allowed("172.18.0.2", {}, {
        "transport_encryption_mode": "optional",
        "trusted_proxy_cidrs": "172.18.0.0/16",
        "plaintext_shared_secret": "",
    })
    # Non-loopback CIDR WITH matching secret is accepted; wrong secret rejected
    cfg_secret = {
        "transport_encryption_mode": "optional",
        "trusted_proxy_cidrs": "172.18.0.0/16",
        "plaintext_shared_secret": "s3cr3t",
    }
    assert is_plaintext_allowed("172.18.0.2", {"X-TF-Plaintext-Secret": "s3cr3t"}, cfg_secret)
    assert not is_plaintext_allowed("172.18.0.2", {"X-TF-Plaintext-Secret": "wrong"}, cfg_secret)


def test_http_plaintext_offload_and_untrusted_rejection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app, _, udb = _make_test_app(tmp_path, {"transport_encryption_mode": "optional"})
    try:
        client = app.test_client()
        # Trusted loopback with X-TF-Plaintext: 1 succeeds
        resp = client.post(
            "/auth/login",
            json={"uid": 0, "password": "Password123!", "jwt": True},
            headers={"X-TF-Plaintext": "1"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert resp.status_code == 200
        assert resp.headers.get("X-TF-Plaintext") == "1"
        assert "token" in resp.get_json()

        # Untrusted direct client IP with X-TF-Plaintext: 1 MUST NOT be treated as plaintext
        resp_untrusted = client.post(
            "/auth/login",
            json={"uid": 0, "password": "Password123!", "jwt": True},
            headers={"X-TF-Plaintext": "1", "X-Forwarded-For": "127.0.0.1"},
            environ_base={"REMOTE_ADDR": "203.0.113.50"},
        )
        assert resp_untrusted.data == b"Wrong Requests!"
    finally:
        udb.conn.close()


def test_http_required_mode_rejects_plaintext_header(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app, _, udb = _make_test_app(tmp_path, {"transport_encryption_mode": "required"})
    try:
        client = app.test_client()
        resp = client.post(
            "/auth/login",
            json={"uid": 0, "password": "Password123!"},
            headers={"X-TF-Plaintext": "1"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert resp.data == b"Wrong Requests!"
    finally:
        udb.conn.close()


def test_proxy_security_warnings_for_loopback_and_wildcard():
    warnings = []
    emit_proxy_security_warnings({
        "reverse_proxy_enabled": True,
        "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
        "transport_encryption_mode": "required",
    }, "127.0.0.1", warnings.append)
    assert any("仅包含回环地址" in w for w in warnings)

    warnings.clear()
    emit_proxy_security_warnings({
        "reverse_proxy_enabled": True,
        "trusted_proxy_cidrs": "0.0.0.0/0",
        "transport_encryption_mode": "optional",
    }, "0.0.0.0", warnings.append)
    assert any("0.0.0.0/0" in w for w in warnings)
    assert any("plaintext_shared_secret" in w for w in warnings)
