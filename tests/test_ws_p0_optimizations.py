import asyncio
import base64
import contextlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from argon2 import PasswordHasher
import websockets
from websockets.exceptions import ConnectionClosed

import crypto
import jwt_tool
from channel import InstantConnect
from db.group import GroupDb
from db.messages import MessagesDb
from db.punishments import PunishmentsDb
from db.user import UserDb


def _encrypted(message, key):
    iv, data = crypto.aes_encrypt(json.dumps(message), key)
    return json.dumps({
        "iv": base64.b64encode(iv).decode(),
        "content": base64.b64encode(data).decode(),
    })


async def _recv_encrypted(ws, key):
    env = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
    return json.loads(
        crypto.aes_decrypt(
            base64.b64decode(env["iv"]),
            base64.b64decode(env["content"]),
            key,
        )
    )


async def _recv_plain(ws, *, skip_presence=False):
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
        if skip_presence and frame.get("type") == "presence.update":
            continue
        return frame


def _make_channel_with_dbs(tmp_dir, cfg_dict, *, hasher=None, jwt_secret="test-secret-0123456789abcdef"):
    port = 18901
    res_dir = Path(tmp_dir) / "res" / str(port)
    (res_dir / "db").mkdir(parents=True, exist_ok=True)
    res_dir.joinpath("config.json").write_text(json.dumps(cfg_dict), encoding="utf-8")

    pri_key, pub_key, *_ = crypto.generate_rsa_keys()
    if hasher is None:
        hasher = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, hash_len=16, salt_len=16)
    udb = UserDb(hasher, str(res_dir / "db" / "user.db"), port, port + 1)
    udb.create_user_table()
    udb.create_friend_table()
    gdb = GroupDb(str(res_dir / "db" / "group.db"), port, config_reader=lambda: cfg_dict)
    mdb = MessagesDb(str(res_dir / "db" / "messages.db"), port)
    pdb = PunishmentsDb(str(res_dir / "db" / "punishments.db"), port)

    old_cwd = os.getcwd()
    os.chdir(tmp_dir)
    try:
        with (patch("channel.crypto.load_pri", return_value=pri_key),
              patch.object(InstantConnect, "_start_cleanup_thread")):
            ic = InstantConnect(
                port, port + 1, Mock(), udb, mdb, gdb,
                file_cursor=None, jwt_secret=jwt_secret, jwt_key_store=None,
                punishments_cursor=pdb,
            )
    finally:
        os.chdir(old_cwd)
    return ic, udb, gdb, mdb, pdb, pub_key, res_dir


def _close_dbs(*dbs):
    for db_obj in dbs:
        if hasattr(db_obj, "close_all"):
            db_obj.close_all()
        elif hasattr(db_obj, "close"):
            db_obj.close()


