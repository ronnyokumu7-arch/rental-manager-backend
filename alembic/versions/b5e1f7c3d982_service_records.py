"""Service records: an optional third car document, and the next service mileage.

- vehicles.service_doc: the latest service record (the service tag or garage
  invoice: when it was serviced, what was done, when the next service is due).
- partner_car_submissions.service_doc and next_service_km, copied to the fleet
  car when the agency accepts it.
- Partners may now also set next_service_km and upload service_doc on their own
  cars; the update guard is replaced with the wider list.

Revision ID: b5e1f7c3d982
Revises: a8d4e2f61c37
"""
import sqlalchemy as sa
from alembic import op

revision = "b5e1f7c3d982"
down_revision = "a8d4e2f61c37"
branch_labels = None
depends_on = None


def _guard(columns: tuple[str, ...], message: str) -> str:
    allowed = ", ".join(f"'{c}'" for c in columns)
    return f"""
        CREATE OR REPLACE FUNCTION vehicles_partner_update_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF app_current_partner_id() IS NOT NULL
               AND (to_jsonb(NEW) - ARRAY[{allowed}]) IS DISTINCT FROM (to_jsonb(OLD) - ARRAY[{allowed}])
            THEN
                RAISE EXCEPTION '{message}' USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
    """


BEFORE = ("insurance_number", "insurance_expiry", "insurance_doc", "inspection_doc", "features", "updated_at")
AFTER = BEFORE + ("service_doc", "next_service_km")


def upgrade() -> None:
    op.add_column("vehicles", sa.Column("service_doc", sa.String(500), nullable=True))
    op.add_column("partner_car_submissions", sa.Column("service_doc", sa.String(500), nullable=True))
    op.add_column("partner_car_submissions", sa.Column("next_service_km", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_partner_car_submissions_next_service",
        "partner_car_submissions",
        "next_service_km IS NULL OR next_service_km >= 0",
    )
    op.execute(_guard(AFTER, "A partner may only change insurance, documents, next service and features on a car"))


def downgrade() -> None:
    op.execute(_guard(BEFORE, "A partner may only change insurance, documents and features on a car"))
    op.drop_constraint("ck_partner_car_submissions_next_service", "partner_car_submissions", type_="check")
    op.drop_column("partner_car_submissions", "next_service_km")
    op.drop_column("partner_car_submissions", "service_doc")
    op.drop_column("vehicles", "service_doc")
