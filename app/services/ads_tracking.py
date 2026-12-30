from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.order import AttributionRecord, ConsentRecord, Order, OrderStatus
from app.models.tracking import OutboxEvent, TrackingEvent
from app.integrations.tracking.mapping import map_event


FUNNEL_EVENTS = {"PageViewed", "ProductViewed", "CartItemAdded", "CheckoutStarted"}
PURCHASE_EVENTS = {"Purchase", "OrderConfirmed"}
BLOCKED_PURCHASE_STATUSES = {OrderStatus.CANCELLED, OrderStatus.RETURNED}


def capi_destinations(settings: Settings) -> list[str]:
    if not settings.tracking_enabled:
        return []
    destinations: list[str] = []
    if settings.meta_capi_enabled:
        destinations.append("meta")
    if settings.tiktok_capi_enabled:
        destinations.append("tiktok")
    if settings.snap_capi_enabled:
        destinations.append("snap")
    return destinations


def _value_major(minor: int | None) -> float | None:
    if minor is None:
        return None
    return round(minor) / 100


def enqueue_ads_event(
    db: Session,
    settings: Settings,
    *,
    event_id: uuid.UUID,
    event_type: str,
    event_source_url: str,
    advertising: bool,
    content_ids: list[str] | None = None,
    contents: list[dict[str, Any]] | None = None,
    value_minor: int | None = None,
    currency: str = "MAD",
    num_items: int | None = None,
    order: Order | None = None,
    consent: ConsentRecord | None = None,
    attribution: AttributionRecord | None = None,
    user_agent: str | None = None,
    client_ip: str | None = None,
    fbc: str | None = None,
    fbp: str | None = None,
    ttclid: str | None = None,
    ttp: str | None = None,
    snap_click_id: str | None = None,
) -> bool:
    if event_type == "OrderSubmitted":
        return False
    if event_type in PURCHASE_EVENTS:
        if not settings.purchase_tracking_enabled:
            return False
        if order is None or order.status in BLOCKED_PURCHASE_STATUSES:
            return False
    elif event_type not in FUNNEL_EVENTS:
        return False
    if not advertising:
        return False
    destinations = [
        destination
        for destination in capi_destinations(settings)
        if map_event(event_type, destination)
    ]
    if not destinations:
        return False

    existing = db.scalar(
        select(TrackingEvent).where(TrackingEvent.internal_event_id == event_id)
    )
    if existing is None:
        db.add(
            TrackingEvent(
                internal_event_id=event_id,
                event_type=event_type,
                order_id=order.id if order is not None else None,
                source="browser" if order is None else "server",
                payload_version=2,
                consent_snapshot_id=consent.id if consent is not None else (
                    order.consent_snapshot_id if order is not None else None
                ),
            )
        )
        db.flush()

    payload = {
        "event_id": str(event_id),
        "event_type": event_type,
        "event_time": int(datetime.now(timezone.utc).timestamp()),
        "event_source_url": event_source_url,
        "content_ids": content_ids or [],
        "contents": contents or [],
        "value": _value_major(value_minor),
        "currency": currency,
        "num_items": num_items,
        "order_id": order.public_reference if order is not None else None,
        "phone_e164": order.phone_e164 if order is not None else None,
        "fbc": fbc or (attribution.fbc if attribution is not None else None),
        "fbp": fbp or (attribution.fbp if attribution is not None else None),
        "ttclid": ttclid or (attribution.ttclid if attribution is not None else None),
        "ttp": ttp or (attribution.ttp if attribution is not None else None),
        "snap_click_id": snap_click_id or (
            attribution.snap_click_id if attribution is not None else None
        ),
        "user_agent": user_agent
        or (attribution.user_agent if attribution is not None else None),
        "client_ip": client_ip,
    }
    queued = False
    for destination in destinations:
        already = db.scalar(
            select(OutboxEvent).where(
                OutboxEvent.internal_event_id == event_id,
                OutboxEvent.destination == destination,
            )
        )
        if already is not None:
            continue
        db.add(
            OutboxEvent(
                internal_event_id=event_id,
                aggregate_type="order" if order is not None else "ads_event",
                aggregate_id=order.id if order is not None else event_id,
                event_type=event_type,
                destination=destination,
                payload_version=2,
                payload=payload,
            )
        )
        queued = True
    return queued


def _existing_purchase_event_id(db: Session, order: Order) -> uuid.UUID | None:
    with db.no_autoflush:
        return db.scalar(
            select(TrackingEvent.internal_event_id).where(
                TrackingEvent.order_id == order.id,
                TrackingEvent.event_type.in_(tuple(PURCHASE_EVENTS)),
            )
        )


def queue_successful_purchase(
    db: Session,
    settings: Settings,
    order: Order,
    *,
    event_source_url: str | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
) -> uuid.UUID | None:
    """Queue Purchase after a successful customer checkout.

    Previous confirm-gate: Purchase was queued only after admin confirmation,
    which always 409s because new orders keep total_is_final=false. COD checkout
    success is the conversion the storefront can actually observe. Cancelled and
    returned orders stay blocked. total_is_final is left unchanged.
    """
    if order.status in BLOCKED_PURCHASE_STATUSES:
        return None
    consent = db.get(ConsentRecord, order.consent_snapshot_id) if order.consent_snapshot_id else None
    if consent is None or not consent.advertising:
        return None
    attribution = db.get(AttributionRecord, order.attribution_id) if order.attribution_id else None
    event_id = _existing_purchase_event_id(db, order) or uuid.uuid4()
    if _existing_purchase_event_id(db, order) is None:
        db.add(
            TrackingEvent(
                internal_event_id=event_id,
                event_type="Purchase",
                order_id=order.id,
                source="server",
                payload_version=2,
                consent_snapshot_id=consent.id,
            )
        )
        db.flush()
    enqueue_ads_event(
        db,
        settings,
        event_id=event_id,
        event_type="Purchase",
        event_source_url=event_source_url or f"https://hanin.cc/order/{order.public_reference}",
        advertising=True,
        content_ids=[item.sku_snapshot or item.product_slug or "unconfigured" for item in order.items],
        contents=[
            {
                "id": item.sku_snapshot or item.product_slug or "unconfigured",
                "quantity": item.offer_quantity,
                "item_price": item.line_total_minor / 100,
            }
            for item in order.items
        ],
        value_minor=order.total_minor,
        currency=order.currency,
        num_items=sum(item.offer_quantity for item in order.items),
        order=order,
        consent=consent,
        attribution=attribution,
        user_agent=user_agent,
        client_ip=client_ip,
    )
    return event_id


def queue_confirmed_purchase(db: Session, settings: Settings, order: Order) -> uuid.UUID | None:
    if order.status.value != "confirmed":
        return None
    return queue_successful_purchase(db, settings, order)


def purchase_event_id_for(db: Session, order: Order) -> uuid.UUID | None:
    if order.status in BLOCKED_PURCHASE_STATUSES:
        return None
    return _existing_purchase_event_id(db, order)
