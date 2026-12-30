import asyncio
import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response, Body, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.limiter import limiter
from app.core.session_keys import SID_CLAIM, new_session_key
from app.core.login_codes import CODE_TTL, LoginCodes, mask_email, new_code, secret_stamp
from app.core.security import (
    create_access_token,
    get_password_hash,
    normalize_email,
    password_needs_rehash,
    validate_email_format,
    verify_password,
)
from app.db.database import get_db, set_rls_context
from app.models.refresh_tokens import RefreshToken
from app.models.users import User, UserRole
from app.models.user_device import UserDevice
from app.schemas.auth import (
    DeviceLimitOut,
    DeviceOut,
    LoginCodeChallengeOut,
    LoginRequest,
    TokenOut,
    VerifyLoginCodeRequest,
)
from app.services import user_devices
from app.models.user_sign_in import UserSignIn
from app.services.sign_in_history import (
    BY_CODE,
    BY_REMEMBERED_DEVICE,
    SIGNED_IN,
    WRONG_CODE,
    WRONG_PASSWORD,
    SignInBook,
    request_ip,
)
from app.core.errors import (
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    RateLimitedError,
    ServerError,
    ValidationFailedError,
)
from app.partners.security import LockoutState, after_failed_login, is_locked
from app.services._email.auth import send_login_code_email, send_new_device_email
from ._helpers import generate_refresh_token

router = APIRouter()
settings = get_settings()
logger = logging.getLogger(__name__)

REFRESH_COOKIE_NAME = "rm_refresh_token"

# ✅ ROTATION-RACE GRACE WINDOW: a token revoked less than this many seconds ago
# (but not expired) is treated as a concurrent-rotation race and rotated forward
# instead of 401-ing. Kills the "two parallel 401s = silent logout" death spiral.
ROTATION_GRACE_SECONDS = 60

# "Remember me" ticked: 7 days, renewed each time the app is used, so it only
# ends after 7 days without use (the device drops off at the same point).
# Not ticked: 12 hours from signing in, never extended.
REMEMBERED_SESSION = timedelta(days=7)
SHORT_SESSION = timedelta(hours=12)

STAFF_CODES = LoginCodes("staff")
SIGN_INS = SignInBook(UserSignIn, "user_id")

_LOCKED = RateLimitedError(
    title="Account Temporarily Locked",
    message="Too many wrong attempts. Try again in 15 minutes, or reset your password.",
)
_CODE_EXPIRED = BadRequestError(
    title="Code Expired",
    message="This sign-in attempt has expired. Sign in again to get a new code.",
)


def _password_stamp(user: User) -> str:
    """Changes whenever the password does, so remembered devices and codes die with it."""
    return secret_stamp(user.password_hash)


def _session_expiry(remember: bool, now: datetime) -> datetime:
    return now + (REMEMBERED_SESSION if remember else SHORT_SESSION)


def _renewed_expiry(record: RefreshToken, now: datetime) -> datetime:
    """A remembered session slides forward on use; a 12-hour one keeps its end time."""
    # Sessions from before Remember me existed (7 days) slide the same way.
    if record.created_at is None:
        return now + timedelta(days=settings.refresh_token_expire_days)
    lifetime = _as_utc(record.expires_at) - _as_utc(record.created_at)
    if lifetime > timedelta(days=1):
        return now + min(lifetime, REMEMBERED_SESSION)
    return _as_utc(record.expires_at)


def _set_refresh_cookie(response: Response, raw: str, expires_at: datetime, now: datetime) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=raw,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=max(int((expires_at - now).total_seconds()), 0),
        path="/",
    )


async def _count_failure(
    db: AsyncSession, user: User, now: datetime, request: Optional[Request] = None, outcome: Optional[str] = None
) -> bool:
    """Count a wrong password or code; returns True if that locked the account.
    With request + outcome it also goes in the person's sign-in history."""
    if request is not None and outcome is not None:
        SIGN_INS.record(db, request, user.id, user.tenant_id, outcome, now)
    state = after_failed_login(LockoutState(user.failed_login_attempts or 0, user.account_locked_until), now)
    user.failed_login_attempts = state.failed_login_attempts
    user.account_locked_until = state.account_locked_until
    await db.commit()  # persist now: the request is about to fail
    return state.account_locked_until is not None and state.account_locked_until > now


