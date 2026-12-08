"""What was paid on a sales invoice, read from the payment ledger."""

import frappe
from frappe.query_builder import Case, Order
from frappe.query_builder.functions import Max, Min, Sum


def payments_on_invoice(invoice):
	"""Each Payment Entry the ledger holds on an invoice, oldest first."""
	if not invoice:
		return []

	ple = frappe.qb.DocType("Payment Ledger Entry")
	payment = frappe.qb.DocType("Payment Entry")
	# money paid out to the customer, a refund, is a minus
	received = (
		Case()
		.when(payment.payment_type == "Pay", payment.base_received_amount * -1)
		.else_(payment.base_paid_amount)
	)
	rows = (
		frappe.qb.from_(ple)
		.inner_join(payment)
		.on(payment.name == ple.voucher_no)
		.select(
			ple.voucher_no.as_("payment"),
			Min(ple.posting_date).as_("posting_date"),
			Max(payment.reference_no).as_("bank_reference"),
			Max(received).as_("received"),
			# a receipt lowers what the customer owes, so the ledger holds it as a minus
			(Sum(ple.amount) * -1).as_("amount"),
		)
		# a credit note or a journal on the invoice is not listed as a payment
		.where(ple.voucher_type == "Payment Entry")
		.where(ple.against_voucher_type == "Sales Invoice")
		.where(ple.against_voucher_no == invoice)
		# a cancelled payment's rows stay in the ledger, marked delinked
		.where(ple.delinked == 0)
		.groupby(ple.voucher_no)
		# with an immutable ledger a cancel adds an opposite row instead
		.having(Sum(ple.amount) != 0)
		.orderby(Min(ple.posting_date), order=Order.asc)
		.orderby(ple.voucher_no, order=Order.asc)
		.run(as_dict=True)
	)

	free = _not_applied([row.payment for row in rows])
	for row in rows:
		row.not_applied = free.get(row.payment, 0)
	return rows


def _not_applied(payments):
	"""The money each payment holds on no invoice: free, or kept as an advance on an order."""
	if not payments:
		return {}

	ple = frappe.qb.DocType("Payment Ledger Entry")
	rows = (
		frappe.qb.from_(ple)
		.select(ple.against_voucher_no.as_("payment"), (Sum(ple.amount) * -1).as_("not_applied"))
		# the ledger holds such money against the payment itself
		.where(ple.against_voucher_type == "Payment Entry")
		.where(ple.against_voucher_no.isin(payments))
		.where(ple.delinked == 0)
		.groupby(ple.against_voucher_no)
		.run(as_dict=True)
	)
	return {row.payment: row.not_applied for row in rows}
