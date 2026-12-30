import hashlib
import json
import logging
import re
import secrets
import unicodedata
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.integrations.minfraud import build_outbox_payload, is_minfraud_ready
from app.integrations.sheets.payload import PUBLIC_REFERENCE_PREFIX, build_sheets_payload
from app.services.catalog import PRODUCTS
from app.models.order import (
    AttributionRecord, ConsentRecord, IdempotencyRecord, Order, OrderItem,
    OrderPayment, OrderStatus, OrderStatusHistory,
)
from app.models.tracking import OutboxEvent, TrackingEvent
from app.repositories.orders import OrderRepository
from app.schemas.order import OrderCreate, OrderPublic, OrderStatusEntryPublic
from app.services.ads_tracking import purchase_event_id_for, queue_successful_purchase
from app.services.catalog import quote_cart
from app.services.phone import normalize_moroccan_mobile

logger = logging.getLogger("hanin.orders")


class IdempotencyConflict(ValueError):
    pass


class InvalidCity(ValueError):
    """Raised when a provided city string is unreasonable or not on a set allow-list."""


_CITY_LETTER_RE = re.compile(r"[A-Za-z\u00C0-\u024F\u0600-\u06FF]")
_CITY_MAX_LENGTH = 80


def normalize_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _is_reasonable_city(normalized: str) -> bool:
    if not normalized or len(normalized) > _CITY_MAX_LENGTH:
        return False
    if normalized.isdigit():
        return False
    return _CITY_LETTER_RE.search(normalized) is not None


def resolve_city(payload_city: str | None, allowed: list[str]) -> str | None:
    """Normalize optional free-text city. Do not invent coverage.

    City stays optional. Empty / whitespace becomes None. When a value is
    present it must be a reasonable trimmed name (Arabic/Latin/French letters;
    not digits-only). If `allowed` is empty, any reasonable city is stored.
    If `allowed` is populated, a provided city must match that list; a missing
    city is still accepted as None.
    """
    if payload_city is None:
        return None
    normalized = payload_city.strip()
    if not normalized:
        return None
    if not _is_reasonable_city(normalized):
        raise InvalidCity("unreasonable")
    if allowed and normalized not in allowed:
        raise InvalidCity("unsupported")
    return normalized


def request_fingerprint(
    payload: OrderCreate,
    normalized_name: str,
    phone: str,
    extra: dict[str, object] | None = None,
) -> str:
    canonical = payload.model_dump(mode="json")
    canonical["full_name"] = normalized_name
    canonical["phone"] = phone
    canonical.pop("client_event_id", None)
    if extra:
        canonical["checkout"] = extra
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


@dataclass(frozen=True)
class CheckoutAttachment:
    """Checkout-v2 fields written onto the same orders row. Absent on POST /v1/orders."""

    delivery_address: str | None
    payment_method: str
    payment_status: str
    payment_fee_minor: int
    shipping_minor: int | None
    payment_provider: str


def generate_public_reference() -> str:
    return f"{PUBLIC_REFERENCE_PREFIX}{secrets.token_urlsafe(18)}"


CUSTOMER_NUMBER_START = 10001


def format_customer_order_number(number: int) -> str:
    return f"HANIN - MA {number}"


def allocate_customer_number(db: Session) -> int:
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        value = db.scalar(text("SELECT nextval('order_customer_number_seq')"))
        if value is None:
            raise RuntimeError("order_customer_number_seq returned null")
        return int(value)
    current = db.scalar(select(func.max(Order.customer_number)))
    return (current or (CUSTOMER_NUMBER_START - 1)) + 1


def _public_product_id(item: OrderItem) -> str:
    product = PRODUCTS.get(item.product_slug or "")
    if product is not None:
        return product.id
    return item.sku_snapshot or item.product_slug or "unconfigured"


