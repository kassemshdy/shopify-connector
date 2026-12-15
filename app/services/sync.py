"""What a tenant's product becomes in its shop's Shopify store.

One product, one default variant, created with ``productSet`` the first time
and updated in place after that. Two things are never guessed: a price in a
currency the store does not sell in, and a missing price. Both are recorded
as SKIPPED with the reason, and the tenant is told.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, sessionmaker

from app import shopify
from app.config import Settings
from app.crypto import decrypt
from app.models import Job, Product, Store, SyncState
from app.services import apps, events, profile, setup
from app.shopify import ShopifyClient, ShopifyError, raise_user_errors

logger = logging.getLogger(__name__)

UPSERT = "product.upsert"
DELETE = "product.delete"
MAX_ATTEMPTS = 8
BATCH = 20

SHOP_QUERY = "{ shop { currencyCode primaryDomain { host } } }"
PRODUCT_SET = """
mutation productSet($input: ProductSetInput!) {
  productSet(synchronous: true, input: $input) {
    product { id handle status variants(first: 1) { nodes { id } } }
    userErrors { field message }
  }
}
"""
PRODUCT_DELETE = """
mutation productDelete($input: ProductDeleteInput!) {
  productDelete(input: $input) { deletedProductId userErrors { field message } }
}
"""
PUBLICATIONS = "{ publications(first: 20) { nodes { id name } } }"
PUBLISH = """
mutation publish($id: ID!, $input: [PublicationInput!]!) {
  publishablePublish(id: $id, input: $input) { userErrors { field message } }
}
"""
WEBHOOK_SUBSCRIBE = """
mutation subscribe($topic: WebhookSubscriptionTopic!, $url: URL!) {
  webhookSubscriptionCreate(
    topic: $topic, webhookSubscription: {callbackUrl: $url, format: JSON}
  ) { userErrors { field message } }
}
"""
WEBHOOK_TOPICS = ("APP_UNINSTALLED", "SHOP_UPDATE")


class SkipProduct(Exception):
    pass


#: Renew an expiring access token this long before Shopify would refuse it.
REFRESH_MARGIN = timedelta(minutes=5)


def _refresh_if_due(store: Store, settings: Settings, http: httpx.Client) -> None:
    """Renew the store's expiring access token, and keep the new pair at once.

    Shopify retires the old refresh token as soon as the new one is used, so
    the new pair is committed immediately rather than with the caller's work.
    """
    expires = store.access_token_expires_at
    if expires is None or expires - REFRESH_MARGIN > datetime.now(UTC):
        return
    if not store.refresh_token_enc or not store.shop_domain:
        raise ShopifyError("the store's access token expired; reconnect it")
    db = object_session(store)
    creds = apps.for_shop(db, settings, store.shop_domain) if db is not None else None
    if creds is None:
        raise ShopifyError("no app is configured for this store")
    try:
        grant = shopify.refresh_token(
            http, store.shop_domain, api_key=creds.client_id, api_secret=creds.secret,
            refresh=decrypt(settings, store.refresh_token_enc),
        )
    except ShopifyError:
        logger.warning("Token refresh failed", extra={"store_id": str(store.id)})
        raise
    from app.services.stores import set_token

    set_token(store, settings, grant)
    if db is not None:
        db.commit()
    logger.info("Access token renewed", extra={"store_id": str(store.id)})


def client_for(store: Store, settings: Settings, http: httpx.Client) -> ShopifyClient:
    assert store.shop_domain and store.access_token_enc
    _refresh_if_due(store, settings, http)
    token = decrypt(settings, store.access_token_enc)
    return ShopifyClient(http, store.shop_domain, token, settings.shopify_api_version)


def refresh_shop(store: Store, client: ShopifyClient) -> None:
    shop = client.graphql(SHOP_QUERY).get("shop") or {}
    store.currency = shop.get("currencyCode")
    host = (shop.get("primaryDomain") or {}).get("host")
    if host:
        store.primary_domain = host


def register_webhooks(client: ShopifyClient, callback_url: str) -> None:
    for topic in WEBHOOK_TOPICS:
        result = (
            client.graphql(WEBHOOK_SUBSCRIBE, {"topic": topic, "url": callback_url}).get(
                "webhookSubscriptionCreate"
            )
            or {}
        )
        raise_user_errors(result, ignore=("taken", "already"))


def _description_html(text: str | None) -> str:
    if not text:
        return ""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    return "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in paragraphs)


def _details_html(details: Any) -> str:
    """The website's labelled facts as a list under the description."""
    if not isinstance(details, dict):
        return ""
    rows = [r for r in details.get("rows") or []
            if isinstance(r, dict) and r.get("label") and r.get("value")]
    if not rows:
        return ""
    items = "".join(
        "<li><strong>" + html.escape(str(r["label"])) + ":</strong> "
        + html.escape(str(r["value"])).replace("\n", "<br>") + "</li>"
        for r in rows
    )
    heading = details.get("heading")
    top = "<h3>" + html.escape(str(heading)) + "</h3>" if heading else ""
    return top + "<ul>" + items + "</ul>"


