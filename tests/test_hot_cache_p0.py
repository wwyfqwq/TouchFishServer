import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from argon2 import PasswordHasher

from db.dialect import MySQLDialect, PostgreSQLDialect
from db.group import GroupDb
from db.messages import MessagesDb
from db.punishments import PunishmentsDb
from db.user import UserDb
from hot_cache import HotCache


def _make_hasher():
    return PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, hash_len=16, salt_len=16)


def test_hot_cache_barrier_rejects_stale_backfill_and_isolates_keys():
    cache = HotCache(max_entries=8, ttl_seconds=30.0, max_version_entries=16)
    found_a, _, tok_a = cache.get_with_epoch("A")
    found_b, _, tok_b = cache.get_with_epoch("B")
    assert not found_a and not found_b

    read_started = threading.Event()
    write_done = threading.Event()

    def writer():
        assert read_started.wait(2.0)
        cache.invalidate("A")
        write_done.set()

    t = threading.Thread(target=writer)
    t.start()
    read_started.set()
    assert write_done.wait(2.0)
    t.join()

    # Stale backfill for A MUST be rejected; B (untouched key) MUST succeed!
    assert cache.put_if_fresh("A", "stale-value", tok_a) is False
    assert cache.put_if_fresh("B", "fresh-b", tok_b) is True
    assert cache.stats()["epoch_rejects"] == 1
    assert cache.get_with_epoch("A")[0] is False
    assert cache.get_with_epoch("B")[:2] == (True, "fresh-b")


def test_hot_cache_lru_eviction_preserves_version_and_pruning_rejects_old_readers():
    # Capacity 2 data entries, 4 version entries
    cache = HotCache(max_entries=2, ttl_seconds=30.0, max_version_entries=4)
    _, _, tok_1 = cache.get_with_epoch("k1")
    cache.put_if_fresh("k1", "v1", tok_1)

    # Evict k1 from _data while keeping its version in _key_versions
    for k in ("k2", "k3"):
        _, _, tk = cache.get_with_epoch(k)
        cache.put_if_fresh(k, f"val-{k}", tk)
    assert cache.stats()["evictions"] >= 1

    # Re-miss k1 while writer invalidates k1 concurrently (barrier)
    _, _, stale_tok = cache.get_with_epoch("k1")
    b = threading.Barrier(2)

    def invalidator():
        b.wait(timeout=2.0)
        cache.invalidate("k1")

    t = threading.Thread(target=invalidator)
    t.start()
    b.wait(timeout=2.0)
    t.join()

    assert cache.put_if_fresh("k1", "stale-after-evict", stale_tok) is False
    assert cache.stats()["epoch_rejects"] >= 1

    # Exceed max_version_entries (4) so k1's tombstone is pruned -> _clear_epoch bumps
    _, _, pre_prune_tok = cache.get_with_epoch("k2")
    for k in ("k4", "k5", "k6", "k7"):
        cache.get_with_epoch(k)
    assert cache.put_if_fresh("k2", "stale-pre-prune", pre_prune_tok) is False


def test_group_cache_auth_gate_and_mutation_invalidation(tmp_path):
    with GroupDb(str(tmp_path / "group.db"), 0, config_reader=dict) as gdb:
        gid = gdb.create_group(1, "room", "", "")
        assert gdb.add_member(gid, 2)
        # Warm cache
        assert sorted(gdb.get_member_uids_for_sender(gid, 1)) == [1, 2]
        assert gdb.is_member(gid, 2) is True
        # Non-member auth gate MUST return [] even when gid cache is warm!
        assert gdb.get_member_uids_for_sender(gid, 999) == []
        assert gdb.is_member(gid, 999) is False

        # Removing member invalidates immediately
        assert gdb.remove_member(gid, 2)
        assert gdb.is_member(gid, 2) is False
        assert gdb.get_member_uids_for_sender(gid, 2) == []
        assert gdb.get_member_uids(gid) == [1]

        # Deleting group invalidates
        assert gdb.delete_group(gid)
        assert gdb.get_member_uids(gid) == []
        assert gdb.get_member_uids_for_sender(gid, 1) == []


