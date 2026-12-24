from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.order import Order, OrderPayment, OrderStatus
from app.models.tracking import OutboxEvent, TrackingEvent


@pytest.fixture
def db_engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def client(db_engine):
    def _override_db():
        with Session(db_engine, expire_on_commit=False) as session:
            yield session

    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as test_client:
        yield test_client
    if previous is not None:
        app.dependency_overrides[get_db] = previous
    else:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def checkout_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHECKOUT_V2_ENABLED", "true")
    monkeypatch.setenv("COD_FEE_MINOR", "5000")
    monkeypatch.delenv("CHECKOUT_SHIPPING_MINOR", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def admin_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ADMIN_USERNAME", "hanin-ops")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setenv("ADMIN_SESSION_SECRET", "a" * 48)
    monkeypatch.setenv("IP_HASH_SECRET", "b" * 48)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


ITEM = {"product_slug": "smart-baby-lamp", "offer_code": "OFFER_2"}


def checkout_payload(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "full_name": "مريم العلوي",
        "phone": "0612345678",
        "city": "الدار البيضاء",
        "payment_method": "cod",
        "items": [ITEM],
        "consent": {
            "notice_version": "2026-08-v1",
            "action": "reject",
            "advertising": False,
            "occurred_at": "2026-12-24T12:00:00+00:00",
            "source": "checkout",
        },
    }
    body.update(overrides)
    return body


def test_checkout_disabled_by_default(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHECKOUT_V2_ENABLED", "false")
    get_settings.cache_clear()
    config = client.get("/v1/checkout/config")
    assert config.status_code == 200
    assert config.json()["checkout_v2_enabled"] is False
    assert config.json()["default_payment_method"] == "cod"
    assert config.json()["card_enabled"] is False
    assert config.json()["card_status"] == "coming_soon"
    created = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-off-key"},
        json=checkout_payload(),
    )
    assert created.status_code == 404
    assert created.json()["code"] == "CHECKOUT_V2_DISABLED"
    card = client.post("/v1/checkout/card-sessions")
    assert card.status_code == 404


def test_legacy_orders_still_work_when_checkout_is_off(client: TestClient) -> None:
    created = client.post(
        "/v1/orders",
        headers={"Idempotency-Key": "legacy-still-works"},
        json={"full_name": "مريم العلوي", "phone": "0612345678", "items": [ITEM]},
    )
    assert created.status_code == 201
    body = created.json()
    assert body["total_minor"] == 69_900
    assert body["shipping_minor"] is None
    confirmation = client.get(f"/v1/orders/{body['public_reference']}")
    assert confirmation.status_code == 200
    assert confirmation.json()["total_minor"] == 69_900


def test_cod_order_stores_address_fee_and_separate_payment_status(
    client: TestClient, checkout_on: None, db_engine
) -> None:
    created = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-cod-1"},
        json=checkout_payload(),
    )
    assert created.status_code == 201
    body = created.json()
    assert body["payment_method"] == "cod"
    assert body["payment_status"] == "due_on_delivery"
    assert body["status"] == "pending"
    assert body["delivery_address"] is None
    assert body["merchandise_total_minor"] == 69_900
    assert body["payment_fee_minor"] == 5_000
    assert body["shipping_minor"] is None
    assert body["amount_due_minor"] == 74_900
    assert body["total_minor"] == 74_900
    assert body["total_is_final"] is False
    assert body["card_payment_available"] is False

    with Session(db_engine) as db:
        order = db.scalar(select(Order).where(Order.public_reference == body["public_reference"]))
        assert order is not None
        assert order.delivery_address == body["delivery_address"]
        assert order.payment_method == "cod"
        assert order.payment_status == "due_on_delivery"
        assert order.status == OrderStatus.PENDING
        payment = db.scalar(select(OrderPayment).where(OrderPayment.order_id == order.id))
        assert payment is not None
        assert payment.status == "due_on_delivery"
        assert payment.collected_minor is None
        assert payment.provider == "manual"
        assert db.scalar(select(func.count(TrackingEvent.id))) == 1
        assert db.scalar(select(func.count(OutboxEvent.id))) >= 0

    confirmation = client.get(f"/v1/orders/{body['public_reference']}")
    assert confirmation.status_code == 200
    assert confirmation.json()["total_minor"] == 74_900
    checkout_view = client.get(f"/v1/checkout/orders/{body['public_reference']}")
    assert checkout_view.status_code == 200
    assert checkout_view.json()["payment_status"] == "due_on_delivery"


