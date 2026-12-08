"""What was paid on a plot invoice. Real records, every write rolled back."""

from unittest.mock import patch

import frappe
from erpnext.accounts.utils import update_accounting_ledgers_after_reference_removal
from frappe.desk.form.load import getdoc
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, today

from landms.payment_sync import create_payment_entry_for_sales_order
from landms.utils.invoice_payments import payments_on_invoice


def _no_commit():
	raise AssertionError("a database commit happened inside the test")


def _no_outside_call(*args, **kwargs):
	raise AssertionError("an outside call was attempted inside the test")


def _plot_invoice(contract):
	return frappe.db.get_value("Sales Order", contract.sales_order, "plot_sales_invoice")


def _open_contract():
	"""An ongoing contract that can still take a payment."""
	for name in frappe.get_all(
		"Plot Contract",
		filters={"docstatus": 1, "contract_status": "Ongoing"},
		pluck="name",
		order_by="name desc",
	):
		contract = frappe.get_doc("Plot Contract", name)
		order = frappe.db.get_value(
			"Sales Order", contract.sales_order, ["docstatus", "status"], as_dict=True
		)
		invoice = frappe.db.get_value(
			"Sales Invoice", _plot_invoice(contract), ["docstatus", "outstanding_amount"], as_dict=True
		)
		if (
			order
			and order.docstatus == 1
			and order.status not in ("Closed", "Cancelled", "Completed")
			and invoice
			and invoice.docstatus == 1
			and flt(invoice.outstanding_amount) > 5000
			and frappe.db.get_value("Plot Master", contract.plot, "status") == "Reserved"
			and not frappe.db.exists("Plot Handover", {"contract": name, "docstatus": ["!=", 2]})
		):
			return contract
	return None


def _pay(contract, amount, named_after_reference=True):
	"""Book a payment the way a bank notice does; returns (payment, bank reference)."""
	reference = f"TEST-{frappe.generate_hash(length=10).upper()}"
	payment = create_payment_entry_for_sales_order(
		sales_order_name=contract.sales_order,
		amount=amount,
		payment_date=None,
		bank_account=frappe.db.get_single_value("LandMS Settings", "tcb_bank_account"),
		reference_no=reference,
		name_from_reference=named_after_reference,
	)
	return payment, reference


def _overpay(contract, extra):
	"""Pay all that is owed and some more; returns (payment, what was owed)."""
	owed = flt(frappe.db.get_value("Sales Invoice", _plot_invoice(contract), "outstanding_amount"))
	payment, _reference = _pay(contract, owed + extra)
	return payment, owed


def _free_money_row(payment):
	"""The ledger row that holds what the payment did not apply."""
	return frappe.db.get_value(
		"Payment Ledger Entry",
		{"voucher_no": payment, "against_voucher_type": "Payment Entry", "against_voucher_no": payment},
		"name",
	)


def _listed(contract):
	return payments_on_invoice(_plot_invoice(contract))


def _line(contract, payment):
	return next(row for row in _listed(contract) if row.payment == payment)


def _form(name):
	"""The contract as its form receives it."""
	frappe.response.docs = []
	getdoc("Plot Contract", name)
	return frappe.response.docs[0]


def _ledger_rows(payment, invoice):
	return frappe.get_all(
		"Payment Ledger Entry",
		filters={
			"voucher_no": payment,
			"against_voucher_type": "Sales Invoice",
			"against_voucher_no": invoice,
			"delinked": 0,
		},
		pluck="name",
	)


def _add_ledger_row(like, **changes):
	"""One more ledger row, a copy of a real one with some values changed."""
	row = frappe.copy_doc(frappe.get_doc("Payment Ledger Entry", like))
	row.update(changes)
	row.amount_in_account_currency = row.amount
	row.docstatus = 1
	row.db_insert()


