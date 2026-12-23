app_name = "glia_donations"
app_title = "Glia Donations"
app_publisher = "Glia"
app_description = "Recurring donations for glia.org — Stripe Billing subscriptions that write Donation records"
app_email = "info@glia.org"
app_license = "MIT"

required_apps = ["payments"]

after_install = "glia_donations.install.after_install"

# One-off donations bought in the shop become Donation records when the money
# lands (Payment Entry), so the donor CRM keeps receiving gifts after cutover.
doc_events = {
	"Payment Entry": {
		"on_submit": "glia_donations.donation_from_sales.on_payment_entry_submit",
	},
	# Thank-you automation for every Donation, from every source. The hook only
	# enqueues; it is a no-op until Donation Settings enables it and the
	# activation timestamp has passed.
	"Donation": {
		"after_insert": "glia_donations.thank_you.on_donation_insert",
	},
}

# Sweep for donations the insert hook missed or failed to process. No-op unless
# thank-you automation is enabled with an activation timestamp.
scheduler_events = {
	"cron": {
		"*/15 * * * *": ["glia_donations.thank_you.process_pending"],
	}
}

# Keep the Donation doctype (a DB-level custom doctype) adjusted on every migrate,
# because a restore or a fresh site may not carry the custom fields.
after_migrate = ["glia_donations.install.after_install"]
