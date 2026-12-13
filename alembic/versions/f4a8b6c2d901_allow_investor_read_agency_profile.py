"""allow investors to read their agency profile for document branding

Revision ID: f4a8b6c2d901
Revises: c9f5a1b728d4
Create Date: 2026-12-13

"""
from typing import Sequence, Union

from alembic import op


revision: str = "f4a8b6c2d901"
down_revision: Union[str, Sequence[str], None] = "c9f5a1b728d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Investors may see branding/contact details for their own agency, which
    # is required to render their contract PDFs. This is read-only and remains
    # strictly limited to the tenant attached to the investor's session.
    op.execute(
        """
        CREATE POLICY investor_read_own_agency_profile ON tenant_profiles
        FOR SELECT
        USING (
            app_is_investor()
            AND tenant_id = app_current_tenant_id()
        )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS investor_read_own_agency_profile ON tenant_profiles"
    )
