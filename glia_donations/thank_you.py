"""Donor thank-you automation and high-value-donor (HVD) OpenProject tasks.

Every Donation (Shopify, Patreon, LaunchGood or Website) gets one branded
thank-you per Contact, using the Email Builder templates stored in ERPNext:

* one-time gifts -> "Thank you - one time donation auto-reply"
* recurring gifts -> "Recurring Giving - Monthly Donor", only on the first
  charge/subscription start (later monthly charges are not thanked again)

Gifts purchased through our own platform (`Website`) additionally receive the
existing Glia receipt (see emails.py); third-party platforms issue their own
receipts and get the thank-you only.

High-value donors get a personal follow-up task in OpenProject. The task is
created through OpenProject's REST API with a least-privilege token stored in
Donation Settings; failures are logged and retried by the scheduled sweep and
never block the thank-you email.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_days, cint, cstr, flt, get_datetime, get_url, getdate, now_datetime, today

ONE_TIME_TEMPLATE = "Thank you - one time donation auto-reply"
RECURRING_TEMPLATE = "Recurring Giving - Monthly Donor"
BOOST_CONTACT = "Donation Boost"
UNSUBSCRIBE_MARKER = "<!--unsubscribe_url-->"
UNSUBSCRIBE_METHOD = "/api/method/frappe.email.queue.unsubscribe"


# ---------------------------------------------------------------------------
# Settings / permissions
# ---------------------------------------------------------------------------


def _cfg():
	return frappe.get_cached_doc("Donation Settings")


def _require_system_manager():
	roles = set(frappe.get_roles())
	if frappe.session.user == "Administrator" or "System Manager" in roles:
		return
	frappe.throw("Only System Manager can run donor thank-you automation.", frappe.PermissionError)


# ---------------------------------------------------------------------------
# Contact / email helpers
# ---------------------------------------------------------------------------


def _contact_doc(donation):
	name = donation.get("contact")
	if name and frappe.db.exists("Contact", name):
		return frappe.get_doc("Contact", name)
	return None


def _donor_email(donation, contact):
	candidates = []
	if contact:
		candidates.append(contact.get("email_id"))
		if not contact.get("email_id"):
			candidates.append(
				frappe.db.get_value(
					"Contact Email", {"parent": contact.name, "is_primary": 1}, "email_id"
				)
			)
	candidates.append(donation.get("donor_email"))

	from frappe.utils import validate_email_address

	for value in candidates:
		value = (value or "").strip()
		if not value:
			continue
		try:
			validate_email_address(value, throw=True)
			return value
		except Exception:
			continue
	return None


def _suppression_reason(contact, email):
	"""Global/contact-level suppression blocks thank-yous; campaign-level does not.

	Rows tied to an Email Campaign or Email Group are ignored (thank-yous neither
	respect nor modify campaign-level unsubscribe state). A global unsubscribe or
	a Contact/thank-you-scoped row blocks the thank-you.
	"""
	if cint(contact.get("unsubscribed")):
		return "contact unsubscribed"
	if contact.get("contact_frequency") == "Do Not Contact":
		return "do not contact"
	rows = frappe.get_all(
		"Email Unsubscribe",
		filters={"email": email},
		fields=["reference_doctype", "reference_name", "global_unsubscribe"],
	)
	for row in rows:
		if cint(row.get("global_unsubscribe")):
			return "global unsubscribe"
		if row.get("reference_doctype") in ("Email Campaign", "Email Group"):
			continue
		return "thank-you unsubscribe"
	return None


def _unsubscribe_url(email, contact_name):
	from frappe.email.queue import get_unsubcribed_url

	return get_unsubcribed_url(
		"Contact", contact_name or "", email, UNSUBSCRIBE_METHOD, None
	)


def _bake_unsubscribe(content, email, contact_name):
	if not content or not email:
		return content
	try:
		url = _unsubscribe_url(email, contact_name)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Thank-you unsubscribe URL generation failed")
		return content
	return content.replace(UNSUBSCRIBE_MARKER, url)


def render_template(template_name, contact, email, recurring=False):
	"""Render an Email Template against a Contact, with the unsubscribe URL baked in."""
	template = frappe.get_doc("Email Template", template_name)
	doc = dict(contact.as_dict() if hasattr(contact, "as_dict") else contact)
	doc["is_recurring_donor"] = "1" if recurring else "0"
	context = dict(doc)
	context["doc"] = doc
	context["doctype"] = "Contact"
	context["email"] = email
	subject = frappe.render_template(template.subject or "", context)
	content = frappe.render_template(template.response_, context)
	content = _bake_unsubscribe(content, email, doc.get("name"))
	return subject, content


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _send_now(recipient, subject, content, reference_doctype=None, reference_name=None):
	"""Queue and send immediately, raising unless the Email Queue row is Sent."""
	kwargs = {}
	if reference_doctype:
		kwargs["reference_doctype"] = reference_doctype
	if reference_name:
		kwargs["reference_name"] = reference_name
	q = frappe.sendmail(
		recipients=[recipient],
		subject=subject,
		content=content,
		add_unsubscribe_link=0,
		retry=99,
		now=True,
		**kwargs,
	)
	# now=True registers q.send on after_commit; commit flushes it synchronously.
	frappe.db.commit()
	name = getattr(q, "name", None)
	status = frappe.db.get_value("Email Queue", name, "status") if name else None
	if status != "Sent":
		raise RuntimeError(f"Email Queue {name or '?'} status is {status!r}, not Sent")
	return q


def _set_donation_fields(donation_name, updates):
	frappe.db.set_value("Donation", donation_name, updates, update_modified=False)
	frappe.db.commit()


def _skip(donation_name, reason):
	_set_donation_fields(
		donation_name, {"thank_you_status": "Skipped", "thank_you_reason": cstr(reason)[:500]}
	)
	return {"status": "Skipped", "reason": reason}


def _is_first_recurring(donation):
	"""First charge of this subscription (Website) or the donor's recurring history."""
	filters = {
		"donation_type": "Recurring",
		"name": ["!=", donation.name],
		"creation": ["<", donation.creation],
	}
	if donation.get("recurring_donation"):
		filters["recurring_donation"] = donation.recurring_donation
	else:
		filters["contact"] = donation.contact
	return not frappe.db.exists("Donation", filters)


