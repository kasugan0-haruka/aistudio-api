"""Snapshot preparation, field-level postings and same-snapshot hardware keys."""

from __future__ import annotations

import sqlite3
import time
import zlib

from . import archiver, network, schema as s

CORE = 180
EXTRA = 181
PROXY_EXIT = 182
NOISE = {
    "rtt",
    "downlink",
    "effective_type",
    "inner_width",
    "inner_height",
    "outer_width",
    "outer_height",
    "timer_step",
    "base_latency",
    "storage_quota",
    "window_properties",
}
HARDWARE = (
    "gpu_renderer",
    "width",
    "height",
    "dpr",
    "refresh_rate",
    "hardware_concurrency",
    "device_memory",
)
RENDER = ("canvas", "webgl", "audio")
DEFAULT_FONTS = frozenset(
    [
        "youyuan",
        "lisu",
        "fzshuti",
        "fzyaoti",
        "stcaiyun",
        "sthupo",
        "stxinwei",
        "stzhongsong",
        "harmonyos sans sc",
        "misans",
        "oppo sans",
        "alibaba puhuiti",
        "source han sans sc",
        "source han serif sc",
        "noto sans cjk sc",
        "noto serif cjk sc",
        "arial",
        "dengxian",
        "microsoft jhenghei",
        "leelawadee ui",
        "nirmala ui",
        "cascadia code",
        "cascadia mono",
        "ms gothic",
        "yu mincho",
        "biz udgothic",
        "biz udmincho",
        "ud digi kyokasho n-r",
        "hiragino sans gb",
        "sf pro text",
        "heiti sc",
        "songti sc",
        "kaiti sc",
        "stkaiti",
        "stsong",
        "stxihei",
        "ubuntu",
        "cantarell",
        "microsoft yahei ui",
        "yu gothic ui",
        "segoe ui variable",
        "ms mincho",
        "simsun-extb",
        "apple color emoji",
        "segoe ui symbol",
        "segoe mdl2 assets",
        "segoe fluent icons",
        "cambria math",
        "franklin gothic medium",
        "lucida console",
        "lucida sans unicode",
        "palatino linotype",
        "microsoft sans serif",
        "corbel",
        "constantia",
        "candara",
        "bahnschrift",
        "aptos",
        "arial unicode ms",
        "hiragino kaku gothic pro",
        "pingfang hk",
        "apple sd gothic neo",
        "arial black",
        "times new roman",
        "courier new",
        "calibri",
        "cambria",
        "comic sans ms",
        "consolas",
        "georgia",
        "impact",
        "verdana",
        "trebuchet ms",
        "tahoma",
        "segoe ui",
        "segoe ui emoji",
        "symbol",
        "webdings",
        "wingdings",
        "helvetica",
        "helvetica neue",
        "monaco",
        "menlo",
        "san francisco",
        "pingfang sc",
        "pingfang tc",
        "hiragino sans",
        "microsoft yahei",
        "simsun",
        "simhei",
        "kaiti",
        "fangsong",
        "微软雅黑",
        "宋体",
        "黑体",
        "楷体",
        "仿宋",
        "meiryo",
        "yu gothic",
        "malgun gothic",
        "noto sans",
        "roboto",
        "sans-serif",
        "serif",
        "monospace",
    ]
)


def names(data: dict, *keys: str) -> set[str]:
    return {
        v.casefold()
        for key in keys
        if isinstance(data.get(key), list)
        for v in data[key]
        if isinstance(v, str) and v
    }


def core(data: dict) -> str:
    if not all(data.get(k) for k in (*HARDWARE, *RENDER)):
        return ""
    return s.encode([data[k] for k in (*HARDWARE, *RENDER)])


def submit(
    uid: str, fields: dict, source: str = "claim", at: float | None = None
) -> bool:
    when = time.time() if at is None else at

    def prepare(_c: sqlite3.Connection) -> archiver.Write:
        data = network.normalize(
            {
                k: v
                for k, v in fields.items()
                if k in s.KINDS
                and k not in s.GROUPS["rp"]
                and v is not None
                and v != ""
            }
        )
        observed = s.mask(data)
        raw = s.encode(data)
        compressed = zlib.compress(raw.encode(), 3)
        fingerprint = s.digest(
            s.encode({k: v for k, v in data.items() if k not in NOISE})
        )
        atoms = [(s.KINDS[k], s.encode(v)) for k, v in data.items()]
        atoms.extend((PROXY_EXIT, s.encode(ip)) for ip in network.exits(data))
        if hardware := core(data):
            atoms.append((CORE, hardware))
        atoms.extend((EXTRA, s.encode(v)) for v in names(data, "extensions", "wallets"))

        def write(c: sqlite3.Connection) -> int:
            sid = s.subject(c, uid, when, observed)
            if data.keys() == {"etag_did"}:
                s.observe(c, sid, s.KINDS["etag_did"], s.encode(data["etag_did"]), when)
                return sid
            snap = c.execute(
                """INSERT INTO ev_snapshot(subject_id,source,env_digest,observed_mask,first_at,last_at,raw_z)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET hits=hits+1, raw_z=excluded.raw_z,observed_mask=excluded.observed_mask,
                first_at=min(first_at,excluded.first_at), last_at=max(last_at,excluded.last_at) RETURNING snapshot_id""",
                (sid, source, fingerprint, observed, when, when, compressed),
            ).fetchone()[0]
            for kind, value in atoms:
                s.observe(c, sid, kind, value, when, snap)
            return sid

        return write

    return archiver.submit(prepare, len(s.encode(fields).encode()))
