from html import escape

from app.core.config import get_settings
from app.core.brand import app_url, platform_email
from app.services._email.client import _send
from app.services._email.templates import _premium_template, facts, notice

settings = get_settings()


@platform_email
async def send_invoice_notification(
    to: str, company_name: str, invoice_number: str, amount_due: str, currency: str, due_date: str,
) -> bool:
    body = f"""
    <p>Dear {company_name},</p>
    <p>A new invoice has been issued for your Rental Garage subscription.</p>
    
    <div class="divider"></div>
    
    <table class="detail-table">
        <tr><td>Invoice Number</td><td>{invoice_number}</td></tr>
        <tr><td>Amount Due</td><td><strong>{currency} {amount_due}</strong></td></tr>
        <tr><td>Due Date</td><td>{due_date}</td></tr>
    </table>
    
    <p>Please log in to your portal to view and pay this invoice before the due date to avoid service interruption.</p>
    """
    return await _send(
        to,
        f"Invoice {invoice_number} — Payment Due",
        _premium_template(
            title="Invoice Issued",
            body=body,
            cta_text="View & Pay Invoice",
            cta_url=f"{settings.frontend_url}/invoices",
            preview_text=f"Invoice {invoice_number} is now available.",
        )
    )


@platform_email
async def send_payment_received(
    to: str, company_name: str, invoice_number: str, amount_paid: str, currency: str,
) -> bool:
    body = f"""
    <p>Dear {company_name},</p>
    <p><strong>Payment received!</strong> Thank you for your payment.</p>
    
    <div class="divider"></div>
    
    <table class="detail-table">
        <tr><td>Invoice Number</td><td>{invoice_number}</td></tr>
        <tr><td>Amount Paid</td><td><strong>{currency} {amount_paid}</strong></td></tr>
        <tr><td>Status</td><td><span class="badge badge-confirmed">Paid</span></td></tr>
    </table>
    
    <p>Your account is now up to date. Thank you for being a valued customer!</p>
    """
    return await _send(
        to,
        f"Payment Received — {invoice_number}",
        _premium_template(
            title="Payment Received",
            body=body,
            cta_text="View Payment Details",
            cta_url=f"{settings.frontend_url}/invoices",
            preview_text="Thank you for your payment.",
        )
    )


def _hi(company_name: str) -> str:
    return f"<p>Hi {escape(company_name)},</p>"


def _billing_url() -> str:
    return app_url("/dashboard/settings?module=billing")


def _in_days(days: int) -> str:
    return "tomorrow" if days == 1 else f"in {days} days"


@platform_email
async def send_trial_ending_warning(
    to: str, company_name: str, days_left: int, trial_ends_at: str, starter: bool = False,
) -> bool:
    """Sent 7, 3 and 1 day(s) before a trial ends. starter: the 14-day starter trial (the last one)."""
    trial = "starter trial" if starter else "free trial"
    when = _in_days(days_left)
    if starter:
        next_step = (
            "<p>Choose a plan before then to keep everything running. If no plan is chosen, your account "
            "becomes overdue, and 7 days after that it turns view-only until it's paid.</p>"
        )
    else:
        next_step = (
            "<p>Nothing stops when it ends: you'll move straight onto a <strong>14-day starter trial</strong>. "
            "Choosing a plan now just means you won't have to think about it later.</p>"
        )
    body = (
        _hi(company_name)
        + f"<p>Your Rental Garage {trial} ends {when}. We hope it's made running your fleet a little easier.</p>"
        + facts([("Trial", trial.capitalize()), ("Ends on", trial_ends_at)])
        + next_step
    )
    return await _send(
        to,
        f"Your {trial} ends {when}",
        _premium_template(
            title=f"Your {trial} ends {when}",
            body=body,
            cta_text="Choose a plan",
            cta_url=_billing_url(),
            preview_text=f"It ends on {trial_ends_at}. Here's what happens next.",
            signoff=True,
        )
    )


@platform_email
async def send_subscription_past_due(
    to: str, company_name: str, grace_period_ends_at: str,
) -> bool:
    body = (
        _hi(company_name)
        + "<p>Your Rental Garage subscription has ended and the payment is now overdue. Everything keeps "
        f"working as normal until <strong>{escape(grace_period_ends_at)}</strong>, so there's still time.</p>"
        + facts([("Status", "Payment overdue"), ("Full access until", grace_period_ends_at)])
        + notice(
            "What happens next",
            f"If it's still unpaid on {escape(grace_period_ends_at)}, your account turns view-only: you'll see "
            "all your records, but you won't be able to add or change anything until it's paid.",
            tone="warning",
        )
    )
    return await _send(
        to,
        "Your Rental Garage payment is overdue",
        _premium_template(
            title="Your payment is overdue",
            body=body,
            cta_text="Pay now",
            cta_url=_billing_url(),
            after_cta='<p style="margin-top: 24px;">Already paid? Thank you. It clears as soon as we confirm it.</p>',
            preview_text=f"Everything keeps working until {grace_period_ends_at}.",
            signoff=True,
        )
    )


@platform_email
async def send_subscription_suspended(
    to: str, company_name: str,
) -> bool:
    body = (
        _hi(company_name)
        + "<p>We haven't received your subscription payment, so your Rental Garage account is now "
        "<strong>view-only</strong>.</p>"
        "<p>Your records are safe and you can still see everything. You just can't add or change anything "
        "for now. As soon as we confirm your payment, everything opens up again.</p>"
    )
    return await _send(
        to,
        "Your Rental Garage account is now view-only",
        _premium_template(
            title="Your account is now view-only",
            body=body,
            cta_text="Pay and reopen",
            cta_url=_billing_url(),
            after_cta='<p style="margin-top: 24px;">Already paid? Thank you. It reopens as soon as we confirm it.</p>',
            preview_text="Your records are safe. Pay to reopen your account.",
            signoff=True,
        )
    )
