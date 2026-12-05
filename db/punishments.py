import time

from db.dialect import SQLiteDialect
from db.tool import Db
from hot_cache import HotCache, default_ttl_for_dialect

# 处罚类型：
#   warn     警告，不影响账号
#   mute     禁言，无法写入内容
#   ban      封禁（只读）：可以登录、可以浏览，但任何写入（含改自身资料）
#            都被拒绝，只能提交申诉工单
#   ban_full 完全封禁：无法登录，也无法续期
#
PUNISHMENT_KINDS = ("warn", "mute", "ban", "ban_full")


# 高级 ban 版本
BAN_KIND_MIGRATION = "punishment_ban_kind_v1"


class PunishmentsDb(Db):
    def __init__(self, path: str, port_api: int, dialect=None):
        super().__init__(path, port_api, -1, dialect=dialect)
        self._restriction_cache = HotCache(
            max_entries=10000,
            ttl_seconds=default_ttl_for_dialect(self.dialect, external_enabled=False),
        )
        self._ensure_table()

    def configure_hot_cache(self, ttl_seconds: float) -> None:
        if isinstance(self.dialect, SQLiteDialect):
            self._restriction_cache.configure(ttl_seconds=ttl_seconds)
        else:
            self._restriction_cache.configure(ttl_seconds=0.0)

    def hot_cache_stats(self) -> dict:
        return {"restrictions": self._restriction_cache.stats()}

    def _ensure_table(self):
        self.execute("""
CREATE TABLE IF NOT EXISTS punishments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    reason     TEXT    NOT NULL,
    issued_by  INTEGER NOT NULL,
    created_at REAL    NOT NULL,
    expires_at REAL,
    revoked_at REAL,
    revoked_by INTEGER
)
""")
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_punishments_uid_time "
            "ON punishments (uid, created_at)"
        )
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_punishments_active "
            "ON punishments (uid, revoked_at, expires_at)"
        )
        self.execute("""
CREATE TABLE IF NOT EXISTS punishment_migrations (
    name       TEXT PRIMARY KEY,
    applied_at REAL NOT NULL
)
""")
        self._migrate_legacy_ban_kind()

    def _migrate_legacy_ban_kind(self):
        with self.lock:
            def operation():
                self.cursor.execute(
                    "SELECT 1 FROM punishment_migrations WHERE name = ?",
                    (BAN_KIND_MIGRATION,),
                )
                if self.cursor.fetchone() is not None:
                    return False
                self.cursor.execute(
                    "UPDATE punishments SET kind = 'ban_full' WHERE kind = 'ban'"
                )
                self.cursor.execute(
                    "INSERT INTO punishment_migrations (name, applied_at) "
                    "VALUES (?, ?)",
                    (BAN_KIND_MIGRATION, time.time()),
                )
                self.conn.commit()
                return True

            return self._execute_with_retry(operation)

    def create(self, uid: int, kind: str, reason: str, issued_by: int,
               duration_seconds=None) -> int:
        if kind not in PUNISHMENT_KINDS:
            return 0
        now = time.time()
        expires_at = None
        if duration_seconds is not None and duration_seconds > 0:
            expires_at = now + float(duration_seconds)
        # 不要在外层再套 self.lock
        # execute() 内部已加锁
        pid = int(self.execute(
            "INSERT INTO punishments (uid, kind, reason, issued_by, "
            "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (int(uid), kind, reason, int(issued_by), now, expires_at),
        ) or 0)
        self._restriction_cache.invalidate(int(uid))
        return pid

    def list_for_user(self, uid: int, include_inactive: bool = True):
        rows = self.query(
            "SELECT id, uid, kind, reason, issued_by, created_at, expires_at, "
            "revoked_at, revoked_by FROM punishments WHERE uid = ? "
            "ORDER BY created_at DESC",
            (int(uid),),
        )
        if include_inactive:
            return rows
        now = time.time()
        return [
            row for row in rows
            if row[7] is None and (row[6] is None or row[6] > now)
        ]

    def get(self, punishment_id: int):
        rows = self.query(
            "SELECT id, uid, kind, reason, issued_by, created_at, expires_at, "
            "revoked_at, revoked_by FROM punishments WHERE id = ?",
            (int(punishment_id),),
        )
        return rows[0] if rows else None

    def active_of_kind(self, uid: int, kind: str):
        """
        当前生效的某类处罚
        """
        rows = self.query(
            "SELECT id, uid, kind, reason, issued_by, created_at, expires_at, "
            "revoked_at, revoked_by FROM punishments "
            "WHERE uid = ? AND kind = ? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY created_at DESC LIMIT 1",
            (int(uid), kind, time.time()),
        )
        return rows[0] if rows else None

    def active_ban(self, uid: int):
        """当前生效的完全封禁"""
        row = self.active_restriction(uid)
        return row if (row is not None and row[2] == "ban_full") else None

    def active_permanent_ban(self, uid: int):
        """当前生效的永久完全封禁（不限时）"""
        rows = self.query(
            "SELECT id, uid, kind, reason, issued_by, created_at, expires_at, "
            "revoked_at, revoked_by FROM punishments "
            "WHERE uid = ? AND kind = 'ban_full' AND revoked_at IS NULL "
            "AND expires_at IS NULL ORDER BY created_at DESC LIMIT 1",
            (int(uid),),
        )
        return rows[0] if rows else None

    def active_readonly_ban(self, uid: int):
        """当前生效的只读封禁"""
        return self.active_of_kind(uid, "ban")

    def active_mute(self, uid: int):
        """当前生效的禁言（内容写入拦截"""
        return self.active_of_kind(uid, "mute")

    def active_restriction(self, uid: int):
        """当前生效的最高优先级处罚"""
        uid_int = int(uid)
        found, cached, token = self._restriction_cache.get_with_epoch(uid_int)
        if found:
            if cached is None:
                return None
            expires_at = cached[6]
            if expires_at is not None and expires_at <= time.time():
                self._restriction_cache.invalidate(uid_int)
            else:
                return tuple(cached)
        rows = self.query(
            "SELECT id, uid, kind, reason, issued_by, created_at, expires_at, "
            "revoked_at, revoked_by FROM punishments "
            "WHERE uid = ? AND kind IN ('ban_full', 'ban', 'mute', 'warn') "
            "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY CASE kind WHEN 'ban_full' THEN 0 WHEN 'ban' THEN 1 "
            "WHEN 'mute' THEN 2 ELSE 3 END, created_at DESC LIMIT 1",
            (uid_int, time.time()),
        )
        row = tuple(rows[0]) if rows else None
        self._restriction_cache.put_if_fresh(uid_int, row, token)
        return row

    def revoke(self, punishment_id: int, revoked_by: int) -> bool:
        pid_int = int(punishment_id)
        revoker = int(revoked_by)
        with self.lock:
            def operation():
                self.cursor.execute(
                    "SELECT uid FROM punishments WHERE id = ?", (pid_int,)
                )
                row = self.cursor.fetchone()
                self.cursor.execute(
                    "UPDATE punishments SET revoked_at = ?, revoked_by = ? "
                    "WHERE id = ? AND revoked_at IS NULL",
                    (time.time(), revoker, pid_int),
                )
                changed = self.cursor.rowcount > 0
                self.conn.commit()
                if row is not None:
                    self._restriction_cache.invalidate(int(row[0]))
                return changed
            return self._execute_with_retry(operation)
        return True

    @staticmethod
    def is_expired(row) -> bool:
        expires_at = row[6]
        return expires_at is not None and expires_at <= time.time()