def _choose_template_live(donation, cfg):
	if donation.get("donation_type") == "Recurring":
		if not _is_first_recurring(donation):
			return None, "later recurring charge"
		return (
			cfg.get("thank_you_recurring_template") or RECURRING_TEMPLATE,
			"recurring",
		)
	return (
		cfg.get("thank_you_one_time_template") or ONE_TIME_TEMPLATE,
		"one-time",
	)


def _deliver_thank_you(donation_name, cfg):
	donation = frappe.get_doc("Donation", donation_name)
	contact = _contact_doc(donation)
	if not contact:
		return _skip(donation_name, "no contact")
	email = _donor_email(donation, contact)
	if not email:
		return _skip(donation_name, "no email")
	reason = _suppression_reason(contact, email)
	if reason:
		return _skip(donation_name, reason)

	template_name, kind = _choose_template_live(donation, cfg)
	if not template_name:
		return _skip(donation_name, kind)
	if not frappe.db.exists("Email Template", template_name):
		_set_donation_fields(
			donation_name,
			{
				"thank_you_status": "Failed",
				"thank_you_reason": f"Email Template not found: {template_name}",
			},
		)
		return {"status": "Failed", "reason": "template not found"}

	subject, content = render_template(
		template_name, contact, email, recurring=(kind == "recurring")
	)
	_send_now(email, subject, content, reference_doctype="Donation", reference_name=donation_name)
	_set_donation_fields(
		donation_name,
		{
			"thank_you_sent": 1,
			"thank_you_sent_at": now_datetime(),
			"thank_you_template": template_name,
			"thank_you_status": "Sent",
			"thank_you_reason": "",
			"acknowledged": 1,
			"acknowledged_date": today(),
		},
	)
	return {"status": "Sent", "template": template_name, "recipient": email}