CONFIRMATION_MESSAGE_AR = (
    "استلمنا طلبكِ. سنتصل لتأكيد عنوان التوصيل قبل الشحن، ثم نجهّزه ليصلكِ في المنزل. الدفع عند الاستلام."
)


def _city_from_history(order: Order) -> str | None:
    for entry in order.status_history:
        metadata = entry.safe_metadata or {}
        if not isinstance(metadata, dict):
            continue
        city = metadata.get("city")
        if isinstance(city, str) and city.strip():
            return city.strip()
    return None


def to_public(
    order: Order,
    event_id: uuid.UUID,
    purchase_event_id: uuid.UUID | None = None,
) -> OrderPublic:
    return OrderPublic(
        public_reference=order.public_reference,
        customer_number=order.customer_number,
        customer_order_number=(
            format_customer_order_number(order.customer_number)
            if order.customer_number is not None
            else None
        ),
        status=order.status,
        customer_name=order.full_name,
        phone_e164=order.phone_e164,
        city=_city_from_history(order),
        created_at=order.created_at,
        items=[
                {
                    "product_id": _public_product_id(item),
                    "product_slug": item.product_slug or "unconfigured",
                    "sku": item.sku_snapshot or "unconfigured",
                    "product_name_ar": item.name_snapshot_ar,
                "offer_code": item.offer_code or order.offer_code,
                "offer_version": item.offer_version or order.offer_version,
                "offer_quantity": item.offer_quantity,
                "line_total_minor": item.line_total_minor,
                "saving_minor": item.saving_minor,
                "role": item.role,
            }
            for item in order.items
        ],
        currency="MAD",
        subtotal_minor=order.subtotal_minor,
        discount_minor=order.discount_minor,
        total_minor=order.total_minor,
        event_id=event_id,
        purchase_event_id=purchase_event_id,
        status_history=[
            OrderStatusEntryPublic(status=entry.to_status, occurred_at=entry.occurred_at)
            for entry in order.status_history
        ],
        blocker_code="ADDRESS_SHIPPING_TAX_REQUIRED",
        message_ar=CONFIRMATION_MESSAGE_AR,
    )


def public_from_idempotency(stored: dict, order: Order) -> OrderPublic:
    """Replay a stored confirmation, filling contact fields older snapshots lack."""
    payload = dict(stored)
    payload.setdefault("customer_name", order.full_name)
    payload.setdefault("phone_e164", order.phone_e164)
    payload.setdefault("city", _city_from_history(order))
    payload.setdefault("created_at", order.created_at)
    payload.setdefault("customer_number", order.customer_number)
    payload.setdefault("purchase_event_id", None)
    if order.customer_number is not None:
        payload.setdefault(
            "customer_order_number",
            format_customer_order_number(order.customer_number),
        )
    return OrderPublic.model_validate(payload)


@dataclass(frozen=True)
class CreateOrderResult:
    response: OrderPublic
    replayed: bool


