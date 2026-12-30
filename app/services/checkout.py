from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings
from app.models.order import Order, OrderPayment
from app.schemas.checkout import (
    CashCollectionPublic,
    CheckoutConfigPublic,
    CheckoutOrderCreate,
    CheckoutOrderPublic,
)
from app.schemas.order import OrderCreate
from app.services.orders import (
    CheckoutAttachment,
    CreateOrderResult,
    IdempotencyConflict,
    create_order,
    to_public,
)

COD_PROVIDER = "manual"
COD_METHOD = "cod"
COD_DUE = "due_on_delivery"
COD_COLLECTED = "collected"


class CheckoutDisabled(ValueError):
    pass


class CardPaymentUnavailable(ValueError):
    pass


class CityRequired(ValueError):
    pass


class CashCollectionRejected(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def require_checkout_enabled(settings: Settings) -> None:
    if not settings.checkout_v2_enabled:
        raise CheckoutDisabled


def checkout_config(settings: Settings) -> CheckoutConfigPublic:
    return CheckoutConfigPublic(
        checkout_v2_enabled=settings.checkout_v2_enabled,
        cod_fee_minor=settings.cod_fee_minor,
        shipping_minor=settings.checkout_shipping_minor,
    )


def _order_create_from_checkout(payload: CheckoutOrderCreate) -> OrderCreate:
    return OrderCreate(
        full_name=payload.full_name,
        phone=payload.phone,
        city=payload.city,
        items=payload.items,
        upsell_intent=payload.upsell_intent,
        client_event_id=payload.client_event_id,
        consent=payload.consent,
        attribution=payload.attribution,
    )


def to_checkout_public(order: Order, event_id, purchase_event_id=None) -> CheckoutOrderPublic:
    base = to_public(order, event_id, purchase_event_id).model_dump()
    base["shipping_minor"] = order.shipping_minor
    payment_status = order.payment_status if order.payment_status in {COD_DUE, COD_COLLECTED} else COD_DUE
    return CheckoutOrderPublic(
        **base,
        delivery_address=order.delivery_address,
        payment_method="cod",
        payment_status=payment_status,  # type: ignore[arg-type]
        merchandise_total_minor=order.subtotal_minor - order.discount_minor,
        payment_fee_minor=order.payment_fee_minor or 0,
        amount_due_minor=order.total_minor,
    )


def _load_checkout_order(db: Session, public_reference: str) -> Order | None:
    return db.scalar(
        select(Order)
        .options(
            selectinload(Order.items),
            selectinload(Order.status_history),
            selectinload(Order.payment),
        )
        .where(Order.public_reference == public_reference)
    )


@dataclass(frozen=True)
class CreateCheckoutResult:
    response: CheckoutOrderPublic
    replayed: bool


def create_checkout_order(
    db: Session,
    payload: CheckoutOrderCreate,
    idempotency_key: str,
    settings: Settings,
    *,
    user_agent: str | None = None,
    client_ip: str | None = None,
    accept_language: str | None = None,
) -> CreateCheckoutResult:
    require_checkout_enabled(settings)
    if payload.payment_method != COD_METHOD:
        raise CardPaymentUnavailable
    if not payload.city.strip():
        raise CityRequired
    order_payload = _order_create_from_checkout(payload)
    created: CreateOrderResult = create_order(
        db,
        order_payload,
        idempotency_key,
        settings,
        user_agent=user_agent,
        client_ip=client_ip,
        accept_language=accept_language,
        checkout=CheckoutAttachment(
            delivery_address=None,
            payment_method=COD_METHOD,
            payment_status=COD_DUE,
            payment_fee_minor=settings.cod_fee_minor,
            shipping_minor=settings.checkout_shipping_minor,
            payment_provider=COD_PROVIDER,
        ),
        idempotency_scope="create_checkout_order",
    )
    order = _load_checkout_order(db, created.response.public_reference)
    if order is None:
        raise IdempotencyConflict
    return CreateCheckoutResult(
        response=to_checkout_public(
            order,
            created.response.event_id,
            created.response.purchase_event_id,
        ),
        replayed=created.replayed,
    )


def get_checkout_order(db: Session, public_reference: str, event_id) -> CheckoutOrderPublic | None:
    order = _load_checkout_order(db, public_reference)
    if order is None or order.payment_method != COD_METHOD:
        return None
    from app.services.ads_tracking import purchase_event_id_for

    return to_checkout_public(order, event_id, purchase_event_id_for(db, order))


def record_cod_collection(
    db: Session,
    public_reference: str,
    collected_minor: int,
    *,
    actor_id: str,
) -> CashCollectionPublic:
    order = _load_checkout_order(db, public_reference)
    if order is None:
        raise CashCollectionRejected("ORDER_NOT_FOUND", "تعذر العثور على مرجع الطلب.")
    if order.payment_method != COD_METHOD or order.payment is None:
        raise CashCollectionRejected(
            "PAYMENT_NOT_COD",
            "تسجيل التحصيل متاح لطلبات الدفع عند الاستلام فقط.",
        )
    payment: OrderPayment = order.payment
    if collected_minor != order.total_minor:
        raise CashCollectionRejected(
            "COLLECTION_AMOUNT_MISMATCH",
            "المبلغ المحصّل يجب أن يساوي المبلغ المستحق.",
        )
    if payment.status == COD_COLLECTED:
        if payment.collected_minor != collected_minor:
            raise CashCollectionRejected(
                "COLLECTION_ALREADY_RECORDED",
                "تم تسجيل تحصيل هذا الطلب مسبقًا.",
            )
        return CashCollectionPublic(
            public_reference=order.public_reference,
            delivery_status=order.status.value,
            payment_method="cod",
            payment_status="collected",
            amount_due_minor=order.total_minor,
            collected_minor=payment.collected_minor or collected_minor,
            collected_at=payment.collected_at.isoformat() if payment.collected_at else "",
            collected_by=payment.collected_by or actor_id,
        )
    if payment.status != COD_DUE:
        raise CashCollectionRejected(
            "PAYMENT_NOT_DUE",
            "لا يمكن تسجيل التحصيل لهذه حالة الدفع.",
        )
    now = datetime.now(timezone.utc)
    payment.status = COD_COLLECTED
    payment.collected_minor = collected_minor
    payment.collected_at = now
    payment.collected_by = actor_id
    order.payment_status = COD_COLLECTED
    db.commit()
    db.refresh(order)
    db.refresh(payment)
    return CashCollectionPublic(
        public_reference=order.public_reference,
        delivery_status=order.status.value,
        payment_method="cod",
        payment_status="collected",
        amount_due_minor=order.total_minor,
        collected_minor=collected_minor,
        collected_at=now.isoformat(),
        collected_by=actor_id,
    )
