import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db.base import Base
from app.integrations.tracking.delivery import deliver_meta, deliver_snap, deliver_tiktok
from app.models.order import ConsentRecord, Order, OrderItem, OrderStatus
from app.models.tracking import OutboxEvent
from app.services.ads_tracking import enqueue_ads_event, queue_confirmed_purchase, queue_successful_purchase
from app.services.lifecycle import InvalidTransition, transition_order
from tests.test_orders import settings


@pytest.fixture
def db() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session


def _settings(**overrides: object) -> Settings:
    return settings(
        tracking_enabled=True,
        purchase_tracking_enabled=True,
        meta_capi_enabled=True,
        meta_pixel_id="meta-pixel",
        meta_access_token="meta-token",
        tiktok_capi_enabled=True,
        tiktok_pixel_id="tiktok-pixel",
        tiktok_access_token="tiktok-token",
        snap_capi_enabled=True,
        snap_pixel_id="snap-pixel",
        snap_access_token="snap-token",
        **overrides,
    )


def test_capi_payloads_share_event_id_and_hide_raw_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, dict]] = []

    def fake_post(url: str, json: dict, headers: dict | None = None, timeout: float = 8.0):
        captured.append((url, json))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "post", fake_post)
    payload = {
        "event_id": "shared-event",
        "event_type": "OrderConfirmed",
        "event_time": 1_700_000_000,
        "event_source_url": "https://hanin.cc/order/HNIN-MA-1",
        "content_ids": ["HANIN-LAMP-01"],
        "contents": [{"id": "HANIN-LAMP-01", "quantity": 1}],
        "value": 399.0,
        "currency": "MAD",
        "order_id": "HNIN-MA-1",
        "phone_e164": "+212612345678",
    }
    config = _settings()
    assert deliver_meta(config, payload).delivered is True
    assert deliver_tiktok(config, payload).delivered is True
    assert deliver_snap(config, payload).delivered is True
    assert captured[0][1]["data"][0]["event_id"] == "shared-event"
    assert captured[0][1]["data"][0]["event_name"] == "Purchase"
    assert captured[1][1]["data"][0]["event_id"] == "shared-event"
    assert captured[1][1]["data"][0]["event"] == "Purchase"
    assert captured[2][1]["data"][0]["event_id"] == "shared-event"
    assert captured[2][1]["data"][0]["event_name"] == "PURCHASE"
    assert captured[2][1]["data"][0]["custom_data"]["order_id"] == "HNIN-MA-1"
    dumped = str(captured)
    assert "+212612345678" not in dumped
    assert "meta-token" in captured[0][0]
    assert "snap-token" in captured[2][0]


def test_pending_cod_order_without_consent_does_not_queue_purchase(db: Session) -> None:
    order = Order(
        public_reference="HNIN-MA-pending",
        status=OrderStatus.PENDING,
        full_name="مريم العلوي",
        phone_e164="+212612345678",
        currency="MAD",
        subtotal_minor=39900,
        discount_minor=0,
        total_minor=39900,
        total_is_final=False,
        offer_code="OFFER_1",
        offer_version=1,
    )
    order.items.append(
        OrderItem(
            product_slug="smart-baby-lamp",
            sku_snapshot="HANIN-LAMP-01",
            name_snapshot_ar="مصباح",
            offer_quantity=1,
            quantity=1,
            unit_minor=39900,
            line_total_minor=39900,
        )
    )
    db.add(order)
    db.flush()
    with pytest.raises(InvalidTransition):
        transition_order(order, OrderStatus.CONFIRMED, reason_code="test", actor_type="admin")
    assert queue_successful_purchase(db, _settings(), order) is None
    assert queue_confirmed_purchase(db, _settings(), order) is None
    assert db.scalar(select(func.count()).select_from(OutboxEvent)) == 0


def test_successful_pending_cod_order_queues_purchase(db: Session) -> None:
    consent = ConsentRecord(
        notice_version="2026-08-development",
        action="accept",
        advertising=True,
        source="banner",
        occurred_at=datetime.now(timezone.utc),
    )
    db.add(consent)
    db.flush()
    order = Order(
        public_reference="HNIN-MA-pending-ok",
        status=OrderStatus.PENDING,
        full_name="مريم العلوي",
        phone_e164="+212612345678",
        currency="MAD",
        subtotal_minor=39900,
        discount_minor=0,
        total_minor=39900,
        total_is_final=False,
        offer_code="OFFER_1",
        offer_version=1,
        consent_snapshot_id=consent.id,
    )
    order.items.append(
        OrderItem(
            product_slug="smart-baby-lamp",
            sku_snapshot="HANIN-LAMP-01",
            name_snapshot_ar="مصباح",
            offer_quantity=1,
            quantity=1,
            unit_minor=39900,
            line_total_minor=39900,
        )
    )
    db.add(order)
    db.flush()
    event_id = queue_successful_purchase(db, _settings(), order)
    assert event_id is not None
    rows = db.scalars(select(OutboxEvent)).all()
    assert {row.destination for row in rows} == {"meta", "tiktok", "snap"}
    assert {row.event_type for row in rows} == {"Purchase"}
    assert order.total_is_final is False


def test_confirmed_order_queues_one_purchase_id(db: Session) -> None:
    consent = ConsentRecord(
        notice_version="2026-08-development",
        action="accept",
        advertising=True,
        source="banner",
        occurred_at=datetime.now(timezone.utc),
    )
    db.add(consent)
    db.flush()
    order = Order(
        public_reference="HNIN-MA-confirmed",
        status=OrderStatus.PENDING,
        full_name="مريم العلوي",
        phone_e164="+212612345678",
        currency="MAD",
        subtotal_minor=39900,
        discount_minor=0,
        total_minor=39900,
        total_is_final=True,
        offer_code="OFFER_1",
        offer_version=1,
        consent_snapshot_id=consent.id,
    )
    order.items.append(
        OrderItem(
            product_slug="smart-baby-lamp",
            sku_snapshot="HANIN-LAMP-01",
            name_snapshot_ar="مصباح",
            offer_quantity=1,
            quantity=1,
            unit_minor=39900,
            line_total_minor=39900,
        )
    )
    db.add(order)
    db.flush()
    history = transition_order(order, OrderStatus.CONFIRMED, reason_code="test", actor_type="admin")
    db.add(history)
    db.flush()
    first = queue_confirmed_purchase(db, _settings(), order)
    second = queue_confirmed_purchase(db, _settings(), order)
    assert first is not None
    assert second == first
    rows = db.scalars(select(OutboxEvent)).all()
    assert {row.destination for row in rows} == {"meta", "tiktok", "snap"}
    assert {row.payload["event_id"] for row in rows} == {str(first)}
    assert {row.event_type for row in rows} == {"Purchase"}


def test_missing_capi_credentials_are_rejected() -> None:
    with pytest.raises(ValueError, match="META_PIXEL_ID"):
        settings(meta_capi_enabled=True)
