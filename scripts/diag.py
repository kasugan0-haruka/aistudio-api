"""Read-only loopback diagnostics. Never serialize upstream objects or free text."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REMOTE = "/srv/ai-gateways/aistudio-api"
SLOTS = "/api/pool/failure-slots"
SLOT_ID = r"slot_[0-9a-f]{24}"
TZ = timezone(timedelta(hours=8))
MAX_OUTPUT = 8000  # Include the final LF.
REDACTED = "[redacted]"
MARKERS = {"双马尾", "三红", "呼噜", "喵赛亚", "泉此方", "创世回廊"}
KINDS = {
    "http_error",
    "stream_error",
    "empty_or_blocked",
    "aborted_timeout",
    "aborted_partial",
}
STATUS = {
    "ok", "active", "error", "aborted", "skipped", "pending", "timeout", "failed", "limited"
}
CREDENTIAL = re.compile(
    r"(?i)sk-|AIza|bearer|cookie|password|token=|api[-_]?key|authorization|https?://|@|"
    r"[A-Za-z0-9]{30,}|eyJ[A-Za-z0-9_-]{10,}"
)


def obj(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def num(value):
    if type(value) in (float, int) and -1e15 < value < 1e15:
        return value
    return None


def flag(value):
    return value if isinstance(value, bool) else None


def restricted(models):
    if models is None:
        return False
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
        return None
    patterns = {m.strip() for m in models if m.strip()}
    return bool(patterns) and "*" not in patterns


def enum(value, options):
    return value if isinstance(value, str) and value in options else None


def label(value, pattern=r"[\w.-]{1,48}"):
    if not value:
        return None
    if (
        isinstance(value, str)
        and re.fullmatch(pattern, value)
        and not CREDENTIAL.search(value)
    ):
        return value
    return REDACTED


def model(value):
    return label(
        value,
        r"(?:ge/|models/)?(?:gemini|gemma|imagen|veo|gpt|claude|text)[a-zA-Z0-9._-]{0,48}(?:-(?:流式|假流式|抗截断))?(?:[（(]不支持工具调用[）)])?",
    )


def mask_email(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[^@\s]+@[a-zA-Z0-9.-]+\.[a-zA-Z]+", value
    ):
        return None
    user, domain = value.split("@")
    return user[:1] + "***" + (user[-1:] if len(user) > 2 else "") + "@" + domain


def reason(value):
    """Emit known diagnostics only. Error bodies can contain reflected prompts."""
    if not value:
        return None
    text = str(value).lower()
    known = (
        "未收到有效输出，客户端已断开",
        "已输出部分内容后连接中断",
        "无有效正文或工具调用",
        "安全过滤",
        "已返回兜底提示",
    )
    if text in known:
        return text
    rules = (
        ("waa/create|local proof minting|spidermonkey waa|cors 预检|下载 waa 解释器", "waa_proof"),
        (r"\beof\b", "eof"),
        ("disconnect|断开|client abort|客户端中断", "client_disconnect"),
        ("cancel|取消", "cancelled"),
        ("timed? ?out|context deadline exceeded|超时", "timeout"),
        ("missing_thought_signature", "missing_thought_signature"),
        ("(?<![a-z0-9])quota|resource_exhausted|配额|限流|rate.limit", "rate_limit"),
        ("expired|过期", "expired"),
        ("unauth|鉴权|认证|invalid api key", "auth"),
        ("upstream|上游", "upstream"),
        ("unavailable|不可用", "unavailable"),
        ("overload|过载", "overload"),
        ("safety|安全过滤", "safety"),
        ("blocked|拦截", "blocked"),
        ("connection|连接", "connection"),
        ("empty|无有效|空回", "empty"),
        ("stream.error|流式错误", "stream_error"),
        ("invalid.argument", "invalid_argument"),
        ("skipped|跳过", "skipped"),
    )
    tags = [tag for pattern, tag in rules if re.search(pattern, text)]
    status = re.search(r"\b(400|401|403|404|408|429|499|500|502|503|504)\b", text)
    if status:
        tags.insert(0, "HTTP " + status[1])
    return " ".join(tags[:3]) or REDACTED


def timestamp(row):
    ts = row.get("ts")
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts).timestamp()
        except (ValueError, OSError, OverflowError):
            return 0
    return num(ts) or 0


def clock(ts):
    if 0 < ts < 253402214400:
        return datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M:%S")
    return None


def tail(path, match, limit=10):
    """Scan newest first with bounded I/O. A partially written last line is harmless."""
    try:
        with path.open("rb") as src:
            size = src.seek(0, 2)
            start = max(0, size - 4 * 1024 * 1024)
            src.seek(start)
            lines = src.read(4 * 1024 * 1024).splitlines()
    except OSError:
        return [], "missing/unreadable"
    found = []
    for line in reversed(lines[1 if start else 0 :]):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and match(row):
            found.append(row)
            if len(found) >= limit:
                break
    return found, "tail_only" if start and len(found) < limit else None


def probe(port, path, password=None):
    # No environment proxies, redirects, retries, or credential-bearing error strings.
    if port == 8080 and not password:
        return "no_auth", {}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.2)
    try:
        headers = (
            {"Authorization": "Bearer " + str(password)}
            if port == 8080 and password
            else {}
        )
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            return response.status, {}
        raw = response.read(5 * 1024 * 1024 + 1)
        if len(raw) > 5 * 1024 * 1024:
            return "too_large", {}
        return 200, obj(json.loads(raw))
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return "unavailable", {}
    finally:
        conn.close()


def journal(lines):
    """Count warnings and errors without copying MESSAGE, URLs or request details."""
    result = {}
    if lines is None:
        return "not_supplied"
    for count, line in enumerate(lines, 1):
        if count == 2000:
            result["tail_limit"] = 2000
        if line.strip() == "unavailable":
            return "unavailable"
        try:
            row = obj(json.loads(line))
        except (ValueError, RecursionError):
            continue
        unit = {
            "aistudio-api.service": "PG",
            "pg-lax1-tunnel.service": "tunnel",
            "cloudflared-pg.service": "tunnel",
        }.get(row.get("_SYSTEMD_UNIT", ""))
        message = str(row.get("MESSAGE", ""))
        level = re.search(
            r"\b(WARN(?:ING)?|ERR(?:OR)?|CRITICAL|FATAL)\b", message, re.I
        )
        priority = str(row.get("PRIORITY", "6"))
        if not unit or (not level and priority not in {"0", "1", "2", "3", "4"}):
            continue
        if (
            "/pool/extension/sync" in message
            and "INFO" in message
            and priority not in {"0", "1", "2", "3", "4"}
        ):
            continue
        kind = (
            "WARN"
            if (level and level[1].upper().startswith("W"))
            or (not level and priority == "4")
            else "ERR"
        )
        key = f"{unit} {kind} {reason(message) or 'other'}"
        ts = str(row.get("__REALTIME_TIMESTAMP", ""))
        item = result.setdefault(key, [0, None])
        item[0] += 1
        if ts.isdigit() and len(ts) <= 18:
            item[1] = clock(int(ts) / 1e6)
    return result


def messages(payload):
    return rows(payload.get("messages") or payload.get("contents"))


def chars(message):
    body = message.get("content", message.get("parts"))
    if isinstance(body, str):
        return len(body)
    return sum(len(p["text"]) for p in rows(body) if isinstance(p.get("text"), str))


def function_name(tool):
    return label(
        (obj(tool.get("function")) or tool).get("name"),
        r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}",
    )


def topology(payload):
    result = []
    for n, message in enumerate(messages(payload)):
        role = enum(
            message.get("role"),
            {"system", "developer", "user", "assistant", "tool", "function", "model"},
        )
        calls = rows(message.get("tool_calls"))
        calls += [
            obj(p["functionCall"])
            for p in rows(message.get("parts"))
            if "functionCall" in p
        ]
        names = [function_name(t) for t in calls]
        result.append([n, role, chars(message), names])
    return result


def tool_choice(value):
    if isinstance(value, str):
        return (
            enum(value, {"auto", "none", "required", "any", "AUTO", "ANY", "NONE"})
            or REDACTED
        )
    data = obj(value)
    return (
        function_name(data)
        or enum(
            obj(data.get("functionCallingConfig")).get("mode"),
            {"AUTO", "ANY", "NONE", "VALIDATED"},
        )
        or enum(data.get("type"), {"function", "custom"})
    )


def diff_payload(a, b):
    """Only metadata about differences. Never return a value from either payload."""
    missing = object()

    def changed(x, y):
        return sorted(
            label(k, r"[a-zA-Z_][a-zA-Z0-9_]{0,48}") or "?"
            for k in x.keys() | y.keys()
            if x.get(k, missing) != y.get(k, missing)
        )

    changes = []
    for n, (x, y) in enumerate(zip(messages(a), messages(b), strict=True)):
        if x != y:
            changes.append([n, changed(x, y)])
    return {"keys": changed(a, b), "changed_count": len(changes), "messages": changes}


def pairs(details):
    last = {}
    result = []
    for n, row in enumerate(details):
        caller = row.get("caller")
        prev = last.get(caller)
        last[caller] = n
        if prev is None:
            continue
        old = details[prev]
        gap = timestamp(old) - timestamp(row)
        a, b = (obj(r.get("request_payload")) for r in (old, row))
        if not (timestamp(row) and 0 <= gap < 5 and a and b):
            continue
        if not any(k in a and k in b for k in ("messages", "contents")):
            continue
        if len(messages(a)) != len(messages(b)):
            continue
        counts = [
            obj(obj(r.get("inspection")).get("message_topology")).get("message_count")
            for r in (old, row)
        ]
        if counts[0] != counts[1]:
            continue
        result.append(
            {
                "slots": [prev, n],
                "gap_ms": round(gap * 1000, 2),
                "partial": bool(old.get("truncation") or row.get("truncation")),
                **diff_payload(a, b),
            }
        )
    return result


def describe(row, caller):
    info, error = obj(row.get("inspection")), obj(row.get("error_context"))
    flags = obj(info.get("gateway_flags"))
    tools = obj(info.get("tools_and_schema"))
    meta = obj(info.get("message_topology"))
    body = obj(row.get("request_payload"))
    names = tools.get("tool_names") or []
    names = [function_name({"name": t}) for t in names] or [
        function_name(t) for t in rows(body.get("tools") or body.get("functions"))
    ]
    topology_rows = topology(body)
    fmt = tools.get("response_format_type") or obj(body.get("response_format")).get(
        "type"
    )
    return [
        caller,
        clock(timestamp(row)),
        label(row.get("slot_id"), SLOT_ID),
        enum(row.get("failure_kind"), KINDS),
        num(row.get("duration_ms")),
        num(error.get("http_status")),
        label(error.get("finish_reason"), r"[A-Za-z_]{1,40}"),
        reason(error.get("error_message")),
        model(info.get("requested_model") or body.get("model")),
        model(info.get("resolved_model")),
        flag(flags.get("stream", body.get("stream"))),
        flag(flags.get("fake_stream")),
        flag(flags.get("anti_truncation")),
        enum(
            flags.get("auto_yield_reason"),
            {
                "tools",
                "json_schema / JSON",
                "tools + json_schema / JSON",
                "tool_choice=none",
            },
        ),
        names,
        tool_choice(body.get("tool_choice") or tools.get("tool_choice")),
        label(fmt, r"[a-zA-Z_/.-]{1,40}"),
        num(meta.get("message_count", len(topology_rows))),
        num(meta.get("text_chars", sum(m[2] for m in topology_rows))),
        [m for m in meta.get("detected_markers", []) if enum(m, MARKERS)],
        label(error.get("account_id")),
        row.get("_detail_status", "partial" if row.get("truncation") else "ok"),
        topology_rows,
    ]


def table(columns, data):
    return {"columns": columns.split(), "rows": data}


def collect(args, root=ROOT, fetch=probe, lines=None):
    import yaml
    from dotenv import dotenv_values

    issues = {}
    try:
        password = dotenv_values(root / ".env").get("AISTUDIO_WEB_PASSWORD")
    except (OSError, ValueError):
        password = None
    try:
        keys = rows(
            obj(yaml.safe_load((root / "config.yaml").read_text("utf8"))).get(
                "api_keys"
            )
        )
    except (OSError, ValueError, yaml.YAMLError):
        keys = []
        issues["config"] = "unavailable"
    names = {
        r.get("key"): r.get("name")
        for r in keys
        if isinstance(r.get("key"), str) and r["key"]
    }
    known = {r["name"] for r in keys if isinstance(r.get("name"), str)} | {
        "default",
        "sillytavern",
    }
    ge_alias = {name.replace("/", "_"): name for name in known if "/" in name}
    keyword = (args.caller or "").strip().casefold()
    focus = bool(keyword or args.slot)
    since = time.time() - 60 * args.minutes if args.minutes else 0

    def caller(row):
        name = row.get("caller") or row.get("key") or ""
        mapped = str(names.get(str(name), name) or "")
        if "caller" not in row and mapped not in known:
            return ge_alias.get(mapped, mapped)
        return mapped

    def display(name):
        if name in known:
            return label(name, r"[\w. /+՞()（）-]{1,64}")
        # Unknown historical names or raw GE credentials must never be echoed.
        return (
            "unknown-" + hashlib.sha256(name.encode()).hexdigest()[:6] if name else None
        )

    def matches(row):
        return (
            keyword in caller(row).casefold()
            or keyword in str(row.get("key", "")).casefold()
        ) and timestamp(row) >= since

    def get(port, path):
        status, body = fetch(port, path, password if port == 8080 else None)
        if status != 200:
            issues[path] = status
        return body

    def get_tunnel():
        path = "/api/status"
        status, body = fetch(20249, path, None)
        if status == "unavailable":
            path = "/ready"
            status, body = fetch(20248, path, None)
            ready = num(body.get("readyConnections"))
        else:
            ready = sum(p.get("status") == "running" for p in rows(body.get("tcp")))
        if status != 200:
            issues[path] = status
        return {"http": status, "readyConnections": ready}

    with ThreadPoolExecutor(max_workers=6) as pool:
        tunnel = pool.submit(get_tunnel)
        activity, accounts, slots, ge = list(
            pool.map(
                lambda target: get(*target),
                [
                    (8080, "/api/pool/activity?limit=500"),
                    (8080, "/rotation/accounts"),
                    (8080, SLOTS),
                    (8800, "/health"),
                ],
            )
        )
        groups = rows(slots.get("groups"))
        recent = []
        summary = []
        for group in groups:
            items = [
                dict(r, caller=group.get("caller")) for r in rows(group.get("items"))
            ]
            items = sorted(
                (
                    r
                    for r in items
                    if matches(r) and (not args.slot or r.get("slot_id") == args.slot)
                ),
                key=timestamp,
                reverse=True,
            )
            if items:
                latest = items[0]
                summary.append(
                    [
                        display(caller(latest)),
                        len(items),
                        enum(latest.get("failure_kind"), KINDS),
                        clock(timestamp(latest)),
                    ]
                )
                recent.extend(items)
        recent.sort(key=timestamp, reverse=True)
        if args.slot and not keyword:
            keyword = caller(recent[0]).casefold() if recent else "\0"

        def detail(row):
            slot = row.get("slot_id")
            if not isinstance(slot, str) or not re.fullmatch(SLOT_ID, slot):
                return dict(row, _detail_status="invalid_id")
            status, body = fetch(8080, SLOTS + "/" + slot, password)
            if (
                status != 200
                or body.get("slot_id") != slot
                or body.get("caller") != row.get("caller")
            ):
                return dict(row, _detail_status="unavailable")
            return body

        details = list(pool.map(detail, recent[:20])) if focus else []
        if focus and len(recent) > len(details):
            issues["slots_omitted"] = len(recent) - len(details)

    totals = obj(activity.get("totals"))
    report = {
        "time": clock(time.time()),
        "zone": "+08:00",
        "PG": {
            "active": num(activity.get("active")),
            "totals": {k: num(totals.get(k)) for k in ("ok", "error", "avg_ms")},
        },
        "GE": {"ok": flag(ge.get("ok")), "http": issues.get("/health", 200)},
        "tunnel": tunnel.result(),
        "accounts": table(
            "id email enabled tier available session_expired cooldown_s avoid75_s model_cooldowns",
            [
                [
                    label(k),
                    mask_email(a.get("email")),
                    flag(a.get("enabled")),
                    label(a.get("tier")),
                    flag(a.get("is_available")),
                    flag(a.get("session_expired")),
                    num(a.get("cooldown_remaining")),
                    num(a.get("network_avoid_remaining")),
                    len(obj(a.get("model_cooldowns"))),
                ]
                for k, a in accounts.items()
                if isinstance(a, dict)
            ],
        ),
    }
    if args.slot and not recent:
        issues["slot"] = "not_found_in_selection"
    if focus:
        report["matches"] = [
            {"name": display(r["name"]), "restricted": restricted(r.get("allowed_models"))}
            for r in keys
            if keyword
            and isinstance(r.get("name"), str)
            and keyword in r["name"].casefold()
        ]
        report["slots"] = table(
            "caller time slot_id failure_kind ms http finish_reason error_message requested_model resolved_model "
            "stream fake_stream anti_truncation auto_yield_reason tools tool_choice response_format message_count "
            "text_chars detected_markers account_id detail topology[index,role,chars,tool_calls_names]",
            [describe(r, display(caller(r))) for r in details],
        )
        report["possible_duplicates"] = pairs(details)
    else:
        report["failures"] = table("caller count latest_kind latest_time", summary)

    items = [
        r
        for r in rows(activity.get("items"))
        if matches(r) and (focus or r.get("status") != "ok")
    ]
    report["activity"] = table(
        "caller time id status model account_id ms in out error",
        [
            [
                display(caller(r)),
                clock(timestamp(r)),
                label(r.get("id")),
                enum(r.get("status"), STATUS),
                model(r.get("model")),
                label(r.get("account_id")),
                num(r.get("duration_ms")),
                num(r.get("prompt_tokens")),
                num(r.get("completion_tokens")),
                reason(r.get("error")),
            ]
            for r in items[: args.limit]
        ],
    )
    errors, issue = tail(root / "data/errors.jsonl", matches)
    if issue:
        issues["errors"] = issue
    report["errors"] = table(
        "caller time id status code source model account_id message",
        [
            [
                display(caller(r)),
                clock(timestamp(r)),
                label(r.get("id")),
                num(r.get("status")),
                label(r.get("code")),
                label(r.get("source")),
                model(r.get("model")),
                label(r.get("account_id")),
                reason(r.get("message")),
            ]
            for r in errors
        ],
    )
    if focus:
        usage, issue = tail(root.parent / "ge-vps/usage.jsonl", matches)
        if issue:
            issues["usage"] = issue
        report["usage"] = table(
            "caller time status model stream latency_s in out",
            [
                [
                    display(caller(r)),
                    clock(timestamp(r)),
                    enum(r.get("status"), STATUS),
                    model(r.get("model")),
                    flag(r.get("stream")),
                    num(r.get("latency")),
                    num(r.get("prompt_tokens")),
                    num(r.get("output_tokens")),
                ]
                for r in usage
            ],
        )
    # A single caller is common to all four tables. Carry it once in the header.
    if focus:
        tables = [report[k] for k in ("slots", "activity", "errors", "usage")]
        unique = {r[0] for t in tables for r in t["rows"]}
        if len(unique) == 1:
            report["caller"] = unique.pop()
            for t in tables:
                t["columns"].pop(0)
                for r in t["rows"]:
                    r.pop(0)
    report["journal"] = {"minutes": args.minutes or 30, "warnings": journal(lines)}
    if issues:
        report["issues"] = issues
    return report, [s for s in [password, *names] if isinstance(s, str) and s]


def encode(report: dict[str, Any], secrets=()) -> bytes:
    """Enforce a byte budget on complete UTF-8 JSON, retaining each evidence source."""

    def scrub(value: Any) -> Any:
        if isinstance(value, str):
            return (
                REDACTED
                if any(s == value or (len(s) >= 5 and s in value) for s in secrets)
                else value
            )
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, dict):
            return {k: scrub(v) for k, v in value.items()}
        return value

    report = scrub(report)

    def dump():
        text = json.dumps(
            report, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        return (text + "\n").encode("utf8")

    data = dump()
    if len(data) <= MAX_OUTPUT:
        return data
    omitted = report["omitted"] = {}
    for pair in report.get("possible_duplicates", []):
        if len(pair["messages"]) > 12:
            omitted["diff_rows"] = (
                omitted.get("diff_rows", 0) + len(pair["messages"]) - 12
            )
            pair["messages"] = pair["messages"][:12]
    slots = report.get("slots", {}).get("rows", [])
    for index in reversed(range(len(slots))):
        topology_rows = slots[index][-1]
        while len(topology_rows) > 4 and len(data) > MAX_OUTPUT:
            count = min(len(topology_rows) - 4, max(1, (len(data) - MAX_OUTPUT) // 24))
            del topology_rows[2 : 2 + count]
            key = f"slots[{index}].messages"
            omitted[key] = omitted.get(key, 0) + count
            data = dump()
    for key in ("activity", "usage", "errors", "failures", "slots", "accounts"):
        records = report.get(key, {}).get("rows", [])
        while len(data) > MAX_OUTPUT and len(records) > (2 if key == "slots" else 1):
            records.pop()
            omitted[key] = omitted.get(key, 0) + 1
            data = dump()
    if len(data) > MAX_OUTPUT:
        return (
            b'{"issues":{"output":"oversized metadata; narrow caller or use --slot"}}\n'
        )
    return data


def remote_command(args):
    minutes = args.minutes or 30
    journal_cmd = (
        "sudo -n journalctl -q --no-pager -u aistudio-api -u pg-lax1-tunnel -u cloudflared-pg "
        f"--since '-{minutes}m' -n 2000 -o json --output-fields=_SYSTEMD_UNIT,PRIORITY,MESSAGE 2>/dev/null"
    )
    argv = [
        "sudo",
        "-n",
        "-u",
        "aigateway",
        REMOTE + "/.venv/bin/python",
        "-B",
        REMOTE + "/scripts/diag.py",
        "--journal-stdin",
        "--limit",
        str(args.limit),
    ]
    if args.minutes:
        argv += ["--minutes", str(args.minutes)]
    if args.slot:
        argv += ["--slot", args.slot]
    if args.caller:
        argv += ["--", args.caller]
    return f"({journal_cmd} || echo unavailable) | " + shlex.join(argv)


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("caller", nargs="?")
    parser.add_argument("--limit", type=int, default=10, help="activity rows (1-500)")
    parser.add_argument(
        "--minutes", type=int, help="lookback for all sources (journal defaults to 30)"
    )
    parser.add_argument("--slot", help="one exact failure slot ID")
    parser.add_argument(
        "--journal-stdin", action="store_true", help="read journalctl JSON from stdin"
    )
    parser.add_argument("--ssh", metavar="CONFIG", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 500 or (
        args.minutes is not None and not 1 <= args.minutes <= 525600
    ):
        parser.error("invalid limit or time window")
    if args.slot and not re.fullmatch(SLOT_ID, args.slot):
        parser.error("invalid slot ID")
    return args


def main():
    args = parse()
    if args.ssh:
        return subprocess.call(["ssh", "-F", args.ssh, "lan-125", remote_command(args)])
    report, secrets = collect(args, lines=sys.stdin if args.journal_stdin else None)
    sys.stdout.buffer.write(encode(report, secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
