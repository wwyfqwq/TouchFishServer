"""应 wyf 要求由 GPT-6.3 Astra 编写（😭😭）"""
import json
import re
import secrets

from db.dialect import SQLiteDialect


ROLES = ('admin', 'banned', 'root', 'user')
DEFAULTS = [
    dict(id='admin', label='管理', description='服务器管理员', color='#2563EB', icon='', auto_roles=['admin']),
    dict(id='banned', label='封禁', description='账号已封禁', color='#8B5A2B', icon='', auto_roles=['banned']),
    dict(id='root', label='Root', description='服务器超级管理员', color='#DC2626', icon='', auto_roles=['root']),
]


class BadgeError(ValueError):
    pass


def create_tables(db):
    db.execute('CREATE TABLE IF NOT EXISTS badge_catalog (id INTEGER PRIMARY KEY, templates TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS badge_grants (
        uid INTEGER NOT NULL, badge_id VARCHAR(32) NOT NULL, PRIMARY KEY (uid, badge_id),
        FOREIGN KEY (uid) REFERENCES users(uid) ON DELETE CASCADE
    )''')
    db.execute('INSERT OR IGNORE INTO badge_catalog (id, templates) VALUES (1, ?)',
               (json.dumps(DEFAULTS, ensure_ascii=False),))


def _text(req, key, limit):
    value = req.get(key, '')
    if key == 'description' and isinstance(value, str):
        value = value.replace('\r\n', '\n').replace('\r', '\n')
    if (not isinstance(value, str) or len(value) > limit
            or re.search(r'[\x00-\x09\x0b-\x1f\x7f\ud800-\udfff]', value)
            or (key != 'description' and '\n' in value)):
        raise BadgeError('invalid_request')
    return value.strip()


def _template(req, badge_id):
    label = _text(req, 'label', 24)
    description = _text(req, 'description', 200)
    color = _text(req, 'color', 7)
    icon = _text(req, 'icon', 64)
    roles = req.get('auto_roles', [])
    if (not label or not re.fullmatch(r'#[0-9a-fA-F]{6}', color)
            or not re.fullmatch('[a-z0-9_]*', icon)
            or not isinstance(roles, list) or len(roles) > len(ROLES)
            or any(role not in ROLES for role in roles) or len(set(roles)) != len(roles)):
        raise BadgeError('invalid_request')
    return dict(id=badge_id, label=label, description=description, color=color.upper(),
                icon=icon, auto_roles=roles)


def read_templates(db):
    return json.loads(db.query('SELECT templates FROM badge_catalog WHERE id = 1')[0][0])


def list_badges(db, uid):
    templates = read_templates(db)
    auto = {role: [b['id'] for b in templates if role in b['auto_roles']] for role in ROLES}
    grants = {}
    effective = {}
    # 不列出没有徽章的普通账号
    roles = [role for role in ROLES if auto[role]]
    where_auto = ' OR u.stat IN (' + ','.join('?' for _ in roles) + ')' if roles else ''
    rows = db.query('SELECT u.uid, u.stat, g.badge_id FROM users u '
                    'LEFT JOIN badge_grants g ON g.uid = u.uid '
                    'WHERE u.uid = ? OR g.badge_id IS NOT NULL' + where_auto,
                    (uid, *roles))
    manager = False
    valid = {b['id'] for b in templates}
    for target, role, badge_id in rows:
        if target == uid:
            manager = role in ('admin', 'root')
        key = str(target)
        if auto.get(role) and key not in effective:
            effective[key] = auto[role].copy()
        if badge_id in valid:
            grants.setdefault(key, []).append(badge_id)
            if badge_id not in effective.setdefault(key, []):
                effective[key].append(badge_id)
    result = dict(success=True, badges=templates, effective=effective)
    if manager:
        result['grants'] = grants
    return result


def change(db, uid, action, req):
    badge_id = req.get('id', '')
    if not isinstance(badge_id, str) or not re.fullmatch('[a-z0-9]{0,32}', badge_id):
        raise BadgeError('invalid_request')
    if not badge_id and action != 'save':
        raise BadgeError('invalid_request')

    def operation():
        # 锁住模板行
        # 避免并发编辑覆盖
        cursor = db.cursor
        cursor.execute('UPDATE badge_catalog SET id = id WHERE id = 1')
        lock = '' if isinstance(db.dialect, SQLiteDialect) else ' FOR UPDATE'
        cursor.execute('SELECT stat FROM users WHERE uid = ?' + lock, (uid,))
        operator = cursor.fetchone()
        if not operator or not (operator[0] == 'root' or (operator[0] == 'admin' and action == 'grant')):
            raise BadgeError('forbidden')
        cursor.execute('SELECT templates FROM badge_catalog WHERE id = 1')
        templates = json.loads(cursor.fetchone()[0])
        index = next((i for i, b in enumerate(templates) if b['id'] == badge_id), None)
        if badge_id and index is None:
            raise BadgeError('badge_not_found')
        result_id = badge_id or secrets.token_hex(12)
        if action == 'grant':
            target, enabled = req.get('target_uid'), req.get('enabled')
            if type(target) is not int or not 0 <= target <= 2147483647 or type(enabled) is not bool:
                raise BadgeError('invalid_request')
            cursor.execute('SELECT stat FROM users WHERE uid = ?' + lock, (target,))
            row = cursor.fetchone()
            if not row:
                raise BadgeError('user_not_found')
            if row[0] not in (ROLES if operator[0] == 'root' else ('user', 'banned')):
                raise BadgeError('forbidden')
            sql = ('INSERT OR IGNORE INTO badge_grants (uid, badge_id) VALUES (?, ?)' if enabled else
                   'DELETE FROM badge_grants WHERE uid = ? AND badge_id = ?')
            cursor.execute(sql, (target, badge_id))
        else:
            if action == 'delete':
                templates.pop(index)
                cursor.execute('DELETE FROM badge_grants WHERE badge_id = ?', (badge_id,))
            else:
                template = _template(req, result_id)
                if index is not None:
                    templates[index] = template
                elif len(templates) >= 32:
                    raise BadgeError('badge_limit')
                else:
                    templates.append(template)
            cursor.execute('UPDATE badge_catalog SET templates = ? WHERE id = 1',
                           (json.dumps(templates, ensure_ascii=False),))
        db.conn.commit()
        return result_id

    with db.lock:
        return db._execute_with_retry(operation, ambiguous_is_fatal=True)
