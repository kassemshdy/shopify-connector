"""Calls to Shopify, and the checks on calls Shopify makes to us."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

SHOP_DOMAIN = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")
MAX_RETRIES = 4


class ShopifyError(Exception):
    """Shopify refused or failed a call; the message is safe to show a tenant."""


def normalize_shop(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"^https?://", "", value).split("/", 1)[0]
    if value.startswith("admin.shopify.com"):
        return ""
    if "." not in value:
        value = f"{value}.myshopify.com"
    return value


def is_shop_domain(value: str) -> bool:
    return bool(SHOP_DOMAIN.fullmatch(value))


def authorize_url(shop: str, *, api_key: str, scopes: str, redirect_uri: str, state: str) -> str:
    query = urlencode(
        {"client_id": api_key, "scope": scopes, "redirect_uri": redirect_uri, "state": state}
    )
    return f"https://{shop}/admin/oauth/authorize?{query}"


def verify_query_hmac(params: Mapping[str, str], secret: str) -> bool:
    received = params.get("hmac", "")
    message = "&".join(
        f"{k}={v}" for k, v in sorted(params.items()) if k not in ("hmac", "signature")
    )
    digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return bool(received) and hmac.compare_digest(digest, received)


def verify_webhook_hmac(body: bytes, header: str | None, secret: str) -> bool:
    if not header:
        return False
    digest = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(digest, header)


@dataclass(frozen=True)
class Grant:
    """An offline access token as Shopify issued it.

    Apps created from December 2026 on may only use expiring offline tokens
    (1 hour, renewed with a 90-day refresh token); requesting them costs older
    apps nothing, so every grant asks for one. ``expires_at`` is None for a
    token Shopify issued without expiry.
    """

    access_token: str
    scopes: str
    expires_at: datetime | None = None
    refresh_token: str | None = None
    refresh_expires_at: datetime | None = None


def _grant(data: dict[str, Any]) -> Grant:
    now = datetime.now(UTC)

    def after(key: str) -> datetime | None:
        seconds = data.get(key)
        return now + timedelta(seconds=int(seconds)) if seconds else None

    refresh = data.get("refresh_token")
    return Grant(
        access_token=str(data["access_token"]),
        scopes=str(data.get("scope", "")),
        expires_at=after("expires_in"),
        refresh_token=str(refresh) if refresh else None,
        refresh_expires_at=after("refresh_token_expires_in"),
    )


def _token_request(http: httpx.Client, shop: str, body: dict[str, str], what: str) -> Grant:
    response = http.post(f"https://{shop}/admin/oauth/access_token", json=body)
    if response.status_code != 200:
        raise ShopifyError(f"{what} failed ({response.status_code})")
    return _grant(response.json())


def exchange_code(
    http: httpx.Client, shop: str, *, api_key: str, api_secret: str, code: str
) -> Grant:
    return _token_request(http, shop, {
        "client_id": api_key, "client_secret": api_secret, "code": code, "expiring": "1",
    }, "token exchange")


def refresh_token(
    http: httpx.Client, shop: str, *, api_key: str, api_secret: str, refresh: str
) -> Grant:
    """A new access token and a new refresh token; the old refresh token retires."""
    return _token_request(http, shop, {
        "client_id": api_key, "client_secret": api_secret,
        "grant_type": "refresh_token", "refresh_token": refresh,
    }, "token refresh")


def verify_session_token(token: str, api_key: str, secrets: list[str]) -> str | None:
    """The shop a Shopify session token (an App Bridge id_token) was issued for, if valid."""
    for secret in secrets:
        try:
            claims = jwt.decode(
                token, secret, algorithms=["HS256"], audience=api_key, leeway=10,
                options={"require": ["exp", "dest", "aud"]},
            )
        except jwt.PyJWTError:
            continue
        shop = urlsplit(str(claims.get("dest", ""))).hostname or ""
        return shop if is_shop_domain(shop) else None
    return None


def token_exchange(
    http: httpx.Client, shop: str, *, api_key: str, api_secret: str, session_token: str
) -> Grant:
    """Swap a session token for the store's offline access token (managed install)."""
    return _token_request(http, shop, {
        "client_id": api_key,
        "client_secret": api_secret,
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": session_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
        "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "expiring": "1",
    }, "token exchange")


def revoke_token(http: httpx.Client, shop: str, token: str) -> None:
    http.delete(
        f"https://{shop}/admin/api_permissions/current.json",
        headers={"X-Shopify-Access-Token": token},
    )


def _reason(response: httpx.Response) -> str:
    """Shopify's own words for a refusal, short; never a token or a header."""
    try:
        errors = response.json().get("errors")
    except ValueError:
        return ""
    text = errors if isinstance(errors, str) else ""
    return f": {text[:200]}" if text else ""


class ShopifyClient:
    def __init__(self, http: httpx.Client, shop: str, token: str, api_version: str) -> None:
        self._http = http
        self._url = f"https://{shop}/admin/api/{api_version}/graphql.json"
        self._token = token

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(MAX_RETRIES + 1):
            response = self._http.post(
                self._url,
                json={"query": query, "variables": variables or {}},
                headers={"X-Shopify-Access-Token": self._token},
            )
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < MAX_RETRIES:
                    time.sleep(float(response.headers.get("Retry-After", 2**attempt)))
                    continue
                raise ShopifyError(f"Shopify unavailable ({response.status_code})")
            if response.status_code == 401:
                raise ShopifyError("the store's access token was refused")
            if response.status_code != 200:
                raise ShopifyError(f"Shopify answered {response.status_code}{_reason(response)}")
            body: dict[str, Any] = response.json()
            errors = body.get("errors")
            if errors:
                throttled = any(
                    (e.get("extensions") or {}).get("code") == "THROTTLED" for e in errors
                )
                if throttled and attempt < MAX_RETRIES:
                    time.sleep(2**attempt)
                    continue
                raise ShopifyError("; ".join(str(e.get("message")) for e in errors))
            return dict(body.get("data") or {})
        raise ShopifyError("Shopify kept throttling")


def raise_user_errors(result: Mapping[str, Any], ignore: tuple[str, ...] = ()) -> None:
    errors = [
        e
        for e in result.get("userErrors") or []
        if not any(word in str(e.get("message", "")).lower() for word in ignore)
    ]
    if errors:
        raise ShopifyError("; ".join(str(e.get("message")) for e in errors))
