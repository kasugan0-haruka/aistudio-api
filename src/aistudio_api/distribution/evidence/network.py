"""Classify observed endpoints conservatively. A shared gateway alone proves nothing."""

from __future__ import annotations

import ipaddress
import queue
import re
import socket
import threading
import time
from collections import OrderedDict

TRACES = ("trace_chatgpt", "trace_claude", "trace_cloudflare")
DIRECT = ("cn_direct_ip", "ipv6_prefix")
IP_FIELDS = (
    "gateway_ip",
    "cn_direct_ip",
    "ipv6",
    "webrtc_ipv4",
    "webrtc_ipv6",
    "dns_ip",
    "trace_local",
    *TRACES,
)
_cloud = re.compile(
    r"cloud|aliyun|amazon|aws|vultr|digitalocean|hosting|datacenter|tencent|idc|阿里云|腾讯云|华为云|机房|数据中心|"
    r"linode|akamai|cloudflare|warp|oracle|hetzner|contabo|choopa|dmit|bandwagon|bwh|racknerd|sharktech|"
    r"AS(?:45102|45090|16509|13335|63949|20940|31898|24940|51167|20473|906|25820|35916|14061|16276|8075|15169)\b",
    re.I,
)
_fixed = re.compile(
    r"电信|联通|广电|telecom|unicom|chinanet|broadnet|\.163data\.com\.cn|\.adsl\.|AS(?:4134|4837|9929|4809|4812|17621|17623)\b",
    re.I,
)
_cgnat = re.compile(
    r"移动|铁通|chinamobile|cmnet|cmcc|tietong|AS(?:9808|24400|56040|56041|56042|56044|56046|56047|56048)\b",
    re.I,
)
_cellular = re.compile(r"cellular|手机|蜂窝|移动数据|无线流量", re.I)
_education = re.compile(r"AS4538\b|\.edu\.cn\b|教育网|cernet", re.I)
_cache: OrderedDict[str, tuple[float, str]] = OrderedDict()
_lock = threading.Lock()
_jobs: queue.Queue[str] = queue.Queue(256)
_worker: threading.Thread | None = None


def address(value: object) -> str:
    if not isinstance(value, str) or "%" in value:
        return ""
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return ""
    return str(ip) if ip.is_global and not ip.is_multicast else ""


def _resolve() -> None:
    while True:
        ip = _jobs.get()
        try:
            name = socket.gethostbyaddr(ip)[0][:255]
        except (OSError, UnicodeError):
            name = ""
        with _lock:
            _cache[ip] = time.monotonic() + 86400, name
            while len(_cache) > 4096:
                _cache.popitem(last=False)


def ptr(ip: str) -> str:
    global _worker
    if not address(ip):
        return ""
    with _lock:
        expiry, host = _cache.get(ip, (0, ""))
        if expiry < time.monotonic() and not _jobs.full():
            if not _worker or not _worker.is_alive():
                _worker = threading.Thread(target=_resolve, daemon=True, name="ev-ptr")
                _worker.start()
            _cache[ip] = time.monotonic() + 300, ""
            _jobs.put_nowait(ip)
        return host


_CLOUD_NETS = tuple(
    ipaddress.ip_network(net)
    for net in ("2a09:bac0::/29", "2606:4700::/32", "162.158.0.0/15", "172.64.0.0/13")
)


def classify(data: dict, ip: str, host: str = "") -> str:
    direct = ip == data.get("cn_direct_ip")
    country = "CN" if direct else data.get("country", "")
    local = direct or (ip == data.get("ipv6") and not data.get("cn_direct_ip"))
    info = f"{host} {data.get('isp', '') if local else ''}"
    try:
        addr = ipaddress.ip_address(ip.split("/")[0])
    except ValueError:
        addr = None
    if _cloud.search(info) or (addr and any(addr in net for net in _CLOUD_NETS)):
        return "cloud"
    if _education.search(info):
        return "education"
    if _cellular.search(info + " " + str(data.get("connection_type", ""))):
        return "cellular"
    if country == "CN" and _cgnat.search(info):
        return "cgnat"
    if country == "CN" and _fixed.search(info):
        return "fixed"
    return "unknown"


_RESIDENTIAL = tuple(
    ipaddress.IPv6Network(net)
    for net in ("240e::/18", "2408:8000::/20", "2409:8000::/20", "240a:4000::/21")
)


def is_cn_residential_ipv6(ip: str) -> bool:
    # The allowlist excludes CERNET, local addresses and overseas allocations.
    if not isinstance(ip, str) or "%" in ip:
        return False
    try:
        addr = ipaddress.IPv6Address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _RESIDENTIAL)


def is_mobile_client(data: dict) -> bool:
    ua = f"{data.get('platform', '')} {data.get('user_agent', '')}".lower()
    return (
        data.get("mobile") is True
        or data.get("connection_type") == "cellular"
        or any(
            token in ua
            for token in ("iphone", "ipad", "ios", "android", "; wv", "mobile")
        )
    )


def exits(data: dict) -> set[str]:
    gateway = address(data.get("gateway_ip"))
    direct = address(data.get("cn_direct_ip"))
    traces = {address(data.get(k)) for k in TRACES} - {""}
    known: set[str] = set()
    foreign = data.get("country") not in ("CN", "", "XX", None)
    if gateway and (foreign or classify(data, gateway) == "cloud"):
        known.add(gateway)
    if direct:
        known.update((traces | {gateway}) - {"", direct})
    ipv6 = address(data.get("ipv6"))
    if ":" in ipv6:
        net = ipaddress.IPv6Network(ipv6 + "/64", strict=False)
        overseas = traces | ({gateway} if foreign else set())
        if any(ipaddress.IPv6Address(ip) in net for ip in overseas if ":" in ip):
            known.update((ipv6, str(net)))
    return known


def normalize(data: dict) -> dict:
    fields = data.copy()
    for key in IP_FIELDS:
        if key in fields:
            ip = address(fields[key])
            if ip:
                fields[key] = ip
            else:
                del fields[key]
    prefix = fields.pop("ipv6_prefix", None)
    if ip := fields.get("ipv6"):
        addr = ipaddress.ip_address(ip)
        if addr.version == 6:
            fields["ipv6_prefix"] = str(ipaddress.ip_network(ip + "/64", strict=False))
            fields["ipv6_eui64"] = addr.packed[11:13] == b"\xff\xfe"
    elif isinstance(prefix, str) and prefix.endswith("/64"):
        base = address(prefix[:-3])
        if ":" in base:
            fields["ipv6_prefix"] = str(
                ipaddress.IPv6Network(base + "/64", strict=False)
            )
    return fields
