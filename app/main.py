import os
from contextlib import asynccontextmanager
import logging
import time
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from app.core.brand import reset_brand, use_brand_for_request
from fastapi_cache import FastAPICache
from fastapi_cache.backends.redis import RedisBackend
from redis import asyncio as aioredis
from pydantic import ValidationError

# 🚨 Rate Limiting Imports
from slowapi.errors import RateLimitExceeded
from app.core.limiter import limiter

from app.core.config import get_settings
from app.core.exceptions import (
    rate_limit_handler,
    global_exception_handler,
    http_exception_handler,
    validation_exception_handler,
    pydantic_validation_handler,
)
from app.jobs.scheduler import start_scheduler, stop_scheduler
from app.db.database import test_db_connection

from app.routers import (
    activity_logs,
    admin,
    agency_requests,
    airport_transfer,
    contact_messages,
    link_previews,
    auth,
    check,  # The public check page: agreements and receipts (rentalgarage.co.ke/check)
    bookings,
    client_auth,  # ✅ NEW: Client Portal Authentication
    client_portal,  # ✅ NEW: Client Portal self-service (bookings, etc.)
    client_invites,
    clients,
    client_vetting,
    commission,
    contracts,
    drivers,
    files,
    financials,
    health,
    invoices,
    quotations,
    notifications,  # ✅ ADDED: Notifications router
    payment_verifications,
    payments,
    pricing,
    reports,
    role_templates,
    services,
    subscriptions,
    system,
    tasks,
    tenant_policies,
    tenant_profile,
    tenants,
    user_preferences,
    users,
    vehicles,
    vault,
    refunds,
    cancellation_rules,
)

from app.endpoints.health import router as agency_health_router
from app.partners.router import router as partner_router
from app.website.router import router as website_public_router
from app.website.staff_router import router as website_staff_router
from app.car_share.router import router as car_share_public_router
from app.car_share.staff_router import catalogue_router as car_catalogue_staff_router
from app.car_share.staff_router import router as car_share_staff_router
from app.companies.router import router as companies_router
from app.companies.terms_router import router as company_terms_router
from app.realtime.router import router as live_router
from app.realtime.hub import hub as live_hub, listen_dsn

settings = get_settings()
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # ✅ 1. TEST DATABASE CONNECTIVITY FIRST
    db_ok = await test_db_connection()
    if not db_ok:
        print("⚠️ WARNING: Database connection failed at startup. The app will continue, but authenticated requests will fail.")
        print("   Check that DATABASE_URL points to a resolvable hostname (same region as this web service).")
    
    # ✅ 2. Initialize Redis cache using the centralized fail-safe client
    try:
        from app.core.redis_client import init_redis, get_redis, close_redis
        await init_redis()
        redis_client = await get_redis()
        
        if redis_client:
            FastAPICache.init(RedisBackend(redis_client), expire=300)
            print("✅ FastAPICache initialized with Redis backend")
        else:
            print("⚠️ Redis unavailable — cache operations will be no-ops")
    except Exception as e:
        print(f"⚠️ Redis initialization warning: {e}")

    # 3. Headless Chrome (contract PDFs) is NOT started here: it takes 200-300 MB
    #    of a 512 MB server. It starts on the first PDF and closes when idle
    #    (app/services/browser_pool.py).

    # ✅ 4. Start background scheduler
    start_scheduler()

    # ✅ 5. Listen for saved changes so open screens update themselves (see app/realtime)
    live_hub.start(listen_dsn(settings.database_url))
    
    yield
    
    # ─── SHUTDOWN PHASE ────────────────────────────────────────────────────
    print("🔄 Shutting down application gracefully...")
    
    stop_scheduler()
    await live_hub.stop()
    
    try:
        from app.services.browser_pool import browser_pool
        await browser_pool.close()
        print("✅ Headless Chrome closed gracefully.")
    except Exception as e:
        print(f"⚠️ Browser shutdown warning: {e}")
    
    try:
        from app.core.redis_client import close_redis
        await close_redis()
    except Exception as e:
        print(f"⚠️ Redis shutdown warning: {e}")

