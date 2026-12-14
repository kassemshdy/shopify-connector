"""Expiring offline access tokens: asked for at every grant, renewed before they lapse."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.crypto import decrypt, encrypt
from app.models import Store
from app.services.sync import client_for
from app.shopify import ShopifyError
from tests.conftest import FakeRemote, connect, make_tenant

EXPIRING = {"access_token": "shpat_expiring", "scope": "read_products", "expires_in": 3600,
            "refresh_token": "shprt_first", "refresh_token_expires_in": 7776000}


def token_requests(remote: FakeRemote) -> list[dict[str, str]]:
    return [json.loads(r.content) for r in remote.requests
            if r.url.path == "/admin/oauth/access_token"]


def test_connecting_asks_for_an_expiring_token_and_keeps_its_refresh_token(
    client: TestClient, db: Session, settings: Settings, remote: FakeRemote
) -> None:
    remote.token_answer = EXPIRING
    _, key, _ = make_tenant(db, settings, "alpha")
    connect(client, key, "alpha")
    assert token_requests(remote)[0]["expiring"] == "1"
    store = db.scalars(select(Store)).one()
    db.refresh(store)
    assert store.refresh_token_enc and decrypt(settings, store.refresh_token_enc) == "shprt_first"
    assert "shprt_first" not in store.refresh_token_enc
    assert store.access_token_expires_at is not None
    assert store.access_token_expires_at > datetime.now(UTC) + timedelta(minutes=50)


def test_a_token_about_to_lapse_is_renewed_and_the_new_pair_kept(
    client: TestClient, db: Session, settings: Settings, remote: FakeRemote,
    http: httpx.Client,
) -> None:
    remote.token_answer = EXPIRING
    _, key, _ = make_tenant(db, settings, "alpha")
    connect(client, key, "alpha")
    store = db.scalars(select(Store)).one()
    store.access_token_expires_at = datetime.now(UTC) + timedelta(minutes=2)
    db.commit()

    remote.token_answer = {**EXPIRING, "access_token": "shpat_renewed",
                           "refresh_token": "shprt_second"}
    client_for(store, settings, http)
    sent = token_requests(remote)[-1]
    assert sent["grant_type"] == "refresh_token"
    assert sent["refresh_token"] == "shprt_first"
    db.expire_all()
    store = db.scalars(select(Store)).one()
    assert store.access_token_enc and decrypt(settings, store.access_token_enc) == "shpat_renewed"
    assert store.refresh_token_enc
    assert decrypt(settings, store.refresh_token_enc) == "shprt_second"


def test_a_fresh_or_non_expiring_token_is_not_renewed(
    client: TestClient, db: Session, settings: Settings, remote: FakeRemote,
    http: httpx.Client,
) -> None:
    _, key, _ = make_tenant(db, settings, "alpha")
    connect(client, key, "alpha")  # Shopify answers without expiry, as for older apps.
    store = db.scalars(select(Store)).one()
    before = len(token_requests(remote))
    client_for(store, settings, http)
    assert len(token_requests(remote)) == before
    assert store.access_token_expires_at is None


def test_an_expired_token_without_a_refresh_token_says_to_reconnect(
    db: Session, settings: Settings, http: httpx.Client
) -> None:
    tenant, _, _ = make_tenant(db, settings, "alpha")
    store = Store(tenant_id=tenant.id, external_ref="s", shop_domain="x.myshopify.com",
                  access_token_enc=encrypt(settings, "old"),
                  access_token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
    db.add(store)
    db.commit()
    with pytest.raises(ShopifyError, match="reconnect"):
        client_for(store, settings, http)


def test_shopifys_reason_for_a_refusal_is_kept(
    settings: Settings, remote: FakeRemote, http: httpx.Client
) -> None:
    from app.shopify import ShopifyClient

    remote.graphql_status = 403
    with pytest.raises(ShopifyError, match="Non-expiring access tokens"):
        ShopifyClient(http, "x.myshopify.com", "t", "2026-07").graphql("{ shop { name } }")
