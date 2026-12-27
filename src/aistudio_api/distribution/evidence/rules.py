"""Six read-time rules. No database, request state, decisions or mutable grades."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import product

from . import network, schema as s, snapshots as env, text

LABELS = {
    "R1": "同一浏览器配置实例",
    "R2": "跨维交叉关联",
    "R3": "跨号续聊或网关长文复用",
    "M1": "同期共享国内固网出口",
    "M2": "个性化桌面环境一致",
    "M3": "单段回声或浏览器弱信标",
}


@dataclass
class Player:
    sid: int
    uid: str
    observations: dict[str, dict[str, dict]] = field(default_factory=dict)
    snapshots: list[dict] = field(default_factory=list)
    turns: list[dict] = field(default_factory=list)
    generated: dict[str, float] = field(default_factory=dict)
    received: set[str] = field(default_factory=set)


@dataclass
class Facts:
    masks: list[int]
    counts: dict[tuple[int, str], int]
    proxies: set[str]
    hosts: dict[str, str]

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


def _personal(a: dict, b: dict, k: int, facts: Facts) -> list[str]:
    fonts = (env.names(a, "fonts") & env.names(b, "fonts")) - env.DEFAULT_FONTS
    if k == 2 and len(fonts) >= 6:
        return ["fonts"]
    extras = env.names(a, "extensions", "wallets")
    if (
        len(fonts) >= 3
        and any(2 <= facts.frequency("fonts", v)["k"] <= 5 for v in fonts)
        and len(extras) >= 3
        and extras == env.names(b, "extensions", "wallets")
        and any(
            2 <= facts.count(env.EXTRA, s.digest(s.encode(v)).hex()) <= 5
            for v in extras
        )
    ):
        return ["fonts", "extensions"]
    return []


@dataclass
class _Candidate:
    proof: dict
    fresh: bool

    @property
    def priority(self) -> tuple:
        return (
            self.fresh,
            "requests" in self.proof,
            max(self.proof["window"]),
            -self.proof.get("delta", 0),
        )


class _Matches:
    """Keep the full fingerprint set separate from the displayed witnesses."""

    def __init__(self, dismissed: frozenset[str]):
        self.dismissed = dismissed
        self.tokens: set[str] = set()
        self.candidates: dict[str, list[_Candidate]] = defaultdict(list)

    def add(self, code: str, proof: dict, tokens: set[str]) -> None:
        self.tokens.update(tokens)
        self.candidates[code].append(_Candidate(proof, not tokens <= self.dismissed))

    def combine(self, code: str, components: list[_Candidate]) -> None:
        # A later observation outside the seven-day window must not hide a
        # qualifying combination. Each component already contributed its tokens.
        for component, ip in product(components, self.candidates["M1"]):
            a, b = ip.proof["window"], component.proof["window"]
            if max(min(a), min(b)) - min(max(a), max(b)) > 7 * s.DAY:
                continue
            token = f"R2:{code}"
            proof = {
                **component.proof,
                "component_details": [ip.proof, component.proof],
                "components": ["M1", code],
            }
            self.tokens.add(token)
            fresh = token not in self.dismissed or ip.fresh or component.fresh
            self.candidates["R2"].append(_Candidate(proof, fresh))
            break

    def representatives(self, facts: Facts) -> list[dict]:
        candidates = self.candidates
        for items in candidates.values():
            items.sort(key=lambda item: item.priority, reverse=True)
        # R1 subsumes weak beacons, R3 subsumes single echoes. Keep an
        # independent new weak witness visible alongside a dismissed strong one.
        weak = []
        visible = []
        for item in candidates.get("M3", []):
            stronger = candidates.get("R3" if "requests" in item.proof else "R1")
            if not stronger:
                weak.append(item)
            if not stronger or (
                self.dismissed and item.fresh and not stronger[0].fresh
            ):
                visible.append(item)
        candidates["M3"] = visible
        if candidates.get("M1"):
            self.combine("M2", candidates.get("M2", []))
            self.combine("M3", weak)
        best = {
            code: max(items, key=lambda item: item.priority)
            for code, items in candidates.items()
            if items
        }
        # Both the comparison viewer and retention take the first RP proof.
        order = sorted(
            (code for code in LABELS if code in best),
            key=lambda code: not best[code].fresh,
        )
        return [
            dict(
                rule_code=code,
                label=LABELS[code],
                N=len(facts.masks),
                **best[code].proof,
            )
            for code in order
        ]


def _terminal(left: Player, right: Player, facts: Facts, matches: _Matches) -> None:
    if not left.snapshots or not right.snapshots:
        return
    right_by_core: dict[str, list[dict]] = defaultdict(list)
    for b in right.snapshots:
        key = b.get("_core_hex")
        if key is None:
            core_raw = env.core(b["fields"])
            key = s.digest(core_raw).hex() if core_raw else ""
        if key:
            right_by_core[key].append(b)
    if not right_by_core:
        return
    for a in left.snapshots:
        key = a.get("_core_hex")
        if key is None:
            core_raw = env.core(a["fields"])
            key = s.digest(core_raw).hex() if core_raw else ""
        if not key or key not in right_by_core:
            continue
        k = facts.count(env.CORE, key)
        x = a["fields"]
        if not (2 <= k <= 8 and _desktop(x)):
            continue
        for b in right_by_core[key]:
            y = b["fields"]
            if not _desktop(y):
                continue
            marks = _personal(x, y, k, facts)
            if marks:
                matches.add(
                    "M2",
                    {
                        "k": k,
                        "n": facts.n((*env.HARDWARE, *env.RENDER)),
                        "markers": marks,
                        "snapshots": [a["snapshot_id"], b["snapshot_id"]],
                        "window": [a["last_at"], b["last_at"]],
                    },
                    {f"M2:{key}"},
                )


def _fixed_ips(player: Player, facts: Facts) -> dict[tuple[str, str], set[float]]:
    result: dict[tuple[str, str], set[float]] = {}
    for snap in player.snapshots:
        data = snap["fields"]
        if network.is_mobile_client(data):
            continue
        direct = data.get("cn_direct_ip")
        prefix, ipv6 = data.get("ipv6_prefix"), data.get("ipv6")
        addresses = []
        if (
            direct
            and direct == data.get("gateway_ip")
            and data.get("country") == "CN"
            and direct not in facts.proxies
            and network.classify(data, direct, facts.hosts.get(direct, "")) == "fixed"
        ):
            addresses.append(("cn_direct_ip", direct))
        if (
            prefix
            and ipv6
            and network.is_cn_residential_ipv6(ipv6)
            and prefix not in facts.proxies
            and ipv6 not in facts.proxies
            and network.classify(data, ipv6, facts.hosts.get(ipv6, ""))
            not in ("cloud", "education", "cellular", "cgnat")
        ):
            addresses.append(("ipv6_prefix", prefix))
        for name, value in addresses:
            obs = player.observations.get(name, {}).get(value)
            if obs and 2 <= obs["k"] <= 16:
                result.setdefault((name, value), set(obs["times"])).update(
                    (snap["first_at"], snap["last_at"])
                )
    return result


def _identity(left: Player, right: Player, facts: Facts, matches: _Matches) -> None:
    for name in ("cookie_did", "storage_did", "etag_did"):
        a, b = left.observations.get(name, {}), right.observations.get(name, {})
        for value in sorted(a.keys() & b.keys()):
            x, y = a[value], b[value]
            if not 2 <= x["k"] <= 256:
                continue
            xs = x["times"] or [x["last_at"]]
            ys = y["times"] or [y["last_at"]]
            # Use the minimum gap for the tier and the latest qualifying pair for display.
            u, v = min(product(xs, ys), key=lambda p: abs(p[0] - p[1]))
            old = abs(u - v) > 30 * s.DAY and name != "etag_did"
            if name == "etag_did":
                u, v = xs[-1], ys[-1]
            elif not old:
                u, v = max(
                    ((i, j) for i, j in product(xs, ys) if abs(i - j) <= 30 * s.DAY),
                    key=max,
                )
            code = "M3" if old or name == "etag_did" else "R1"
            matches.add(
                code,
                {
                    "k": x["k"],
                    "n": facts.n((name,)),
                    "field": name,
                    "window": [u, v],
                    "note": "跨月无交叉·疑似旧机流转" if old else "",
                },
                {f"{code}:{name}:{value}"},
            )
    xs, ys = _fixed_ips(left, facts), _fixed_ips(right, facts)
    for key in sorted(xs.keys() & ys.keys()):
        name, value = key
        for u, v in product(xs[key], ys[key]):
            gap = abs(u - v)
            if gap > 7200:
                continue
            matches.add(
                "M1",
                {
                    "k": left.observations[name][value]["k"],
                    "n": facts.n((name,)),
                    "field": name,
                    "window": [u, v],
                    "delta": gap,
                    "verified_direct": name == "cn_direct_ip",
                },
                {f"M1:{name}:{value}"},
            )
    _terminal(left, right, facts, matches)


def _conversation(a: Player, b: Player, facts: Facts, matches: _Matches) -> None:
    common = {
        h
        for h in a.generated.keys() & b.received
        if 1 <= facts.count(text.OUTPUT_ANCHOR, h) <= 2
    }
    if not common:
        return
    for turn in b.turns:
        incoming = {
            h: (i, start, end)
            for h, i, start, end in turn["in_hits"]
            if h in common and b.generated.get(h, float("inf")) >= turn["at"]
        }
        if not incoming:
            continue
        for origin in a.turns:
            if origin["end"] >= turn["at"]:
                continue
            matched: list[str] = []
            tokens: set[str] = set()
            last = -1
            # Winnowing emits monotonically increasing output positions.
            for h, start, end in origin["out_anchors"]:
                if h not in incoming:
                    continue
                # Overlap limits the tier, not the fingerprint snapshot.
                tokens.add(f"echo:{h}")
                if start < last:
                    continue
                i, x, y = incoming[h]
                if any(
                    i == j and x < v and u < y
                    for j, u, v in (incoming[key] for key in matched)
                ):
                    continue
                last = end
                matched.append(h)
            if not matched:
                continue
            code = "R3" if len(matched) >= 2 else "M3"
            if code == "R3":
                tokens.add("rule:R3")
            matches.add(
                code,
                {
                    "k": max(facts.count(text.OUTPUT_ANCHOR, h) for h in matched),
                    "n": facts.n(("output_text",)),
                    "reason": "gateway_echo",
                    "blocks": matched,
                    "requests": {a.uid: origin["id"], b.uid: turn["id"]},
                    "window": [origin["at"], turn["at"]],
                },
                tokens,
            )


def evaluate(
    left: Player, right: Player, facts: Facts, dismissed: frozenset[str] = frozenset()
) -> tuple[list[dict], set[str]]:
    matches = _Matches(dismissed)
    _identity(left, right, facts, matches)
    _conversation(left, right, facts, matches)
    _conversation(right, left, facts, matches)
    return matches.representatives(facts), matches.tokens