async def _user_context(db: AsyncSession, user: User) -> None:
    await set_rls_context(
        db,
        user_id=user.id,
        tenant_id=user.tenant_id,
        is_super_admin=user.role == UserRole.super_admin,
    )


async def _start_session(
    request: Request,
    response: Response,
    db: AsyncSession,
    user: User,
    remember: bool,
    now: datetime,
    device: Optional[UserDevice] = None,
    device_token: Optional[str] = None,
    method: Optional[str] = None,
) -> TokenOut:
    """Full sign-in: clears the lockout count, records the sign-in, issues tokens.
    method (code / remembered) marks a real sign-in for the history; profile
    changes that hand out fresh tokens pass None."""
    user.failed_login_attempts = 0
    user.account_locked_until = None
    if method is not None:
        user.last_login_at = now  # also makes every earlier sign-in code unusable
        SIGN_INS.record(db, request, user.id, user.tenant_id, SIGNED_IN, now, method)

    session_key = new_session_key()
    access_token = create_access_token(
        subject=str(user.id),
        claims={"tenant_id": user.tenant_id, "role": user.role, SID_CLAIM: session_key},
    )
    expires_at = _session_expiry(remember, now)
    refresh_token = await generate_refresh_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
        db=db,
        user_agent=request.headers.get("User-Agent", "Unknown")[:500],
        ip_address=request_ip(request),
        expires_at=expires_at,
        device_id=device.id if device is not None else None,
        session_key=session_key,
    )
    await db.commit()
    # The commit expired the changed row; read it back (the RLS identity is
    # per transaction, so set it again first).
    await _user_context(db, user)
    await db.refresh(user)
    _set_refresh_cookie(response, refresh_token, expires_at, now)
    return TokenOut(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        user=user,
        device_token=device_token,
    )


def _refresh_candidates(request: Request, body_token: Optional[str] = None) -> List[str]:
    """
    ✅ VALID-TOKEN-WINS precedence: body first (cross-site primary), then cookie.
    Every candidate is validated; the first fully-valid one wins. A stale
    third-party cookie can no longer shadow a good body token.
    """
    candidates: List[str] = []
    if body_token:
        candidates.append(body_token)
    cookie_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if cookie_token and cookie_token not in candidates:
        candidates.append(cookie_token)
    return candidates


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _load_record(db: AsyncSession, raw: str) -> Optional[RefreshToken]:
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    await set_rls_context(db, public_token_hash=token_hash)
    stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash)
    return (await db.execute(stmt)).scalar_one_or_none()