def product_input(product: Product) -> dict[str, Any]:
    d = product.desired
    store = product.store
    if d.get("price") in (None, ""):
        raise SkipProduct("no price")
    if store.currency and d.get("currency") and d["currency"] != store.currency:
        raise SkipProduct(f"priced in {d['currency']}, the store sells in {store.currency}")
    data: dict[str, Any] = {
        "title": d["title"],
        "descriptionHtml": _description_html(d.get("description"))
        + _details_html(d.get("details")),
        "status": "ACTIVE" if d.get("available", True) else "DRAFT",
        "productOptions": [{"name": "Title", "values": [{"name": "Default Title"}]}],
        "variants": [
            {
                "optionValues": [{"optionName": "Title", "name": "Default Title"}],
                "price": f"{float(d['price']):.2f}",
            }
        ],
    }
    if d.get("vendor"):
        data["vendor"] = d["vendor"]
    if d.get("product_type"):
        data["productType"] = d["product_type"]
    if d.get("tags"):
        data["tags"] = list(d["tags"])
    images = [u for u in d.get("images") or [] if isinstance(u, str) and u.startswith("https://")]
    if images:
        data["files"] = [
            {"originalSource": u, "contentType": "IMAGE"} for u in dict.fromkeys(images)
        ]
    return data


def content_hash(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _online_store_publication(client: ShopifyClient) -> str | None:
    nodes = (client.graphql(PUBLICATIONS).get("publications") or {}).get("nodes") or []
    return next((str(n["id"]) for n in nodes if n.get("name") == "Online Store"), None)


def push(db: Session, product: Product, client: ShopifyClient) -> None:
    store = product.store
    try:
        data = product_input(product)
    except SkipProduct as skip:
        product.state = SyncState.SKIPPED
        product.last_error = str(skip)
        logger.info("Product skipped", extra={"product_id": str(product.id), "reason": str(skip)})
        events.emit(db, store.tenant_id, "product.failed", events.product_payload(product))
        return
    digest = content_hash(data)
    if product.shopify_product_id and product.synced_hash == digest:
        # Nothing Shopify sees changed: no call. The website is still told the
        # product is in the store, with its buy link: a failure it heard about
        # earlier (a store blocked over billing answers 402) made it hide the
        # link, and only this report brings it back.
        product.state = SyncState.SYNCED
        product.last_error = None
        events.emit(db, store.tenant_id, "product.synced", events.product_payload(product))
        return
    created = product.shopify_product_id is None
    if not created:
        data["id"] = product.shopify_product_id
    result = client.graphql(PRODUCT_SET, {"input": data}).get("productSet") or {}
    raise_user_errors(result)
    shopify_product = result.get("product") or {}
    variants = (shopify_product.get("variants") or {}).get("nodes") or []
    if created:
        publication = _online_store_publication(client)
        if publication:
            published = client.graphql(
                PUBLISH, {"id": shopify_product["id"], "input": [{"publicationId": publication}]}
            ).get("publishablePublish") or {}
            raise_user_errors(published)
    now = datetime.now(UTC)
    product.shopify_product_id = str(shopify_product["id"])
    product.shopify_variant_id = str(variants[0]["id"]) if variants else None
    product.handle = str(shopify_product.get("handle") or "")
    product.active = shopify_product.get("status") == "ACTIVE"
    product.state = SyncState.SYNCED
    product.synced_hash = digest
    product.synced_at = now
    product.last_error = None
    store.last_sync_at = now
    logger.info(
        "Product pushed",
        extra={"product_id": str(product.id), "action": "created" if created else "updated"},
    )
    events.emit(db, store.tenant_id, "product.synced", events.product_payload(product))


def enqueue(db: Session, store: Store, kind: str, payload: dict[str, Any]) -> None:
    db.add(
        Job(kind=kind, store_id=store.id, payload=payload, attempts=0,
            next_attempt_at=datetime.now(UTC))
    )


def _handle(db: Session, job: Job, settings: Settings, http: httpx.Client) -> None:
    store = db.get(Store, job.store_id)
    if store is None or not store.is_live:
        return
    client = client_for(store, settings, http)
    if job.kind == UPSERT:
        product = db.get(Product, uuid.UUID(job.payload["product_id"]))
        if product is not None and product.store_id == store.id:
            push(db, product, client)
    elif job.kind == profile.PROFILE:
        profile.push_profile(store, client, job.payload)
        events.emit(db, store.tenant_id, "store.updated", events.store_payload(store))
    elif job.kind == setup.SETUP:
        store.setup_report = setup.run_setup(store, client, job.payload)
        events.emit(db, store.tenant_id, "store.updated", events.store_payload(store))
    elif job.kind == DELETE:
        result = client.graphql(
            PRODUCT_DELETE, {"input": {"id": job.payload["shopify_product_id"]}}
        ).get("productDelete") or {}
        raise_user_errors(result, ignore=("not exist",))
        logger.info("Product deleted", extra={"store_id": str(store.id)})


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** max(attempts - 1, 0), 3600))