def process_donation(donation_name):
	"""Background worker: deliver the thank-you and optionally create the HVD task."""
	cfg = _cfg()
	if not cint(cfg.get("thank_you_enabled")) or not cfg.get("thank_you_activation"):
		return {"skipped": "disabled"}
	donation = frappe.get_doc("Donation", donation_name)
	activation = get_datetime(cfg.thank_you_activation)
	if get_datetime(donation.creation) < activation:
		return {"skipped": "before activation"}
	# Historical gifts imported after go-live belong to the backfill, not the
	# live hook (a late import must not thank a pre-activation / pre-Nov-1 donor).
	if donation.get("donation_date") and getdate(donation.donation_date) < getdate(activation):
		return _skip(donation_name, "gift date before activation date; backfill handles historical gifts")
	if cint(donation.get("thank_you_sent")) or donation.get("thank_you_status") == "Sent":
		return {"skipped": "already sent"}
	if donation.get("thank_you_status") == "Sending":
		return {"skipped": "in progress"}

	# Atomic-ish claim: lock the row and flip to Sending before releasing the lock.
	claimed = frappe.db.sql(
		"""
		select name from `tabDonation`
		where name = %s
		  and coalesce(thank_you_sent, 0) = 0
		  and (
			thank_you_status is null
			or thank_you_status in ('', 'Pending', 'Failed')
		  )
		for update
		""",
		(donation_name,),
		as_dict=True,
	)
	if not claimed:
		frappe.db.rollback()
		return {"skipped": "already claimed"}
	frappe.db.set_value("Donation", donation_name, "thank_you_status", "Sending", update_modified=False)
	frappe.db.commit()

	result = {"donation": donation_name}
	try:
		result.update(_deliver_thank_you(donation_name, cfg))
	except Exception:
		trace = frappe.get_traceback()
		frappe.log_error(trace, f"Donation thank-you failed ({donation_name})")
		_set_donation_fields(
			donation_name,
			{"thank_you_status": "Failed", "thank_you_reason": trace[:500]},
		)
		result.update({"status": "Failed", "error": "see Error Log"})

	# HVD follow-up is independent of the email outcome.
	try:
		hvd = maybe_create_hvd_task(frappe.get_doc("Donation", donation_name), cfg)
		if hvd:
			result["hvd"] = hvd
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"HVD task failed ({donation_name})")
	return result