class TestPaymentsOnInvoice(FrappeTestCase):
	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		frappe.db.before_commit.add(_no_commit)
		p = patch("requests.sessions.Session.request", new=_no_outside_call)
		p.start()
		self.addCleanup(p.stop)

	def _contract(self):
		contract = _open_contract()
		if not contract:
			self.skipTest("no ongoing contract that can take a payment on this site")
		return contract

	def test_a_booked_payment_is_listed_with_its_reference_and_amount(self):
		contract = self._contract()
		before = _listed(contract)

		payment, reference = _pay(contract, 1000, named_after_reference=False)

		after = _listed(contract)
		self.assertEqual(len(after), len(before) + 1)
		row = next(r for r in after if r.payment == payment)
		self.assertNotEqual(payment, reference)
		self.assertEqual(row.bank_reference, reference)
		self.assertEqual(flt(row.amount, 2), 1000)
		self.assertEqual(row.posting_date, frappe.db.get_value("Payment Entry", payment, "posting_date"))
		self.assertEqual([r for r in after if r.payment != payment], before)

	def test_a_cancelled_payment_leaves_the_list(self):
		contract = self._contract()
		before = _listed(contract)
		payment, _reference = _pay(contract, 1000)

		frappe.get_doc("Payment Entry", payment).cancel()

		self.assertEqual(_listed(contract), before)

	def test_money_taken_off_the_invoice_leaves_the_list(self):
		contract = self._contract()
		before = _listed(contract)
		payment, _reference = _pay(contract, 1000)

		# what ERPNext's Unreconcile does to the ledger
		update_accounting_ledgers_after_reference_removal("Sales Invoice", _plot_invoice(contract), payment)

		self.assertEqual(_listed(contract), before)

	def test_a_delinked_ledger_row_is_not_counted(self):
		contract = self._contract()
		before = _listed(contract)
		payment, _reference = _pay(contract, 1000)
		for row in _ledger_rows(payment, _plot_invoice(contract)):
			frappe.db.set_value("Payment Ledger Entry", row, "delinked", 1)

		self.assertEqual(_listed(contract), before)

	def test_a_payment_the_ledger_reversed_in_full_is_not_listed(self):
		contract = self._contract()
		before = _listed(contract)
		payment, _reference = _pay(contract, 1000)
		_add_ledger_row(_ledger_rows(payment, _plot_invoice(contract))[0], amount=1000)

		self.assertEqual(_listed(contract), before)

	def test_a_credit_note_or_a_journal_is_not_a_payment(self):
		contract = self._contract()
		payment, _reference = _pay(contract, 1000)
		listed = _listed(contract)
		real = _ledger_rows(payment, _plot_invoice(contract))[0]

		# the rows a credit note and a journal leave on the invoice
		_add_ledger_row(real, voucher_type="Sales Invoice", voucher_no="TEST-CREDIT-NOTE", amount=-500)
		_add_ledger_row(real, voucher_type="Journal Entry", voucher_no=payment, amount=-500)

		self.assertEqual(_listed(contract), listed)

	def test_a_row_against_another_kind_of_document_is_not_counted(self):
		contract = self._contract()
		payment, _reference = _pay(contract, 1000)
		listed = _listed(contract)
		_add_ledger_row(
			_ledger_rows(payment, _plot_invoice(contract))[0], against_voucher_type="Sales Order", amount=-500
		)

		self.assertEqual(_listed(contract), listed)

	def test_two_ledger_rows_of_one_payment_are_one_line(self):
		contract = self._contract()
		payment, _reference = _pay(contract, 1000)
		_add_ledger_row(_ledger_rows(payment, _plot_invoice(contract))[0], amount=-250)

		rows = [r for r in _listed(contract) if r.payment == payment]
		self.assertEqual(len(rows), 1)
		self.assertEqual(flt(rows[0].amount, 2), 1250)

	def test_the_list_is_oldest_first(self):
		contract = self._contract()
		_pay(contract, 1000)
		earlier, _reference = _pay(contract, 1500)
		for row in _ledger_rows(earlier, _plot_invoice(contract)):
			frappe.db.set_value("Payment Ledger Entry", row, "posting_date", "2000-01-01")

		rows = _listed(contract)
		dates = [r.posting_date for r in rows]
		self.assertEqual(rows[0].payment, earlier)
		self.assertEqual(dates, sorted(dates))

	def test_a_payment_taken_in_full_has_nothing_left_over(self):
		contract = self._contract()
		payment, _reference = _pay(contract, 1000)

		row = _line(contract, payment)
		self.assertEqual(flt(row.received, 2), 1000)
		self.assertEqual(flt(row.amount, 2), 1000)
		self.assertEqual(flt(row.not_applied, 2), 0)

	def test_an_overpaid_payment_shows_what_was_taken_and_what_is_left(self):
		contract = self._contract()
		payment, owed = _overpay(contract, 250000)

		row = _line(contract, payment)
		self.assertEqual(flt(row.received, 2), flt(owed + 250000, 2))
		self.assertEqual(flt(row.amount, 2), flt(owed, 2))
		self.assertEqual(flt(row.not_applied, 2), 250000)
		self.assertEqual(
			flt(row.not_applied, 2),
			flt(frappe.db.get_value("Payment Entry", payment, "unallocated_amount"), 2),
		)

	def test_what_is_left_over_belongs_to_its_own_payment(self):
		contract = self._contract()
		first, _reference = _pay(contract, 1000)
		second, _owed = _overpay(contract, 250000)

		self.assertEqual(flt(_line(contract, first).not_applied, 2), 0)
		self.assertEqual(flt(_line(contract, second).not_applied, 2), 250000)

	def test_free_money_a_journal_took_is_no_longer_left_over(self):
		contract = self._contract()
		payment, _owed = _overpay(contract, 250000)

		# the row a refund journal that names the payment leaves in the ledger
		_add_ledger_row(
			_free_money_row(payment), voucher_type="Journal Entry", voucher_no="TEST-REFUND", amount=100000
		)

		self.assertEqual(flt(_line(contract, payment).not_applied, 2), 150000)

	def test_money_kept_on_a_sales_order_counts_as_not_applied(self):
		contract = self._contract()
		payment, _owed = _overpay(contract, 250000)

		# the row ERPNext writes for money a payment keeps as an advance on an order
		_add_ledger_row(_free_money_row(payment), amount=-70000)

		self.assertEqual(flt(_line(contract, payment).not_applied, 2), 320000)

	def test_a_same_named_document_of_another_kind_is_not_counted(self):
		contract = self._contract()
		payment, _owed = _overpay(contract, 250000)

		# names are unique only within one kind of document
		_add_ledger_row(_free_money_row(payment), against_voucher_type="Journal Entry", amount=-70000)

		self.assertEqual(flt(_line(contract, payment).not_applied, 2), 250000)

	def test_a_refund_paid_out_shows_as_a_minus(self):
		contract = self._contract()
		payment, _reference = _pay(contract, 1000)
		invoice = frappe.get_doc("Sales Invoice", _plot_invoice(contract))
		# the row a credit note 300 above the balance leaves, so that ERPNext accepts a refund of 300
		_add_ledger_row(
			_ledger_rows(payment, invoice.name)[0],
			voucher_type="Sales Invoice",
			voucher_no="TEST-CREDIT-NOTE",
			amount=-(flt(invoice.outstanding_amount) + 300),
		)
		frappe.db.set_value("Sales Invoice", invoice.name, "outstanding_amount", -300)

		refund = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Pay",
				"posting_date": today(),
				"company": invoice.company,
				"party_type": "Customer",
				"party": invoice.customer,
				"paid_from": frappe.db.get_single_value("LandMS Settings", "tcb_bank_account"),
				"paid_to": invoice.debit_to,
				"paid_amount": 300,
				"received_amount": 300,
				"reference_no": f"TEST-{frappe.generate_hash(length=10).upper()}",
				"reference_date": today(),
				"references": [
					{
						"reference_doctype": "Sales Invoice",
						"reference_name": invoice.name,
						"allocated_amount": -300,
					}
				],
			}
		).insert(ignore_permissions=True)
		refund.submit()

		row = _line(contract, refund.name)
		self.assertEqual(flt(row.received, 2), -300)
		self.assertEqual(flt(row.amount, 2), -300)
		self.assertEqual(flt(row.not_applied, 2), 0)

	def test_a_delinked_free_money_row_is_not_counted(self):
		contract = self._contract()
		payment, owed = _overpay(contract, 250000)
		frappe.db.set_value("Payment Ledger Entry", _free_money_row(payment), "delinked", 1)

		row = _line(contract, payment)
		self.assertEqual(flt(row.not_applied, 2), 0)
		self.assertEqual(flt(row.amount, 2), flt(owed, 2))

	def test_no_invoice_or_an_unknown_one_lists_nothing(self):
		self.assertEqual(payments_on_invoice(None), [])
		self.assertEqual(payments_on_invoice(""), [])
		self.assertEqual(payments_on_invoice("NO-SUCH-INVOICE"), [])

	def test_the_contract_form_carries_the_list(self):
		contract = self._contract()
		_pay(contract, 1000)
		listed = _listed(contract)

		self.assertTrue(listed)
		self.assertEqual(_form(contract.name).get("__onload").payments, listed)

	def test_the_contract_reads_its_own_invoice_when_the_order_names_none(self):
		contract = self._contract()
		if contract.booking_fee_invoice != _plot_invoice(contract):
			self.skipTest("this contract does not name the order's plot invoice")
		_pay(contract, 1000)
		listed = _listed(contract)
		frappe.db.set_value("Sales Order", contract.sales_order, "plot_sales_invoice", None)

		self.assertEqual(_form(contract.name).get("__onload").payments, listed)

	def test_the_contract_reads_the_invoice_its_order_names(self):
		contract = self._contract()
		_pay(contract, 1000)
		listed = _listed(contract)
		frappe.db.set_value("Plot Contract", contract.name, "booking_fee_invoice", None)

		self.assertEqual(_form(contract.name).get("__onload").payments, listed)

	def test_the_form_still_opens_when_the_contract_has_no_order(self):
		contract = self._contract()
		for order in (None, "NO-SUCH-ORDER"):
			frappe.db.set_value(
				"Plot Contract", contract.name, {"sales_order": order, "booking_fee_invoice": None}
			)

			self.assertEqual(_form(contract.name).get("__onload").payments, [])

	def test_a_reader_of_the_contract_sees_its_payments(self):
		contract = self._contract()
		payment, _reference = _pay(contract, 1000)
		reader = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"reader-{frappe.generate_hash(length=8)}@example.com",
				"first_name": "Contract Reader",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales User"}],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(reader.name)
		if frappe.has_permission("Payment Entry", "read"):
			self.skipTest("on this site a Sales User may read payments anyway")

		self.assertIn(payment, [r.payment for r in _form(contract.name).get("__onload").payments])