def drain_once(
    session_factory: sessionmaker[Session], settings: Settings, http: httpx.Client
) -> int:
    finished = 0
    now = datetime.now(UTC)
    with session_factory() as db:
        ids = list(
            db.scalars(
                select(Job.id)
                .where(Job.done_at.is_(None), Job.next_attempt_at <= now)
                .order_by(Job.created_at)
                .limit(BATCH)
            )
        )
    for job_id in ids:
        with session_factory() as db:
            job = db.scalars(
                select(Job).where(Job.id == job_id, Job.done_at.is_(None))
                .with_for_update(skip_locked=True)
            ).first()
            if job is None:
                continue
            try:
                _handle(db, job, settings, http)
            except Exception as exc:
                db.rollback()
                job = db.get(Job, job_id)
                if job is None:
                    continue
                message = str(exc)[:2000] if isinstance(exc, ShopifyError) else type(exc).__name__
                logger.warning("Job failed", extra={
                    "job_id": str(job_id), "kind": job.kind, "store_id": str(job.store_id),
                    "reason": message[:300]})
                job.attempts += 1
                job.last_error = message
                store = db.get(Store, job.store_id)
                if store is not None:
                    store.last_error = message
                # Shopify's refusal of theme edits will not change on retry.
                if job.attempts >= MAX_ATTEMPTS or isinstance(exc, profile.ThemeAccessDenied):
                    job.done_at = datetime.now(UTC)
                    _fail_product(db, job, message)
                else:
                    job.next_attempt_at = datetime.now(UTC) + _backoff(job.attempts)
                db.commit()
                continue
            job.done_at = datetime.now(UTC)
            job.last_error = None
            # The store answered: a problem recorded by an earlier job (a 402
            # while its billing was blocked) is over, and a website showing it
            # would keep reporting a fault that has gone.
            store = db.get(Store, job.store_id)
            if store is not None and store.last_error is not None:
                store.last_error = None
                events.emit(db, store.tenant_id, "store.updated", events.store_payload(store))
            db.commit()
            finished += 1
    return finished


def _fail_product(db: Session, job: Job, message: str) -> None:
    if job.kind != UPSERT:
        return
    product = db.get(Product, uuid.UUID(job.payload["product_id"]))
    if product is None:
        return
    product.state = SyncState.FAILED
    product.last_error = message
    events.emit(db, product.store.tenant_id, "product.failed", events.product_payload(product))
