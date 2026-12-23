"""Thank-you/HVD automation helpers (no emails are sent by these tests)."""

import unittest
from unittest.mock import patch

import frappe

from glia_donations import thank_you


class TestThankYouTemplates(unittest.TestCase):
	def test_templates_render_with_contact_context(self):
		contact = frappe._dict(
			name="Test Contact",
			first_name="Sam",
			last_name="Tester",
			email_id="sam@example.org",
		)
		for template, recurring in (
			(thank_you.ONE_TIME_TEMPLATE, False),
			(thank_you.RECURRING_TEMPLATE, True),
		):
			if not frappe.db.exists("Email Template", template):
				continue
			subject, content = thank_you.render_template(
				template, contact, contact.email_id, recurring=recurring
			)
			self.assertIn("Sam", content)
			self.assertNotIn(thank_you.UNSUBSCRIBE_MARKER, content)
			self.assertTrue(subject)

	def test_one_time_and_recurring_templates_are_named(self):
		self.assertIn("one time donation", thank_you.ONE_TIME_TEMPLATE.lower())
		self.assertIn("recurring giving", thank_you.RECURRING_TEMPLATE.lower())


class TestSuppression(unittest.TestCase):
	def test_campaign_level_unsubscribe_is_ignored(self):
		contact = frappe._dict(unsubscribed=0, contact_frequency="")
		rows = [
			frappe._dict(
				reference_doctype="Email Campaign",
				reference_name="campaign-1",
				global_unsubscribe=0,
			),
			frappe._dict(
				reference_doctype="Email Group",
				reference_name="group-1",
				global_unsubscribe=0,
			),
		]
		with patch.object(thank_you.frappe, "get_all", return_value=rows):
			self.assertIsNone(thank_you._suppression_reason(contact, "sam@example.org"))

	def test_global_unsubscribe_blocks(self):
		contact = frappe._dict(unsubscribed=0, contact_frequency="")
		rows = [frappe._dict(reference_doctype="Email Campaign", global_unsubscribe=1)]
		with patch.object(thank_you.frappe, "get_all", return_value=rows):
			self.assertEqual(
				thank_you._suppression_reason(contact, "sam@example.org"),
				"global unsubscribe",
			)

	def test_contact_unsubscribed_blocks(self):
		contact = frappe._dict(unsubscribed=1, contact_frequency="")
		self.assertEqual(
			thank_you._suppression_reason(contact, "sam@example.org"),
			"contact unsubscribed",
		)


class TestTemplateSelection(unittest.TestCase):
	def test_later_recurring_charge_is_not_thanked_again(self):
		cfg = frappe._dict(
			thank_you_recurring_template="Recurring Giving - Monthly Donor",
			thank_you_one_time_template="Thank you - one time donation auto-reply",
		)
		donation = frappe._dict(donation_type="Recurring", name="D1", contact="C1")
		with patch.object(thank_you, "_is_first_recurring", return_value=False):
			template, kind = thank_you._choose_template_live(donation, cfg)
		self.assertIsNone(template)
		self.assertEqual(kind, "later recurring charge")

	def test_one_time_gift_uses_one_time_template(self):
		cfg = frappe._dict(
			thank_you_recurring_template="Recurring Giving - Monthly Donor",
			thank_you_one_time_template="Thank you - one time donation auto-reply",
		)
		donation = frappe._dict(donation_type="One-time", name="D2", contact="C1")
		template, kind = thank_you._choose_template_live(donation, cfg)
		self.assertEqual(template, "Thank you - one time donation auto-reply")
		self.assertEqual(kind, "one-time")


class TestHVDQualification(unittest.TestCase):
	def test_amount_at_threshold_qualifies(self):
		donation = frappe._dict(amount=1000, currency="CAD", donation_date="2026-12-01")
		contact = frappe._dict(is_major_donor=0, major_donor_override=0, lifetime_cad=0)
		cfg = frappe._dict(hvd_threshold=1000)
		with patch.object(thank_you, "_amount_cad", return_value=1000.0):
			self.assertTrue(thank_you._qualifies_hvd(donation, contact, cfg))

	def test_below_threshold_does_not_qualify(self):
		donation = frappe._dict(amount=500, currency="CAD", donation_date="2026-12-01")
		contact = frappe._dict(
			is_major_donor=0, major_donor_override=0, lifetime_cad=500
		)
		cfg = frappe._dict(hvd_threshold=1000)
		with patch.object(thank_you, "_amount_cad", return_value=500.0):
			self.assertFalse(thank_you._qualifies_hvd(donation, contact, cfg))

	def test_major_donor_flag_qualifies(self):
		donation = frappe._dict(amount=50, currency="CAD", donation_date="2026-12-01")
		contact = frappe._dict(is_major_donor=1, major_donor_override=0, lifetime_cad=50)
		cfg = frappe._dict(hvd_threshold=1000)
		with patch.object(thank_you, "_amount_cad", return_value=50.0):
			self.assertTrue(thank_you._qualifies_hvd(donation, contact, cfg))
