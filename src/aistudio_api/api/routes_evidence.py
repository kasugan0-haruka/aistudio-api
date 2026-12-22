"""Claim diagnostics and authenticated distribution evidence views."""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from aistudio_api.distribution.client_meta import extract_client_metadata
from aistudio_api.distribution.evidence import (
    alignment,
    portal,
    query,
    schema,
    snapshots,
)
from aistudio_api.distribution.store import distribution_store as db

from . import routes_claim as claim

public = APIRouter(prefix="/claim")
admin = APIRouter(prefix="/evidence")
MAX_PROBE = 65536
ALLOWED = set(schema.FIELDS) - {
    "cookie_did",
    "storage_did",
    "etag_did",
    "api_device",
    "gateway_ip",
    "country",
    "user_agent",
    "request_text",
    "output_text",
}
IP_FIELDS = {
    "cn_direct_ip",
    "ipv6",
    "webrtc_ipv4",
    "webrtc_ipv6",
    "dns_ip",
    "trace_local",
    "trace_chatgpt",
    "trace_claude",
    "trace_cloudflare",
}


def _ip(key: str, value: str) -> str | None:
    if "%" in value:
        return None
    try:
        if key == "ipv6_prefix":
            network = ipaddress.IPv6Network(value.strip(), strict=False)
            return str(network) if network.prefixlen == 64 else None
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if key in {"cn_direct_ip", "webrtc_ipv4"} and address.version != 4:
        return None
    if key in {"ipv6", "webrtc_ipv6"} and address.version != 6:
        return None
    return str(address)


def _observe(request: Request, response: Response, fields: dict) -> None:
    did = claim._device_id(request, response)
    uid = claim.get_session_discord_id(request)
    meta = extract_client_metadata(request)
    signed = claim.read_claim_cookie(
        claim._COOKIE_DEVICE,
        request.cookies.get(claim._COOKIE_DEVICE, ""),
        claim._DEVICE_TTL,
    )
    if not uid and signed != did:
        return
    if not portal.allow(meta.ip, uid, did):
        return
    if uid and db.get_verified_user(
        uid, verify_ttl_days=claim._VERIFY_TTL_DAYS, read_only=True
    ):
        if fields.keys() != {"etag_did"}:
            fields = {**portal.pending(did), **fields}
            claim.add_observation_metadata(request, did, meta, fields)
        snapshots.submit(uid, fields)
    elif signed == did:
        defaults: dict = {}
        claim.add_observation_metadata(request, did, meta, defaults)
        portal.pending(did, fields, defaults=defaults)


@public.get("/etag", include_in_schema=False)
def etag(request: Request) -> Response:
    token = (
        request.headers.get("if-none-match", "").strip().removeprefix("W/").strip('"')
    )
    value = claim.read_claim_cookie("etag_did", token, claim._DEVICE_TTL)
    valid = bool(value and re.fullmatch(r"etag_[0-9a-f]{32}", value))
    if not valid:
        value = "etag_" + secrets.token_hex(16)
        token = claim.sign_claim_cookie("etag_did", value)
    response = Response(
        status_code=304 if valid else 200,
        headers={
            "ETag": f'"{token}"',
            "Cache-Control": "private, no-cache, must-revalidate",
        },
    )
    if request.headers.get("sec-fetch-site", "same-origin") == "same-origin":
        _observe(request, response, {"etag_did": value})
    return response


def _probe_fields(data: dict) -> dict:
    fields = {}
    for key in ALLOWED.intersection(data):
        value = data[key]
        if key in IP_FIELDS or key == "ipv6_prefix":
            if isinstance(value, str) and (address := _ip(key, value)):
                fields[key] = address
        elif isinstance(value, (str, int, float, bool)) or (
            isinstance(value, list) and all(isinstance(i, str) for i in value)
        ):
            fields[key] = value[:128] if isinstance(value, list) else value
    return fields


@public.post("/probe", status_code=204, include_in_schema=False)
async def probe(request: Request) -> Response:
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        return response
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        return response
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_PROBE:
            return response
        raw.extend(chunk)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return response
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        return response
    fields = _probe_fields(data)
    token = data.get("storage_did")
    value = (
        claim.read_claim_cookie("storage_did", token, claim._DEVICE_TTL)
        if isinstance(token, str)
        else None
    )
    if not value or not re.fullmatch(r"storage_[0-9a-f]{32}", value):
        value = "storage_" + secrets.token_hex(16)
        response.headers["X-Claim-Sync"] = claim.sign_claim_cookie("storage_did", value)
    fields["storage_did"] = value
    _observe(request, response, fields)
    return response


class Pair(BaseModel):
    left_player_id: str
    right_player_id: str


class Compare(Pair):
    left_snapshot_id: int | None = None
    right_snapshot_id: int | None = None


class Payloads(Pair):
    left_request_id: str | None = None
    right_request_id: str | None = None
    left_sample_id: str | None = None
    right_sample_id: str | None = None


class Review(Pair):
    verdict: Annotated[str, Field(max_length=64)] = ""
    note: Annotated[str, Field(max_length=4000)] = ""


@admin.get("/subjects/{player_id}")
def subject(player_id: str) -> dict:
    result = query.subject_detail(player_id)
    if not (
        result["environment_snapshots"]
        or result["rp_slots"]
        or result["network_profiles"]
        or any(t["player_id"] == player_id for t in db.list_unified_tokens())
    ):
        raise HTTPException(404, "未找到账号")
    return result


@admin.post("/compare")
def compare(body: Compare) -> dict:
    return query.compare(**body.model_dump())


@admin.post("/compare/payloads")
def payloads(body: Payloads) -> dict:
    return alignment.compare_payloads(**body.model_dump())


@admin.post("/reviews")
def review(body: Review) -> dict:
    return query.review(**body.model_dump())


@admin.post("/pins/{pin_id}/release")
def release(pin_id: int) -> dict:
    return query.release(pin_id)
