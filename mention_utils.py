import re


_MENTION_RE = re.compile(r"(?<!\S)@([^\s@]+)")
_TRAILING_PUNCTUATION = ",.!?;:，。！？；："
EVERYONE_MENTION_NAME = "everyone"


def resolve_mentioned_uids(content, user_cursor, allowed_uids=None, exclude_uid=None, expand_everyone=False):
    """
    解析 @用户名
    """
    if not isinstance(content, str) or "@" not in content:
        return []
    names = {
        match.group(1).rstrip(_TRAILING_PUNCTUATION)
        for match in _MENTION_RE.finditer(content)
    }
    names.discard("")
    mention_everyone = any(name.lower() == EVERYONE_MENTION_NAME for name in names)
    names = {name for name in names if name.lower() != EVERYONE_MENTION_NAME}
    allowed = set(int(uid) for uid in allowed_uids) if allowed_uids is not None else None
    found = set()
    if names:
        placeholders = ",".join("?" * len(names))
        rows = user_cursor.query(
            "SELECT uid, username FROM users WHERE stat != 'banned' AND username IN ({})".format(placeholders),
            tuple(names),
        )
        found.update(
            int(uid) for uid, _ in rows
            if int(uid) != exclude_uid and (allowed is None or int(uid) in allowed)
        )
    if mention_everyone and expand_everyone and allowed is not None:
        found.update(uid for uid in allowed if uid != exclude_uid)
    return sorted(found)


def alert_from_preference(pref, uid, mentioned_uids) -> bool:
    """根据已批量取到的房间偏好判断是否需要提醒（缺 = 0 级）"""
    level = int((pref or {}).get("notify_level", 0))
    if level == 2:
        return False
    if level == 1:
        return uid in mentioned_uids
    return True


def should_alert(messages_cursor, uid, room_id, mentioned_uids):
    """按房间偏好判断是否需要提醒（单房询版"""
    return alert_from_preference(
        messages_cursor.get_room_preference(uid, room_id), uid, mentioned_uids
    )
