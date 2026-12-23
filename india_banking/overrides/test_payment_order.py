from unittest import mock

import frappe
from frappe.desk.notifications import get_open_count
from frappe.tests.utils import FrappeTestCase
from frappe.utils import nowdate

from india_banking.overrides.journal_entry import make_payment_order
from india_banking.overrides.payment_order import get_party_summary
from india_banking.patches.v15_0 import set_journal_entry_on_payment_order_references


class TestPaymentOrderConnections(FrappeTestCase):
	"""Connections between a Payment Order and the Journal Entries it pays.

	Each test submits real Bank Entries and real Journal Entry orders. The orders'
	own code commits, so commits are stubbed out and everything rolls back.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		party_account = frappe.qb.DocType("Bank Account")
		company_account = frappe.get_all(
			"Bank Account",
			filters={"is_company_account": 1, "disabled": 0, "account": ["is", "set"]},
			fields=["name", "company", "account"],
			limit=1,
		)
		supplier_account = (
			frappe.qb.from_(party_account)
			.select(party_account.name, party_account.party)
			.where(
				(party_account.party_type == "Supplier")
				& (party_account.is_default == 1)
				& (party_account.disabled == 0)
				& (party_account.currency == "INR")
				& (party_account.workflow_state == "Approved")
			)
			.limit(1)
		).run(as_dict=True)
		if not company_account or not supplier_account:
			raise frappe.DoesNotExistError(
				"Need a company Bank Account and an approved default supplier Bank Account"
			)
		cls.company_bank_account = company_account[0].name
		cls.company = company_account[0].company
		cls.bank_gl_account = company_account[0].account
		cls.supplier = supplier_account[0].party
		cls.payable = frappe.get_cached_value(
			"Company", cls.company, "default_payable_account"
		)

	def setUp(self):
		patcher = mock.patch.object(frappe.db, "commit")
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.db.rollback()

	def _bank_entry(self, *amounts):
		"""A submitted Bank Entry with one supplier row per amount."""
		rows = [
			{
				"account": self.payable,
				"party_type": "Supplier",
				"party": self.supplier,
				"debit_in_account_currency": amount,
			}
			for amount in amounts
		]
		rows.append(
			{
				"account": self.bank_gl_account,
				"credit_in_account_currency": sum(amounts),
			}
		)
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"voucher_type": "Bank Entry",
				"company": self.company,
				"posting_date": nowdate(),
				"cheque_no": "TEST-CONNECTIONS",
				"cheque_date": nowdate(),
				"accounts": rows,
			}
		).insert()
		doc.submit()
		return doc.name

	def _order(self, journal_entry, keep_rows=None, submit=True):
		"""A Journal Entry order built the way the form builds it.

		keep_rows picks which of the not yet ordered rows go on this order, which is
		how one Journal Entry ends up split across two orders.
		"""
		order = make_payment_order(journal_entry)
		order.company_bank_account = self.company_bank_account
		order.posting_date = nowdate()
		order.summarise_payment_based_on = "Voucher"
		if keep_rows is not None:
			order.references = [
				row for i, row in enumerate(order.references) if i in keep_rows
			]
		for row in get_party_summary(
			references=frappe.as_json([row.as_dict() for row in order.references]),
			company_bank_account=self.company_bank_account,
			summarise_payment_based_on="Voucher",
		):
			order.append("summary", row)
		order.insert()
		if submit:
			order.submit()
		return order

	def _open_count(self, doctype, name):
		"""The counts the form's Connections panel asks for."""
		frappe.clear_cache(doctype=doctype)
		try:
			return get_open_count(doctype, name)["count"]
		finally:
			# get_open_count sets a 1 s statement limit for the rest of the request;
			# in a test that would carry into the next cancel.
			frappe.db.set_execution_timeout(0)

	def _orders_shown_on(self, journal_entry):
		count = self._open_count("Journal Entry", journal_entry)["external_links_found"]
		found = next(d for d in count if d["doctype"] == "Payment Order")
		listed = frappe.get_all(
			"Payment Order",
			filters={"journal_entry": journal_entry},
			pluck="name",
			distinct=True,
		)
		return found["count"], sorted(listed)

	def _journal_entries_shown_on(self, order):
		count = self._open_count("Payment Order", order)["internal_links_found"]
		found = [d for d in count if d["doctype"] == "Journal Entry"]
		return found[0]["names"] if found else []

	def test_an_order_lists_every_journal_entry_it_pays(self):
		first, second = self._bank_entry(1000), self._bank_entry(2000)
		order = make_payment_order(first)
		order = make_payment_order(second, target_doc=order)
		order.company_bank_account = self.company_bank_account
		order.summarise_payment_based_on = "Voucher"
		for row in get_party_summary(
			references=frappe.as_json([row.as_dict() for row in order.references]),
			company_bank_account=self.company_bank_account,
			summarise_payment_based_on="Voucher",
		):
			order.append("summary", row)
		order.insert()
		order.submit()

		self.assertEqual(
			sorted(self._journal_entries_shown_on(order.name)), sorted([first, second])
		)
		self.assertEqual(self._orders_shown_on(first), (1, [order.name]))
		self.assertEqual(self._orders_shown_on(second), (1, [order.name]))

	def test_a_split_journal_entry_shows_both_submitted_orders(self):
		journal_entry = self._bank_entry(1000, 2000)
		first = self._order(journal_entry, keep_rows=[0])
		# The second order only offers the row the first did not take.
		second = self._order(journal_entry)
		self.assertEqual(len(second.references), 1)

		self.assertEqual(
			self._orders_shown_on(journal_entry), (2, sorted([first.name, second.name]))
		)
		self.assertEqual(self._journal_entries_shown_on(first.name), [journal_entry])
		self.assertEqual(self._journal_entries_shown_on(second.name), [journal_entry])

	def test_cancelling_one_order_leaves_the_other_order_listed(self):
		journal_entry = self._bank_entry(1000, 2000)
		first = self._order(journal_entry, keep_rows=[0])
		second = self._order(journal_entry)

		first.reload()
		first.cancel()

		# The cancelled order stays listed as history; the live one is not lost.
		self.assertEqual(
			self._orders_shown_on(journal_entry), (2, sorted([first.name, second.name]))
		)
		self.assertEqual(
			frappe.db.get_value("Payment Order", second.name, "docstatus"), 1
		)
		self.assertEqual(self._journal_entries_shown_on(second.name), [journal_entry])
		self.assertEqual(
			frappe.db.get_value(
				"Journal Entry Account",
				first.references[0].journal_entry_account,
				"payment_status",
			),
			"Initiated",
		)

	def test_cancelling_an_order_leaves_the_journal_entry_submitted(self):
		journal_entry = self._bank_entry(1000)
		order = self._order(journal_entry)

		order.reload()
		order.cancel()

		self.assertEqual(
			frappe.db.get_value("Payment Order", order.name, "docstatus"), 2
		)
		self.assertEqual(
			frappe.db.get_value("Journal Entry", journal_entry, "docstatus"), 1
		)

	def test_a_journal_entry_with_a_submitted_order_cannot_be_cancelled(self):
		journal_entry = self._bank_entry(1000)
		self._order(journal_entry)

		with self.assertRaises(frappe.LinkExistsError):
			frappe.get_doc("Journal Entry", journal_entry).cancel()

	def test_the_order_writes_nothing_on_the_journal_entry(self):
		journal_entry = self._bank_entry(1000)
		before = frappe.db.get_value(
			"Journal Entry", journal_entry, ["payment_order", "modified"]
		)

		self._order(journal_entry).cancel()

		self.assertEqual(
			frappe.db.get_value(
				"Journal Entry", journal_entry, ["payment_order", "modified"]
			),
			before,
		)

	def test_only_journal_entry_rows_get_the_field(self):
		journal_entry = self._bank_entry(1000)
		order = self._order(journal_entry, submit=False)
		order.append(
			"references",
			{
				**order.references[0].as_dict(),
				"name": None,
				"reference_doctype": "Payment Entry",
			},
		)
		order.set_journal_entry_on_references()

		self.assertEqual(
			[row.journal_entry for row in order.references], [journal_entry, None]
		)

	def test_the_patch_fills_old_orders_and_only_journal_entry_rows(self):
		journal_entry = self._bank_entry(1000)
		order = self._order(journal_entry)
		reference = order.references[0].name
		# What an order submitted before this change looks like.
		frappe.db.set_value("Payment Order Reference", reference, "journal_entry", None)
		self.assertEqual(self._orders_shown_on(journal_entry), (0, []))
		other_rows = frappe.get_all(
			"Payment Order Reference",
			filters={
				"reference_doctype": ["!=", "Journal Entry"],
				"journal_entry": ["is", "set"],
			},
			pluck="name",
		)

		set_journal_entry_on_payment_order_references.execute()

		self.assertEqual(
			frappe.db.get_value("Payment Order Reference", reference, "journal_entry"),
			journal_entry,
		)
		self.assertEqual(self._orders_shown_on(journal_entry), (1, [order.name]))
		self.assertEqual(
			frappe.get_all(
				"Payment Order Reference",
				filters={
					"reference_doctype": ["!=", "Journal Entry"],
					"journal_entry": ["is", "set"],
				},
				pluck="name",
			),
			other_rows,
		)

	def test_payment_entry_and_bank_transaction_connections_are_kept(self):
		frappe.clear_cache(doctype="Payment Order")
		order_data = frappe.get_meta("Payment Order").get_dashboard_data()
		self.assertEqual(order_data.fieldname, "payment_order")
		self.assertIn("Payment Entry", order_data.transactions[0]["items"])

		journal_data = frappe.get_meta("Journal Entry").get_dashboard_data()
		self.assertEqual(
			journal_data.internal_links["Bank Transaction"],
			["payment_entries", "payment_entry"],
		)
		self.assertEqual(journal_data.fieldname, "payment_entry")
