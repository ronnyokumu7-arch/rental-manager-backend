"""The agency's partner contract wording: view, save (edit, hide, add, reorder) and reset.

A saved template applies to contracts sent from then on. Contracts already
sent keep the exact wording they were sent with.
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.core.limiter import limiter
from app.db.database import get_db
from app.models.users import User
from app.partners.agency.deps import require_partner_admin
from app.partners.contract_terms import (
    DEFAULT_CLAUSES,
    DEFAULT_KEYS,
    MAX_CLAUSES,
    MAX_CONTENT,
    MAX_TITLE,
    applies_to,
    template_clauses,
)
from app.partners.models import PartnerContractClause
from app.schemas.standard_response import success_with_data
from app.services.activity_logs.service import ActivityLogService

router = APIRouter(prefix="/partners/contract-template")


class ClauseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Optional[str] = Field(default=None, max_length=50)
    title: str = Field(..., min_length=2, max_length=MAX_TITLE)
    content: str = Field(..., min_length=10, max_length=MAX_CONTENT)
    is_active: bool = True

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        return " ".join(value.split())

    @field_validator("content")
    @classmethod
    def _content(cls, value: str) -> str:
        # Keep paragraphs, drop stray spaces at line ends.
        return "\n".join(line.rstrip() for line in value.strip().splitlines())


class TemplateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clauses: list[ClauseIn] = Field(..., min_length=1, max_length=MAX_CLAUSES)


class ClauseOut(BaseModel):
    key: Optional[str]
    title: str
    content: str
    is_active: bool
    is_default_wording: bool
    applies_to: Literal["all", "daily", "monthly"] = "all"  # contracts only carry clauses that fit their cars


class TemplateOut(BaseModel):
    customised: bool
    clauses: list[ClauseOut]
    defaults: list[ClauseOut]


_DEFAULT_BY_KEY = {c.key: c for c in DEFAULT_CLAUSES}


def _out(key, title, content, is_active) -> ClauseOut:
    default = _DEFAULT_BY_KEY.get(key)
    same = default is not None and default.title == title and default.content == content
    return ClauseOut(key=key, title=title, content=content, is_active=is_active, is_default_wording=same,
                     applies_to=applies_to(key))


async def _template_out(db: AsyncSession, tenant_id: int) -> TemplateOut:
    clauses, customised = await template_clauses(db, tenant_id)
    return TemplateOut(
        customised=customised,
        clauses=[_out(c.key, c.title, c.content, c.is_active) for c in clauses],
        defaults=[_out(c.key, c.title, c.content, True) for c in DEFAULT_CLAUSES],
    )


@router.get("", response_model=TemplateOut)
async def read_template(user: User = Depends(require_partner_admin), db: AsyncSession = Depends(get_db)):
    return await _template_out(db, user.tenant_id)


@router.put("")
@limiter.limit("20/minute")
async def save_template(
    request: Request,
    payload: TemplateIn,
    user: User = Depends(require_partner_admin),
    db: AsyncSession = Depends(get_db),
):
    keys = [c.key for c in payload.clauses if c.key is not None]
    unknown = set(keys) - DEFAULT_KEYS
    if unknown or len(keys) != len(set(keys)):
        raise BadRequestError(title="Check the clauses", message="Some clauses are repeated or not recognised. Reload and try again.")
    if not any(c.is_active for c in payload.clauses):
        raise BadRequestError(title="Nothing to sign", message="Keep at least one clause switched on.")

    await db.execute(delete(PartnerContractClause).where(PartnerContractClause.tenant_id == user.tenant_id))
    for order, clause in enumerate(payload.clauses, start=1):
        db.add(PartnerContractClause(
            tenant_id=user.tenant_id,
            clause_key=clause.key,
            title=clause.title,
            content=clause.content,
            display_order=order,
            is_active=clause.is_active,
            created_by=user.id,
        ))
    await db.flush()
    await ActivityLogService.log(
        db=db, tenant_id=user.tenant_id, user_id=user.id,
        action="partner_contract_template_saved", label="Partner Contract Wording Saved",
        target_type="tenant", target_id=user.tenant_id,
        details={"clauses": len(payload.clauses), "switched_off": sum(not c.is_active for c in payload.clauses)},
    )
    await db.commit()
    return success_with_data(
        "Contract wording saved",
        "New contracts will use this wording. Contracts already sent keep the wording they were sent with.",
        (await _template_out(db, user.tenant_id)).model_dump(mode="json"),
    )


@router.delete("")
@limiter.limit("10/minute")
async def reset_template(request: Request, user: User = Depends(require_partner_admin), db: AsyncSession = Depends(get_db)):
    await db.execute(delete(PartnerContractClause).where(PartnerContractClause.tenant_id == user.tenant_id))
    await ActivityLogService.log(
        db=db, tenant_id=user.tenant_id, user_id=user.id,
        action="partner_contract_template_reset", label="Partner Contract Wording Reset",
        target_type="tenant", target_id=user.tenant_id, details={},
    )
    await db.commit()
    return success_with_data(
        "Back to the standard wording",
        "New contracts will use the standard wording.",
        (await _template_out(db, user.tenant_id)).model_dump(mode="json"),
    )