def test_user_cache_partial_miss_batched_and_friend_invalidation(tmp_path):
    hasher = _make_hasher()
    with UserDb(hasher, str(tmp_path / "user.db"), 0, 0) as udb:
        udb.create_user_table()
        udb.create_friend_table()
        now = time.time()
        assert udb.user_create("alice1", "Pass1234!", now)
        assert udb.user_create("bob123", "Pass1234!", now)
        assert udb.user_create("carol1", "Pass1234!", now)

        # Warm only uid 0
        flags0 = udb.get_show_status_flags([0])
        assert flags0[0]["show_read_status"] is True

        # Request [0, 1, 2]: uid 0 hits cache; uids 1 & 2 miss -> MUST do only ONE batched query
        with patch.object(udb, "query", wraps=udb.query) as spy_query:
            flags = udb.get_show_status_flags([0, 1, 2])
            assert spy_query.call_count == 1
            assert set(flags) == {0, 1, 2}

        assert udb.set_show_read_status(1, False)
        assert udb.get_show_status_flags([1])[1]["show_read_status"] is False

        # Friendship canonicalization & block invalidation
        assert udb.ensure_friend(0, 1)
        assert udb.is_friend(0, 1) is True
        assert udb.is_friend(1, 0) is True
        assert udb.set_blocked(1, 0, 1) is True
        assert udb.is_friend(0, 1) is False
        assert udb.is_friend(1, 0) is False


def test_punishments_cache_expiration_and_revoke(tmp_path):
    with PunishmentsDb(str(tmp_path / "punish.db"), 0) as pdb:
        pid = pdb.create(5, "mute", "noisy", 0, duration_seconds=0.05)
        assert pdb.active_restriction(5)[2] == "mute"
        time.sleep(0.08)
        # Cached row expires automatically without any write invalidation
        assert pdb.active_restriction(5) is None

        pid2 = pdb.create(5, "ban_full", "bad", 0, duration_seconds=60)
        assert pdb.active_ban(5)[0] == pid2
        pdb.revoke(pid2, 0)
        assert pdb.active_ban(5) is None
        assert pdb.active_restriction(5) is None


def test_external_dialect_disables_relation_group_and_punishment_caches(tmp_path):
    for dialect_cls in (MySQLDialect, PostgreSQLDialect):
        d = dialect_cls()
        with patch.object(d, "connect", return_value=MagicMock()):
            with patch.object(UserDb, "query", return_value=[]):
                udb = UserDb(_make_hasher(), {"host": "127.0.0.1"}, 0, 0, dialect=d)
                assert udb._uid_cache.ttl_seconds == 2.0
                assert udb._privacy_cache.ttl_seconds == 2.0
                assert udb._friend_cache.ttl_seconds == 0.0
                udb.configure_hot_cache(30.0)
                assert udb._friend_cache.ttl_seconds == 0.0

            with patch.object(GroupDb, "create_group_table"):
                gdb = GroupDb({"host": "127.0.0.1"}, 0, dialect=d)
                assert gdb._members_cache.ttl_seconds == 0.0
                gdb.configure_hot_cache(30.0)
                assert gdb._members_cache.ttl_seconds == 0.0

            with patch.object(PunishmentsDb, "_ensure_table"):
                pdb = PunishmentsDb({"host": "127.0.0.1"}, 0, dialect=d)
                assert pdb._restriction_cache.ttl_seconds == 0.0
                pdb.configure_hot_cache(30.0)
                assert pdb._restriction_cache.ttl_seconds == 0.0

            with (
                patch.object(MessagesDb, "_create_table"),
                patch.object(MessagesDb, "_migrate"),
                patch.object(MessagesDb, "_create_indexes"),
                patch.object(MessagesDb, "_refresh_room_sequences"),
                patch.object(MessagesDb, "_backfill_direct_rooms"),
            ):
                mdb = MessagesDb({"host": "127.0.0.1"}, 0, dialect=d)
                assert mdb._pref_cache.ttl_seconds == 2.0
                assert mdb._pref_map_cache.ttl_seconds == 2.0
