"""Booking close-out: deposits, mileage readings, check-in and extra charges.

- vehicles.deposit_amount: the security deposit a client pays for the car (0 = none).
- bookings.deposit_amount (copied from the car), pickup_mileage, return_mileage,
  checked_in_at / checked_in_by / check_in_note.
- booking_charges: extra charges added at check-in (late return, fuel, damage...).
  Rows are visible only inside their agency (and to platform admins and the system).

Bookings already finished before this release count as checked in (at their
return time), so none of them suddenly asks to be checked in.

Revision ID: e2b4d6f8a1c3
Revises: d8f0a2c4e6b8
"""
import sqlalchemy as sa
from alembic import op

revision = "e2b4d6f8a1c3"
down_revision = "d8f0a2c4e6b8"
branch_labels = None
depends_on = None

TABLE = "booking_charges"
ACCESS = "(app_is_system() OR app_is_super_admin() OR (tenant_id = app_current_tenant_id()))"


def upgrade() -> None:
    op.add_column("vehicles", sa.Column("deposit_amount", sa.Numeric(10, 2), nullable=False, server_default="0"))
    op.create_check_constraint("ck_vehicles_deposit_non_negative", "vehicles", "deposit_amount >= 0")

    op.add_column("bookings", sa.Column("deposit_amount", sa.Numeric(10, 2), nullable=False, server_default="0"))
    op.add_column("bookings", sa.Column("pickup_mileage", sa.Integer(), nullable=True))
    op.add_column("bookings", sa.Column("return_mileage", sa.Integer(), nullable=True))
    op.add_column("bookings", sa.Column("checked_in_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "bookings",
        sa.Column("checked_in_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("bookings", sa.Column("check_in_note", sa.Text(), nullable=True))
    op.create_check_constraint("ck_bookings_deposit_non_negative", "bookings", "deposit_amount >= 0")
    op.create_check_constraint(
        "ck_bookings_return_mileage_after_pickup",
        "bookings",
        "return_mileage IS NULL OR pickup_mileage IS NULL OR return_mileage >= pickup_mileage",
    )

    # Finished trips from before this release count as checked in.
    op.execute("SELECT set_config('app.is_system', 'true', true)")
    op.execute(
        "UPDATE bookings SET checked_in_at = COALESCE(actual_return_at, end_date) "
        "WHERE status = 'completed' AND checked_in_at IS NULL"
    )
    op.execute("SELECT set_config('app.is_system', 'false', true)")

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False, server_default="active"),
        sa.Column("added_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("void_reason", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.CheckConstraint("amount > 0", name="ck_booking_charges_amount_positive"),
    )
    op.create_index("ix_booking_charges_id", TABLE, ["id"])
    op.create_index("ix_booking_charges_created_by", TABLE, ["created_by"])
    op.create_index("ix_booking_charges_tenant_booking", TABLE, ["tenant_id", "booking_id"])

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {ACCESS} WITH CHECK {ACCESS}")


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.drop_table(TABLE)
    op.drop_constraint("ck_bookings_return_mileage_after_pickup", "bookings", type_="check")
    op.drop_constraint("ck_bookings_deposit_non_negative", "bookings", type_="check")
    for col in ("check_in_note", "checked_in_by", "checked_in_at", "return_mileage", "pickup_mileage", "deposit_amount"):
        op.drop_column("bookings", col)
    op.drop_constraint("ck_vehicles_deposit_non_negative", "vehicles", type_="check")
    op.drop_column("vehicles", "deposit_amount")
