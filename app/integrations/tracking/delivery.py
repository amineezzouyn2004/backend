from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings
from app.integrations.tracking.hashing import hash_meta_phone, hash_snap_phone, hash_tiktok_phone
from app.integrations.tracking.mapping import map_event


@dataclass(frozen=True)
class TrackingDeliveryResult:
    delivered: bool
    retryable: bool
    error_code: str | None = None


def _retryable_status(status_code: int) -> bool:
    return status_code >= 500 or status_code == 429


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> TrackingDeliveryResult:
    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=timeout)
    except (httpx.TimeoutException, httpx.NetworkError):
        return TrackingDeliveryResult(False, True, "network_error")
    if _retryable_status(response.status_code):
        return TrackingDeliveryResult(False, True, f"http_{response.status_code}")
    if response.status_code >= 400:
        return TrackingDeliveryResult(False, False, f"http_{response.status_code}")
    return TrackingDeliveryResult(True, False)


def _contents(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("contents")
    return raw if isinstance(raw, list) else []


def deliver_meta(settings: Settings, payload: dict[str, Any]) -> TrackingDeliveryResult:
    event_name = map_event(str(payload.get("event_type", "")), "meta")
    if not event_name or not settings.meta_pixel_id or not settings.meta_access_token:
        return TrackingDeliveryResult(False, False, "meta_unconfigured")
    endpoint = (settings.meta_capi_endpoint or "").strip() or (
        f"https://graph.facebook.com/{settings.meta_graph_api_version}/{settings.meta_pixel_id}/events"
    )
    user_data: dict[str, Any] = {}
    phone = payload.get("phone_e164")
    if isinstance(phone, str) and phone:
        user_data["ph"] = [hash_meta_phone(phone)]
    if payload.get("fbc"):
        user_data["fbc"] = payload["fbc"]
    if payload.get("fbp"):
        user_data["fbp"] = payload["fbp"]
    if payload.get("user_agent"):
        user_data["client_user_agent"] = payload["user_agent"]
    if payload.get("client_ip"):
        user_data["client_ip_address"] = payload["client_ip"]
    custom_data: dict[str, Any] = {}
    if event_name != "PageView":
        custom_data["currency"] = payload.get("currency", "MAD")
        if payload.get("value") is not None:
            custom_data["value"] = payload["value"]
        if payload.get("content_ids"):
            custom_data["content_ids"] = payload["content_ids"]
            custom_data["content_type"] = "product"
        if _contents(payload):
            custom_data["contents"] = _contents(payload)
        if payload.get("num_items") is not None:
            custom_data["num_items"] = payload["num_items"]
        if payload.get("order_id"):
            custom_data["order_id"] = payload["order_id"]
    body: dict[str, Any] = {
        "data": [{
            "event_name": event_name,
            "event_time": payload["event_time"],
            "event_id": payload["event_id"],
            "event_source_url": payload.get("event_source_url"),
            "action_source": "website",
            "user_data": user_data,
            **({"custom_data": custom_data} if custom_data else {}),
        }]
    }
    if settings.meta_test_event_code:
        body["test_event_code"] = settings.meta_test_event_code
    return _post_json(f"{endpoint}?access_token={settings.meta_access_token}", body)


def deliver_tiktok(settings: Settings, payload: dict[str, Any]) -> TrackingDeliveryResult:
    event_name = map_event(str(payload.get("event_type", "")), "tiktok")
    if not event_name or not settings.tiktok_pixel_id or not settings.tiktok_access_token:
        return TrackingDeliveryResult(False, False, "tiktok_unconfigured")
    endpoint = (settings.tiktok_capi_endpoint or "").strip() or (
        "https://business-api.tiktok.com/open_api/v1.3/event/track/"
    )
    user: dict[str, Any] = {}
    phone = payload.get("phone_e164")
    if isinstance(phone, str) and phone:
        user["phone"] = hash_tiktok_phone(phone)
    if payload.get("ttclid"):
        user["ttclid"] = payload["ttclid"]
    if payload.get("ttp"):
        user["ttp"] = payload["ttp"]
    if payload.get("user_agent"):
        user["user_agent"] = payload["user_agent"]
    if payload.get("client_ip"):
        user["ip"] = payload["client_ip"]
    properties: dict[str, Any] = {}
    if event_name != "PageView":
        properties["currency"] = payload.get("currency", "MAD")
        if payload.get("value") is not None:
            properties["value"] = payload["value"]
        if payload.get("content_ids"):
            properties["content_ids"] = payload["content_ids"]
            properties["content_type"] = "product"
        contents = []
        for item in _contents(payload):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            mapped: dict[str, Any] = {"content_id": item["id"]}
            if item.get("quantity") is not None:
                mapped["quantity"] = item["quantity"]
            if item.get("item_price") is not None:
                mapped["price"] = item["item_price"]
            contents.append(mapped)
        if contents:
            properties["contents"] = contents
    body: dict[str, Any] = {
        "event_source": "web",
        "event_source_id": settings.tiktok_pixel_id,
        "data": [{
            "event": event_name,
            "event_time": payload["event_time"],
            "event_id": payload["event_id"],
            "user": user,
            "page": {"url": payload.get("event_source_url")},
            **({"properties": properties} if properties else {}),
        }],
    }
    if settings.tiktok_test_event_code:
        body["test_event_code"] = settings.tiktok_test_event_code
    return _post_json(
        endpoint,
        body,
        headers={"Access-Token": settings.tiktok_access_token, "Content-Type": "application/json"},
    )


def deliver_snap(settings: Settings, payload: dict[str, Any]) -> TrackingDeliveryResult:
    event_name = map_event(str(payload.get("event_type", "")), "snap")
    if not event_name or not settings.snap_pixel_id or not settings.snap_access_token:
        return TrackingDeliveryResult(False, False, "snap_unconfigured")
    endpoint = (
        f"https://tr.snapchat.com/v3/{settings.snap_pixel_id}/events"
        f"?access_token={settings.snap_access_token}"
    )
    user_data: dict[str, Any] = {}
    phone = payload.get("phone_e164")
    if isinstance(phone, str) and phone:
        user_data["ph"] = [hash_snap_phone(phone)]
    if payload.get("snap_click_id"):
        user_data["sc_click_id"] = payload["snap_click_id"]
    if payload.get("user_agent"):
        user_data["client_user_agent"] = payload["user_agent"]
    if payload.get("client_ip"):
        user_data["client_ip_address"] = payload["client_ip"]
    custom_data: dict[str, Any] = {}
    if event_name != "PAGE_VIEW":
        custom_data["currency"] = payload.get("currency", "MAD")
        if payload.get("value") is not None:
            custom_data["value"] = payload["value"]
        if payload.get("content_ids"):
            custom_data["content_ids"] = payload["content_ids"]
            custom_data["content_type"] = "product"
        if _contents(payload):
            custom_data["contents"] = _contents(payload)
        if payload.get("num_items") is not None:
            custom_data["num_items"] = str(payload["num_items"])
        if payload.get("order_id"):
            custom_data["order_id"] = payload["order_id"]
    event: dict[str, Any] = {
        "event_name": event_name,
        "event_time": payload["event_time"],
        "event_id": payload["event_id"],
        "action_source": "WEB",
        "event_source_url": payload.get("event_source_url") or "https://hanin.cc",
        "user_data": user_data,
        **({"custom_data": custom_data} if custom_data else {}),
    }
    body: dict[str, Any] = {"data": [event]}
    if settings.snap_test_event_code:
        body["test_event_code"] = settings.snap_test_event_code
    return _post_json(endpoint, body)
