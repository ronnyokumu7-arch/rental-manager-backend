"""Personal use on monthly-rate cars: default price becomes 5% of the monthly pay.

Until now a monthly car without an agency personal-use price cost the monthly
pay / 30 a day, worked out live. Contracts printed that price, and partners
signed it. So that nobody's signed price changes, this writes today's price
(monthly / 30) onto every existing monthly car and pending monthly proposal
that has no price of its own. Only cars set up from now on get 5%.

Agency contract wording saved before now still has the old standard sentence;
it is replaced with the new one where it appears word for word. Wording an
agency wrote itself is left alone. Contracts already sent keep the wording and
prices they were sent with (their terms are frozen).

Revision ID: f1b3d5a7c9e2
Revises: d4e6a8c0b2f1
"""
from alembic import op

revision = "f1b3d5a7c9e2"
down_revision = "d4e6a8c0b2f1"
branch_labels = None
depends_on = None

OLD_SENTENCE = "If the Agency did not set one, a day costs the monthly rate divided by 30."
NEW_SENTENCE = "If the Agency did not set one, a day costs 5% of the monthly rate."


def _system() -> None:
    # Partner tables use row-level security; data changes run as the system.
    op.execute("SELECT set_config('app.is_system', 'true', true)")


def upgrade() -> None:
    _system()
    op.execute(
        """
        UPDATE partner_vehicle_assignments
           SET personal_rate = round(daily_rate / 30, 2)
         WHERE rate_type = 'monthly' AND personal_rate IS NULL AND daily_rate > 0
        """
    )
    op.execute(
        """
        UPDATE partner_vehicle_assignments
           SET proposed_personal_rate = round(proposed_daily_rate / 30, 2)
         WHERE proposed_rate_type = 'monthly' AND proposed_personal_rate IS NULL
           AND proposed_daily_rate IS NOT NULL AND proposed_daily_rate > 0
        """
    )
    op.execute(
        f"""
        UPDATE partner_contract_clauses
           SET content = replace(content, '{OLD_SENTENCE}', '{NEW_SENTENCE}')
         WHERE clause_key = 'personal_monthly' AND position('{OLD_SENTENCE}' in content) > 0
        """
    )


def downgrade() -> None:
    # Prices written onto cars stay: they are the prices the contracts show.
    _system()
    op.execute(
        f"""
        UPDATE partner_contract_clauses
           SET content = replace(content, '{NEW_SENTENCE}', '{OLD_SENTENCE}')
         WHERE clause_key = 'personal_monthly' AND position('{NEW_SENTENCE}' in content) > 0
        """
    )
