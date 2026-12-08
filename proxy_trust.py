"""Trusted reverse-proxy boundary checks for forwarded IP resolution and TLS offload."""
from __future__ import annotations

import hmac
import ipaddress
import re

DEFAULT_TRUSTED_PROXY_CIDRS = "127.0.0.1/32,::1/128"


def _normalize_ip_str(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if "%" in value:
        # Strip IPv6 zone identifier if present.
        value = value.split("%", 1)[0]
    return value


def _parse_ip(raw: str | None):
    cleaned = _normalize_ip_str(raw)
    if not cleaned:
        return None
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def parse_trusted_proxy_cidrs(raw) -> list:
    if raw is None:
        raw = DEFAULT_TRUSTED_PROXY_CIDRS
    if isinstance(raw, str):
        tokens = [tok.strip() for tok in re.split(r"[\s,]+", raw) if tok.strip()]
    elif isinstance(raw, (list, tuple)):
        tokens = [str(tok).strip() for tok in raw if str(tok).strip()]
    else:
        tokens = []
    networks = []
    for token in tokens:
        try:
            net = ipaddress.ip_network(token, strict=False)
            if isinstance(net, ipaddress.IPv6Network) and net.network_address.ipv4_mapped is not None:
                prefix_delta = max(0, net.prefixlen - 96)
                net = ipaddress.IPv4Network((net.network_address.ipv4_mapped, prefix_delta), strict=False)
            networks.append(net)
        except ValueError:
            continue
    return networks


def ip_in_networks(ip_str: str | None, networks: list) -> bool:
    if not networks:
        return False
    addr = _parse_ip(ip_str)
    if addr is None:
        return False
    return any(addr in net for net in networks)


def cidrs_all_loopback(networks: list) -> bool:
    return bool(networks) and all(net.is_loopback for net in networks)


def cidrs_contain_wildcard(networks: list) -> bool:
    return any(net.prefixlen == 0 for net in networks)


def has_non_loopback_cidr(networks: list) -> bool:
    return any(not net.is_loopback for net in networks)


def resolve_forwarded_ip(
    peer_ip: str | None,
    xff_header: str | None,
    *,
    reverse_proxy_enabled: bool,
    proxy_count: int,
    trusted_networks: list,
) -> str:
    peer_clean = _normalize_ip_str(peer_ip) or "unknown"
    if not reverse_proxy_enabled or proxy_count <= 0:
        return peer_clean
    if not ip_in_networks(peer_clean, trusted_networks):
        return peer_clean
    if not isinstance(xff_header, str) or not xff_header.strip():
        return peer_clean
    parts = []
    for item in xff_header.split(","):
        parsed = _parse_ip(item)
        if parsed is None:
            return peer_clean
        parts.append(str(parsed))
    if len(parts) < proxy_count:
        return peer_clean
    return parts[-proxy_count]


def _get_header_ci(headers, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
        val = headers.get(target)
        if val is not None:
            return str(val)
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v)
    return ""


def is_plaintext_allowed(
    peer_ip: str | None,
    headers,
    cfg: dict,
    trusted_networks: list | None = None,
) -> bool:
    if not isinstance(cfg, dict):
        return False
    if cfg.get("transport_encryption_mode", "required") != "optional":
        return False
    networks = (
        parse_trusted_proxy_cidrs(cfg.get("trusted_proxy_cidrs", DEFAULT_TRUSTED_PROXY_CIDRS))
        if trusted_networks is None
        else trusted_networks
    )
    if not ip_in_networks(peer_ip, networks):
        return False
    secret = cfg.get("plaintext_shared_secret", "")
    secret_str = secret.strip() if isinstance(secret, str) else ""
    if has_non_loopback_cidr(networks) and not secret_str:
        return False
    if secret_str:
        provided = _get_header_ci(headers, "X-TF-Plaintext-Secret")
        # compare_digest rejects non-ASCII str; compare as UTF-8 bytes instead.
        if not provided or not hmac.compare_digest(
                provided.encode("utf-8"), secret_str.encode("utf-8")):
            return False
    return True


def emit_proxy_security_warnings(cfg: dict, bind_host: str, warn_fn) -> None:
    if not isinstance(cfg, dict):
        return
    networks = parse_trusted_proxy_cidrs(cfg.get("trusted_proxy_cidrs", DEFAULT_TRUSTED_PROXY_CIDRS))
    reverse_proxy = bool(cfg.get("reverse_proxy_enabled", False))
    mode = cfg.get("transport_encryption_mode", "required")
    secret = cfg.get("plaintext_shared_secret", "")
    secret_str = secret.strip() if isinstance(secret, str) else ""

    if reverse_proxy and cidrs_all_loopback(networks):
        warn_fn(
            "[WARN] reverse_proxy_enabled=True 但 trusted_proxy_cidrs 仅包含回环地址；"
            "若反代位于独立主机或 Docker 容器，请补充反代网段，否则所有客户端将回退为反代 IP 并共享限流桶。"
        )
    if cidrs_contain_wildcard(networks):
        warn_fn(
            "[WARN] trusted_proxy_cidrs 包含全网通配网段 (0.0.0.0/0 或 ::/0)，"
            "这将允许任意直连客户端伪造 X-Forwarded-For！"
        )
    if mode == "optional":
        if has_non_loopback_cidr(networks) and not secret_str:
            warn_fn(
                "[WARN] transport_encryption_mode='optional' 且 trusted_proxy_cidrs 含非回环网段，"
                "因未配置 plaintext_shared_secret，非回环代理的明文卸载请求将被拒绝。"
            )
        if not reverse_proxy and bind_host not in ("127.0.0.1", "::1"):
            warn_fn(
                "[WARN] transport_encryption_mode='optional' 且未启用 reverse_proxy_enabled，"
                "当前绑定地址为 {}；请确认反代到源站一跳为受信任隔离网络或已启用 TLS。".format(bind_host)
            )
