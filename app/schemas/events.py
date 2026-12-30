from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class PageViewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=500)
    product_slug: str | None = Field(default=None, max_length=160)
    occurred_at: datetime | None = None


class AdsContentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=1, le=100)
    item_price: float | None = Field(default=None, ge=0, le=100_000)


class AdsEventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=8, max_length=80)
    event_type: str = Field(min_length=1, max_length=40)
    event_source_url: str = Field(min_length=8, max_length=500)
    advertising: bool
    notice_version: str = Field(min_length=1, max_length=40)
    content_ids: list[str] = Field(default_factory=list, max_length=20)
    contents: list[AdsContentIn] = Field(default_factory=list, max_length=20)
    value_minor: int | None = Field(default=None, ge=0, le=10_000_000)
    currency: str = Field(default="MAD", max_length=3)
    num_items: int | None = Field(default=None, ge=0, le=100)
    fbp: str | None = Field(default=None, max_length=300)
    fbc: str | None = Field(default=None, max_length=300)
    ttclid: str | None = Field(default=None, max_length=300)
    ttp: str | None = Field(default=None, max_length=300)
    snap_click_id: str | None = Field(default=None, max_length=300)
