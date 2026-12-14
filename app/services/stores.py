"""Connecting a tenant's shop to its Shopify store, and everything after.

1. ``start_connect``: the tenant asks for an authorize URL for its shop
   ``store_ref``. The shop name is checked, the ``return_url`` must be on the
   tenant's allow-list (otherwise this would be an open redirect), and a
   signed ``state`` carries tenant, store ref, shop and return URL, because
   Shopify's redirect arrives without the tenant's key.
2. ``complete_connect``: Shopify's HMAC, the state and the shop are all
   checked; the offline token is stored encrypted; the store is subscribed to
   the webhooks we handle; the tenant is told ``store.connected``. The return
   URL gets ``?status=connected`` or an error code.
3. ``disconnect`` / ``forget``: the token is revoked and the DNS record
   removed. Products already in Shopify stay: they are the shop owner's.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import shopify
from app.cloudflare import RESERVED, SUBDOMAIN, CloudflareDns, CloudflareError
from app.config import Settings
from app.crypto import decrypt, encrypt
from app.errors import Conflict, Invalid, NotFound
from app.models import Installation, Product, ShopifyApp, Store, StoreStatus, Tenant
from app.services import apps, events
from app.services.sync import client_for, refresh_shop, register_webhooks

logger = logging.getLogger(__name__)

STATE_AUDIENCE = "connector-install"
STATE_TTL = timedelta(minutes=15)
CALLBACK_PATH = "/shopify/callback"
WEBHOOK_PATH = "/shopify/webhooks"


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".rstrip("/")


def check_page_url(tenant: Tenant, page_url: str) -> None:
    """A shop's page must be on the website itself: it is linked inside Shopify."""
    if _origin(page_url) not in tenant.origins:
        raise Invalid("bad_page_url", "page_url is not on this tenant's allow-list.")


def with_status(return_url: str, status: str) -> str:
    joiner = "&" if "?" in return_url else "?"
    return f"{return_url}{joiner}{urlencode({'shopify': status})}"


def get_store(db: Session, tenant: Tenant, ref: str) -> Store:
    store = db.scalars(
        select(Store).where(Store.tenant_id == tenant.id, Store.external_ref == ref)
    ).first()
    if store is None:
        raise NotFound("store_not_found", "No store with this ref for this tenant.")
    return store


def set_token(holder: Store | Installation, settings: Settings, grant: shopify.Grant) -> None:
    holder.access_token_enc = encrypt(settings, grant.access_token)
    holder.access_token_expires_at = grant.expires_at
    holder.refresh_token_enc = encrypt(settings, grant.refresh_token) if grant.refresh_token \
        else None
    holder.refresh_token_expires_at = grant.refresh_expires_at
    if grant.scopes:
        holder.scopes = grant.scopes


def copy_token(source: Installation, store: Store) -> None:
    store.access_token_enc = source.access_token_enc
    store.access_token_expires_at = source.access_token_expires_at
    store.refresh_token_enc = source.refresh_token_enc
    store.refresh_token_expires_at = source.refresh_token_expires_at
    store.scopes = source.scopes


