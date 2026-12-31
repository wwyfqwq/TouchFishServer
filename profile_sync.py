from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import os
import sqlite3
import time

import avatar


VERSIONS = 'profile_versions_v1'
EVENTS = 'profile_events_v1'
_ENTITIES = ('user', 'group', 'forum')
_EVENTS = {
    'user': 'USER.PROFILE_UPDATED',
    'group': 'GROUP.PROFILE_UPDATED',
    'forum': 'FORUM.PROFILE_UPDATED',
    'default': 'ASSET.UPDATED',
    'logo': 'ASSET.UPDATED',
}


def requested_keys(req):
    caps, items = req.get('capabilities'), req.get('items')
    if not isinstance(caps, list) or VERSIONS not in caps:
        return None
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        return None
    keys = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        kind, ident = item.get('type'), item.get('id')
        if kind in _ENTITIES:
            if type(ident) is not int or not 0 <= ident <= 2**63 - 1:
                return None
        elif kind == 'default':
            if ident not in _ENTITIES:
                return None
        elif kind != 'logo' or ident != 'logo':
            return None
        keys[kind, ident] = None
    return list(keys)


@lru_cache(maxsize=2048)
def _image_digest(path, inode, size, modified, created):
    digest = sha256()
    with open(path, 'rb') as src:
        for chunk in iter(lambda: src.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _image(path):
    try:
        stat = os.stat(path)
        return _image_digest(path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except FileNotFoundError:
        return ''


class ProfileSync:
    def __init__(self, port, users, groups, forums, channel):
        self.port = port
        self.users, self.groups, self.forums = users, groups, forums
        self.channel = channel
        self.path = f'res/{port}/profile_versions.sqlite3'

    def _public_fields(self, keys):
        # Explicit allowlists: never serialize full account rows, even for self.
        result = {}
        for kind, db, table, key, columns, names in (
            ('user', self.users, 'users', 'uid', 'username, sign, introduction',
             ('username', 'personal_sign', 'introduction')),
            ('group', self.groups, 'groups', 'gid', 'groupname, introduction',
             ('name', 'introduction')),
            ('forum', self.forums, 'forums', 'fid', 'forumname, introduction',
             ('name', 'introduction')),
        ):
            ids = tuple(ident for typ, ident in keys if typ == kind)
            if not ids:
                continue
            placeholders = ','.join('?' for _ in ids)
            rows = db.query(f'SELECT {key}, {columns} FROM {table} WHERE {key} IN ({placeholders})', ids)
            for row in rows:
                result[kind, row[0]] = {key: row[0], **dict(zip(names, row[1:]))}
        return result

    def snapshot(self, keys, changed=()):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE IF NOT EXISTS profile_versions (
                resource TEXT PRIMARY KEY, image_hash TEXT NOT NULL, fields_hash TEXT NOT NULL,
                avatar_version INTEGER NOT NULL, profile_version INTEGER NOT NULL)''')
            conn.execute('CREATE INDEX IF NOT EXISTS profile_clock ON profile_versions(profile_version)')
            clock = conn.execute('SELECT COALESCE(MAX(profile_version), 0) FROM profile_versions').fetchone()[0]
            fields = self._public_fields(keys)
            assets = {}

            def reconcile(key, image, public, force=()):
                nonlocal clock
                resource = '{}:{}'.format(*key)
                signature = sha256(repr(tuple(public.items())).encode('utf-8')).hexdigest()
                old = conn.execute('SELECT image_hash, fields_hash, avatar_version, profile_version '
                                   'FROM profile_versions WHERE resource=?', (resource,)).fetchone()
                if old and (image, signature) == old[:2] and not force:
                    return old[2], old[3]
                clock = max(clock + 1, time.time_ns() // 1_000_000)
                # On removal of a custom image preserve a newer transition version
                # even when the default image predates that custom image.
                if old is None:
                    av = clock if image or key[0] not in _ENTITIES else 0
                else:
                    av = clock if image != old[0] or 'avatar' in force else old[2]
                conn.execute('INSERT OR REPLACE INTO profile_versions VALUES (?, ?, ?, ?, ?)',
                             (resource, image, signature, av, clock))
                return av, clock

            def asset(key):
                if key not in assets:
                    image = _image(avatar.default_avatar_path(self.port, key[1]))
                    assets[key] = reconcile(key, image, {}, changed if key in keys else ())
                return assets[key]

            result = []
            for key in keys:
                kind, ident = key
                public = fields.get(key)
                fallback = False
                if kind in _ENTITIES:
                    if public is None:
                        continue
                    image = _image(avatar.avatar_path(self.port, ident, kind))
                    fallback = not image
                    default_av = asset(('default', kind))[0] if fallback else 0
                    av, pv = reconcile(key, image, public, changed)
                    av = max(av, default_av)
                    pv = max(pv, av)
                else:
                    av, pv = asset(key)
                result.append(dict(type=kind, id=ident, avatar_version=av, profile_version=pv,
                                   uses_default=fallback, **(public or {})))
            return result

    def _recipients(self, kind, ident):
        if kind in ('default', 'logo'):
            return None
        if kind == 'user':
            recipients = {ident, *self.users.list_friend_uids(ident)}
            for db, table, column in ((self.groups, 'group_members', 'gid'),
                                      (self.forums, 'forum_members', 'fid')):
                peers = db.query(f'SELECT DISTINCT peer.uid FROM {table} mine JOIN {table} peer '
                                 f'ON mine.{column}=peer.{column} WHERE mine.uid=?', (ident,))
                recipients.update(row[0] for row in peers)
            return recipients
        if kind == 'group':
            return set(self.groups.get_member_uids(ident))
        return {row[0] for row in self.forums.query(
            'SELECT uid FROM forum_members WHERE fid=? UNION SELECT creater FROM forums WHERE fid=?',
            (ident, ident))}

    def changed(self, kind, ident, fields):
        if kind in _ENTITIES:
            ident = int(ident)
        items = self.snapshot([(kind, ident)], changed=fields)
        if not items:
            return
        item = items[0]
        data = {k: item[k] for k in ('type', 'id', 'avatar_version', 'profile_version')}
        data['changed_fields'] = list(fields)
        self.channel.push_profile_update(self._recipients(kind, ident), {
            'type': _EVENTS[kind], 'data': data,
        })