def on_donation_insert(doc, method=None):
	"""Donation.after_insert hook: enqueue processing once automation is enabled."""
	try:
		cfg = _cfg()
		if not cint(cfg.get("thank_you_enabled")):
			return
		activation = cfg.get("thank_you_activation")
		if not activation:
			return
		if get_datetime(doc.creation) < get_datetime(activation):
			return
		if doc.get("donation_date") and getdate(doc.donation_date) < getdate(activation):
			return
		frappe.enqueue(
			"glia_donations.thank_you.process_donation",
			donation_name=doc.name,
			queue="short",
			enqueue_after_commit=True,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Thank-you enqueue failed ({doc.name})")


def process_pending(limit=None):
	"""Scheduled sweep: retry missed/failed thank-yous and HVD tasks."""
	cfg = _cfg()
	outcome = {"thank_you": 0, "hvd": 0}
	if cint(cfg.get("thank_you_enabled")) and cfg.get("thank_you_activation"):
		limit = cint(limit) or cint(cfg.get("thank_you_per_run_limit")) or 200
		rows = frappe.db.sql(
			"""
			select name from `tabDonation`
			where creation >= %s
			  and coalesce(thank_you_sent, 0) = 0
			  and coalesce(thank_you_status, '') != 'Sending'
			  and (
				thank_you_status is null
				or thank_you_status in ('', 'Pending', 'Failed')
			  )
			order by creation asc
			limit %s
			""",
			(cfg.thank_you_activation, limit),
			as_dict=True,
		)
		for row in rows:
			try:
				process_donation(row["name"])
				outcome["thank_you"] += 1
			except Exception:
				frappe.log_error(frappe.get_traceback(), f"Thank-you sweep failed ({row['name']})")
	if cint(cfg.get("openproject_enabled")):
		outcome["hvd"] = process_pending_hvd(limit=cint(cfg.get("thank_you_per_run_limit")) or 200)
	return outcome


# ---------------------------------------------------------------------------
# OpenProject HVD tasks
# ---------------------------------------------------------------------------


def _amount_cad(donation):
	currency = (donation.get("currency") or "CAD").upper()
	amount = flt(donation.get("amount"))
	if currency == "CAD":
		return amount
	date = donation.get("donation_date") or today()
	rate = None
	try:
		from erpnext.setup.utils import get_exchange_rate

		rate = get_exchange_rate(currency, "CAD", date)
	except Exception:
		rate = None
	if not rate:
		rate = frappe.db.get_value(
			"Currency Exchange",
			{"from_currency": currency, "to_currency": "CAD", "date": ["<=", date]},
			"exchange_rate",
			order_by="date desc",
		)
	return amount * flt(rate) if rate else None


def _qualifies_hvd(donation, contact, cfg):
	threshold = flt(cfg.get("hvd_threshold") or 1000)
	if threshold <= 0:
		return False
	amount_cad = _amount_cad(donation)
	if amount_cad is not None and amount_cad >= threshold:
		return True
	if contact and (
		cint(contact.get("is_major_donor"))
		or cint(contact.get("major_donor_override"))
		or flt(contact.get("lifetime_cad")) >= threshold
	):
		return True
	return False


def _openproject_token(cfg):
	token = cfg.get_password("openproject_api_token", raise_exception=False) if cfg else None
	return token or frappe.conf.get("openproject_api_token") or ""


def _find_existing_hvd_task(contact_name, reference_date, window_days):
	start = add_days(reference_date, -cint(window_days))
	end = add_days(reference_date, cint(window_days))
	rows = frappe.get_all(
		"Donation",
		filters={
			"contact": contact_name,
			"hvd_op_work_package_id": ["!=", ""],
			"donation_date": ["between", [start, end]],
		},
		fields=["hvd_op_work_package_id", "hvd_op_url"],
		order_by="creation desc",
		limit=1,
	)
	return rows[0] if rows else None


def _donor_display_name(contact, donations):
	name = (contact.get("full_name") or "").strip()
	if not name:
		name = " ".join(
			part for part in ((contact.get("first_name") or "").strip(), (contact.get("last_name") or "").strip()) if part
		)
	if not name and donations:
		name = donations[0].get("donor_name") or ""
	return name or contact.name


def _submit_hvd_task(contact, donations, cfg):
	"""Create one OpenProject Task Thank You for the given Donation documents."""
	import requests

	token = _openproject_token(cfg)
	if not token:
		raise RuntimeError("OpenProject API token is not configured in Donation Settings")
	base = (cfg.get("openproject_url") or "https://project.glia.org").rstrip("/")
	project_id = cint(cfg.get("openproject_project_id")) or 84
	type_id = cint(cfg.get("openproject_type_id")) or 13
	assignee_id = cint(cfg.get("openproject_assignee_id"))
	window_days = cint(cfg.get("hvd_per_donor_window_days")) or 30
	due_days = cint(cfg.get("hvd_due_days")) or 2

	email = (contact.get("email_id") or "").strip()
	donor_name = _donor_display_name(contact, donations)
	total_cad = sum(_amount_cad(d) or 0 for d in donations)
	amount_label = f"CAD {total_cad:,.2f}" if total_cad else f"{donations[0].get('currency') or 'CAD'} {flt(donations[0].get('amount')):,.2f}"

	lines = [
		"Personal thank-you follow-up for a high-value donor.",
		"",
		f"- **Donor:** {donor_name} ({contact.name})",
		f"- **Email:** {email or '—'}",
		f"- **ERPNext Contact:** {get_url()}/app/contact/{contact.name}",
		"",
		"### Qualifying gift(s)",
	]
	for d in donations:
		cad = _amount_cad(d)
		ref = d.get("recurring_donation") or ""
		cad_text = f" (CAD {cad:,.2f})" if cad is not None and (d.get("currency") or "CAD") != "CAD" else ""
		lines.append(
			f"- {d.get('donation_date')} — {d.get('currency') or ''} {flt(d.get('amount')):,.2f}{cad_text} — "
			f"{d.get('source') or 'Unknown'} / {d.get('donation_type') or 'One-time'} — "
			f"campaign: {d.get('campaign') or '—'}"
			+ (f" — subscription: {ref}" if ref else "")
			+ f" — Donation: {get_url()}/app/donation/{d.get('name')}"
		)
	lines += [
		"",
		f"- **Automated thank-you:** {donations[0].get('thank_you_status') or 'pending'}"
		+ (f" ({donations[0].get('thank_you_template')})" if donations[0].get("thank_you_template") else ""),
		f"- **One task per donor per {window_days} days:** this task covers the gifts above.",
	]
	payload = {
		"subject": f"Thank you follow-up: {donor_name} — {amount_label}",
		"description": {"raw": "\n".join(lines)},
		"dueDate": add_days(today(), due_days),
		"_links": {"type": {"href": f"/api/v3/types/{type_id}"}},
	}
	if assignee_id:
		payload["_links"]["assignee"] = {"href": f"/api/v3/users/{assignee_id}"}

	response = requests.post(
		f"{base}/api/v3/projects/{project_id}/work_packages",
		json=payload,
		headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
		timeout=20,
	)
	if response.status_code not in (200, 201):
		raise RuntimeError(
			f"OpenProject create failed: HTTP {response.status_code}: {response.text[:1000]}"
		)
	data = response.json()
	wp_id = cstr(data.get("id") or "")
	if not wp_id:
		raise RuntimeError("OpenProject response did not include a work-package id")
	return {"work_package_id": wp_id, "url": f"{base}/wp/{wp_id}"}


def _mark_hvd_for_donations(donation_names, updates):
	for name in donation_names:
		frappe.db.set_value("Donation", name, updates, update_modified=False)
	frappe.db.commit()


def _link_or_create_hvd_task(contact, donations, cfg):
	"""One OpenProject task for a group of qualifying gifts from one donor."""
	window_days = cint(cfg.get("hvd_per_donor_window_days")) or 30
	donations = sorted(
		donations, key=lambda d: cstr(d.get("donation_date") or "")
	)
	donation_names = [d.get("name") if hasattr(d, "get") else d.name for d in donations]
	_set_required = {"hvd_followup_required": 1, "hvd_op_status": "Pending"}
	_mark_hvd_for_donations(donation_names, _set_required)

	reference_date = donations[0].get("donation_date") or today()
	existing = _find_existing_hvd_task(contact.name, reference_date, window_days)
	if existing:
		_mark_hvd_for_donations(
			donation_names,
			{
				"hvd_followup_required": 1,
				"hvd_op_work_package_id": existing["hvd_op_work_package_id"],
				"hvd_op_url": existing.get("hvd_op_url") or "",
				"hvd_op_synced_at": now_datetime(),
				"hvd_op_status": "Synced",
				"hvd_op_reason": "Linked to existing HVD task",
			},
		)
		return {"status": "linked", "work_package_id": existing["hvd_op_work_package_id"]}

	try:
		result = _submit_hvd_task(contact, donations, cfg)
	except Exception:
		error = frappe.get_traceback()
		frappe.log_error(error, "OpenProject HVD task failed")
		last_error = error.strip().splitlines()[-1][:500]
		_mark_hvd_for_donations(
			donation_names,
			{"hvd_followup_required": 1, "hvd_op_status": "Failed", "hvd_op_reason": last_error},
		)
		return {"status": "Failed", "error": "see Error Log"}

	_mark_hvd_for_donations(
		donation_names,
		{
			"hvd_followup_required": 1,
			"hvd_op_work_package_id": result["work_package_id"],
			"hvd_op_url": result["url"],
			"hvd_op_synced_at": now_datetime(),
			"hvd_op_status": "Synced",
			"hvd_op_reason": "",
		},
	)
	return {"status": "synced", **result}


def maybe_create_hvd_task(donation, cfg=None):
	"""Create/link the OpenProject follow-up task for a qualifying Donation."""
	cfg = cfg or _cfg()
	if not cint(cfg.get("openproject_enabled")):
		return None
	if donation.get("hvd_op_work_package_id"):
		return None
	contact = _contact_doc(donation)
	if not contact:
		return None
	if not _qualifies_hvd(donation, contact, cfg):
		return None
	return _link_or_create_hvd_task(contact, [donation], cfg)


def process_pending_hvd(limit=None):
	if not cint(_cfg().get("openproject_enabled")):
		return 0
	limit = cint(limit) or 200
	rows = frappe.db.sql(
		"""
		select name from `tabDonation`
		where hvd_followup_required = 1
		  and coalesce(hvd_op_work_package_id, '') = ''
		  and (
			hvd_op_status is null
			or hvd_op_status in ('', 'Pending', 'Failed')
		  )
		order by creation asc
		limit %s
		""",
		(limit,),
		as_dict=True,
	)
	processed = 0
	for row in rows:
		try:
			maybe_create_hvd_task(frappe.get_doc("Donation", row["name"]))
			processed += 1
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"HVD sweep failed ({row['name']})")
	return processed


