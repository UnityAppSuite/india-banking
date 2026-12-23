import frappe

from india_banking.install import create_payment_order_custom_fields


def execute():
	"""Copy reference_name into the new journal_entry field on existing Journal Entry rows,
	so orders made before the field existed show under Connections too.

	The value is already on the same row. Only Journal Entry rows are touched, and
	modified is left alone.
	"""
	create_payment_order_custom_fields()

	reference = frappe.qb.DocType("Payment Order Reference")
	(
		frappe.qb.update(reference)
		.set(reference.journal_entry, reference.reference_name)
		.where(
			(reference.parenttype == "Payment Order")
			& (reference.reference_doctype == "Journal Entry")
			& (reference.reference_name.isnotnull())
			& (reference.journal_entry.isnull())
		)
	).run()
