from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import nowdate

from india_banking.overrides.payment_order import CustomPaymentOrder


def _order(name, *references, order_type="Journal Entry"):
	"""A stand-in with the only two things the link code reads."""
	return frappe._dict(
		name=name,
		payment_order_type=order_type,
		references=[
			frappe._dict(reference_doctype=doctype, reference_name=ref_name)
			for doctype, ref_name in references
		],
	)


class TestJournalEntryLink(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		company = frappe.db.get_value("Company", {}, "name", order_by="creation")
		accounts = frappe.get_all(
			"Account",
			filters={
				"company": company,
				"is_group": 0,
				"root_type": "Asset",
				"account_type": ["not in", ["Receivable", "Payable"]],
			},
			pluck="name",
			limit=2,
		)
		if len(accounts) < 2:
			raise frappe.DoesNotExistError(
				"Need two asset accounts to build a Journal Entry"
			)
		cls.company, cls.accounts = company, accounts
		cls.created = []

	@classmethod
	def tearDownClass(cls):
		for name in cls.created:
			frappe.delete_doc("Journal Entry", name, force=True)
		frappe.db.commit()
		super().tearDownClass()

	def _journal_entry(self):
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": nowdate(),
				"voucher_type": "Journal Entry",
				"accounts": [
					{"account": self.accounts[0], "debit_in_account_currency": 1},
					{"account": self.accounts[1], "credit_in_account_currency": 1},
				],
			}
		).insert()
		self.created.append(doc.name)
		return doc.name

	def _link(self, journal_entry):
		return frappe.db.get_value("Journal Entry", journal_entry, "payment_order")

	def test_submit_writes_the_order_on_each_journal_entry(self):
		first, second = self._journal_entry(), self._journal_entry()
		order = _order("PMO-A", ("Journal Entry", first), ("Journal Entry", second))

		CustomPaymentOrder.update_journal_entry_link(order)

		self.assertEqual(self._link(first), "PMO-A")
		self.assertEqual(self._link(second), "PMO-A")

	def test_a_journal_entry_on_two_reference_rows_is_written_once(self):
		journal_entry = self._journal_entry()
		order = _order(
			"PMO-B", ("Journal Entry", journal_entry), ("Journal Entry", journal_entry)
		)

		with mock.patch.object(frappe.db, "set_value") as set_value:
			CustomPaymentOrder.update_journal_entry_link(order)

		self.assertEqual(set_value.call_count, 1)

	def test_rows_that_are_not_journal_entries_are_left_alone(self):
		journal_entry = self._journal_entry()
		order = _order("PMO-C", ("Payment Entry", journal_entry), ("Journal Entry", ""))

		CustomPaymentOrder.update_journal_entry_link(order)

		self.assertFalse(self._link(journal_entry))

	def test_cancel_clears_only_its_own_link(self):
		mine, taken = self._journal_entry(), self._journal_entry()
		CustomPaymentOrder.update_journal_entry_link(
			_order("PMO-D", ("Journal Entry", mine))
		)
		CustomPaymentOrder.update_journal_entry_link(
			_order("PMO-OTHER", ("Journal Entry", taken))
		)

		order = _order("PMO-D", ("Journal Entry", mine), ("Journal Entry", taken))
		CustomPaymentOrder.update_journal_entry_link(order, cancel=True)

		self.assertFalse(self._link(mine))
		self.assertEqual(self._link(taken), "PMO-OTHER")

	def test_cancel_leaves_a_link_another_order_takes_just_before_the_write(self):
		journal_entry = self._journal_entry()
		CustomPaymentOrder.update_journal_entry_link(
			_order("PMO-G", ("Journal Entry", journal_entry))
		)
		real_set_value = frappe.db.set_value

		def another_order_submits_first(doctype, name, *args, **kwargs):
			# PMO-H lands after PMO-G has decided to clear, before its write runs.
			frappe.db.sql(
				"update `tabJournal Entry` set payment_order = %s where name = %s",
				("PMO-H", journal_entry),
			)
			return real_set_value(doctype, name, *args, **kwargs)

		with mock.patch.object(
			frappe.db, "set_value", side_effect=another_order_submits_first
		):
			CustomPaymentOrder.update_journal_entry_link(
				_order("PMO-G", ("Journal Entry", journal_entry)), cancel=True
			)

		self.assertEqual(self._link(journal_entry), "PMO-H")

	def test_submit_and_cancel_through_the_status_update_set_and_clear_the_link(self):
		journal_entry = self._journal_entry()
		row = frappe.db.get_value(
			"Journal Entry Account", {"parent": journal_entry}, "name"
		)
		order = frappe._dict(
			name="PMO-I",
			payment_order_type="Journal Entry",
			references=[
				frappe._dict(
					reference_doctype="Journal Entry",
					reference_name=journal_entry,
					journal_entry_account=row,
				)
			],
		)
		order.db_set = mock.Mock()
		order.update_journal_entry_link = lambda cancel=False: (
			CustomPaymentOrder.update_journal_entry_link(order, cancel)
		)

		CustomPaymentOrder.update_payment_status(order)
		self.assertEqual(self._link(journal_entry), "PMO-I")
		self.assertEqual(
			frappe.db.get_value("Journal Entry Account", row, "payment_status"),
			"Payment Ordered",
		)

		CustomPaymentOrder.update_payment_status(order, cancel=True)
		self.assertFalse(self._link(journal_entry))
		self.assertEqual(
			frappe.db.get_value("Journal Entry Account", row, "payment_status"),
			"Initiated",
		)

	def test_the_write_does_not_change_the_journal_entry_modified_time(self):
		journal_entry = self._journal_entry()
		before = frappe.db.get_value("Journal Entry", journal_entry, "modified")

		CustomPaymentOrder.update_journal_entry_link(
			_order("PMO-E", ("Journal Entry", journal_entry))
		)

		self.assertEqual(
			frappe.db.get_value("Journal Entry", journal_entry, "modified"), before
		)

	def test_the_status_update_sets_the_link_for_journal_entry_orders_only(self):
		for order_type, expected_calls in (("Journal Entry", 1), ("Payment Entry", 0)):
			order = _order("PMO-F", order_type=order_type)
			order.db_set = mock.Mock()
			order.update_journal_entry_link = mock.Mock()

			with mock.patch.object(frappe.db, "set_value"):
				CustomPaymentOrder.update_payment_status(order, cancel=True)

			self.assertEqual(
				order.update_journal_entry_link.call_count, expected_calls, order_type
			)
			if expected_calls:
				order.update_journal_entry_link.assert_called_once_with(True)
