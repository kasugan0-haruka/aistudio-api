"""Seven read-time rules. No database, request state, decisions or mutable grades."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from itertools import pairwise, product

from . import network, schema as s, snapshots as env, text

LABELS = {
    "R1": "同一浏览器配置实例",
    "R2": "跨维交叉关联",
    "R3": "跨号续聊或生长对话",
    "M1": "同期共享国内固网出口",
    "M2": "个性化桌面环境一致",
    "M3": "单段回声、首调尾链或浏览器信标",
    "M4": "个人额度耗尽后接力",
}


@dataclass
class Player:
    sid: int
    uid: str
    observations: dict[str, dict[str, dict]] = field(default_factory=dict)
    snapshots: list[dict] = field(default_factory=list)
    turns: list[dict] = field(default_factory=list)
    generated: dict[str, float] = field(default_factory=dict)
    private: set[str] = field(default_factory=set)


@dataclass
class Facts:
    masks: list[int]
    counts: dict[tuple[int, str], int]
    proxies: set[str]
    hosts: dict[str, str]
    denials: dict[str, float]

    n_cache: dict[tuple[str, ...], int] = field(default_factory=dict)

    def n(self, names: tuple[str, ...]) -> int:
        if names not in self.n_cache:
            needed = s.bits(s.mask(names))
            self.n_cache[names] = sum(m & needed == needed for m in self.masks)
        return self.n_cache[names]

    def count(self, kind: int, value: str) -> int:
        return self.counts.get((kind, value), 0)

    def frequency(self, name: str, value: object) -> dict:
        return {
            "k": self.count(s.KINDS[name], s.digest(s.encode(value)).hex()),
            "n": self.n((name,)),
            "N": len(self.masks),
        }

    def rare(self, key: str) -> int:
        return max(self.count(text.MESSAGE, key), self.count(text.SHORT, key))


def _desktop(d: dict) -> bool:
    platform = (str(d.get("platform", "")) + " " + str(d.get("user_agent", ""))).lower()
    if d.get("mobile") or any(
        x in platform
        for x in ("android", "ios", "ipad", "iphone", "mobile", "; wv", "webview")
    ):
        return False
    if "mac" in platform and d.get("touch_points"):
        return False
    if not any(x in platform for x in ("win", "linux", "mac", "cros")):
        return False
    return all(
        not d.get(k + "_noise") and d.get(k) == d.get(k + "_repeat")
        for k in ("canvas", "audio")
    )


def _dock(data: dict) -> tuple | None:
    keys = ("width", "height", "avail_width", "avail_height", "avail_left", "avail_top")
    if not all(isinstance(data.get(k), (float, int)) for k in keys):
        return None
    w, h, aw, ah, x, y = (data[k] for k in keys)
    if x != 0 or w != aw or y > 50 or h - ah > 140:
        return (w - aw, h - ah, x, y)
    return None


def _personal(a: dict, b: dict, facts: Facts) -> list[str]:
    markers = []
    if len((env.names(a, "fonts") & env.names(b, "fonts")) - env.DEFAULT_FONTS) >= 3:
        markers.append("fonts")
    extras = env.names(a, "extensions", "wallets")
    if (
        len(extras) >= 3
        and extras == env.names(b, "extensions", "wallets")
        and any(
            2 <= facts.count(env.EXTRA, s.digest(s.encode(v)).hex()) <= 5
            for v in extras
        )
    ):
        markers.append("extensions")
    if _dock(a) and _dock(a) == _dock(b):
        markers.append("dock")
    return markers


def _terminal(left: Player, right: Player, facts: Facts) -> dict | None:
    for a, b in product(left.snapshots, right.snapshots):
        x, y = a["fields"], b["fields"]
        core = env.core(x)
        if not core or core != env.core(y) or len(x.keys() & y.keys()) < 40:
            continue
        k = facts.count(env.CORE, s.digest(core).hex())
        if not (2 <= k <= 4 and _desktop(x) and _desktop(y)):
            continue
        marks = _personal(x, y, facts)
        if len(marks) >= 2:
            return {
                "k": k,
                "n": facts.n((*env.HARDWARE, *env.RENDER)),
                "markers": marks,
                "snapshots": [a["snapshot_id"], b["snapshot_id"]],
                "window": [a["last_at"], b["last_at"]],
            }
    return None


def _fixed_ips(player: Player, facts: Facts) -> dict[str, dict[float, bool]]:
    result: dict[str, dict[float, bool]] = {}
    for snap in player.snapshots:
        data = snap["fields"]
        if network.is_mobile_client(data):
            continue
        direct = data.get("cn_direct_ip")
        if (
            direct
            and direct not in facts.proxies
            and network.classify(data, direct, facts.hosts.get(direct, "")) == "fixed"
        ):
            verified = data.get("gateway_ip") == direct and data.get("country") == "CN"
            stamps = result.setdefault(direct, {})
            for at in (snap["first_at"], snap["last_at"]):
                stamps[at] = stamps.get(at, False) or verified
        prefix = data.get("ipv6_prefix")
        ipv6 = data.get("ipv6")
        if (
            prefix
            and ipv6
            and network.is_cn_residential_ipv6(ipv6)
            and prefix not in facts.proxies
            and ipv6 not in facts.proxies
            and network.classify(data, ipv6, facts.hosts.get(ipv6, ""))
            not in ("cloud", "education", "cellular")
        ):
            result.setdefault(prefix, {}).update(
                {snap["first_at"]: False, snap["last_at"]: False}
            )
    return result


def _identity(left: Player, right: Player, facts: Facts) -> dict[str, dict]:
    hits: dict[str, dict] = {}
    a = left.observations
    b = right.observations
    # Each signed channel is independent. A rotated cookie cannot veto another match.
    for name in ("cookie_did", "storage_did", "etag_did"):
        for value in sorted(a.get(name, {}).keys() & b.get(name, {}).keys()):
            x, y = a[name][value], b[name][value]
            if x["k"] >= 2:
                gap = max(x["first_at"], y["first_at"]) - min(
                    x["last_at"], y["last_at"]
                )
                old = gap > 30 * s.DAY and name != "etag_did"
                code = "M3" if old or name == "etag_did" else "R1"
                if name == "etag_did" and "M3" in hits:
                    continue
                if code == "R1":
                    hits.pop("M3", None)
                hits[code] = {
                    "k": x["k"],
                    "n": facts.n((name,)),
                    "field": name,
                    "window": [x["last_at"], y["last_at"]],
                    "note": "跨月无交叉·疑似旧机流转" if old else "",
                }
                if code == "R1":
                    break
        if "R1" in hits:
            break
    left_ips, right_ips = _fixed_ips(left, facts), _fixed_ips(right, facts)
    for value in sorted(left_ips.keys() & right_ips.keys()):
        name = "ipv6_prefix" if "/" in value else "cn_direct_ip"
        if value not in a.get(name, {}) or value not in b.get(name, {}):
            continue
        x = a[name][value]
        if 2 <= x["k"] <= 3:
            xs, ys = left_ips[value], right_ips[value]
            for u, v in product(xs, ys):
                gap = abs(u - v)
                if gap > 21600:
                    continue
                verified = xs[u] and ys[v]
                old_hit = hits.get("M1")
                if old_hit and (old_hit["verified_direct"], -old_hit["delta"]) >= (
                    verified,
                    -gap,
                ):
                    continue
                hits["M1"] = {
                    "k": x["k"],
                    "n": facts.n((name,)),
                    "field": name,
                    "window": [u, v],
                    "delta": gap,
                    "verified_direct": verified,
                }
    if terminal := _terminal(left, right, facts):
        hits["M2"] = terminal
    return hits


def _ordered(
    tail: list[dict], facts: Facts, excluded: set[str]
) -> dict[tuple[str, str, str], int]:
    result = {}
    for first, second in pairwise(tail):
        roles = [first["r"], second["r"]]
        pair = (first["m"], second["m"])
        if (
            roles[0] == roles[1]
            or excluded.intersection(pair)
            or first.get("n", 0) + second.get("n", 0) < 8
        ):
            continue
        seq = text.sequence_key(roles, list(pair)).hex()
        k = facts.count(text.PAIR, seq)
        if 2 <= k <= 5:
            result[(seq, pair[0], pair[1])] = k
    return result


def gateway_echo(
    origin: dict, turn: dict, receiver: Player, key: str, facts: Facts
) -> bool:
    return (
        origin["end"] < turn["at"]
        and key in origin["out"]
        and key not in receiver.generated
        and 2 <= facts.count(text.PARAGRAPH, key) <= 5
    )


def _conversation(
    a: Player,
    b: Player,
    facts: Facts,
    hits: dict[str, dict],
    growth_matches: set[tuple[int, int, str]] | None = None,
) -> None:
    outputs: dict[str, list[tuple[dict, int]]] = {}
    links: dict[tuple[str, str, str], dict] = {}
    starts: dict[tuple[str, str, str], dict] = {}
    excluded = a.private | b.private
    denied = []
    for req in a.turns:
        if req["id"] in facts.denials and req["tail"]:
            denied.append((facts.denials[req["id"]], req))
        for pos, key in enumerate(req["out"]):
            if key not in b.generated and 2 <= facts.count(text.PARAGRAPH, key) <= 5:
                outputs.setdefault(key, []).append((req, pos))
        if not req["active"]:
            continue
        for pair in _ordered(req["tail"], facts, excluded):
            if all(key in req["growth"] for key in pair[1:]):
                links.setdefault(pair, req)
            if req["first"]:
                starts.setdefault(pair, req)
    denied.sort(key=lambda item: item[0])
    times = [item[0] for item in denied]
    n = facts.n(("request_text",))
    for turn in b.turns:
        tail = turn["tail"]

        def hit(
            code: str,
            reason: str,
            origin: dict,
            k: int,
            keys: list[str],
            turn: dict = turn,
        ) -> None:
            if code not in hits or (
                code == "M3"
                and (
                    "requests" not in hits[code]
                    or (
                        reason == "gateway_echo"
                        and hits[code].get("reason") == "static_overlap"
                    )
                )
            ):
                hits[code] = {
                    "k": k,
                    "n": n,
                    "reason": reason,
                    "blocks": keys,
                    "requests": {a.uid: origin["id"], b.uid: turn["id"]},
                    "window": [origin["at"], turn["at"]],
                }

        echoes: dict[str, dict[str, int]] = {}
        for i, msg in enumerate(tail):
            if msg["r"] != "assistant":
                continue
            for key in msg["p"]:
                for origin, pos in outputs.get(key, ()):
                    seen = echoes.setdefault(origin["id"], {})
                    if key in seen or not gateway_echo(origin, turn, b, key, facts):
                        continue
                    k = facts.count(text.PARAGRAPH, key)
                    if i and tail[i - 1]["r"] == "user" and origin["tail"]:
                        user = tail[i - 1]["m"]
                        last = origin["tail"][-1]
                        if (
                            last["m"] == user
                            and last["r"] == "user"
                            and 2 <= facts.rare(user) <= 5
                        ):
                            hit(
                                "R3",
                                "gateway_echo",
                                origin,
                                max(k, facts.rare(user)),
                                [user, key],
                            )
                    for prev, p in seen.items():
                        if p < pos:
                            hit("R3", "gateway_echo", origin, k, [prev, key])
                            break
                    seen[key] = pos
                    hit("M3", "gateway_echo", origin, k, [key])
        if turn["active"]:
            for pair, k in _ordered(tail, facts, excluded).items():
                keys = list(pair[1:])
                if pair in links and links[pair]["at"] < turn["at"]:
                    hit("R3", "dynamic_growth", links[pair], k, keys)
                    if growth_matches is not None:
                        growth_matches.update(
                            (links[pair]["flow"], turn["flow"], key) for key in keys
                        )
                elif pair in starts and turn["first"]:
                    hit("M3", "static_overlap", starts[pair], k, keys)
        if not tail or not turn.get("ok", True) or turn["id"] in facts.denials:
            continue
        tip = tail[-1]
        key = tip["m"]
        if (
            tip["r"] != "user"
            or tip.get("n", 0) < 8
            or key in excluded
            or not 2 <= facts.rare(key) <= 5
        ):
            continue
        for _, prior in denied[
            bisect_left(times, turn["at"] - 900) : bisect_left(times, turn["at"])
        ]:
            old = prior["tail"][-1]
            if old["r"] == "user" and key == old["m"] and old.get("n", 0) >= 8:
                hit("M4", "personal_quota", prior, facts.rare(key), [key])
                break


def evaluate(left: Player, right: Player, facts: Facts) -> list[dict]:
    hits = _identity(left, right, facts)
    _conversation(left, right, facts, hits)
    _conversation(right, left, facts, hits)
    if "R3" in hits and hits.get("M3", {}).get("reason") in (
        "gateway_echo",
        "static_overlap",
    ):
        hits.pop("M3")
    if "M1" in hits:
        for code in ("M2", "M3", "M4"):
            if (
                code == "M3"
                and not hits["M1"]["verified_direct"]
                and hits.get(code, {}).get("reason") == "static_overlap"
            ):
                continue
            if code in hits:
                hits["R2"] = {
                    "component_details": [hits["M1"], hits[code]],
                    **hits[code],
                    "components": ["M1", code],
                }
                break
    return [
        dict(rule_code=code, label=LABELS[code], N=len(facts.masks), **hits[code])
        for code in LABELS
        if code in hits
    ]
