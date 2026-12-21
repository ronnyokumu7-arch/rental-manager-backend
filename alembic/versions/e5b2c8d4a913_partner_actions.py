"""Partner actions: partners look after their own cars.

- A partner session may change ONLY insurance, document and feature columns on
  its own cars. Enforced in the database by a trigger, on top of the API.
- Partners no longer insert cars directly; new cars come through the agency's
  review (the agency creates the car), so the partner insert rule is dropped.

Revision ID: e5b2c8d4a913
Revises: c71e5a9d3f20
"""
from alembic import op

revision = "e5b2c8d4a913"
down_revision = "c71e5a9d3f20"
branch_labels = None
depends_on = None

PARTNER_EDITABLE_VEHICLE_COLUMNS = (
    "insurance_number",
    "insurance_expiry",
    "insurance_doc",
    "inspection_doc",
    "features",
    "updated_at",
)


def upgrade() -> None:
    allowed = ", ".join(f"'{c}'" for c in PARTNER_EDITABLE_VEHICLE_COLUMNS)
    op.execute(
        f"""
        CREATE FUNCTION vehicles_partner_update_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF app_current_partner_id() IS NOT NULL
               AND (to_jsonb(NEW) - ARRAY[{allowed}]) IS DISTINCT FROM (to_jsonb(OLD) - ARRAY[{allowed}])
            THEN
                RAISE EXCEPTION 'A partner may only change insurance, documents and features on a car'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER vehicles_partner_update_guard BEFORE UPDATE ON vehicles "
        "FOR EACH ROW EXECUTE FUNCTION vehicles_partner_update_guard()"
    )
    op.execute("DROP POLICY IF EXISTS partner_vehicles_insert ON vehicles")


def downgrade() -> None:
    op.execute(
        "CREATE POLICY partner_vehicles_insert ON vehicles FOR INSERT WITH CHECK ("
        "(app_current_partner_id() IS NOT NULL) AND (partner_id = app_current_partner_id()) "
        "AND (tenant_id = app_current_partner_tenant_id()))"
    )
    op.execute("DROP TRIGGER IF EXISTS vehicles_partner_update_guard ON vehicles")
    op.execute("DROP FUNCTION IF EXISTS vehicles_partner_update_guard()")
