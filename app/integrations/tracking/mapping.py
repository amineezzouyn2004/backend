from typing import Literal

InternalEvent = Literal[
    "PageViewed", "ProductViewed", "CartItemAdded", "CheckoutStarted",
    "OfferSelected", "UpsellShown", "UpsellAccepted", "UpsellDeclined",
    "OrderSubmitted", "Purchase", "OrderConfirmed",
]

MAPPINGS = {
    "PageViewed": {"meta": "PageView", "tiktok": "PageView", "snap": "PAGE_VIEW"},
    "ProductViewed": {"meta": "ViewContent", "tiktok": "ViewContent", "snap": "VIEW_CONTENT"},
    "CartItemAdded": {"meta": "AddToCart", "tiktok": "AddToCart", "snap": "ADD_CART"},
    "CheckoutStarted": {"meta": "InitiateCheckout", "tiktok": "InitiateCheckout", "snap": "START_CHECKOUT"},
    # Successful COD checkout is the Purchase trigger. Admin confirmation stays
    # mapped so a later confirm cannot invent a second conversion name.
    "Purchase": {"meta": "Purchase", "tiktok": "Purchase", "snap": "PURCHASE"},
    "OrderConfirmed": {"meta": "Purchase", "tiktok": "Purchase", "snap": "PURCHASE"},
}


def map_event(event: str, platform: str) -> str | None:
    return MAPPINGS.get(event, {}).get(platform)