class StoreService:
    def __init__(self, db: Session, settings: Settings, http: httpx.Client) -> None:
        self.db = db
        self.settings = settings
        self.http = http

    # --- connect ------------------------------------------------------------

    def start_connect(
        self, tenant: Tenant, ref: str, shop_input: str, return_url: str,
        page_url: str | None = None,
    ) -> str:
        shop = shopify.normalize_shop(shop_input)
        if not shopify.is_shop_domain(shop):
            raise Invalid("bad_shop", "Expected a <name>.myshopify.com store address.")
        if _origin(return_url) not in tenant.origins:
            raise Invalid("bad_return_url", "return_url is not on this tenant's allow-list.")
        if page_url is not None:
            check_page_url(tenant, page_url)
        if self.settings.require_store_app and not apps.has_own(self.db, shop):
            raise Invalid("no_store_app", "Register this store's own app before connecting it.")
        now = datetime.now(UTC)
        state = jwt.encode(
            {
                "aud": STATE_AUDIENCE,
                "tid": str(tenant.id),
                "ref": ref,
                "shop": shop,
                "ret": return_url,
                "nonce": secrets.token_urlsafe(12),
                "iat": int(now.timestamp()),
                "exp": int((now + STATE_TTL).timestamp()),
            },
            self.settings.secret_key,
            algorithm="HS256",
        )
        store = self.db.scalars(
            select(Store).where(Store.tenant_id == tenant.id, Store.external_ref == ref)
        ).first()
        if store is None:
            store = Store(tenant_id=tenant.id, external_ref=ref, status=StoreStatus.PENDING)
            self.db.add(store)
        if page_url is not None:
            store.page_url = page_url
        self.db.commit()
        # Installed from Shopify already (the App Store, an install link): link it
        # now, with the token Shopify gave at install, and skip the grant screen.
        installed = self.db.scalars(
            select(Installation).where(
                Installation.shop_domain == shop, Installation.access_token_enc.is_not(None)
            )
        ).first()
        if installed is not None:
            return self._link_installation(tenant, store, installed, return_url)
        creds = self._creds(shop)
        return shopify.authorize_url(
            shop,
            api_key=creds.client_id,
            scopes=self.settings.shopify_scopes,
            redirect_uri=self.settings.public_base_url.rstrip("/") + CALLBACK_PATH,
            state=state,
        )

    def _creds(self, shop: str) -> apps.Credentials:
        creds = apps.for_shop(self.db, self.settings, shop)
        if creds is None:
            raise Invalid("no_app", "No Shopify app is configured for this store.")
        return creds

    def _adopt_permanent_address(self, params: dict[str, str], asked: str) -> bool:
        """A renamed store answers with its permanent address, not the name it was
        registered and connected under. Accept that only when Shopify's signature
        checks out with the app registered for the asked name: a custom app installs
        on one store alone, so the answer is that store. The app then moves to the
        permanent address, which webhooks and launches also use."""
        shop = params.get("shop", "")
        if not asked or asked == shop:
            return False
        app = self.db.scalars(select(ShopifyApp).where(ShopifyApp.shop_domain == asked)).first()
        if app is None or self.db.scalars(
            select(ShopifyApp).where(ShopifyApp.shop_domain == shop)
        ).first() is not None:
            return False
        if not shopify.verify_query_hmac(params, decrypt(self.settings, app.secret_enc)):
            return False
        app.shop_domain = shop
        self.db.flush()
        logger.info("Store app moved to its permanent address",
                    extra={"from": asked, "to": shop})
        return True

    def install_from_launch(self, shop: str, session_token: str) -> Installation:
        """Keep the token of a store that installed the app from Shopify (token exchange)."""
        creds = self._creds(shop)
        grant = shopify.token_exchange(
            self.http, shop,
            api_key=creds.client_id,
            api_secret=creds.secret,
            session_token=session_token,
        )
        installed = self.db.scalars(
            select(Installation).where(Installation.shop_domain == shop)
        ).first()
        if installed is None:
            installed = Installation(shop_domain=shop)
            self.db.add(installed)
        set_token(installed, self.settings, grant)
        installed.claimed_at = None
        store = self.db.scalars(select(Store).where(Store.shop_domain == shop)).first()
        if store is not None:
            # A store a website already linked, reinstalled: it is live again.
            copy_token(installed, store)
            store.status = StoreStatus.CONNECTED
            store.last_error = None
            installed.claimed_at = datetime.now(UTC)
            events.emit(self.db, store.tenant_id, "store.updated", events.store_payload(store))
        self.db.commit()
        logger.info("App installed from Shopify", extra={"shop": shop})
        return installed

    def _link_installation(
        self, tenant: Tenant, store: Store, installed: Installation, return_url: str
    ) -> str:
        taken = self.db.scalars(
            select(Store).where(Store.shop_domain == installed.shop_domain, Store.id != store.id)
        ).first()
        if taken is not None:
            return with_status(return_url, "shop_taken")
        store.shop_domain = installed.shop_domain
        copy_token(installed, store)
        store.status = StoreStatus.CONNECTED
        store.connected_at = datetime.now(UTC)
        store.last_error = None
        installed.claimed_at = datetime.now(UTC)
        try:
            client = client_for(store, self.settings, self.http)
            refresh_shop(store, client)
            register_webhooks(client, self.settings.public_base_url.rstrip("/") + WEBHOOK_PATH)
        except shopify.ShopifyError as exc:
            store.last_error = str(exc)
        events.emit(self.db, tenant.id, "store.connected", events.store_payload(store))
        self.db.commit()
        logger.info(
            "Installed store linked", extra={"store_id": str(store.id), "tenant": tenant.slug}
        )
        return with_status(return_url, "connected")

    def read_state(self, state: str) -> dict[str, Any]:
        try:
            claims: dict[str, Any] = jwt.decode(
                state, self.settings.secret_key, algorithms=["HS256"], audience=STATE_AUDIENCE
            )
            return claims
        except jwt.PyJWTError as exc:
            raise Invalid("bad_state", "The connection could not be confirmed.") from exc

    def complete_connect(self, params: dict[str, str]) -> str:
        """Return the URL to send the owner's browser to."""
        shop_param = params.get("shop", "")
        if not shopify.is_shop_domain(shop_param):
            raise Invalid("bad_hmac", "Shopify's signature did not match.")
        claims = self.read_state(params.get("state", ""))
        creds = self._creds(shop_param)
        if not shopify.verify_query_hmac(params, creds.secret):
            if not self._adopt_permanent_address(params, str(claims.get("shop", ""))):
                raise Invalid("bad_hmac", "Shopify's signature did not match.")
            creds = self._creds(shop_param)
            claims["shop"] = shop_param
        return_url = str(claims["ret"])
        shop = params.get("shop", "")
        if not shopify.is_shop_domain(shop) or shop != claims.get("shop"):
            return with_status(return_url, "shop_mismatch")
        tenant = self.db.get(Tenant, uuid.UUID(claims["tid"]))
        if tenant is None or not tenant.active:
            return with_status(return_url, "tenant_inactive")
        store = self.db.scalars(
            select(Store).where(Store.tenant_id == tenant.id, Store.external_ref == claims["ref"])
        ).first()
        if store is None:
            return with_status(return_url, "store_not_found")
        taken = self.db.scalars(
            select(Store).where(Store.shop_domain == shop, Store.id != store.id)
        ).first()
        if taken is not None:
            return with_status(return_url, "shop_taken")

        grant = shopify.exchange_code(
            self.http,
            shop,
            api_key=creds.client_id,
            api_secret=creds.secret,
            code=params.get("code", ""),
        )
        if store.shop_domain and store.shop_domain != shop:
            store.primary_domain = None
        store.shop_domain = shop
        set_token(store, self.settings, grant)
        store.status = StoreStatus.CONNECTED
        store.connected_at = datetime.now(UTC)
        store.last_error = None
        try:
            client = client_for(store, self.settings, self.http)
            refresh_shop(store, client)
            register_webhooks(client, self.settings.public_base_url.rstrip("/") + WEBHOOK_PATH)
        except shopify.ShopifyError as exc:
            store.last_error = str(exc)
        events.emit(self.db, tenant.id, "store.connected", events.store_payload(store))
        self.db.commit()
        logger.info("Store connected", extra={"store_id": str(store.id), "tenant": tenant.slug})
        return with_status(return_url, "connected")

    # --- after --------------------------------------------------------------

    def disconnect(self, tenant: Tenant, store: Store) -> None:
        if store.is_live:
            try:
                assert store.shop_domain and store.access_token_enc
                shopify.revoke_token(
                    self.http, store.shop_domain, decrypt(self.settings, store.access_token_enc)
                )
            except Exception:
                logger.warning("Revoking a store token failed", exc_info=True)
        self.release_subdomain(tenant, store)
        events.emit(
            self.db, tenant.id, "store.disconnected",
            {**events.store_payload(store), "status": "DISCONNECTED", "storefront_url": None},
        )
        self.db.delete(store)
        self.db.commit()

    def assign_subdomain(self, tenant: Tenant, store: Store, raw: str) -> Store:
        dns = self._dns(tenant)
        if dns is None or not tenant.subdomain_base:
            raise NotFound("subdomains_off", "Subdomains are not configured for this tenant.")
        if not store.is_live:
            raise Conflict("not_connected", "The store is not connected.")
        sub = raw.strip().lower()
        if not SUBDOMAIN.fullmatch(sub):
            raise Invalid("bad_subdomain", "Use 2-31 Latin letters, digits or single hyphens.")
        if sub in RESERVED:
            raise Invalid("reserved_subdomain", "This name is reserved.")
        if sub == store.subdomain:
            return store
        taken = self.db.scalars(
            select(Store.id).where(
                Store.tenant_id == tenant.id, Store.subdomain == sub, Store.id != store.id
            )
        ).first()
        if taken is not None:
            raise Conflict("subdomain_taken", "This name is already used.")
        try:
            record_id = dns.create_cname(f"{sub}.{tenant.subdomain_base}")
        except (CloudflareError, httpx.HTTPError) as exc:
            raise Conflict("subdomain_failed", "The DNS record could not be created.") from exc
        old = store.cf_record_id
        store.subdomain = sub
        store.cf_record_id = record_id
        events.emit(self.db, tenant.id, "store.updated", events.store_payload(store))
        self.db.commit()
        if old:
            self._delete_record(dns, old)
        return store

    def release_subdomain(self, tenant: Tenant, store: Store) -> None:
        dns = self._dns(tenant)
        if dns is not None and store.cf_record_id:
            self._delete_record(dns, store.cf_record_id)
        store.cf_record_id = None
        store.subdomain = None

    def handle_shopify_webhook(self, topic: str, shop: str) -> None:
        if topic in ("app/uninstalled", "shop/redact"):
            installed = self.db.scalars(
                select(Installation).where(Installation.shop_domain == shop)
            ).first()
            if installed is not None:
                self.db.delete(installed)
        store = self.db.scalars(select(Store).where(Store.shop_domain == shop)).first()
        if store is None:
            self.db.commit()
            return
        tenant = store.tenant
        if topic == "app/uninstalled":
            store.status = StoreStatus.UNINSTALLED
            store.access_token_enc = None
            store.refresh_token_enc = None
            events.emit(self.db, tenant.id, "store.updated", events.store_payload(store))
            for product in self.db.scalars(select(Product).where(Product.store_id == store.id)):
                events.emit(self.db, tenant.id, "product.synced", events.product_payload(product))
        elif topic == "shop/update" and store.is_live:
            try:
                refresh_shop(store, client_for(store, self.settings, self.http))
            except shopify.ShopifyError as exc:
                store.last_error = str(exc)
            events.emit(self.db, tenant.id, "store.updated", events.store_payload(store))
        elif topic == "shop/redact":
            self.release_subdomain(tenant, store)
            events.emit(
                self.db, tenant.id, "store.disconnected",
                {**events.store_payload(store), "status": "DISCONNECTED", "storefront_url": None},
            )
            self.db.delete(store)
        # customers/data_request and customers/redact: no customer data is held.
        self.db.commit()

    # --- helpers ------------------------------------------------------------

    def _dns(self, tenant: Tenant) -> CloudflareDns | None:
        if not (tenant.cloudflare_token_enc and tenant.cloudflare_zone_id):
            return None
        return CloudflareDns(
            self.http, decrypt(self.settings, tenant.cloudflare_token_enc),
            tenant.cloudflare_zone_id,
        )

    @staticmethod
    def _delete_record(dns: CloudflareDns, record_id: str) -> None:
        try:
            dns.delete(record_id)
        except (CloudflareError, httpx.HTTPError):
            logger.warning("Deleting a DNS record failed", exc_info=True)
