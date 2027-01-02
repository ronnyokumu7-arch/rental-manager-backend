from html import escape
from typing import Optional

from app.core.config import get_settings
from app.core.brand import app_url
from app.services._email.client import _send
from app.services._email.templates import Agency, _premium_template, _format_currency, facts, greeting

settings = get_settings()


async def send_contract_to_client(
    to: str, client_name: str, contract_number: str, vehicle: str,
    start_date: str, end_date: str, total_amount: Optional[str], currency: str, contract_url: str,
    agency: Optional[Agency] = None, link_expires: str = "", paid_by: Optional[str] = None,
) -> bool:
    """The agency sends its client the contract to read and sign. paid_by: a company pays,
    so the driver sees its name instead of the price."""
    who = escape(agency.name) if agency else "We"
    body = (
        greeting(client_name)
        + f"<p>{who} {'has' if agency else 'have'} prepared your rental contract. Please read it through, "
        "and when you're happy, sign it online. It only takes a minute.</p>"
        + facts([
            ("Contract", contract_number),
            ("Car", vehicle),
            ("Pick-up", start_date),
            ("Return", end_date),
            ("Paid by", paid_by) if paid_by else ("Total", _format_currency(total_amount, currency)),
        ])
    )
    expiry = f"until <strong>{escape(link_expires)}</strong>" if link_expires else "for 30 days"
    after = (
        f'<p style="margin-top: 24px;">The link works {expiry}. Spotted something that doesn\'t look right? '
        f"Get in touch with {escape(agency.name) if agency else 'us'} before you sign.</p>"
    )
    return await _send(
        to,
        f"Your rental contract {contract_number} is ready to sign",
        _premium_template(
            title="Your contract is ready to sign",
            body=body,
            cta_text="Read and sign",
            cta_url=contract_url,
            after_cta=after,
            preview_text=f"{vehicle}, {start_date} to {end_date}. Read it and sign online.",
            signoff=True,
            agency=agency,
        )
    )


async def send_invoice_to_client(
    to: str, client_name: str, invoice_number: str, amount_due: str,
    currency: str, due_date: str, invoice_url: str = "",
) -> bool:
    body = f"""
    <p>Dear {client_name},</p>
    <p>An invoice has been issued for your recent rental.</p>
    
    <div class="divider"></div>
    
    <table class="detail-table">
        <tr><td>Invoice Number</td><td>{invoice_number}</td></tr>
        <tr><td>Amount Due</td><td>{_format_currency(amount_due, currency)}</td></tr>
        <tr><td>Due Date</td><td>{due_date}</td></tr>
    </table>
    
    <p>Please review the details and arrange payment at your earliest convenience.</p>
    """
    return await _send(
        to,
        f"Invoice {invoice_number} — Payment Due",
        _premium_template(
            title="Invoice Issued",
            body=body,
            cta_text="View Invoice",
            cta_url=invoice_url or app_url("/invoices"),
            preview_text=f"Invoice {invoice_number} is now available.",
        )
    )


async def send_quotation_to_client(
    to: str, client_name: str, quotation_id: int, quotation_url: str,
    total_amount: str, currency: str, expires_at: str,
) -> bool:
    body = f"""
    <p>Dear {client_name},</p>
    <p>We have prepared a rental quotation for your review.</p>
    
    <div class="divider"></div>
    
    <table class="detail-table">
        <tr><td>Quotation ID</td><td>#{quotation_id}</td></tr>
        <tr><td>Total Amount</td><td>{_format_currency(total_amount, currency)}</td></tr>
        <tr><td>Valid Until</td><td>{expires_at}</td></tr>
    </table>
    
    <p>Please review the details and accept the quotation at your earliest convenience.</p>
    <p style="font-size: 13px; color: #78716C;">This quotation expires on the date specified above.</p>
    """
    return await _send(
        to,
        f"Your Rental Quotation #{quotation_id}",
        _premium_template(
            title="Quotation Ready for Review",
            body=body,
            cta_text="Review Quotation",
            cta_url=quotation_url,
            preview_text=f"Quotation #{quotation_id} is ready for your review.",
        )
    )
