"""Agency website: car fields for the website, website keys and website requests.

- vehicles: transmission, fuel_type, monthly_rate, chauffeur_daily_rate and
  show_on_website (on by default; every car stays exactly as it is).
- website_keys: a hashed secret per agency website. Agency isolation as every
  tenant table, plus one narrow read: a row whose hash equals the hash the
  request sent (app.public_token_hash), so a website can find its own agency.
- website_enquiries: requests sent from the website, agency isolation.

Adds only; nothing existing changes. Downgrade removes all of it.

Revision ID: e8a0c2d4f6b1
Revises: b7d9f1a3c5e8
"""
import sqlalchemy as sa
from alembic import op

revision = "e8a0c2d4f6b1"
down_revision = "b7d9f1a3c5e8"
branch_labels = None
depends_on = None

ISOLATION = "app_is_system() OR app_is_super_admin() OR tenant_id = app_current_tenant_id()"


def _isolate(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({ISOLATION}) WITH CHECK ({ISOLATION})")


def upgrade() -> None:
    op.add_column("vehicles", sa.Column("transmission", sa.String(20), nullable=True))
    op.add_column("vehicles", sa.Column("fuel_type", sa.String(20), nullable=True))
    op.add_column("vehicles", sa.Column("monthly_rate", sa.Numeric(12, 2), nullable=True))
    op.add_column("vehicles", sa.Column("chauffeur_daily_rate", sa.Numeric(10, 2), nullable=True))
    op.add_column(
        "vehicles",
        sa.Column("show_on_website", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_check_constraint(
        "ck_vehicles_monthly_rate_positive", "vehicles", "monthly_rate IS NULL OR monthly_rate > 0"
    )
    op.create_check_constraint(
        "ck_vehicles_chauffeur_rate_positive", "vehicles", "chauffeur_daily_rate IS NULL OR chauffeur_daily_rate > 0"
    )
    op.create_check_constraint(
        "ck_vehicles_transmission_valid", "vehicles", "transmission IS NULL OR transmission IN ('automatic', 'manual')"
    )
    op.create_check_constraint(
        "ck_vehicles_fuel_type_valid",
        "vehicles",
        "fuel_type IS NULL OR fuel_type IN ('petrol', 'diesel', 'hybrid', 'electric')",
    )

    op.create_table(
        "website_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("key_prefix", sa.String(16), nullable=False),
        sa.Column("label", sa.String(80), nullable=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_website_keys_tenant", "website_keys", ["tenant_id"])
    _isolate("website_keys")
    op.execute(
        "CREATE POLICY website_key_by_hash ON website_keys FOR SELECT "
        "USING (key_hash = app_public_token_hash())"
    )

    status = sa.Enum("new", "contacted", "booked", "closed", name="websiteenquirystatus")
    op.create_table(
        "website_enquiries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", status, nullable=False, server_default="new"),
        sa.Column("service", sa.String(30), nullable=False),
        sa.Column("group_key", sa.String(160), nullable=True),
        sa.Column("car_label", sa.String(160), nullable=True),
        sa.Column("pickup_place", sa.String(160), nullable=False),
        sa.Column("pickup_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("return_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("flight", sa.String(40), nullable=True),
        sa.Column("quoted_total", sa.Integer(), nullable=True),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.Column("phone", sa.String(40), nullable=False),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("emergency_name", sa.String(120), nullable=True),
        sa.Column("emergency_phone", sa.String(40), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index(
        "ix_website_enquiries_tenant_status_created", "website_enquiries", ["tenant_id", "status", "created_at"]
    )
    op.create_index("ix_website_enquiries_ip_created", "website_enquiries", ["ip_hash", "created_at"])
    op.create_index("ix_website_enquiries_created_by", "website_enquiries", ["created_by"])
    _isolate("website_enquiries")


def downgrade() -> None:
    op.drop_table("website_enquiries")
    sa.Enum(name="websiteenquirystatus").drop(op.get_bind(), checkfirst=True)
    op.drop_table("website_keys")
    for name in (
        "ck_vehicles_fuel_type_valid",
        "ck_vehicles_transmission_valid",
        "ck_vehicles_chauffeur_rate_positive",
        "ck_vehicles_monthly_rate_positive",
    ):
        op.drop_constraint(name, "vehicles", type_="check")
    for column in ("show_on_website", "chauffeur_daily_rate", "monthly_rate", "fuel_type", "transmission"):
        op.drop_column("vehicles", column)