def create_order(
    db: Session,
    payload: OrderCreate,
    idempotency_key: str,
    settings: Settings,
    *,
    user_agent: str | None = None,
    client_ip: str | None = None,
    accept_language: str | None = None,
    checkout: CheckoutAttachment | None = None,
    idempotency_scope: str = "create_order",
) -> CreateOrderResult:
    name = normalize_name(payload.full_name)
    phone = normalize_moroccan_mobile(payload.phone)
    # Optional city is stored in the initial status_history.safe_metadata JSON
    # when present (no dedicated column). Empty allow-list still accepts any
    # reasonable trimmed city; it is not silently dropped.
    resolved_city = resolve_city(payload.city, settings.allowed_city_list)
    fingerprint = request_fingerprint(
        payload,
        name,
        phone,
        extra=(
            {
                "delivery_address": checkout.delivery_address,
                "payment_method": checkout.payment_method,
            }
            if checkout
            else None
        ),
    )
    repository = OrderRepository(db)
    existing = repository.find_idempotency(idempotency_scope, idempotency_key)
    if existing:
        if existing.request_fingerprint != fingerprint:
            raise IdempotencyConflict
        stored_order = db.get(Order, existing.order_id)
        if stored_order is None:
            raise IdempotencyConflict
        replayed = public_from_idempotency(existing.response_json, stored_order)
        if replayed.purchase_event_id is None:
            replayed = replayed.model_copy(
                update={"purchase_event_id": purchase_event_id_for(db, stored_order)}
            )
        return CreateOrderResult(response=replayed, replayed=True)

    quote = quote_cart(
        payload.items,
        demo_enabled=settings.demo_offer_mapping_enabled,
        upsell_intent=payload.upsell_intent,
        upsell_enabled=settings.upsell_enabled,
        upsell_product_slug=settings.upsell_product_slug,
    )
    consent_id = None
    if payload.consent:
        consent = ConsentRecord(**payload.consent.model_dump())
        db.add(consent)
        db.flush()
        consent_id = consent.id
    attribution_id = None
    if payload.attribution:
        attribution = AttributionRecord(
            **payload.attribution.model_dump(),
            user_agent=(user_agent or "")[:500] or None,
        )
        db.add(attribution)
        db.flush()
        attribution_id = attribution.id

    event_id = payload.client_event_id or uuid.uuid4()
    shipping_minor = checkout.shipping_minor if checkout else None
    payment_fee_minor = checkout.payment_fee_minor if checkout else None
    total_minor = quote.total_minor
    if checkout:
        total_minor = quote.total_minor + (shipping_minor or 0) + payment_fee_minor
    order = Order(
        public_reference=generate_public_reference(),
        customer_number=allocate_customer_number(db),
        status=OrderStatus.PENDING,
        full_name=name,
        phone_e164=phone,
        subtotal_minor=quote.subtotal_minor,
        discount_minor=quote.discount_minor,
        shipping_minor=shipping_minor,
        total_minor=total_minor,
        total_is_final=False,
        delivery_address=checkout.delivery_address if checkout else None,
        payment_method=checkout.payment_method if checkout else None,
        payment_status=checkout.payment_status if checkout else None,
        payment_fee_minor=payment_fee_minor,
        offer_code=quote.items[0].offer_code,
        offer_version=quote.items[0].offer_version,
        upsell_selected=payload.upsell_intent,
        consent_snapshot_id=consent_id,
        attribution_id=attribution_id,
        utm_source=payload.attribution.utm_source if payload.attribution else None,
        utm_medium=payload.attribution.utm_medium if payload.attribution else None,
        utm_campaign=payload.attribution.utm_campaign if payload.attribution else None,
    )
    for item in quote.items:
        order.items.append(
            OrderItem(
                product_slug=item.product_slug,
                sku_snapshot=item.sku,
                name_snapshot_ar=item.product_name_ar,
                offer_code=item.offer_code,
                offer_version=item.offer_version,
                offer_quantity=item.offer_quantity,
                role=item.role,
                quantity=1,
                unit_minor=item.line_total_minor,
                line_total_minor=item.line_total_minor,
                saving_minor=item.saving_minor,
            )
        )
    safe_metadata: dict[str, object] = {}
    if resolved_city is not None:
        safe_metadata["city"] = resolved_city
    if settings.sandbox_mode:
        safe_metadata["sandbox"] = True
    order.status_history.append(
        OrderStatusHistory(
            from_status=None,
            to_status=OrderStatus.PENDING,
            reason_code="order_submitted",
            actor_type="customer",
            safe_metadata=safe_metadata,
        )
    )
    db.add(order)
    db.flush()
    if checkout:
        db.add(
            OrderPayment(
                order_id=order.id,
                method=checkout.payment_method,
                provider=checkout.payment_provider,
                status=checkout.payment_status,
                amount_minor=order.total_minor,
                currency="MAD",
            )
        )
        db.flush()
    event = TrackingEvent(
        internal_event_id=event_id,
        event_type="OrderSubmitted",
        order_id=order.id,
        source="server",
        payload_version=2,
        consent_snapshot_id=consent_id,
    )
    db.add(event)
    db.flush()

    destinations: list[str] = []
    if settings.sheets_webhook_enabled:
        destinations.append("sheets")
    # Unconfirmed COD submissions are not Purchase events. Ad CAPI Purchase
    # is queued only after the order reaches confirmed.
    if is_minfraud_ready(settings):
        destinations.append("minfraud")
    elif settings.maxmind_minfraud_enabled:
        logger.warning("minfraud_skipped_missing_credentials")
    for destination in destinations:
        if destination == "minfraud":
            db.add(
                OutboxEvent(
                    internal_event_id=event_id,
                    aggregate_type="order",
                    aggregate_id=order.id,
                    event_type="OrderSubmitted",
                    destination="minfraud",
                    payload_version=1,
                    payload=build_outbox_payload(
                        order_id=str(order.id),
                        public_reference=order.public_reference,
                        full_name=name,
                        phone_e164=phone,
                        subtotal_minor=order.subtotal_minor,
                        discount_minor=order.discount_minor,
                        total_minor=order.total_minor,
                        currency=order.currency,
                        offer_code=order.offer_code,
                        created_at=order.created_at.isoformat() if order.created_at else None,
                        client_ip=client_ip,
                        user_agent=user_agent,
                        accept_language=accept_language,
                        items=[
                            {
                                "item_id": item.sku_snapshot or item.product_slug,
                                "quantity": item.quantity,
                                "unit_minor": item.unit_minor,
                            }
                            for item in order.items
                        ],
                    ),
                )
            )
            continue
        payload_data: dict[str, object] = {
            "schema_version": 2,
            "event_id": str(event_id),
            "event_type": "OrderSubmitted",
            "order_public_reference": order.public_reference,
            "order_status": order.status.value,
            "created_at": order.created_at.isoformat() if order.created_at else None,
            "offer_codes": [item.offer_code for item in quote.items],
            "item_quantities": [item.offer_quantity for item in quote.items],
            "subtotal_minor": order.subtotal_minor,
            "discount_minor": order.discount_minor,
            "shipping_minor": order.shipping_minor,
            "tax_minor": None,
            "total_minor": order.total_minor,
            "total_is_final": False,
            "currency": "MAD",
            "consent_version": payload.consent.notice_version if payload.consent else None,
            "utm_source": payload.attribution.utm_source if payload.attribution else None,
            "utm_medium": payload.attribution.utm_medium if payload.attribution else None,
            "utm_campaign": payload.attribution.utm_campaign if payload.attribution else None,
        }
        if destination == "sheets":
            payload_data = build_sheets_payload(
                event_id=str(event_id),
                public_reference=order.public_reference,
                created_at=order.created_at,
                full_name=name,
                phone_e164=phone,
                product_names_ar=[item.product_name_ar for item in quote.items],
                skus=[item.sku for item in quote.items],
                quantities=[item.offer_quantity for item in quote.items],
                total_minor=order.total_minor,
            )
        db.add(
            OutboxEvent(
                internal_event_id=event_id,
                aggregate_type="order",
                aggregate_id=order.id,
                event_type="OrderSubmitted",
                destination=destination,
                payload_version=3 if destination == "sheets" else 2,
                payload=payload_data,
            )
        )
    db.flush()
    purchase_event_id = queue_successful_purchase(
        db,
        settings,
        order,
        client_ip=client_ip,
        user_agent=user_agent,
    )
    response = to_public(order, event_id, purchase_event_id)
    db.add(
        IdempotencyRecord(
            scope=idempotency_scope,
            key=idempotency_key,
            request_fingerprint=fingerprint,
            order_id=order.id,
            response_json=response.model_dump(mode="json"),
        )
    )
    db.commit()
    return CreateOrderResult(response=response, replayed=False)
