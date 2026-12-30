import uuid

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.session import get_db
from app.integrations.minfraud.ip import client_ip_for_minfraud
from app.schemas.events import AdsEventIn, PageViewIn
from app.services.ads_tracking import FUNNEL_EVENTS, enqueue_ads_event
from app.services.analytics import ingest_pageview

router = APIRouter(prefix="/v1/events", tags=["events"])


def _cookie(request: Request, name: str) -> str | None:
    value = request.cookies.get(name)
    if not value:
        return None
    trimmed = value.strip()
    return trimmed[:300] if trimmed else None


@router.post("/view", status_code=204)
def record_view(
    payload: PageViewIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> Response:
    try:
        ingest_pageview(
            db,
            get_settings(),
            request=request,
            path=payload.path,
            product_slug=payload.product_slug,
            user_agent=request.headers.get("user-agent"),
            method=request.method,
        )
    except Exception:  # noqa: BLE001 — never break the storefront
        pass
    response.headers["Cache-Control"] = "no-store"
    return Response(status_code=204)


@router.post("/ads", status_code=204)
def record_ads_event(
    payload: AdsEventIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> Response:
    response.headers["Cache-Control"] = "no-store"
    if not payload.advertising or payload.event_type not in FUNNEL_EVENTS:
        return Response(status_code=204)
    try:
        event_id = uuid.UUID(payload.event_id)
    except ValueError:
        return Response(status_code=204)
    source_url = payload.event_source_url
    if not source_url.startswith(("https://hanin.cc", "https://www.hanin.cc", "http://localhost", "http://127.0.0.1")):
        return Response(status_code=204)
    settings = get_settings()
    try:
        enqueue_ads_event(
            db,
            settings,
            event_id=event_id,
            event_type=payload.event_type,
            event_source_url=source_url,
            advertising=True,
            content_ids=payload.content_ids,
            contents=[item.model_dump() for item in payload.contents],
            value_minor=payload.value_minor,
            currency=payload.currency,
            num_items=payload.num_items,
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip_for_minfraud(request, settings.trusted_proxy_ip_list),
            fbp=payload.fbp or _cookie(request, "_fbp"),
            fbc=payload.fbc or _cookie(request, "_fbc"),
            ttclid=payload.ttclid,
            ttp=payload.ttp or _cookie(request, "_ttp"),
            snap_click_id=payload.snap_click_id,
        )
        db.commit()
    except Exception:  # noqa: BLE001 — never break the storefront
        db.rollback()
    return Response(status_code=204)
