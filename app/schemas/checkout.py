from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.catalog import QuoteItemRequest
from app.schemas.order import AttributionInput, ConsentInput, OrderPublic


class CheckoutOrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=8, max_length=32)
    city: str = Field(min_length=1, max_length=80)
    payment_method: Literal["cod", "card"]
    items: list[QuoteItemRequest] = Field(min_length=1, max_length=10)
    upsell_intent: bool = False
    client_event_id: UUID | None = None
    consent: ConsentInput | None = None
    attribution: AttributionInput | None = None


class CheckoutConfigPublic(BaseModel):
    checkout_v2_enabled: bool
    default_payment_method: Literal["cod"] = "cod"
    cod_fee_minor: int
    shipping_minor: int | None
    card_enabled: Literal[False] = False
    card_status: Literal["coming_soon"] = "coming_soon"
    currency: Literal["MAD"] = "MAD"


class CheckoutOrderPublic(OrderPublic):
    shipping_minor: int | None = None
    delivery_address: str | None = None
    payment_method: Literal["cod"]
    payment_status: Literal["due_on_delivery", "collected"]
    merchandise_total_minor: int
    payment_fee_minor: int
    amount_due_minor: int
    card_payment_available: Literal[False] = False


class CashCollectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    collected_minor: int = Field(ge=0)


class CashCollectionPublic(BaseModel):
    public_reference: str
    delivery_status: str
    payment_method: Literal["cod"]
    payment_status: Literal["collected"]
    amount_due_minor: int
    collected_minor: int
    collected_at: str
    collected_by: str
