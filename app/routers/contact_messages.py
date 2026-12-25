# app/routers/contact_messages.py
"""
Questions from the landing site's contact form (rentalgarage.co.ke/request-demo,
"Just have a question?"), for visitors who aren't ready to ask for a demo.

POST /contact-messages (public)
    Always answers the same "received" reply, so a bot can't tell whether it
    got through. Spam is dropped quietly: a filled-in trap field or a form sent
    within 3 seconds of opening. Each visitor may send 3 an hour and 10 a day.
    A real message is emailed to the super-admins. Nothing is stored for now
    (saving messages comes later with the messaging feature), and the visitor
    gets no email, so the form can't be used to send mail to strangers.
"""
import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limiter import limiter
from app.core.phone import normalize_phone
from app.db.database import get_db, set_system_rls_context
from app.routers.agency_requests import MIN_FILL_MS, _admin_emails, _clean
from app.services._email.contact_messages import send_contact_message_to_admins

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/contact-messages", tags=["Contact messages"])


class ContactMessageIn(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    email: Optional[EmailStr] = Field(default=None, max_length=255)
    phone: Optional[str] = Field(default=None, max_length=30)
    message: str = Field(min_length=5, max_length=2000)
    #: Trap field: hidden from people, filled in by bots. Must stay empty.
    website: Optional[str] = Field(default=None, max_length=500)
    #: How long the form was open before sending (milliseconds), from the page.
    elapsed_ms: int = Field(default=0, ge=0)

    @field_validator("name", "message", mode="before")
    @classmethod
    def _strip(cls, v):
        return _clean(v) if isinstance(v, str) else v

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v):
        if isinstance(v, str):
            v = v.strip().lower()
            return v or None
        return v

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v):
        if not isinstance(v, str) or not v.strip():
            return None
        phone = normalize_phone(v) or ""
        if sum(ch.isdigit() for ch in phone) < 9:
            raise ValueError("Enter a valid phone number")
        return phone

    @model_validator(mode="after")
    def _a_way_to_reply(self):
        if not self.email and not self.phone:
            raise ValueError("Give an email or a phone number so we can reply")
        return self


class ContactMessageReceived(BaseModel):
    received: bool = True
    message: str = "Thanks! We've got your message and will get back to you soon."


@router.post("", response_model=ContactMessageReceived, status_code=202)
@limiter.limit("3/hour;10/day")
async def submit_contact_message(
    request: Request,
    payload: ContactMessageIn,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    reply = ContactMessageReceived()

    if payload.website or payload.elapsed_ms < MIN_FILL_MS:
        logger.info("contact_message_dropped reason=%s", "trap" if payload.website else "too_fast")
        return reply

    await set_system_rls_context(db)
    admins = await _admin_emails(db)
    logger.info("contact_message_received admins=%s", len(admins))

    if admins:
        background.add_task(
            send_contact_message_to_admins,
            admins,
            name=payload.name,
            email=payload.email,
            phone=payload.phone,
            message=payload.message,
        )
    return reply
