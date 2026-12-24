"""Partner portal authentication: /api/v1/partner/auth/*

Separate from staff and client auth in every way: own accounts table, own
refresh-token table, own cookie (scoped to these endpoints), and access tokens
that can only ever authenticate a partner.

RLS identity changes during a request, so every write is flushed while the
identity that is allowed to make it is active:

* finding an account by email      -> public_email (LOGIN_LOOKUP policy)
* finding a refresh token by hash  -> public_token_hash (TOKEN_LOOKUP policy)
* everything after the partner is proven -> partner_id + partner_tenant_id
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import List, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import (
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    RateLimitedError,
    ServerError,
    ValidationFailedError,
)
from app.core.limiter import limiter
from app.core.session_keys import new_session_key
from app.core.security import get_password_hash, password_needs_rehash, verify_password
from app.db.database import get_db, set_rls_context
from app.models.tenants import Tenant
from app.partners.dependencies import get_current_partner
from app.partners import devices as partner_devices
from app.partners import login_codes
from app.partners.sign_ins import SIGN_INS
from app.partners.emails import (
    send_partner_login_code_email,
    send_partner_new_device_email,
    send_partner_password_changed_email,
    send_partner_password_reset_email,
)
from app.partners.models import Partner, PartnerDevice, PartnerRefreshToken
from app.partners.schemas import (
    PartnerChangePasswordRequest,
    PartnerCodeChallengeOut,
    PartnerForgotPasswordRequest,
    PartnerLoginRequest,
    PartnerOut,
    PartnerRefreshRequest,
    PartnerResetPasswordRequest,
    PartnerSetupRequest,
    PartnerTokenOut,
    PartnerVerifyCodeRequest,
)
from app.schemas.auth import DeviceLimitOut, DeviceOut
from app.services.remembered_devices import MAX_REMEMBERED_DEVICES
from app.services.sign_in_history import (
    BY_CODE,
    BY_REMEMBERED_DEVICE,
    SIGNED_IN,
    WRONG_CODE,
    WRONG_PASSWORD,
    request_ip,
)
from app.partners.security import (
    PASSWORD_RESET_TTL,
    REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_PATH,
    ROTATION_GRACE,
    LockoutState,
    after_failed_login,
    as_utc,
    hash_token,
    is_locked,
    issue_access_token,
    new_opaque_token,
    tokens_match,
    utcnow,
)

router = APIRouter(prefix="/partner/auth", tags=["partner-auth"])
settings = get_settings()
logger = logging.getLogger(__name__)

_INVALID_LOGIN = "Invalid email or password."
_SESSION_EXPIRED = "Your session has expired. Please sign in again."
_GENERIC_RESET_REPLY = {
    "type": "info",
    "title": "Check Your Email",
    "message": "If that email belongs to a partner account, a reset link has been sent.",
}

_dummy_hash: Optional[str] = None


def _get_dummy_hash() -> str:
    """A real bcrypt hash, so unknown emails cost the same time as wrong passwords."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = get_password_hash("partner-timing-equalizer")
    return _dummy_hash


# ── Helpers ──────────────────────────────────────────────────────────────────

def _refresh_candidates(request: Request, body_token: Optional[str]) -> List[str]:
    candidates: List[str] = []
    if body_token:
        candidates.append(body_token)
    cookie = request.cookies.get(REFRESH_COOKIE_NAME)
    if cookie and cookie not in candidates:
        candidates.append(cookie)
    return candidates


def _set_refresh_cookie(response: Response, raw: str) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=raw,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=settings.refresh_token_expire_days * 24 * 60 * 60,
        path=REFRESH_COOKIE_PATH,
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(REFRESH_COOKIE_NAME, path=REFRESH_COOKIE_PATH)


async def _find_partner_by_email(db: AsyncSession, email: str) -> Optional[Partner]:
    await set_rls_context(db, public_email=email)
    return (
        await db.execute(select(Partner).where(func.lower(Partner.email) == email))
    ).scalar_one_or_none()