class WsP0OptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_transport_trust_boundaries_and_roundtrip(self):
        cfg = {
            "transport_encryption_mode": "required",
            "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
            "ws_auth_rate_limit": 0,
            "ws_msg_rate_limit": 0,
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ic, udb, gdb, mdb, pdb, pub_key, res_dir = _make_channel_with_dbs(tmp, cfg)
            try:
                assert udb.user_create("alice1", "Pass1234!", 1000.0)
                assert udb.user_create("bob123", "Pass1234!", 1000.0)
                u1, u2 = 0, 1
                udb.ensure_friend(u1, u2)
                ic.loop = asyncio.get_running_loop()

                async with websockets.serve(ic.handler, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]

                    # 1. Required mode rejects REQ.PLAIN_TRANSPORT even on loopback
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                        await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                        with self.assertRaises(ConnectionClosed):
                            await asyncio.wait_for(ws.recv(), timeout=2)

                    # 2. Switch to optional with non-loopback CIDR + shared secret -> missing/wrong secret rejected, right secret accepted
                    cfg["transport_encryption_mode"] = "optional"
                    cfg["trusted_proxy_cidrs"] = "127.0.0.1/32,10.0.0.0/8"
                    cfg["plaintext_shared_secret"] = "s3cr3t-hdr"
                    res_dir.joinpath("config.json").write_text(json.dumps(cfg), encoding="utf-8")
                    old_cwd = os.getcwd()
                    os.chdir(tmp)
                    try:
                        self.assertTrue(ic.refresh_config())
                    finally:
                        os.chdir(old_cwd)

                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_bad:
                        await ws_bad.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                        with self.assertRaises(ConnectionClosed):
                            await asyncio.wait_for(ws_bad.recv(), timeout=2)

                    async with websockets.connect(
                        f"ws://127.0.0.1:{port}",
                        additional_headers={"X-TF-Plaintext-Secret": "wrong"},
                    ) as ws_wrong:
                        await ws_wrong.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                        with self.assertRaises(ConnectionClosed):
                            await asyncio.wait_for(ws_wrong.recv(), timeout=2)

                    # 3. Plaintext roundtrip succeeds with matching shared secret (or loopback-only without secret)
                    async with websockets.connect(
                        f"ws://127.0.0.1:{port}",
                        additional_headers={"X-TF-Plaintext-Secret": "s3cr3t-hdr"},
                    ) as ws1, websockets.connect(
                        f"ws://127.0.0.1:{port}",
                        additional_headers={"X-TF-Plaintext-Secret": "s3cr3t-hdr"},
                    ) as ws2:
                        for ws, uid in ((ws1, u1), (ws2, u2)):
                            await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                            await ws.send(json.dumps({"type": "AUTH.LOGIN", "uid": str(uid), "password": "Pass1234!"}))
                            resp = await _recv_plain(ws)
                            self.assertEqual(resp["type"], "AUTH.LOGIN_SUCCEEDED")

                        await ws1.send(json.dumps({
                            "type": "message.plain",
                            "client_mid": "p-1",
                            "content": {"send_to": f"U{u2}", "plain": "hello plain"},
                        }))
                        ack = await _recv_plain(ws1, skip_presence=True)
                        self.assertEqual(ack["type"], "message.ack")
                        self.assertEqual(ack["status"], "sent")
                        self.assertEqual(ack["client_mid"], "p-1")

                        notif1 = await _recv_plain(ws1, skip_presence=True)
                        notif2 = await _recv_plain(ws2, skip_presence=True)
                        self.assertEqual(notif1["type"], "MESSAGE.NEW")
                        self.assertEqual(notif2["type"], "MESSAGE.NEW")
                        self.assertEqual(notif2["message"]["content"], "hello plain")
            finally:
                _close_dbs(mdb, gdb, udb, pdb)

    async def test_hot_reload_optional_to_required_closes_plain_sockets_keeps_encrypted(self):
        cfg = {
            "transport_encryption_mode": "optional",
            "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
            "ws_auth_rate_limit": 0,
            "ws_msg_rate_limit": 0,
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ic, udb, gdb, mdb, pdb, pub_key, res_dir = _make_channel_with_dbs(tmp, cfg)
            try:
                assert udb.user_create("alice1", "Pass1234!", 1000.0)
                assert udb.user_create("bob123", "Pass1234!", 1000.0)
                u1, u2 = 0, 1
                ic.loop = asyncio.get_running_loop()

                async with websockets.serve(ic.handler, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]

                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_plain, \
                            websockets.connect(f"ws://127.0.0.1:{port}") as ws_enc:
                        await ws_plain.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                        await ws_plain.send(json.dumps({"type": "AUTH.LOGIN", "uid": str(u1), "password": "Pass1234!"}))
                        self.assertEqual((await _recv_plain(ws_plain))["type"], "AUTH.LOGIN_SUCCEEDED")

                        aes_key = crypto.generate_aes_key()
                        await ws_enc.send(json.dumps({
                            "type": "REQ.UPDATE_AES_KEY",
                            "aes_key": base64.b64encode(crypto.encrypt(pub_key, aes_key)).decode(),
                        }))
                        await ws_enc.send(_encrypted({"type": "AUTH.LOGIN", "uid": str(u2), "password": "Pass1234!"}, aes_key))
                        self.assertEqual((await _recv_encrypted(ws_enc, aes_key))["type"], "AUTH.LOGIN_SUCCEEDED")

                        # Hot-reload optional -> required
                        cfg["transport_encryption_mode"] = "required"
                        res_dir.joinpath("config.json").write_text(json.dumps(cfg), encoding="utf-8")
                        old_cwd = os.getcwd()
                        os.chdir(tmp)
                        try:
                            self.assertTrue(ic.refresh_config())
                        finally:
                            os.chdir(old_cwd)

                        # Plaintext WS must be closed with code 1008
                        with self.assertRaises(ConnectionClosed) as ctx:
                            await asyncio.wait_for(ws_plain.recv(), timeout=2)
                        self.assertEqual(ctx.exception.rcvd.code, 1008)

                        # Encrypted WS stays alive and responds to PING
                        await ws_enc.send(_encrypted({"type": "PING"}, aes_key))
                        self.assertEqual(await _recv_encrypted(ws_enc, aes_key), {"type": "PONG"})
            finally:
                _close_dbs(mdb, gdb, udb, pdb)

    async def test_resolve_client_ip_and_untrusted_plain_rejection(self):
        cfg = {
            "reverse_proxy_enabled": True,
            "proxy_count": 2,
            "trusted_proxy_cidrs": "10.0.0.0/8",
            "transport_encryption_mode": "optional",
            "plaintext_shared_secret": "s3cr3t",
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ic, udb, gdb, mdb, pdb, _pub, _res = _make_channel_with_dbs(tmp, cfg)
            try:
                # Untrusted peer spoofing XFF -> ignored, peer returned
                ws_untrusted = SimpleNamespace(
                    remote_address=("203.0.113.50", 5555),
                    request=SimpleNamespace(headers={"X-Forwarded-For": "198.51.100.1, 10.0.0.2"}),
                )
                self.assertEqual(ic._resolve_client_ip(ws_untrusted), "203.0.113.50")

                # Trusted peer with valid proxy_count chain -> strips right-most hops
                ws_trusted = SimpleNamespace(
                    remote_address=("10.1.2.3", 5555),
                    request=SimpleNamespace(headers={"X-Forwarded-For": "198.51.100.7, 10.0.0.5"}),
                )
                self.assertEqual(ic._resolve_client_ip(ws_trusted), "198.51.100.7")

                # Short XFF (< proxy_count) -> safe fallback without IndexError
                ws_short = SimpleNamespace(
                    remote_address=("10.1.2.3", 5555),
                    request=SimpleNamespace(headers={"X-Forwarded-For": "198.51.100.7"}),
                )
                self.assertEqual(ic._resolve_client_ip(ws_short), "10.1.2.3")

                # Untrusted peer sending REQ.PLAIN_TRANSPORT directly -> rejected
                ic.loop = asyncio.get_running_loop()
                async with websockets.serve(ic.handler, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]
                    # 127.0.0.1 is NOT in trusted_proxy_cidrs ("10.0.0.0/8")
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                        await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                        with self.assertRaises(ConnectionClosed):
                            await asyncio.wait_for(ws.recv(), timeout=2)
                    self.assertGreaterEqual(ic.metrics_snapshot().get("plain_rejected", 0), 1)
            finally:
                _close_dbs(mdb, gdb, udb, pdb)

    async def test_fail_bucket_nat_isolation_and_spoof_resistance(self):
        secret = "unit-test-jwt-secret-0123456789abcdef"
        cfg = {
            "transport_encryption_mode": "optional",
            "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
            "ws_auth_rate_limit": 0,
            "ws_auth_fail_rate_limit": 10,
            "ws_auth_anon_fail_rate_limit": 30,
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ic, udb, gdb, mdb, pdb, _pub, _res = _make_channel_with_dbs(tmp, cfg, jwt_secret=secret)
            try:
                assert udb.user_create("user_a", "Pass1234!", 1000.0)
                assert udb.user_create("user_b", "Pass1234!", 1000.0)
                u_a, u_b = 0, 1

                # Create a cryptographically valid local token for u_a whose session is revoked/missing in DB
                revoked_token_a, _ = jwt_tool.issue_token(
                    secret, u_a, 1, 3600, "tf", session_id="revoked-sid-a"
                )
                ic.loop = asyncio.get_running_loop()

                # Mock resolve_session_identity to return active only for sid_b (or check DB methods)
                with patch.object(
                    udb, "resolve_session_identity",
                    side_effect=lambda uid, jti, sid: ("user", 1) if (uid == u_b and sid == "sid-b-1") else None,
                ):
                    token_b, _ = jwt_tool.issue_token(secret, u_b, 1, 3600, "tf", session_id="sid-b-1")

                    async with websockets.serve(ic.handler, "127.0.0.1", 0) as server:
                        port = server.sockets[0].getsockname()[1]

                        # 1. Spoofing u_b with wrong passwords (12 times) MUST only hit anon bucket, NEVER lock (127.0.0.1, u_b)
                        for _ in range(12):
                            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                                await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                                await ws.send(json.dumps({"type": "AUTH.LOGIN", "uid": str(u_b), "password": "WRONG"}))
                                frame = await _recv_plain(ws)
                                self.assertEqual(frame["type"], "AUTH.FAILED")
                        self.assertFalse(ic._is_auth_fail_blocked("127.0.0.1", u_b))

                        # 2. Saturate anon bucket (remaining to reach >= 30 fails) with forged tokens
                        for _ in range(20):
                            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                                await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                                await ws.send(json.dumps({"type": "AUTH.LOGIN", "token": "forged.jwt.token"}))
                                frame = await _recv_plain(ws)
                                self.assertEqual(frame["type"], "AUTH.FAILED")

                        # Extra forged/password attempt is now rate_limited by anon bucket
                        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                            await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                            await ws.send(json.dumps({"type": "AUTH.LOGIN", "token": "forged.jwt.token"}))
                            frame = await _recv_plain(ws)
                            self.assertEqual(frame.get("error"), "rate_limited")

                        # 3. Valid-JWT u_b on SAME IP STILL succeeds despite anon bucket saturation!
                        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                            await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                            await ws.send(json.dumps({"type": "AUTH.LOGIN", "token": token_b}))
                            frame = await _recv_plain(ws)
                            self.assertEqual(frame["type"], "AUTH.LOGIN_SUCCEEDED")

                        # 4. u_a failing 10 times with signed-but-revoked JWT gets locked on (127.0.0.1, u_a)
                        for _ in range(10):
                            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                                await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                                await ws.send(json.dumps({"type": "AUTH.LOGIN", "token": revoked_token_a}))
                                await _recv_plain(ws)
                        self.assertTrue(ic._is_auth_fail_blocked("127.0.0.1", u_a))

                        # u_b on the same IP is STILL completely unaffected!
                        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                            await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                            await ws.send(json.dumps({"type": "AUTH.LOGIN", "token": token_b}))
                            self.assertEqual((await _recv_plain(ws))["type"], "AUTH.LOGIN_SUCCEEDED")
            finally:
                _close_dbs(mdb, gdb, udb, pdb)

    async def test_auth_semaphore_hot_reload_permit_safety(self):
        cfg = {"ws_auth_concurrency": 1}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ic, udb, gdb, mdb, pdb, _pub, _res = _make_channel_with_dbs(tmp, cfg)
            try:
                started = threading.Event()
                release = threading.Event()

                def slow_job():
                    started.set()
                    release.wait(timeout=3.0)
                    return "ok"

                orig_sem = ic._auth_semaphore
                task = asyncio.create_task(ic._auth_work(slow_job))
                while not started.is_set():
                    await asyncio.sleep(0.01)

                # Hot-reload concurrency -> replaces ic._auth_semaphore while task is in flight
                ic._load_config({"ws_auth_concurrency": 8})
                new_sem = ic._auth_semaphore
                self.assertIsNot(orig_sem, new_sem)

                release.set()
                res = await task
                self.assertEqual(res, "ok")
                # Original semaphore permit must have been released properly (back to value 1)
                self.assertFalse(orig_sem.locked())
                # New semaphore must be untouched at full 8 permits
                self.assertEqual(new_sem._value, 8)
            finally:
                _close_dbs(mdb, gdb, udb, pdb)

    async def test_merged_vs_legacy_hotpath_parity_and_frame_order(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = {
                "transport_encryption_mode": "optional",
                "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
                "ws_auth_rate_limit": 0,
                "ws_msg_rate_limit": 0,
                "ws_hotpath_merged": True,
            }
            ic, udb, gdb, mdb, pdb, _pub, _res = _make_channel_with_dbs(tmp, cfg)
            try:
                assert udb.user_create("alice1", "Pass1234!", 1000.0)
                assert udb.user_create("bob123", "Pass1234!", 1000.0)
                u1, u2 = 0, 1
                udb.ensure_friend(u1, u2)
                gid = gdb.create_group(u1, "parity-group", "", "")
                gdb.add_member(gid, u2)
                ic._read_receipt_window = 0.0
                ic.loop = asyncio.get_running_loop()

                async with websockets.serve(ic.handler, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws1, \
                            websockets.connect(f"ws://127.0.0.1:{port}") as ws2:
                        for ws, uid in ((ws1, u1), (ws2, u2)):
                            await ws.send(json.dumps({"type": "REQ.PLAIN_TRANSPORT"}))
                            await ws.send(json.dumps({"type": "AUTH.LOGIN", "uid": str(uid), "password": "Pass1234!"}))
                            self.assertEqual((await _recv_plain(ws))["type"], "AUTH.LOGIN_SUCCEEDED")

                        for mode_merged in (True, False):
                            ic.ws_hotpath_merged = mode_merged
                            tag = "merged" if mode_merged else "legacy"

                            # Private message: ACK must precede MESSAGE.NEW
                            await ws1.send(json.dumps({
                                "type": "message.plain",
                                "client_mid": f"priv-{tag}",
                                "content": {"send_to": f"U{u2}", "plain": f"hi {tag}"},
                            }))
                            f1 = await _recv_plain(ws1, skip_presence=True)
                            f2 = await _recv_plain(ws1, skip_presence=True)
                            r2 = await _recv_plain(ws2, skip_presence=True)
                            rr_send = await _recv_plain(ws2, skip_presence=True)
                            self.assertEqual(f1["type"], "message.ack")
                            self.assertEqual(f1["status"], "sent")
                            self.assertEqual(f2["type"], "MESSAGE.NEW")
                            self.assertEqual(r2["type"], "MESSAGE.NEW")
                            self.assertEqual(r2["message"]["content"], f"hi {tag}")
                            self.assertEqual(rr_send["type"], "message.read_receipt")

                            # Peer reads private message -> u1 receives read_receipt
                            await ws2.send(json.dumps({
                                "type": "message.read",
                                "room_id": f"U{u1}",
                                "last_mid": f1["mid"],
                            }))
                            rr = await _recv_plain(ws1, skip_presence=True)
                            self.assertEqual(rr["type"], "message.read_receipt")
                            self.assertEqual(rr["last_mid"], f1["mid"])

                            # Group message: ACK precedes MESSAGE.NEW
                            await ws1.send(json.dumps({
                                "type": "message.plain",
                                "client_mid": f"grp-{tag}",
                                "content": {"send_to": f"G{gid}", "plain": f"grp {tag} @bob123"},
                            }))
                            g1 = await _recv_plain(ws1, skip_presence=True)
                            g2 = await _recv_plain(ws1, skip_presence=True)
                            gr2 = await _recv_plain(ws2, skip_presence=True)
                            self.assertEqual(g1["type"], "message.ack")
                            self.assertEqual(g2["type"], "MESSAGE.NEW")
                            self.assertEqual(gr2["type"], "MESSAGE.NEW")
                            self.assertEqual(gr2["message"]["mentioned_uids"], [u2])
                            self.assertTrue(gr2["message"]["mentions_me"])
            finally:
                _close_dbs(mdb, gdb, udb, pdb)