def check_openproject():
	"""Read-only check of the configured OpenProject token (used after provisioning)."""
	_require_system_manager()
	import requests

	cfg = _cfg()
	token = _openproject_token(cfg)
	if not token:
		return {"ok": False, "error": "OpenProject API token is not configured"}
	base = (cfg.get("openproject_url") or "https://project.glia.org").rstrip("/")
	response = requests.get(
		f"{base}/api/v3/users/me",
		headers={"Authorization": f"Bearer {token}"},
		timeout=15,
	)
	if response.status_code != 200:
		return {"ok": False, "status": response.status_code, "error": response.text[:300]}
	data = response.json()
	return {
		"ok": True,
		"id": data.get("id"),
		"name": data.get("name"),
		"admin": data.get("admin", False),
	}


# ---------------------------------------------------------------------------
# Backfill (previous donors since the 2026-11-01 cutoff)
# ---------------------------------------------------------------------------


def _backfill_hvd_candidates(contact, cutoff):
	"""Qualifying gifts dated after cutoff, without an existing OP task."""
	rows = frappe.get_all(
		"Donation",
		filters={
			"contact": contact.name,
			"donation_date": [">=", cutoff],
		},
		fields=[
			"name",
			"donation_type",
			"amount",
			"currency",
			"donation_date",
			"source",
			"campaign",
			"recurring_donation",
			"hvd_op_work_package_id",
		],
		order_by="donation_date asc",
	)
	cfg = _cfg()
	documents = []
	for row in rows:
		if row.get("hvd_op_work_package_id"):
			continue
		doc = frappe.get_doc("Donation", row["name"])
		if _qualifies_hvd(doc, contact, cfg):
			documents.append(doc)
	return documents