def test_cod_idempotency_replays_and_conflicts(client: TestClient, checkout_on: None) -> None:
    first = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-cod-replay"},
        json=checkout_payload(),
    )
    replay = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-cod-replay"},
        json=checkout_payload(),
    )
    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.headers["idempotency-replayed"] == "true"
    assert first.json()["public_reference"] == replay.json()["public_reference"]
    conflict = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-cod-replay"},
        json=checkout_payload(city="الرباط"),
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_card_payment_is_rejected_without_creating_an_order(
    client: TestClient, checkout_on: None, db_engine
) -> None:
    response = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-card-1"},
        json=checkout_payload(payment_method="card"),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "CARD_PAYMENT_UNAVAILABLE"
    session = client.post("/v1/checkout/card-sessions")
    assert session.status_code == 409
    with Session(db_engine) as db:
        assert db.scalar(select(func.count(Order.id))) == 0
        assert db.scalar(select(func.count(OrderPayment.id))) == 0


def test_checkout_rejects_street_address_field(client: TestClient, checkout_on: None) -> None:
    response = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-no-address"},
        json={**checkout_payload(), "address": "حي المعاريف، زنقة 12، رقم 5"},
    )
    assert response.status_code == 422


def test_card_payload_cannot_include_card_details(client: TestClient, checkout_on: None) -> None:
    response = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-card-pan"},
        json={**checkout_payload(payment_method="card"), "card_number": "4111111111111111"},
    )
    assert response.status_code == 422


def test_configured_shipping_is_added_to_amount_due(
    client: TestClient, checkout_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHECKOUT_SHIPPING_MINOR", "3000")
    get_settings.cache_clear()
    created = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-ship-1"},
        json=checkout_payload(),
    )
    assert created.status_code == 201
    body = created.json()
    assert body["shipping_minor"] == 3_000
    assert body["amount_due_minor"] == 77_900


def test_cash_collection_does_not_change_delivery_status(
    client: TestClient, checkout_on: None, admin_env: None, db_engine
) -> None:
    created = client.post(
        "/v1/checkout/orders",
        headers={"Idempotency-Key": "checkout-collect-1"},
        json=checkout_payload(),
    )
    reference = created.json()["public_reference"]
    denied = client.post(
        f"/v1/admin/orders/{reference}/cash-collection",
        json={"collected_minor": 74_900},
    )
    assert denied.status_code == 401
    login = client.post(
        "/v1/admin/login",
        json={"username": "hanin-ops", "password": "test-admin-password"},
    )
    assert login.status_code == 200
    mismatch = client.post(
        f"/v1/admin/orders/{reference}/cash-collection",
        json={"collected_minor": 1},
    )
    assert mismatch.status_code == 409
    collected = client.post(
        f"/v1/admin/orders/{reference}/cash-collection",
        json={"collected_minor": 74_900},
    )
    assert collected.status_code == 200
    body = collected.json()
    assert body["payment_status"] == "collected"
    assert body["delivery_status"] == "pending"
    assert body["collected_minor"] == 74_900
    detail = client.get(f"/v1/admin/orders/{reference}")
    assert detail.json()["payment_status"] == "collected"
    assert detail.json()["status"] == "pending"
    with Session(db_engine) as db:
        order = db.scalar(select(Order).where(Order.public_reference == reference))
        assert order is not None
        assert order.status == OrderStatus.PENDING
        assert order.payment_status == "collected"
        assert order.delivered_at is None


def test_legacy_order_cannot_record_cash_collection(
    client: TestClient, admin_env: None
) -> None:
    created = client.post(
        "/v1/orders",
        headers={"Idempotency-Key": "legacy-no-collect"},
        json={"full_name": "مريم العلوي", "phone": "0612345678", "items": [ITEM]},
    )
    login = client.post(
        "/v1/admin/login",
        json={"username": "hanin-ops", "password": "test-admin-password"},
    )
    assert login.status_code == 200
    response = client.post(
        f"/v1/admin/orders/{created.json()['public_reference']}/cash-collection",
        json={"collected_minor": 69_900},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "PAYMENT_NOT_COD"