async def _find_refresh_token(db: AsyncSession, raw: str) -> Optional[PartnerRefreshToken]:
    token_hash = hash_token(raw)
    await set_rls_context(db, public_token_hash=token_hash)
    return (
        await db.execute(select(PartnerRefreshToken).where(PartnerRefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()


async def _enter_partner_session(db: AsyncSession, partner_id: int, partner_tenant_id: int) -> None:
    await set_rls_context(db, partner_id=partner_id, partner_tenant_id=partner_tenant_id)


async def _agency_is_active(db: AsyncSession, tenant_id: int) -> bool:
    """Must run inside the partner session (partners may read only their own agency)."""
    return bool(
        (await db.execute(select(Tenant.is_active).where(Tenant.id == tenant_id))).scalar_one_or_none()
    )


async def _revoke_all_sessions(db: AsyncSession, partner_id: int) -> int:
    """End every session of a partner. Must run inside the partner session.

    Also clears rotated_at on already-rotated tokens, so none of them can use
    the race grace window to rotate forward again.
    """
    now = utcnow()
    result = await db.execute(
        update(PartnerRefreshToken)
        .where(
            PartnerRefreshToken.partner_id == partner_id,
            (PartnerRefreshToken.revoked.is_(False)) | (PartnerRefreshToken.rotated_at.is_not(None)),
        )
        .values(
            revoked=True,
            rotated_at=None,
            revoked_at=func.coalesce(PartnerRefreshToken.revoked_at, now),
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


# Same rules as agency staff. "Remember me" ticked: 7 days, renewed on use (the
# device drops off after 7 days without use). Not ticked: 12 hours, never extended.
REMEMBERED_SESSION = timedelta(days=7)
SHORT_SESSION = timedelta(hours=12)


def _renewed_expiry(record: PartnerRefreshToken, now: datetime) -> datetime:
    """A remembered session slides forward on use; a 12-hour one keeps its end time."""
    lifetime = as_utc(record.expires_at) - as_utc(record.created_at)
    if lifetime > timedelta(days=1):
        return now + min(lifetime, REMEMBERED_SESSION)
    return as_utc(record.expires_at)


async def _start_session(
    db: AsyncSession,
    request: Request,
    partner: Partner,
    remember: bool = False,
    device: Optional[PartnerDevice] = None,
    expires_at=None,
    session_key: Optional[str] = None,
) -> tuple[str, str]:
    """Issue (access token, raw refresh token). Must run inside the partner session.
    A renewal passes the sign-in's session_key; a new sign-in gets a new one."""
    now = utcnow()
    session_key = session_key or new_session_key()
    if expires_at is None:
        expires_at = now + (REMEMBERED_SESSION if remember else SHORT_SESSION)
    limit = settings.max_concurrent_sessions
    if limit > 0:
        active = (
            await db.execute(
                select(PartnerRefreshToken)
                .where(
                    PartnerRefreshToken.partner_id == partner.id,
                    PartnerRefreshToken.revoked.is_(False),
                    PartnerRefreshToken.expires_at > now,
                )
                .order_by(PartnerRefreshToken.created_at.desc())
            )
        ).scalars().all()
        for old in active[limit - 1:]:
            old.revoked = True
            old.revoked_at = now

    raw, token_hash = new_opaque_token()
    db.add(
        PartnerRefreshToken(
            tenant_id=partner.tenant_id,
            partner_id=partner.id,
            token_hash=token_hash,
            # Set here, not by the database: now() is the transaction start, which
            # would date this session before a password change made in the same
            # request and get it refused by _session_outdated().
            created_at=now,
            expires_at=expires_at,
            user_agent=(request.headers.get("User-Agent") or "Unknown")[:500],
            ip_address=request_ip(request),
            device_id=device.id if device is not None else None,
            session_key=session_key,
        )
    )
    return issue_access_token(partner.id, partner.tenant_id, session_key), raw


def _token_response(
    response: Response, partner: Partner, access: str, raw_refresh: str, device_token: Optional[str] = None
) -> PartnerTokenOut:
    _set_refresh_cookie(response, raw_refresh)
    return PartnerTokenOut(
        access_token=access,
        refresh_token=raw_refresh,
        partner=PartnerOut.model_validate(partner),
        device_token=device_token,
    )


def _account_blocked(partner: Partner) -> Optional[AuthorizationError]:
    if not partner.is_active:
        return AuthorizationError(
            title="Account Inactive",
            message="Your partner account is inactive. Please contact your agency.",
        )
    if partner.is_suspended:
        return AuthorizationError(
            title="Account Suspended",
            message="Your partner account is suspended. Please contact your agency.",
        )
    return None


def _session_outdated(partner: Partner, token: PartnerRefreshToken) -> bool:
    """A session from before the latest password change (or reset, or a new
    sign-in link from the agency) must not be refreshed."""
    if not partner.password_hash:
        return True
    if partner.password_changed_at is None:
        return False
    return as_utc(token.created_at) < as_utc(partner.password_changed_at)


_AGENCY_UNAVAILABLE = AuthorizationError(
    title="Agency Unavailable",
    message="Your agency's account is not active right now. Please contact them.",
)


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.post("/login", response_model=Union[PartnerTokenOut, PartnerCodeChallengeOut])
@limiter.limit(lambda: f"{settings.login_rate_limit}/{settings.login_rate_window}second")
async def login(
    request: Request,
    response: Response,
    payload: PartnerLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    now = utcnow()
    partner = await _find_partner_by_email(db, payload.email)

    if partner is None or not partner.password_hash:
        # Unknown email, or invite not accepted yet: same work, same answer.
        await asyncio.to_thread(verify_password, payload.password, _get_dummy_hash())
        raise AuthenticationError(message=_INVALID_LOGIN)

    password_ok = await asyncio.to_thread(verify_password, payload.password, partner.password_hash)

    if not password_ok:
        if not is_locked(partner.account_locked_until, now):
            # Inside the partner's own session, so the attempt shows in their history.
            await _enter_partner_session(db, partner.id, partner.tenant_id)
            SIGN_INS.record(db, request, partner.id, partner.tenant_id, WRONG_PASSWORD, now)
            state = after_failed_login(
                LockoutState(partner.failed_login_attempts, partner.account_locked_until), now
            )
            partner.failed_login_attempts = state.failed_login_attempts
            partner.account_locked_until = state.account_locked_until
            # Persist the count now: the request is about to fail and roll back.
            await db.commit()
        logger.warning("partner_login_failed partner_id=%s", partner.id)
        raise AuthenticationError(message=_INVALID_LOGIN)

    # The password is right, so it's now safe to explain the account's state.
    if is_locked(partner.account_locked_until, now):
        raise RateLimitedError(
            title="Account Temporarily Locked",
            message="Too many failed sign-in attempts. Try again in 15 minutes, or reset your password.",
        )
    blocked = _account_blocked(partner)
    if blocked:
        raise blocked

    await _enter_partner_session(db, partner.id, partner.tenant_id)
    if not await _agency_is_active(db, partner.tenant_id):
        raise _AGENCY_UNAVAILABLE

    if password_needs_rehash(partner.password_hash):
        partner.password_hash = await asyncio.to_thread(get_password_hash, payload.password)

    device = await partner_devices.find_active(db, partner, payload.device_token, now)
    if device is None:
        # Second step: a code to the partner's inbox. The wrong-attempt count is
        # NOT reset here, or someone with the password could keep guessing codes.
        code = login_codes.new_code()
        challenge = login_codes.issue_challenge(partner, code, now)
        await db.commit()
        minutes = int(login_codes.CODE_TTL.total_seconds() // 60)
        if not await send_partner_login_code_email(partner.email, partner.full_name, code, minutes):
            raise ServerError(
                title="Code Not Sent",
                message="We couldn't email your sign-in code. Please try again in a minute.",
            )
        logger.info("partner_login_code_sent partner_id=%s", partner.id)
        return PartnerCodeChallengeOut(
            challenge=challenge,
            sent_to=login_codes.mask_email(partner.email),
            expires_in_minutes=minutes,
        )

    partner.failed_login_attempts = 0
    partner.account_locked_until = None
    partner.last_login_at = now
    partner_devices.book.touch(device, partner_devices.account_stamp(partner), request_ip(request), now)
    SIGN_INS.record(db, request, partner.id, partner.tenant_id, SIGNED_IN, now, BY_REMEMBERED_DEVICE)

    access, raw_refresh = await _start_session(db, request, partner, remember=True, device=device)
    await db.commit()
    logger.info("partner_login_succeeded partner_id=%s tenant_id=%s remembered_device=true", partner.id, partner.tenant_id)
    return _token_response(response, partner, access, raw_refresh)


_CODE_EXPIRED = BadRequestError(
    title="Code Expired",
    message="This sign-in attempt has expired. Sign in again to get a new code.",
)


@router.post("/verify-code", response_model=Union[PartnerTokenOut, DeviceLimitOut])
@limiter.limit(lambda: f"{settings.login_rate_limit}/{settings.login_rate_window}second")
async def verify_code(
    request: Request,
    response: Response,
    payload: PartnerVerifyCodeRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Second sign-in step: the code from the email. Wrong codes count toward the lockout."""
    now = utcnow()
    read = login_codes.read_challenge(payload.challenge)
    if read is None:
        raise _CODE_EXPIRED
    partner_id, tenant_id, claims = read

    await _enter_partner_session(db, partner_id, tenant_id)
    partner = (
        await db.execute(select(Partner).where(Partner.id == partner_id, Partner.tenant_id == tenant_id))
    ).scalar_one_or_none()
    if partner is None or not login_codes.challenge_still_valid(partner, claims):
        raise _CODE_EXPIRED

    if is_locked(partner.account_locked_until, now):
        raise RateLimitedError(
            title="Account Temporarily Locked",
            message="Too many wrong attempts. Try again in 15 minutes, or reset your password.",
        )

    if not login_codes.code_matches(partner, claims, payload.code):
        SIGN_INS.record(db, request, partner.id, partner.tenant_id, WRONG_CODE, now)
        state = after_failed_login(LockoutState(partner.failed_login_attempts, partner.account_locked_until), now)
        partner.failed_login_attempts = state.failed_login_attempts
        partner.account_locked_until = state.account_locked_until
        await db.commit()
        logger.warning("partner_login_code_wrong partner_id=%s", partner.id)
        if state.account_locked_until is not None:
            raise RateLimitedError(
                title="Account Temporarily Locked",
                message="Too many wrong attempts. Try again in 15 minutes, or reset your password.",
            )
        raise ValidationFailedError(
            title="Wrong Code",
            message="That code isn't right. Check the latest email and try again.",
            field_errors={"code": "That code isn't right"},
        )

    blocked = _account_blocked(partner)
    if blocked:
        raise blocked
    if not await _agency_is_active(db, partner.tenant_id):
        raise _AGENCY_UNAVAILABLE

    device: Optional[PartnerDevice] = None
    device_token: Optional[str] = None
    if payload.remember:
        ip = request_ip(request)
        active = await partner_devices.list_active(db, partner, now)
        if payload.replace_device_id is not None:
            gone = next((d for d in active if d.id == payload.replace_device_id), None)
            if gone is not None:
                await partner_devices.book.remove(db, gone, now)
                active = [d for d in active if d.id != gone.id]
        if len(active) >= MAX_REMEMBERED_DEVICES:
            # Nothing is used up: the same code works again once a device is chosen.
            limit = DeviceLimitOut(
                max_devices=MAX_REMEMBERED_DEVICES,
                devices=[DeviceOut.model_validate(d) for d in active],
            )
            await db.rollback()
            return limit
        device, device_token = await partner_devices.remember(
            db, partner, request.headers.get("User-Agent"), ip, now
        )
        background_tasks.add_task(
            send_partner_new_device_email,
            partner.email,
            partner.full_name,
            device.label,
            now.strftime("%d %b %Y, %H:%M UTC"),
            ip,
        )

    partner.failed_login_attempts = 0
    partner.account_locked_until = None
    partner.last_login_at = now  # also makes this code (and any older one) unusable
    SIGN_INS.record(db, request, partner.id, partner.tenant_id, SIGNED_IN, now, BY_CODE)

    access, raw_refresh = await _start_session(db, request, partner, payload.remember, device)
    await db.commit()
    logger.info(
        "partner_login_succeeded partner_id=%s tenant_id=%s remembered=%s",
        partner.id,
        partner.tenant_id,
        bool(device_token),
    )
    return _token_response(response, partner, access, raw_refresh, device_token)


@router.post("/refresh", response_model=PartnerTokenOut)
@limiter.limit("30/minute")
async def refresh(
    request: Request,
    response: Response,
    payload: Optional[PartnerRefreshRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    candidates = _refresh_candidates(request, payload.refresh_token if payload else None)
    if not candidates:
        raise AuthenticationError(message=_SESSION_EXPIRED)

    now = utcnow()
    chosen: Optional[PartnerRefreshToken] = None
    in_grace: Optional[PartnerRefreshToken] = None
    replayed: Optional[PartnerRefreshToken] = None

    for raw in candidates:
        record = await _find_refresh_token(db, raw)
        if record is None or as_utc(record.expires_at) <= now:
            continue
        if not record.revoked:
            chosen = record
            break
        if record.rotated_at is not None and now - as_utc(record.rotated_at) <= ROTATION_GRACE:
            in_grace = in_grace or record  # parallel refresh race: rotate forward
        elif record.rotated_at is not None:
            replayed = replayed or record  # a long-rotated token came back: likely stolen
        # Revoked by logout, reset or a previous theft response: just refuse.

    chosen = chosen or in_grace

    if chosen is None:
        if replayed is not None:
            # A long-revoked token being reused suggests it was stolen. End every
            # session for that partner so the thief's copy dies with it.
            await _enter_partner_session(db, replayed.partner_id, replayed.tenant_id)
            ended = await _revoke_all_sessions(db, replayed.partner_id)
            await db.commit()
            logger.warning(
                "partner_refresh_token_replayed partner_id=%s sessions_revoked=%s",
                replayed.partner_id,
                ended,
            )
        _clear_refresh_cookie(response)
        raise AuthenticationError(message=_SESSION_EXPIRED)

    await _enter_partner_session(db, chosen.partner_id, chosen.tenant_id)
    partner = (
        await db.execute(
            select(Partner).where(Partner.id == chosen.partner_id, Partner.tenant_id == chosen.tenant_id)
        )
    ).scalar_one_or_none()

    if (
        partner is None
        or _account_blocked(partner) is not None
        or _session_outdated(partner, chosen)
        or not await _agency_is_active(db, partner.tenant_id)
    ):
        if not chosen.revoked:
            chosen.revoked = True
            chosen.revoked_at = now
            await db.commit()
        _clear_refresh_cookie(response)
        raise AuthenticationError(message="Your account can't be used right now. Please contact your agency.")

    # A session started on a remembered device ends when that device is removed
    # or has gone 7 days without use.
    device: Optional[PartnerDevice] = None
    if chosen.device_id is not None:
        device = await db.get(PartnerDevice, chosen.device_id)
        if not partner_devices.book.still_usable(device, now):
            chosen.revoked = True
            chosen.revoked_at = now
            await db.commit()
            _clear_refresh_cookie(response)
            raise AuthenticationError(message="This device was signed out. Please sign in again.")
        device.last_used_at = now
        device.last_ip = request_ip(request) or device.last_ip

    if not chosen.revoked:
        chosen.revoked = True
        chosen.revoked_at = now
        chosen.rotated_at = now

    access, raw_refresh = await _start_session(
        db, request, partner, device=device, expires_at=_renewed_expiry(chosen, now),
        session_key=chosen.session_key,
    )
    await db.commit()
    return _token_response(response, partner, access, raw_refresh)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def logout(
    request: Request,
    response: Response,
    payload: Optional[PartnerRefreshRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """Revoke every presented refresh token. Always succeeds (no enumeration)."""
    now = utcnow()
    changed = False
    for raw in _refresh_candidates(request, payload.refresh_token if payload else None):
        record = await _find_refresh_token(db, raw)
        if record is not None and (not record.revoked or record.rotated_at is not None):
            record.revoked = True
            record.revoked_at = record.revoked_at or now
            record.rotated_at = None  # signed out: no grace window
            # Flush while this token's lookup identity is active (RLS).
            await db.flush()
            # Tokens this browser replaced in the last minute can't come back either.
            await _enter_partner_session(db, record.partner_id, record.tenant_id)
            if record.session_key:
                # Every token of this sign-in ends, so its access tokens stop now.
                await db.execute(
                    update(PartnerRefreshToken)
                    .where(
                        PartnerRefreshToken.partner_id == record.partner_id,
                        PartnerRefreshToken.session_key == record.session_key,
                    )
                    .values(
                        revoked=True,
                        rotated_at=None,
                        revoked_at=func.coalesce(PartnerRefreshToken.revoked_at, now),
                    )
                    .execution_options(synchronize_session=False)
                )
            await db.execute(
                update(PartnerRefreshToken)
                .where(
                    PartnerRefreshToken.partner_id == record.partner_id,
                    PartnerRefreshToken.user_agent == record.user_agent,
                    PartnerRefreshToken.rotated_at >= now - ROTATION_GRACE,
                )
                .values(rotated_at=None)
                .execution_options(synchronize_session=False)
            )
            changed = True
    if changed:
        await db.commit()
    _clear_refresh_cookie(response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return None


@router.post("/setup", response_model=PartnerTokenOut)
@limiter.limit("10/minute")
async def accept_invite(
    request: Request,
    response: Response,
    payload: PartnerSetupRequest,
    db: AsyncSession = Depends(get_db),
):
    """Accept an invite: set a password and sign in."""
    now = utcnow()
    invalid = BadRequestError(
        title="Invite Link Invalid",
        message="This invite link is invalid or has expired. Ask your agency to send a new one.",
    )

    partner = await _find_partner_by_email(db, payload.email)
    if (
        partner is None
        or partner.password_hash  # already set up: same answer as a bad link
        or not tokens_match(payload.token, partner.invite_token_hash)
        or partner.invite_expires_at is None
        or as_utc(partner.invite_expires_at) <= now
    ):
        raise invalid

    blocked = _account_blocked(partner)
    if blocked:
        raise blocked

    await _enter_partner_session(db, partner.id, partner.tenant_id)
    if not await _agency_is_active(db, partner.tenant_id):
        raise _AGENCY_UNAVAILABLE

    partner.password_hash = await asyncio.to_thread(get_password_hash, payload.password)
    partner.password_changed_at = now
    partner.email_verified = True  # they proved control of the inbox
    partner.invite_token_hash = None
    partner.invite_expires_at = None
    partner.failed_login_attempts = 0
    partner.account_locked_until = None
    partner.last_login_at = now

    access, raw_refresh = await _start_session(db, request, partner)
    await db.commit()
    logger.info("partner_invite_accepted partner_id=%s tenant_id=%s", partner.id, partner.tenant_id)
    return _token_response(response, partner, access, raw_refresh)


@router.post("/forgot-password")
@limiter.limit(lambda: f"{settings.password_reset_rate_limit}/{settings.password_reset_rate_window}second")
async def forgot_password(
    request: Request,
    payload: PartnerForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Always returns the same reply. The email is sent in the background so
    response timing doesn't reveal whether the account exists."""
    partner = await _find_partner_by_email(db, payload.email)
    if partner is not None and partner.password_hash and _account_blocked(partner) is None:
        raw, token_hash = new_opaque_token()
        partner.password_reset_token_hash = token_hash
        partner.password_reset_expires_at = utcnow() + PASSWORD_RESET_TTL
        await db.commit()
        background_tasks.add_task(
            send_partner_password_reset_email, partner.email, partner.full_name, raw
        )
    return _GENERIC_RESET_REPLY


@router.post("/reset-password")
@limiter.limit("5/minute")
async def reset_password(
    request: Request,
    payload: PartnerResetPasswordRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    now = utcnow()
    invalid = BadRequestError(
        title="Reset Link Invalid",
        message="This reset link is invalid or has expired. Please request a new one.",
    )

    partner = await _find_partner_by_email(db, payload.email)
    if (
        partner is None
        or not tokens_match(payload.token, partner.password_reset_token_hash)
        or partner.password_reset_expires_at is None
        or as_utc(partner.password_reset_expires_at) <= now
    ):
        raise invalid

    blocked = _account_blocked(partner)
    if blocked:
        raise blocked

    await _enter_partner_session(db, partner.id, partner.tenant_id)

    if partner.password_hash and await asyncio.to_thread(
        verify_password, payload.new_password, partner.password_hash
    ):
        raise ValidationFailedError(
            title="Password Reused",
            message="Your new password must be different from your current password.",
            field_errors={"new_password": "Must be different from your current password"},
        )

    partner.password_hash = await asyncio.to_thread(get_password_hash, payload.new_password)
    partner.password_changed_at = now  # kills every access token issued before now
    partner.password_reset_token_hash = None
    partner.password_reset_expires_at = None
    partner.failed_login_attempts = 0
    partner.account_locked_until = None
    await db.flush()
    sessions_ended = await _revoke_all_sessions(db, partner.id)
    await db.commit()

    logger.info("partner_password_reset partner_id=%s sessions_revoked=%s", partner.id, sessions_ended)
    background_tasks.add_task(send_partner_password_changed_email, partner.email, partner.full_name)
    return {
        "type": "success",
        "title": "Password Updated",
        "message": "Your password was changed and you were signed out everywhere. Sign in with your new password.",
    }


async def require_current_password(
    db: AsyncSession, response: Response, partner: Partner, current_password: str, now, action: str
) -> None:
    """Prove the signed-in partner knows their password before a sensitive change.

    Wrong guesses count toward the same lock as login; reaching the lock ends
    every session, so a stolen open session can't be used to guess.
    """
    if is_locked(partner.account_locked_until, now):
        raise RateLimitedError(
            title="Account Temporarily Locked",
            message="Too many wrong passwords. Try again in 15 minutes, or reset your password.",
        )

    current_ok = await asyncio.to_thread(
        verify_password, current_password, partner.password_hash or _get_dummy_hash()
    )
    if not current_ok or not partner.password_hash:
        # Wrong guesses here count toward the same lock as login, so a stolen
        # open session can't be used to guess the password.
        state = after_failed_login(
            LockoutState(partner.failed_login_attempts, partner.account_locked_until), now
        )
        partner.failed_login_attempts = state.failed_login_attempts
        partner.account_locked_until = state.account_locked_until
        locked_now = is_locked(state.account_locked_until, now)
        if locked_now:
            # Someone is guessing from inside a session: end every session.
            await db.flush()
            await _revoke_all_sessions(db, partner.id)
        await db.commit()
        logger.warning("partner_%s_wrong_current partner_id=%s locked=%s", action, partner.id, locked_now)
        if locked_now:
            _clear_refresh_cookie(response)
            raise RateLimitedError(
                title="Account Temporarily Locked",
                message="Too many wrong passwords. You have been signed out. Try again in 15 minutes, or reset your password.",
            )
        raise ValidationFailedError(
            title="Wrong Password",
            message="Your current password is incorrect.",
            field_errors={"current_password": "Incorrect password"},
        )


@router.post("/change-password", response_model=PartnerTokenOut)
@limiter.limit("5/minute")
async def change_password(
    request: Request,
    response: Response,
    payload: PartnerChangePasswordRequest,
    background_tasks: BackgroundTasks,
    x_device_token: Optional[str] = Header(default=None, max_length=256),
    partner: Partner = Depends(get_current_partner),
    db: AsyncSession = Depends(get_db),
):
    """Change password while signed in.

    Signs out every other device. The password change also invalidates every
    earlier access token, including this device's, so fresh tokens for this
    device are returned and the refresh cookie is replaced.
    """
    # get_current_partner has already switched this session to the partner identity.
    now = utcnow()
    await require_current_password(db, response, partner, payload.current_password, now, "change_password")

    if await asyncio.to_thread(verify_password, payload.new_password, partner.password_hash):
        raise ValidationFailedError(
            title="Password Reused",
            message="Your new password must be different from your current password.",
            field_errors={"new_password": "Must be different from your current password"},
        )

    # The device making the change stays remembered (looked up before the stamp changes).
    device = await partner_devices.find_active(db, partner, x_device_token, now)
    partner.password_hash = await asyncio.to_thread(get_password_hash, payload.new_password)
    partner.password_changed_at = now  # kills every access token issued before now
    partner.failed_login_attempts = 0
    partner.account_locked_until = None
    # A pending reset link must not outlive a deliberate password change.
    partner.password_reset_token_hash = None
    partner.password_reset_expires_at = None
    await db.flush()
    sessions_ended = await _revoke_all_sessions(db, partner.id)
    if device is not None:
        partner_devices.book.touch(device, partner_devices.account_stamp(partner), request_ip(request), now)

    access, raw_refresh = await _start_session(db, request, partner, device is not None, device)
    await db.commit()

    logger.info("partner_password_changed partner_id=%s other_sessions_ended=%s", partner.id, sessions_ended)
    background_tasks.add_task(send_partner_password_changed_email, partner.email, partner.full_name)
    return _token_response(response, partner, access, raw_refresh)
