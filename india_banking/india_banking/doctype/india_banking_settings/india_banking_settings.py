# Copyright (c) 2024, Aerele Technologies Private Limited and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class IndiaBankingSettings(Document):
	def validate(self):
		self.enable_or_disable_workflow_to_bank_account()
		self.enable_payment_entry_reposting()
		if not self.notify_party:
			self.payment_notification = []

	def enable_or_disable_workflow_to_bank_account(self):
		"""Enable or disable workflow to bank account based on settings."""
		if frappe.db.exists("Workflow", "Bank Account Approval"):
			frappe.set_value(
				"Workflow",
				"Bank Account Approval",
				"is_active",
				self.activate_workflow_on_bank_account,
			)

	def enable_payment_entry_reposting(self):
		if self.update_posting_date_as_payment_date:
			doc = frappe.get_single("Accounts Settings")
			if "Payment Entry" not in [d.document_type for d in doc.repost_allowed_types]:
				doc.append("repost_allowed_types", {"document_type": "Payment Entry"})
				doc.save()
