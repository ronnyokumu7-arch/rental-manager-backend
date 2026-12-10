from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.investor_ledger import InvestorLedgerStatus, InvestorLedgerType


class InvestorLedgerTransactionCreate(BaseModel):
    amount: Decimal = Field(gt=0, decimal_places=2)
    description: str = Field(min_length=1, max_length=1000)
    vehicle_id: Optional[int] = None

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class InvestorLedgerEntryOut(BaseModel):
    id: int
    vehicle_id: Optional[int]
    vehicle_plate: Optional[str] = None
    transaction_type: InvestorLedgerType
    amount: Decimal
    currency_code: str
    status: InvestorLedgerStatus
    description: str
    period_start: Optional[date]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class InvestorLedgerSummary(BaseModel):
    total_earnings: Decimal
    this_month: Decimal
    next_earnings_date: Optional[date] = None
    total_deductions: Decimal
    total_paid: Decimal
    pending_payout: Decimal
    last_payout_amount: Decimal
    last_payout_date: Optional[datetime]
    total_vehicles: int
    active_leases: int


class InvestorLedgerResponse(BaseModel):
    entries: list[InvestorLedgerEntryOut]
    summary: InvestorLedgerSummary
    total: int
