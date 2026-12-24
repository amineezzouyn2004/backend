from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.session import get_db
from app.errors import DomainProblem
from app.integrations.minfraud import client_ip_for_minfraud, is_minfraud_ready
from app.models.tracking import TrackingEvent
from app.repositories.orders import OrderRepository
from app.schemas.checkout import CheckoutConfigPublic, CheckoutOrderCreate, CheckoutOrderPublic
from app.services.catalog import (
    DuplicateProductError,
    OfferUnavailableError,
    ProductOfferUnconfiguredError,
    UpsellUnavailableError,
)
from app.services.checkout import (
    CardPaymentUnavailable,
    CheckoutDisabled,
    CityRequired,
    checkout_config,
    create_checkout_order,
    get_checkout_order,
    require_checkout_enabled,
)
from app.services.orders import IdempotencyConflict, InvalidCity
from app.services.phone import InvalidMoroccanPhone

router = APIRouter(prefix="/v1/checkout", tags=["checkout"])


def _disabled() -> DomainProblem:
    return DomainProblem(
        404,
        "CHECKOUT_V2_DISABLED",
        "الدفع غير متاح",
        "مسار إتمام الطلب الجديد غير مفتوح.",
    )


@router.get("/config", response_model=CheckoutConfigPublic)
def config(response: Response) -> CheckoutConfigPublic:
    response.headers["Cache-Control"] = "no-store"
    return checkout_config(get_settings())


@router.post("/orders", response_model=CheckoutOrderPublic, status_code=201)
def create(
    payload: CheckoutOrderCreate,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)],
    db: Session = Depends(get_db),
) -> CheckoutOrderPublic:
    settings = get_settings()
    try:
        client_ip = None
        if is_minfraud_ready(settings):
            client_ip = client_ip_for_minfraud(request, settings.trusted_proxy_ip_list)
        result = create_checkout_order(
            db,
            payload,
            idempotency_key,
            settings,
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip,
            accept_language=request.headers.get("accept-language"),
        )
    except CheckoutDisabled as exc:
        raise _disabled() from exc
    except CardPaymentUnavailable as exc:
        raise DomainProblem(
            409,
            "CARD_PAYMENT_UNAVAILABLE",
            "الدفع بالبطاقة غير متاح",
            "الدفع بالبطاقة البنكية سيُفتح بعد اختيار مزود مغربي. يمكنكِ الطلب بالدفع عند الاستلام.",
        ) from exc
    except InvalidMoroccanPhone as exc:
        raise DomainProblem(422, "PHONE_INVALID", "رقم الهاتف غير صالح", "يرجى إدخال رقم هاتف مغربي صحيح.") from exc
    except InvalidCity as exc:
        raise DomainProblem(422, "CITY_INVALID", "المدينة غير صالحة", "يرجى إدخال اسم مدينة صالح.") from exc
    except CityRequired as exc:
        raise DomainProblem(422, "CITY_REQUIRED", "المدينة مطلوبة", "يرجى إدخال المدينة.") from exc
    except OfferUnavailableError as exc:
        raise DomainProblem(409, "OFFER_UNAVAILABLE", "العرض غير متاح", "اختاري عرضًا متاحًا ثم أعيدي المحاولة.") from exc
    except ProductOfferUnconfiguredError as exc:
        raise DomainProblem(409, "PRODUCT_OFFER_UNCONFIGURED", "العرض غير مربوط بالمنتج", "هذا الربط متاح في demo المحلي فقط حتى اعتماده.") from exc
    except DuplicateProductError as exc:
        raise DomainProblem(422, "DUPLICATE_PRODUCT", "اختيار مكرر", "اختاري عرضًا واحدًا فقط لكل منتج.") from exc
    except UpsellUnavailableError as exc:
        raise DomainProblem(409, "UPSELL_UNAVAILABLE", "الإضافة غير متاحة", "الإضافة الاختيارية غير مهيأة حاليًا.") from exc
    except IdempotencyConflict as exc:
        raise DomainProblem(409, "IDEMPOTENCY_CONFLICT", "تعارض المحاولة", "استخدمي مفتاح محاولة جديدًا لهذا الطلب المختلف.") from exc
    except ValueError as exc:
        raise DomainProblem(422, "VALIDATION_FAILED", "تعذر التحقق من البيانات", "راجعي الحقول المشار إليها ثم حاولي مجددًا.") from exc
    response.headers["Idempotency-Replayed"] = str(result.replayed).lower()
    response.headers["Cache-Control"] = "no-store"
    return result.response


@router.get("/orders/{public_reference}", response_model=CheckoutOrderPublic)
def retrieve(public_reference: str, response: Response, db: Session = Depends(get_db)) -> CheckoutOrderPublic:
    settings = get_settings()
    try:
        require_checkout_enabled(settings)
    except CheckoutDisabled as exc:
        raise _disabled() from exc
    order = OrderRepository(db).find_by_public_reference(public_reference)
    if order is None:
        raise DomainProblem(404, "ORDER_NOT_FOUND", "الطلب غير موجود", "تعذر العثور على مرجع الطلب.")
    event_id = db.scalar(
        select(TrackingEvent.internal_event_id).where(
            TrackingEvent.order_id == order.id,
            TrackingEvent.event_type == "OrderSubmitted",
        )
    )
    if event_id is None:
        raise DomainProblem(500, "INTERNAL_ERROR", "تعذر إكمال الطلب", "تعذر تحميل تأكيد الطلب.")
    payload = get_checkout_order(db, public_reference, event_id)
    if payload is None:
        raise DomainProblem(404, "ORDER_NOT_FOUND", "الطلب غير موجود", "تعذر العثور على مرجع الطلب.")
    response.headers["Cache-Control"] = "no-store, private"
    return payload


@router.post("/card-sessions")
def card_session() -> None:
    settings = get_settings()
    try:
        require_checkout_enabled(settings)
    except CheckoutDisabled as exc:
        raise _disabled() from exc
    raise DomainProblem(
        409,
        "CARD_PAYMENT_UNAVAILABLE",
        "الدفع بالبطاقة غير متاح",
        "الدفع بالبطاقة البنكية سيُفتح بعد اختيار مزود دفع مغربي. لا تُجمع بيانات البطاقة على خوادم حنين.",
    )