def _backfill_hvd_for_contact(contact, cutoff, cfg):
	"""Create/link OpenProject HVD tasks for qualifying post-cutoff gifts of one Contact."""
	if not cint(cfg.get("openproject_enabled")):
		return 0
	candidates = _backfill_hvd_candidates(contact, cutoff)
	if not candidates:
		return 0
	created = 0
	groups = []
	window_days = cint(cfg.get("hvd_per_donor_window_days")) or 30
	for candidate in sorted(candidates, key=lambda d: cstr(d.get("donation_date") or "")):
		placed = False
		for group in groups:
			if abs(
				get_datetime(candidate.get("donation_date")).toordinal()
				- get_datetime(group[0].get("donation_date")).toordinal()
			) <= window_days:
				group.append(candidate)
				placed = True
				break
		if not placed:
			groups.append([candidate])
	for group in groups:
		result = _link_or_create_hvd_task(contact, group, cfg)
		if result.get("status") == "synced":
			created += 1
	return created


@frappe.whitelist()
def backfill(cutoff=None, dry_run=1, limit=None):
	"""Thank previously-unthanked Contacts with gifts on/after the cutoff.

	Default is a dry run. `dry_run=0` sends one thank-you per Contact, marks all
	their unthanked gifts since the cutoff as acknowledged, and creates the
	OpenProject HVD task(s) for qualifying gifts dated after the cutoff.
	"""
	_require_system_manager()
	cfg = _cfg()
	cutoff = cutoff or cfg.get("thank_you_backfill_cutoff") or "2026-11-01"
	dry = bool(cint(dry_run))
	limit = cint(limit)

	contacts = frappe.db.sql(
		"""
		select contact, count(*) as gifts
		from `tabDonation`
		where contact is not null
		  and contact != %s
		  and donation_date >= %s
		  and coalesce(thank_you_sent, 0) = 0
		  and (
			thank_you_status is null
			or thank_you_status in ('', 'Pending', 'Failed')
		  )
		group by contact
		order by contact
		""",
		(BOOST_CONTACT, cutoff),
		as_dict=True,
	)
	total_contacts = len(contacts)
	if limit:
		contacts = contacts[:limit]

	summary = {
		"cutoff": str(cutoff),
		"dry_run": dry,
		"contacts_total": total_contacts,
		"contacts_considered": len(contacts),
		"would_send": 0,
		"sent": 0,
		"skipped": 0,
		"hvd_tasks_created": 0,
		"entries": [],
	}
	for row in contacts:
		contact_name = row["contact"]
		eligible = frappe.get_all(
			"Donation",
			filters={
				"contact": contact_name,
				"donation_date": [">=", cutoff],
				"thank_you_sent": 0,
			},
			fields=["name", "donation_type", "amount", "currency", "donation_date", "source", "campaign", "recurring_donation", "thank_you_status"],
		)
		pending = [
			d
			for d in eligible
			if (d.get("thank_you_status") or "") in ("", "Pending", "Failed")
		]
		if not pending:
			continue

		contact = frappe.get_doc("Contact", contact_name)
		email = None
		reason = None
		if not contact:
			reason = "no contact"
		else:
			email = (contact.get("email_id") or "").strip() or None
			if email:
				reason = _suppression_reason(contact, email)
			else:
				reason = "no email"

		recurring = bool(
			contact
			and (
				contact.get("recurring_status") == "Active"
				or any(d.get("donation_type") == "Recurring" for d in pending)
				or frappe.db.exists(
					"Recurring Donation", {"contact": contact.name, "status": "Active"}
				)
			)
		)
		template_name = (
			cfg.get("thank_you_recurring_template") or RECURRING_TEMPLATE
			if recurring
			else cfg.get("thank_you_one_time_template") or ONE_TIME_TEMPLATE
		)
		entry = {
			"contact": contact_name,
			"gifts": len(pending),
			"email": bool(email),
			"template": template_name,
			"action": "skip" if reason else ("would_send" if dry else "send"),
		}

		if reason:
			entry["reason"] = reason
			summary["skipped"] += 1
			if not dry:
				for d in pending:
					frappe.db.set_value(
						"Donation",
						d["name"],
						{"thank_you_status": "Skipped", "thank_you_reason": reason},
						update_modified=False,
					)
				frappe.db.commit()
				summary["hvd_tasks_created"] += _backfill_hvd_for_contact(contact, cutoff, cfg)
			summary["entries"].append(entry)
			continue

		if not frappe.db.exists("Email Template", template_name):
			entry["action"] = "skip"
			entry["reason"] = f"Email Template not found: {template_name}"
			summary["skipped"] += 1
			if not dry:
				for d in pending:
					frappe.db.set_value(
						"Donation",
						d["name"],
						{
							"thank_you_status": "Failed",
							"thank_you_reason": entry["reason"],
						},
						update_modified=False,
					)
				frappe.db.commit()
				summary["hvd_tasks_created"] += _backfill_hvd_for_contact(contact, cutoff, cfg)
			summary["entries"].append(entry)
			continue

		if dry:
			summary["would_send"] += 1
			summary["entries"].append(entry)
			continue

		try:
			subject, content = render_template(
				template_name, contact, email, recurring=recurring
			)
			_send_now(
				email,
				subject,
				content,
				reference_doctype="Donation",
				reference_name=pending[0]["name"],
			)
			for d in pending:
				frappe.db.set_value(
					"Donation",
					d["name"],
					{
						"thank_you_sent": 1,
						"thank_you_sent_at": now_datetime(),
						"thank_you_template": template_name,
						"thank_you_status": "Sent",
						"thank_you_reason": "",
						"acknowledged": 1,
						"acknowledged_date": today(),
					},
					update_modified=False,
				)
			frappe.db.commit()
			summary["sent"] += 1
			entry["action"] = "sent"
		except Exception:
			trace = frappe.get_traceback()
			frappe.log_error(trace, f"Donor thank-you backfill failed ({contact_name})")
			for d in pending:
				frappe.db.set_value(
					"Donation",
					d["name"],
					{
						"thank_you_status": "Failed",
						"thank_you_reason": trace[:500],
					},
					update_modified=False,
				)
			frappe.db.commit()
			entry["action"] = "failed"
			summary["skipped"] += 1

		# HVD OpenProject tasks for qualifying gifts dated after the cutoff.
		if not dry:
			try:
				summary["hvd_tasks_created"] += _backfill_hvd_for_contact(contact, cutoff, cfg)
			except Exception:
				frappe.log_error(frappe.get_traceback(), f"Backfill HVD task failed ({contact_name})")

		summary["entries"].append(entry)

	summary["entries"] = summary["entries"][:100]
	return summary