@router.post("/login", response_model=Union[TokenOut, LoginCodeChallengeOut])
@limiter.limit(lambda: f"{settings.staff_login_rate_limit}/{settings.login_rate_window}second")
async def login(
    request: Request,
    response: Response,
    credentials: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Authenticate user and issue access + refresh tokens.

    ✅ PERF: cheap validation before ANY DB round-trip; bcrypt off the event
    loop; transparent cost-12 → cost-10 rehash on success.
    """
    started_at = time.perf_counter()
    request_id = request.headers.get("X-Request-ID", "-")

    # ✅ CHEAP PRE-VALIDATION: reject garbage before touching DB/RLS
    email = normalize_email(credentials.email or "")
    password = credentials.password or ""
    if not validate_email_format(email) or not (1 <= len(password) <= 72):
        raise AuthenticationError(message="Invalid email or password.")

    await set_rls_context(db, public_email=email)

    stmt = select(User).where(func.lower(User.email) == email)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        # ✅ Burn a dummy bcrypt verify so timing doesn't leak account existence
        await asyncio.to_thread(verify_password, password, get_password_hash("dummy-timing-equalizer"))
        logger.warning(
            "login_failed request_id=%s reason=unknown_user duration_ms=%.1f",
            request_id,
            (time.perf_counter() - started_at) * 1000,
        )
        raise AuthenticationError(message="Invalid email or password.")

    password_matches = False
    if user.password_hash.startswith("$2"):
        # ✅ Normal path: bcrypt verify off the event loop
        password_matches = await asyncio.to_thread(
            verify_password, password, user.password_hash
        )
    else:
        # ✅ LEGACY path: stored value is plaintext (pre-migration rows).
        # Constant-time compare, then self-heal to bcrypt below.
        password_matches = secrets.compare_digest(
            password.encode("utf-8"),
            user.password_hash.encode("utf-8"),
        )

    now = datetime.now(timezone.utc)

    if not password_matches:
        logger.warning(
            "login_failed request_id=%s reason=invalid_password duration_ms=%.1f",
            request_id,
            (time.perf_counter() - started_at) * 1000,
        )
        if not is_locked(user.account_locked_until, now):
            await _user_context(db, user)
            await _count_failure(db, user, now, request, WRONG_PASSWORD)
        raise AuthenticationError(message="Invalid email or password.")

    # The password is right, so it's now safe to explain the account's state.
    if is_locked(user.account_locked_until, now):
        raise _LOCKED

    if not user.is_active:
        raise AuthorizationError(title="Account Inactive", message="Your account is inactive. Contact your administrator for help.")

    if user.is_suspended:
        raise AuthorizationError(title="Account Suspended", message="Your account is suspended. Contact your administrator for help.")

    await _user_context(db, user)

    # Checked before any rehash below, which changes the stored hash once.
    device = (
        await user_devices.find_active(db, user, credentials.device_token, now)
        if credentials.remember
        else None
    )

    # ✅ TRANSPARENT UPGRADE: legacy plaintext OR cost-12 hashes are rehashed
    # at cost 10 on this successful login. One-time cost, then fast forever.
    if password_needs_rehash(user.password_hash):
        user.password_hash = await asyncio.to_thread(get_password_hash, password)

    if device is None:
        # Second step: a code to the user's inbox. The wrong-attempt count is
        # NOT reset here, or someone with the password could keep guessing codes.
        code = new_code()
        challenge = STAFF_CODES.issue_challenge(
            user.id, user.tenant_id, user.email, _password_stamp(user), code, now
        )
        await db.commit()
        minutes = int(CODE_TTL.total_seconds() // 60)
        if not await send_login_code_email(user.email, user.full_name, code, minutes):
            raise ServerError(
                title="Code Not Sent",
                message="We couldn't email your sign-in code. Please try again in a minute.",
            )
        logger.info("login_code_sent request_id=%s user_id=%s", request_id, user.id)
        return LoginCodeChallengeOut(
            challenge=challenge,
            sent_to=mask_email(user.email),
            expires_in_minutes=minutes,
        )

    user_devices.touch(device, user, request_ip(request), now)
    out = await _start_session(
        request, response, db, user, remember=True, now=now, device=device, method=BY_REMEMBERED_DEVICE
    )
    logger.info(
        "login_succeeded request_id=%s user_id=%s tenant_id=%s remembered_device=true duration_ms=%.1f",
        request_id,
        user.id,
        user.tenant_id,
        (time.perf_counter() - started_at) * 1000,
    )
    return out


@router.post("/verify-code", response_model=Union[TokenOut, DeviceLimitOut])
@limiter.limit(lambda: f"{settings.staff_login_rate_limit}/{settings.login_rate_window}second")
async def verify_login_code(
    request: Request,
    response: Response,
    payload: VerifyLoginCodeRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Second sign-in step: the code from the email. Wrong codes count toward the lockout."""
    now = datetime.now(timezone.utc)
    read = STAFF_CODES.read_challenge(payload.challenge)
    if read is None:
        raise _CODE_EXPIRED
    user_id, tenant_id, claims = read

    await set_rls_context(db, user_id=user_id, public_user_id=user_id)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if (
        user is None
        or user.tenant_id != tenant_id
        or not STAFF_CODES.challenge_still_valid(claims, user.email, _password_stamp(user), user.last_login_at)
    ):
        raise _CODE_EXPIRED

    await _user_context(db, user)
    if is_locked(user.account_locked_until, now):
        raise _LOCKED

    if not STAFF_CODES.code_matches(claims, user.id, payload.code):
        logger.warning("login_code_wrong user_id=%s", user.id)
        if await _count_failure(db, user, now, request, WRONG_CODE):
            raise _LOCKED
        raise ValidationFailedError(
            title="Wrong Code",
            message="That code isn't right. Check the latest email and try again.",
            field_errors={"code": "That code isn't right"},
        )

    if not user.is_active:
        raise AuthorizationError(title="Account Inactive", message="Your account is inactive. Contact your administrator for help.")
    if user.is_suspended:
        raise AuthorizationError(title="Account Suspended", message="Your account is suspended. Contact your administrator for help.")

    device: Optional[UserDevice] = None
    device_token: Optional[str] = None
    if payload.remember:
        ip = request_ip(request)
        active = await user_devices.list_active(db, user, now)
        if payload.replace_device_id is not None:
            gone = next((d for d in active if d.id == payload.replace_device_id), None)
            if gone is not None:
                await user_devices.remove(db, gone, user.id, now)
                active = [d for d in active if d.id != gone.id]
        if len(active) >= user_devices.MAX_REMEMBERED_DEVICES:
            # Nothing is used up: the same code works again once a device is chosen.
            limit = DeviceLimitOut(
                max_devices=user_devices.MAX_REMEMBERED_DEVICES,
                devices=[DeviceOut.model_validate(d) for d in active],
            )
            await db.rollback()
            return limit
        device, device_token = await user_devices.remember(
            db, user, request.headers.get("User-Agent"), ip, now
        )
        background_tasks.add_task(
            send_new_device_email,
            user.email,
            user.full_name,
            device.label,
            now.strftime("%d %b %Y, %H:%M UTC"),
            ip,
        )
    out = await _start_session(
        request, response, db, user, payload.remember, now, device, device_token, method=BY_CODE
    )
    logger.info(
        "login_succeeded user_id=%s tenant_id=%s remembered=%s", user.id, user.tenant_id, payload.remember
    )
    return out


@router.post("/refresh", response_model=TokenOut)
@limiter.limit("30/minute")
async def refresh_token(
    request: Request,
    response: Response,
    refresh_token: Optional[str] = Body(None, embed=True),
    db: AsyncSession = Depends(get_db),
):
    """
    Rotates refresh tokens (prevents replay attacks).

    ✅ HARDENED:
    - Valid-token-wins precedence (body → cookie): stale cookies can't shadow
      a good body token (cross-site deployments).
    - Rotation-race grace window: a token revoked <60s ago (not expired) is
      rotated forward instead of 401-ing → parallel 401s no longer log users out.
    - Still revokes old token, re-checks user status, captures audit info.
    """
    candidates = _refresh_candidates(request, refresh_token)

    if not candidates:
        raise AuthenticationError(message="No active session was found. Please log in again.")

    now = datetime.now(timezone.utc)
    chosen: Optional[RefreshToken] = None
    grace_candidate: Optional[RefreshToken] = None

    # ✅ Validate ALL candidates; first fully-valid wins; remember first grace hit
    for raw in candidates:
        rec = await _load_record(db, raw)
        if not rec:
            continue
        if _as_utc(rec.expires_at) <= now:
            continue  # expired — never usable
        if not rec.revoked:
            chosen = rec
            break
        if rec.revoked_at is not None:
            # Only a token replaced by a refresh gets the grace (rotated_at is
            # cleared when a session is ended on purpose).
            if rec.rotated_at is not None and (now - _as_utc(rec.rotated_at)) <= timedelta(
                seconds=ROTATION_GRACE_SECONDS
            ):
                if grace_candidate is None:
                    grace_candidate = rec

    # ✅ Rotation race (two parallel refreshes): rotate forward, don't logout
    if chosen is None and grace_candidate is not None:
        chosen = grace_candidate

    if chosen is None:
        response.delete_cookie(REFRESH_COOKIE_NAME, path="/")
        raise AuthenticationError(message="Your session has expired. Please log in again.")

    await set_rls_context(
        db,
        user_id=chosen.user_id,
        public_user_id=chosen.user_id,
    )

    # User status re-check
    user_stmt = select(User).where(User.id == chosen.user_id)
    user_res = await db.execute(user_stmt)
    user = user_res.scalar_one_or_none()

    # Sessions from before the latest password change are over (covers an admin
    # setting the password too, which doesn't end sessions itself), and so are
    # sessions from before an admin signed this person out everywhere.
    if (
        user is not None
        and user.sessions_valid_from is not None
        and chosen.created_at is not None
        and _as_utc(chosen.created_at) < _as_utc(user.sessions_valid_from)
    ):
        chosen.revoked = True
        chosen.revoked_at = chosen.revoked_at or now
        chosen.rotated_at = None
        await db.commit()
        response.delete_cookie(REFRESH_COOKIE_NAME, path="/")
        raise AuthenticationError(message="You were signed out. Please log in again.")

    if not user or not user.is_active or user.is_suspended:
        chosen.revoked = True
        chosen.revoked_at = now
        await db.commit()
        response.delete_cookie(REFRESH_COOKIE_NAME, path="/")
        raise AuthenticationError(message="Your account is inactive or suspended. Please contact your administrator.")

    await set_rls_context(
        db,
        user_id=user.id,
        tenant_id=user.tenant_id,
        is_super_admin=user.role == UserRole.super_admin,
    )

    # A session started on a remembered device ends when that device is removed.
    device: Optional[UserDevice] = None
    if chosen.device_id is not None:
        device = await db.get(UserDevice, chosen.device_id)
        if not user_devices.still_usable(device, now):
            chosen.revoked = True
            chosen.revoked_at = now
            await db.commit()
            response.delete_cookie(REFRESH_COOKIE_NAME, path="/")
            raise AuthenticationError(message="This device was signed out. Please log in again.")
        device.last_used_at = now
        device.last_ip = request_ip(request) or device.last_ip

    # ROTATION: revoke the consumed token (idempotent if already revoked via grace)
    if not chosen.revoked:
        chosen.revoked = True
        chosen.revoked_at = now
        chosen.rotated_at = now

    user_agent = request.headers.get("User-Agent", "Unknown")[:500]
    ip_address = request_ip(request)

    # The renewed token stays part of the same sign-in (older ones get a key now).
    session_key = chosen.session_key or new_session_key()
    new_access = create_access_token(
        subject=str(user.id),
        claims={"tenant_id": user.tenant_id, "role": user.role, SID_CLAIM: session_key},
    )
    # Keep the choice made at sign-in: a remembered session slides on, 12 hours does not.
    new_expires = _renewed_expiry(chosen, now)
    new_refresh = await generate_refresh_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
        db=db,
        user_agent=user_agent,
        ip_address=ip_address,
        expires_at=new_expires,
        device_id=chosen.device_id,
        session_key=session_key,
    )

    await db.commit()

    _set_refresh_cookie(response, new_refresh, new_expires, now)

    return TokenOut(
        access_token=new_access,
        refresh_token=new_refresh,
        token_type="bearer",
        user=user,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def logout(
    request: Request,
    response: Response,
    refresh_token: Optional[str] = Body(None, embed=True),
    db: AsyncSession = Depends(get_db),
):
    """
    Revokes EVERY presented token (body + cookie) and clears the cookie.
    Silently succeeds even if tokens are invalid (prevents enumeration).
    """
    now = datetime.now(timezone.utc)
    revoked_any = False

    for raw in _refresh_candidates(request, refresh_token):
        rec = await _load_record(db, raw)
        if rec and (not rec.revoked or rec.rotated_at is not None):
            # Looking a token up by its hash only allows reading it; ending it
            # needs the owner's identity (without this, sign-out failed and the
            # session stayed usable until it expired).
            token_hash = rec.token_hash
            await set_rls_context(db, public_token_hash=token_hash, public_user_id=rec.user_id)
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.token_hash == token_hash)
                .values(revoked=True, revoked_at=func.coalesce(RefreshToken.revoked_at, now), rotated_at=None)
                .execution_options(synchronize_session=False)
            )
            # Tokens this browser replaced in the last minute can't come back either
            # (seeing them needs the owner's full identity, not just this token).
            owner = (await db.execute(select(User).where(User.id == rec.user_id))).scalar_one_or_none()
            if owner is not None:
                await _user_context(db, owner)
            if rec.session_key:
                # Every token of this sign-in ends (e.g. one made by two tabs
                # renewing at once), so its access tokens stop working now.
                await db.execute(
                    update(RefreshToken)
                    .where(RefreshToken.user_id == rec.user_id, RefreshToken.session_key == rec.session_key)
                    .values(revoked=True, revoked_at=func.coalesce(RefreshToken.revoked_at, now), rotated_at=None)
                    .execution_options(synchronize_session=False)
                )
            await db.execute(
                update(RefreshToken)
                .where(
                    RefreshToken.user_id == rec.user_id,
                    RefreshToken.user_agent == rec.user_agent,
                    RefreshToken.rotated_at >= now - timedelta(seconds=ROTATION_GRACE_SECONDS),
                )
                .values(rotated_at=None)
                .execution_options(synchronize_session=False)
            )
            revoked_any = True

    if revoked_any:
        await db.commit()

    response.delete_cookie(REFRESH_COOKIE_NAME, path="/")
    return None
