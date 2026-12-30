import os
import warnings
from functools import lru_cache
from typing import List, Union, Optional

from pydantic import field_validator, Field, HttpUrl, AnyUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ─────────────────────────────────────────────────────────────────────────
    # APP IDENTIFICATION
    # ─────────────────────────────────────────────────────────────────────────
    app_name: str = "Rental Garage API"
    environment: str = "development"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    
    # ─────────────────────────────────────────────────────────────────────────
    # SECURITY & TOKENS (REQUIRED - Set in Render Dashboard)
    # ─────────────────────────────────────────────────────────────────────────
    SECRET_KEY: str = Field(..., min_length=32)
    ENCRYPTION_KEY: str = Field(..., min_length=44)
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 RATE LIMITING CONFIGURATION
    # ─────────────────────────────────────────────────────────────────────────
    login_rate_limit: int = 5
    login_rate_window: int = 60
    # Staff sign-in, per internet address: a whole office signs in from one.
    staff_login_rate_limit: int = 15
    
    password_reset_rate_limit: int = 3
    password_reset_rate_window: int = 60
    
    password_reset_token_expire_minutes: int = 60
    
    api_rate_limit: int = 100
    api_rate_window: int = 60
    
    upload_rate_limit: int = 20
    upload_rate_window: int = 60
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 ACCOUNT LOCKOUT CONFIGURATION
    # ─────────────────────────────────────────────────────────────────────────
    max_failed_login_attempts: int = 5
    account_lockout_duration_minutes: int = 15
    failed_attempts_window_seconds: int = 3600
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 SECURITY LOGGING CONFIGURATION
    # ─────────────────────────────────────────────────────────────────────────
    security_log_level: str = "INFO"
    enable_security_audit: bool = True
    log_failed_auth_attempts: bool = True
    log_rate_limit_violations: bool = True
    log_account_lockouts: bool = True
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 PASSWORD POLICY
    # ─────────────────────────────────────────────────────────────────────────
    min_password_length: int = 8
    max_password_length: int = 72
    require_uppercase: bool = True
    require_lowercase: bool = True
    require_number: bool = True
    require_special_char: bool = False
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 SESSION SECURITY
    # ─────────────────────────────────────────────────────────────────────────
    logout_on_password_change: bool = True
    max_concurrent_sessions: int = 10
    session_timeout_minutes: int = 0
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 CORS SECURITY
    # ─────────────────────────────────────────────────────────────────────────
    cors_origins: Union[List[str], str] = Field(
        default=["http://localhost:3000", "http://localhost:5173", "http://localhost:3002"]
    )
    cors_allow_credentials: bool = True
    cors_max_age: int = 3600
    
    # ─────────────────────────────────────────────────────────────────────────
    # DATABASE (REQUIRED - Set in Render Dashboard)
    # ─────────────────────────────────────────────────────────────────────────
    database_url: str = Field(..., min_length=10)
    
    # ✅ ADDED: Database connection pool settings (previously missing, causing AttributeError)
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_timeout: int = Field(default=30, ge=1, le=300)
    db_pool_recycle: int = Field(default=270, ge=60, le=3600)
    
    # ─────────────────────────────────────────────────────────────────────────
    # REDIS (Optional - defaults to local for development)
    # ─────────────────────────────────────────────────────────────────────────
    redis_url: str = "redis://localhost:6379/0"
    
    # ─────────────────────────────────────────────────────────────────────────
    # EMAIL (Optional - defaults allow local testing)
    # ─────────────────────────────────────────────────────────────────────────
    resend_api_key: str = ""
    from_email: str = "onboarding@resend.dev"
    from_name: str = "Rental Garage"
    
    # ─────────────────────────────────────────────────────────────────────────
    # URLS & PATHS (Optional - defaults for local dev)
    # ─────────────────────────────────────────────────────────────────────────
    frontend_url: str = "http://localhost:3000"
    public_url_base: str = "https://rental-manager-backend-live.onrender.com"
    uploads_dir: str = "./uploads"
    google_maps_api_key: str = ""
    
    # ── THE FREE TENANT (app/core/free_tenant.py) ──
    # The one agency that gets everything free, whatever the plans say (Royride).
    # Set on Render only; never in the code. Not set = no agency is free.
    free_tenant_id: Optional[int] = None
    
    # ─────────────────────────────────────────────────────────────────────────
    # ⚠️ SUPERADMIN PASSWORD - NO DEFAULT! Must be set in production.
    # ─────────────────────────────────────────────────────────────────────────
    superadmin_password: Optional[str] = None
    
    # ─────────────────────────────────────────────────────────────────────────
    # STORAGE BACKEND (Cloudinary or local disk)
    # ─────────────────────────────────────────────────────────────────────────
    storage_backend: str = "local"
    cloudinary_cloud_name: str = ""
    cloudinary_api_key: str = ""
    cloudinary_api_secret: str = ""
    
    # ─────────────────────────────────────────────────────────────────────────
    # 📱 M-PESA (DARAJA) PAYMENT INTEGRATION
    # ─────────────────────────────────────────────────────────────────────────
    mpesa_base_url: str = "https://sandbox.safaricom.co.ke"
    mpesa_consumer_key: str = ""
    mpesa_consumer_secret: str = ""
    mpesa_shortcode: str = "174379"
    mpesa_passkey: str = ""
    mpesa_security_credential: str = ""
    mpesa_callback_url: str = "https://rental-manager-backend-live.onrender.com/api/v1/payments/mpesa/callback"
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 FILE UPLOAD SECURITY
    # ─────────────────────────────────────────────────────────────────────────
    max_upload_size: int = 10 * 1024 * 1024
    allowed_file_extensions: List[str] = [
        ".jpg", ".jpeg", ".png", ".gif", ".webp",
        ".pdf",
        ".doc", ".docx",
        ".xls", ".xlsx",
    ]
    allowed_mime_types: List[str] = [
        "image/jpeg", "image/png", "image/gif", "image/webp",
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ]
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 SECURITY HEADERS
    # ─────────────────────────────────────────────────────────────────────────
    enable_hsts: bool = True
    hsts_max_age: int = 31536000
    hsts_include_subdomains: bool = True
    hsts_preload: bool = False
    
    # ─────────────────────────────────────────────────────────────────────────
    # 🔒 BRUTE FORCE PROTECTION
    # ─────────────────────────────────────────────────────────────────────────
    enable_ip_rate_limiting: bool = True
    enable_account_lockout: bool = True
    enable_captcha_after_failures: bool = False
    captcha_threshold: int = 3
    
    # ─────────────────────────────────────────────────────────────────────────
    # PYDANTIC CONFIG
    # ─────────────────────────────────────────────────────────────────────────
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ─────────────────────────────────────────────────────────────────────────
    # VALIDATORS
    # ─────────────────────────────────────────────────────────────────────────
    
    @field_validator("database_url", "redis_url", "frontend_url", "public_url_base", mode="before")
    @classmethod
    def validate_urls(cls, v: str) -> str:
        """Ensure URL fields are properly formatted strings."""
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"URL field must be a non-empty string, got: {type(v)}")
        return v.strip()

    @field_validator("database_url", mode="after")
    @classmethod
    def enforce_asyncpg_driver(cls, v: str) -> str:
        """
        Render provides bare 'postgresql://' URLs which default to the missing psycopg2.
        We force it to use 'postgresql+asyncpg://' for the main async app.
        Alembic's env.py will then safely swap '+asyncpg' to '+psycopg' for sync migrations.
        """
        if v.startswith("postgresql://"):
            return v.replace("postgresql://", "postgresql+asyncpg://", 1)
        return v
    
    @field_validator("SECRET_KEY", "ENCRYPTION_KEY")
    @classmethod
    def validate_secrets(cls, v: str) -> str:
        """Ensure secrets are not empty and meet minimum length requirements."""
        if not v or len(v.strip()) < 32:
            raise ValueError("SECRET_KEY and ENCRYPTION_KEY must be at least 32 characters")
        return v.strip()

    @field_validator("storage_backend", "cloudinary_cloud_name", "cloudinary_api_key", "cloudinary_api_secret")
    @classmethod
    def normalize_storage(cls, v: Optional[str]) -> str:
        """Strip whitespace; empty becomes '' so downstream checks are trivial."""
        if v is None:
            return ""
        return v.strip()
    
    @field_validator("cors_origins", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str], None]) -> List[str]:
        """
        Robustly parses CORS origins from the environment variable.
        Handles both JSON arrays and comma-separated strings.
        """
        if isinstance(v, str):
            v = v.strip()
            if v.startswith("["):
                try:
                    import json
                    parsed = json.loads(v)
                    if isinstance(parsed, list):
                        return [str(origin).strip() for origin in parsed if origin.strip()]
                except Exception:
                    pass
            
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        
        if isinstance(v, list):
            return [str(origin).strip() for origin in v if origin]
            
        return ["http://localhost:3000", "http://localhost:5173", "http://localhost:3002"]
    
    @field_validator("debug", mode="before")
    @classmethod
    def debug_only_when_asked(cls, v: object) -> bool:
        """Debug shows visitors full error pages, so only a clear yes turns it on.

        Settings arrive as text, and any text counts as true in Python, "false"
        included. Blank or anything unclear means off.
        """
        return str(v).strip().lower() in ("true", "1", "yes", "on")
    
    @field_validator("security_log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Ensure security log level is valid."""
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        v_upper = v.upper()
        if v_upper not in valid_levels:
            raise ValueError(f"Invalid log level: {v}. Must be one of {valid_levels}")
        return v_upper
    
    @field_validator("max_upload_size")
    @classmethod
    def validate_upload_size(cls, v: int) -> int:
        """Ensure upload size is reasonable (1MB to 100MB)."""
        if v < 1024 * 1024:
            warnings.warn("max_upload_size is very small (< 1MB)")
        if v > 100 * 1024 * 1024:
            warnings.warn("max_upload_size is very large (> 100MB), consider reducing")
        return v
    
    @field_validator("allowed_file_extensions")
    @classmethod
    def validate_file_extensions(cls, v: List[str]) -> List[str]:
        """Ensure file extensions are properly formatted."""
        return [ext.lower() if ext.startswith('.') else f'.{ext.lower()}' for ext in v]
    
    @field_validator("login_rate_limit", "staff_login_rate_limit", "password_reset_rate_limit", "api_rate_limit", "upload_rate_limit")
    @classmethod
    def validate_rate_limits(cls, v: int, info) -> int:
        """Ensure rate limits are reasonable."""
        if v < 1:
            raise ValueError(f"{info.field_name} must be at least 1")
        if v > 1000:
            warnings.warn(f"{info.field_name} is very high (> 1000), may not provide adequate protection")
        return v
    
    @field_validator("max_failed_login_attempts")
    @classmethod
    def validate_lockout_attempts(cls, v: int) -> int:
        """Ensure lockout threshold is reasonable."""
        if v < 3:
            warnings.warn("max_failed_login_attempts is very low (< 3), may cause user frustration")
        if v > 10:
            warnings.warn("max_failed_login_attempts is high (> 10), may not prevent brute force")
        return v
    
    @field_validator("account_lockout_duration_minutes")
    @classmethod
    def validate_lockout_duration(cls, v: int) -> int:
        """Ensure lockout duration is reasonable."""
        if v < 1:
            raise ValueError("account_lockout_duration_minutes must be at least 1")
        if v > 1440:
            warnings.warn("account_lockout_duration_minutes is very long (> 24 hours)")
        return v
    
    @field_validator("access_token_expire_minutes")
    @classmethod
    def validate_access_token_expiry(cls, v: int) -> int:
        """Ensure access token expiry is reasonable."""
        if v < 5:
            warnings.warn("access_token_expire_minutes is very short (< 5 min), may cause UX issues")
        if v > 1440:
            warnings.warn("access_token_expire_minutes is very long (> 24 hours), security risk")
        return v
    
    @field_validator("refresh_token_expire_days")
    @classmethod
    def validate_refresh_token_expiry(cls, v: int) -> int:
        """Ensure refresh token expiry is reasonable."""
        if v < 1:
            raise ValueError("refresh_token_expire_days must be at least 1")
        if v > 365:
            warnings.warn("refresh_token_expire_days is very long (> 1 year), security risk")
        return v
    
    @field_validator("password_reset_token_expire_minutes")
    @classmethod
    def validate_password_reset_token_expiry(cls, v: int) -> int:
        """Ensure password reset token expiry is reasonable."""
        if v < 15:
            warnings.warn("password_reset_token_expire_minutes is very short (< 15 min), may cause user frustration")
        if v > 1440:
            warnings.warn("password_reset_token_expire_minutes is very long (> 24 hours), security risk")
        return v
    
    @field_validator("min_password_length")
    @classmethod
    def validate_min_password_length(cls, v: int) -> int:
        """Ensure minimum password length is secure."""
        if v < 8:
            warnings.warn("min_password_length is less than 8, consider increasing for security")
        return v
    
    @field_validator("max_concurrent_sessions")
    @classmethod
    def validate_max_sessions(cls, v: int) -> int:
        """Ensure max sessions is reasonable."""
        if v < 0:
            raise ValueError("max_concurrent_sessions cannot be negative")
        return v
    
    @field_validator("mpesa_base_url", "mpesa_callback_url")
    @classmethod
    def validate_mpesa_urls(cls, v: str) -> str:
        """Ensure M-Pesa URLs are properly formatted."""
        if not v or not v.strip():
            return v
        if not v.startswith(("http://", "https://")):
            raise ValueError(f"M-Pesa URL must start with http:// or https://, got: {v}")
        return v.strip()
    
    @field_validator("mpesa_consumer_key", "mpesa_consumer_secret", "mpesa_passkey")
    @classmethod
    def validate_mpesa_credentials(cls, v: str) -> str:
        """Ensure M-Pesa credentials are properly formatted strings."""
        if v is None:
            return ""
        return v.strip()


@lru_cache
def get_settings(_env_file: str | None = ".env") -> Settings:
    """
    Returns a cached instance of Settings.
    """
    return Settings(_env_file=_env_file)


# ─────────────────────────────────────────────────────────────────────────
# ✅ CONVENIENCE FUNCTIONS
# ─────────────────────────────────────────────────────────────────────────

def is_production() -> bool:
    """Check if running in production environment."""
    settings = get_settings()
    return settings.environment.lower() in ("production", "prod")


def is_development() -> bool:
    """Check if running in development environment."""
    settings = get_settings()
    return settings.environment.lower() in ("development", "dev", "local")


def is_testing() -> bool:
    """Check if running in testing environment."""
    settings = get_settings()
    return settings.environment.lower() in ("testing", "test")


def get_security_config_summary() -> dict:
    """
    Returns a summary of security configuration for debugging/logging.
    Does NOT include sensitive values like SECRET_KEY or ENCRYPTION_KEY.
    """
    settings = get_settings()
    return {
        "environment": settings.environment,
        "debug": settings.debug,
        "rate_limiting": {
            "login": {
                "limit": settings.login_rate_limit,
                "window_seconds": settings.login_rate_window,
            },
            "password_reset": {
                "limit": settings.password_reset_rate_limit,
                "window_seconds": settings.password_reset_rate_window,
            },
            "api": {
                "limit": settings.api_rate_limit,
                "window_seconds": settings.api_rate_window,
            },
            "upload": {
                "limit": settings.upload_rate_limit,
                "window_seconds": settings.upload_rate_window,
            },
        },
        "account_lockout": {
            "enabled": settings.enable_account_lockout,
            "max_attempts": settings.max_failed_login_attempts,
            "duration_minutes": settings.account_lockout_duration_minutes,
            "window_seconds": settings.failed_attempts_window_seconds,
        },
        "security_logging": {
            "enabled": settings.enable_security_audit,
            "log_level": settings.security_log_level,
            "log_failed_auth": settings.log_failed_auth_attempts,
            "log_rate_violations": settings.log_rate_limit_violations,
            "log_lockouts": settings.log_account_lockouts,
        },
        "password_policy": {
            "min_length": settings.min_password_length,
            "max_length": settings.max_password_length,
            "require_uppercase": settings.require_uppercase,
            "require_lowercase": settings.require_lowercase,
            "require_number": settings.require_number,
            "require_special": settings.require_special_char,
        },
        "session_security": {
            "logout_on_password_change": settings.logout_on_password_change,
            "max_concurrent_sessions": settings.max_concurrent_sessions,
            "session_timeout_minutes": settings.session_timeout_minutes,
        },
        "token_expiry": {
            "access_token_minutes": settings.access_token_expire_minutes,
            "refresh_token_days": settings.refresh_token_expire_days,
            "password_reset_token_minutes": settings.password_reset_token_expire_minutes,
        },
        "file_upload": {
            "max_size_bytes": settings.max_upload_size,
            "allowed_extensions": settings.allowed_file_extensions,
        },
        "mpesa": {
            "base_url": settings.mpesa_base_url,
            "shortcode": settings.mpesa_shortcode,
            "callback_url": settings.mpesa_callback_url,
        },
    }