# ---------------------------------------------------------------------------
# Preview emails
# ---------------------------------------------------------------------------


@frappe.whitelist()
def send_previews(recipient="tarek@tarek.org"):
	"""Send both thank-you templates to one address (no Donation flags/OP tasks)."""
	_require_system_manager()
	recipient = (recipient or "").strip()
	from frappe.utils import validate_email_address

	validate_email_address(recipient, throw=True)

	contact_name = frappe.db.get_value("Contact Email", {"email_id": recipient}, "parent")
	if not contact_name:
		contact_name = frappe.db.get_value("Contact", {"email_id": recipient}, "name")
	if contact_name:
		contact = frappe.get_doc("Contact", contact_name)
	else:
		contact = frappe._dict(
			name=recipient,
			first_name=recipient.split("@")[0].replace(".", " ").title(),
			last_name="",
			email_id=recipient,
		)

	cfg = _cfg()
	previews = [
		("one-time", cfg.get("thank_you_one_time_template") or ONE_TIME_TEMPLATE, False),
		("recurring", cfg.get("thank_you_recurring_template") or RECURRING_TEMPLATE, True),
	]
	results = []
	for kind, template_name, recurring in previews:
		if not frappe.db.exists("Email Template", template_name):
			results.append(
				{"kind": kind, "template": template_name, "error": "Email Template not found"}
			)
			continue
		subject, content = render_template(
			template_name, contact, recipient, recurring=recurring
		)
		q = _send_now(recipient, subject, content)
		results.append(
			{
				"kind": kind,
				"template": template_name,
				"recipient": recipient,
				"subject": subject,
				"queue": q.name,
				"status": "Sent",
			}
		)
	return results
