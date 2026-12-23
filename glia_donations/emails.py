"""Receipt email, sent from a background worker.

The webhook must never fail because SMTP did: a failed send inside the request
(where Frappe flushes its email queue on commit) turned a successfully recorded
donation into a 500 and made Stripe retry. This runs on the worker instead, and
only logs on failure.

Only donations from our own platform are receipt-eligible (Donation Settings
`thank_you_receipt_sources`, default `Website`). Third-party platforms
(Shopify, Patreon, LaunchGood) issue their own receipts and get the branded
thank-you only.
"""

from __future__ import annotations

import frappe
from frappe.utils import escape_html, flt, get_url


def receipt_sources(cfg=None) -> set[str]:
	cfg = cfg or frappe.get_cached_doc("Donation Settings")
	raw = cfg.get("thank_you_receipt_sources") or "Website"
	return {part.strip() for part in str(raw).replace("\n", ",").split(",") if part.strip()}


def send_receipt_email(donation_name: str):
	"""Receipt email for donations purchased through our own platform.

	Sent from a background worker so a mail failure can never turn a recorded
	donation into a payment error. Includes the details a donor needs for tax
	purposes (amount, date, business number) without claiming a formal receipt
	that finance has not issued.
	"""
	donation = frappe.get_doc("Donation", donation_name)
	cfg = frappe.get_cached_doc("Donation Settings")
	if not cfg.get("send_receipt"):
		return
	if donation.get("receipt_sent"):
		return
	if donation.get("source") not in receipt_sources(cfg):
		return

	recurring_name = donation.get("recurring_donation")
	recurring = frappe.get_doc("Recurring Donation", recurring_name) if recurring_name else None
	contact_email = (
		frappe.db.get_value("Contact", donation.get("contact"), "email_id")
		if donation.get("contact")
		else None
	)
	email = (recurring.email if recurring else None) or contact_email or donation.get("donor_email")
	if not email:
		frappe.log_error(
			f"Donation {donation.name} has no donor email; receipt not sent.",
			"Donation receipt: missing email",
		)
		return

	amount = f"{donation.currency} {flt(donation.amount):.2f}"
	donor = (recurring.donor_name if recurring else donation.get("donor_name")) or "friend"
	kind = "monthly gift" if recurring else "gift"
	manage_url = f"{get_url()}/recurring_donation?token={recurring.cancel_token}" if recurring else None
	manage_line = (
		f'<p style="color:#5b6b70;font-size:13px">You can pause or cancel any time here: '
		f'<a href="{manage_url}">manage your monthly gift</a>.</p>'
		if manage_url
		else ""
	)
	body = f"""
	<div style="font-family:Ubuntu,Arial,sans-serif;color:#032e38;max-width:560px">
	  <h2 style="margin:0 0 12px">Thank you, {escape_html(donor)}</h2>
	  <p>Your {kind} of <strong>{amount}</strong> to Glia was received on {donation.donation_date}.</p>
	  <p>It funds open-source medical devices and training for clinicians working in
	  low-resource settings — thank you for making that possible.</p>
	  <p style="font-size:13px"><strong>For your records</strong><br>
	  Glia · Business Number (BN) 807831391<br>
	  Gift {amount} on {donation.donation_date}</p>
	  <p style="color:#5b6b70;font-size:13px">Keep this email as your receipt. If you need a
	  formal tax receipt or a correction, reply or write to info@glia.org.</p>
	  {manage_line}
	  <p style="color:#5b6b70;font-size:13px">Glia · info@glia.org · https://glia.org</p>
	</div>
	"""

	try:
		frappe.sendmail(
			recipients=[email],
			subject=f"Thank you for your {kind} to Glia ({amount})",
			message=body,
			reference_doctype="Donation",
			reference_name=donation.name,
			add_unsubscribe_link=0,
			now=True,
		)
		updates = {
			"receipt_sent": 1,
			"receipt_sent_at": frappe.utils.now_datetime(),
		}
		frappe.db.set_value("Donation", donation.name, updates, update_modified=False)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Donation receipt failed ({donation.name})")
