"""Turn models into response shapes. No database access."""
from typing import Optional

from app.models.vehicles import Vehicle
from app.partners.agency.lookups import account_status
from app.partners.agency.schemas import (
    AgencyPartnerOut,
    AgreementOut,
    AssignedVehicleOut,
    CycleStatementOut,
)
from app.partners.models import Partner, PartnerAgreement, PartnerVehicleAssignment
from app.partners.statements import CycleStatement
from app.partners.monthly import personal_day_price


def partner_out(partner: Partner) -> AgencyPartnerOut:
    data = {field: getattr(partner, field) for field in AgencyPartnerOut.model_fields if field != "account_status"}
    return AgencyPartnerOut(**data, account_status=account_status(partner))


def agreement_out(agreement: Optional[PartnerAgreement]) -> Optional[AgreementOut]:
    if agreement is None:
        return None
    return AgreementOut.model_validate(
        {**{f: getattr(agreement, f) for f in AgreementOut.model_fields}, "status": agreement.status.value}
    )


def vehicle_out(assignment: PartnerVehicleAssignment, vehicle: Vehicle) -> AssignedVehicleOut:
    status = vehicle.status.value if hasattr(vehicle.status, "value") else str(vehicle.status)
    return AssignedVehicleOut(
        assignment_id=assignment.id,
        vehicle_id=vehicle.id,
        make=vehicle.make,
        model=vehicle.model,
        year=vehicle.year,
        plate_number=vehicle.plate_number,
        status=status,
        daily_rate=assignment.daily_rate,
        assigned_at=assignment.assigned_at,
        waiting_for_contract=assignment.agreement_id is None,
        rate_type=assignment.rate_type or "daily",
        personal_rate=_personal(assignment.daily_rate, assignment.rate_type, assignment.personal_rate),
        personal_rate_set=assignment.personal_rate is not None,
        proposed_daily_rate=assignment.proposed_daily_rate,
        proposed_rate_type=assignment.proposed_rate_type,
        proposed_personal_rate=_personal(
            assignment.proposed_daily_rate, assignment.proposed_rate_type, assignment.proposed_personal_rate
        ),
    )


def _personal(rate, rate_type, personal):
    """What a personal-use day costs on a monthly car: the agency's price, or 5% of the monthly pay."""
    if rate is None or rate_type != "monthly":
        return None
    return personal_day_price(rate, personal)


def statement_out(statement: Optional[CycleStatement]) -> Optional[CycleStatementOut]:
    if statement is None:
        return None
    return CycleStatementOut(
        cycle_start=statement.cycle.start,
        cycle_end=statement.cycle.end,
        brought_forward=statement.brought_forward,
        earned=statement.earned,
        earned_days=statement.earned_days,
        earning_now=statement.earning_now,
        earning_now_days=statement.earning_now_days,
        deductions=statement.deductions,
        payouts=statement.payouts,
        expected_payout=statement.expected_payout,
        trips_without_rate=list(statement.trips_without_rate),
        trip_earned=statement.trip_earned,
        trip_days=statement.trip_days,
        monthly_earned=statement.monthly_earned,
        monthly_earning_now=statement.monthly_earning_now,
        personal_use=statement.personal_use,
    )