app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    debug=settings.debug,
    lifespan=lifespan,
)


@app.middleware("http")
async def brand_from_origin(request: Request, call_next):
    """Emails and links this request makes carry the brand of the address it came
    from: app.royride.com → Royride, anything else → Rental Garage (app/core/brand.py)."""
    token = use_brand_for_request(request.headers.get("origin"))
    try:
        return await call_next(request)
    finally:
        reset_brand(token)


@app.middleware("http")
async def request_diagnostics(request: Request, call_next):
    """Attach a safe correlation ID and log slow/failed requests.

    The ID is accepted from the frontend when present, but generated by the
    API otherwise. Tokens and request URLs are intentionally excluded from
    logs because public document routes contain sensitive share tokens.
    """
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    request.state.request_id = request_id
    started_at = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "request_failed request_id=%s method=%s duration_ms=%.1f",
            request_id,
            request.method,
            (time.perf_counter() - started_at) * 1000,
        )
        raise

    duration_ms = (time.perf_counter() - started_at) * 1000
    response.headers["X-Request-ID"] = request_id
    if response.status_code >= 400 or duration_ms >= 1000:
        logger.warning(
            "request_completed request_id=%s method=%s status=%s duration_ms=%.1f",
            request_id,
            request.method,
            response.status_code,
            duration_ms,
        )
    return response

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_handler)

app.add_middleware(
    CORSMiddleware,
    # Only the addresses listed in CORS_ORIGINS (e.g. app.rentalgarage.co.ke,
    # app.royride.com). No wildcard: anyone can make a site on vercel.app.
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ✅ Exception handlers — order matters: specific → general
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(ValidationError, pydantic_validation_handler)
app.add_exception_handler(Exception, global_exception_handler)

@app.get("/")
def root():
    return {
        "message": "Rental Garage API is running",
        "docs": "/docs",
        "health": "/api/v1/health",
    }

routers = [
    auth,
    tenants,
    users,
    client_invites,
    client_portal,  # ✅ NEW: must precede `clients` so /clients/me/... never hits /clients/{client_id}
    clients,
    client_auth,  # ✅ NEW: Client Portal Authentication
    client_vetting,
    commission,
    vehicles,
    drivers,
    airport_transfer,
    bookings,
    subscriptions,
    invoices,
    quotations,
    payments,
    payment_verifications,
    pricing,
    tenant_profile,
    tenant_policies,
    role_templates,
    services,
    contracts,
    financials,
    admin,
    reports,
    activity_logs,
    tasks,
    system,
    user_preferences,
    vault,
    refunds,
    cancellation_rules,
    files,
    health,
    notifications,  # ✅ ADDED: Notifications router
    agency_requests,  # Demo requests from the landing site
    contact_messages,  # Questions from the landing site's contact form
    link_previews,  # Agency name + number for shared-link previews
    check,
]

# ✅ CLEAN: Register all routers without the blunt global block.
# Security is now handled precisely at the endpoint level via dependencies.
for router in routers:
    app.include_router(router.router, prefix="/api/v1")

app.include_router(agency_health_router, prefix="/api/v1")
# Partner portal: its own auth, its own tokens, isolated by RLS.
app.include_router(partner_router, prefix="/api/v1")
# The agency's own website: public (website key) and staff sides.
app.include_router(website_public_router, prefix="/api/v1")
app.include_router(website_staff_router, prefix="/api/v1")
# Share links for single cars: public page and staff side.
app.include_router(car_share_public_router, prefix="/api/v1")
app.include_router(car_share_staff_router, prefix="/api/v1")
app.include_router(companies_router, prefix="/api/v1")  # Corporate clients
app.include_router(company_terms_router, prefix="/api/v1")
app.include_router(car_catalogue_staff_router, prefix="/api/v1")
# Live change streams for every portal (Server-Sent Events).
app.include_router(live_router, prefix="/api/v1")
