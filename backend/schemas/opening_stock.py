"""Dedicated opening-stock preview, command, and immutable receipt."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt


class OpeningStockPosting(BaseModel):
    model_config = ConfigDict(extra='forbid')
    quantity: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=1000)
    expected_stock_revision: StrictInt = Field(gt=0)
    expected_policy_version: StrictInt = Field(gt=0)
    expected_authz_revision: StrictInt = Field(gt=0)


class OpeningStockPreview(BaseModel):
    sku_id: UUID
    sku_code: str
    unit: str
    package_quantity: str
    quantity_on_hand: str
    stock_revision: int
    policy_version: int
    authz_revision: int
    quantity: str
    quantity_after: str


class OpeningStockReceipt(BaseModel):
    sku_id: UUID
    sku_code: str
    unit: str
    movement_id: UUID
    actor_id: UUID
    quantity: str
    quantity_before: str
    quantity_after: str
    quantity_reserved: str
    quantity_available: str
    reason: str
    recorded_at: datetime
    independently_reviewed: Literal[False]
    replayed: bool
