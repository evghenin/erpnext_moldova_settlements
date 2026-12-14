# Copyright (c) 2026, Evgheni Nemerenco and contributors
# For license information, please see license.txt

"""Load a supplier file into a register and post or match its documents."""

import frappe
from frappe import _
from frappe.model.naming import set_new_name
from frappe.utils import add_days, cint, flt, formatdate, get_datetime, getdate

from erpnext_moldova_settlements.moldova_settlements.parsers.register_file import (
	CARD_FEE_DESCRIPTION,
	AmountMismatch,
	RegisterFileError,
	SettledMonthReport,
	UnreadableDate,
	UnreadableTime,
	parse_register_file,
)

INVOICE_FEE_SOURCES = ("NovaPay", "MegaMega")
MAIB_SOURCES = ("MAIB POS", "MAIB Ecomm")
PAYOUT_LOOKAHEAD_DAYS = 10
MONEY_FIELDS = (
	"payment_amount",
	"fee_amount",
	"net_amount",
	"cash_amount",
	"reversal_amount",
	"reversal_cash_amount",
	"reversed_fee",
	"instant_discount",
)
REFERENCE_FIELD = "referinta_tranzactiei"


def read_source_file(doc):
	if doc.payments or not doc.source_file:
		return
	path, filename = _attached_file(doc.source_file)
	try:
		parsed = parse_register_file(path, filename)
	except SettledMonthReport:
		frappe.throw(_("The monthly settled report does not create a register."))
	except AmountMismatch as exc:
		frappe.throw(
			_(
				"File amounts do not match on row {0}: payment {1}, fee {2}, net {3}."
			).format(exc.label, exc.payment, exc.fee, exc.net)
		)
	except UnreadableDate as exc:
		frappe.throw(_("Cannot read the date {0}.").format(exc.text))
	except UnreadableTime as exc:
		frappe.throw(_("Cannot read the transaction time {0}.").format(exc.text))
	except RegisterFileError as exc:
		frappe.throw(_(str(exc)))

	_reject_duplicate_register(parsed["register_number"])
	doc.source = parsed["source"]
	doc.register_number = parsed["register_number"]
	doc.posting_date = parsed["posting_date"]
	if parsed.get("currency"):
		doc.currency = parsed["currency"]
	if not doc.company:
		doc.company = _only_company(parsed["source"])
	for row in parsed["payments"]:
		values = {}
		for key, value in row.items():
			if value in (None, ""):
				continue
			values[key] = str(value) if key in MONEY_FIELDS else value
		doc.append("payments", values)
	copy_source_settings(doc)


def validate_register(doc):
	_keep_submitted_payment_rows(doc)
	if not doc.payments:
		frappe.throw(_("Attach the supplier file before saving."))
	if not doc.company:
		frappe.throw(_("Select a company for {0}.").format(doc.source))
	if not doc.currency:
		doc.currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if not doc.currency:
		frappe.throw(_("Set the company."))
	copy_source_settings(doc)
	_validate_accounts(doc)
	_validate_payment_links(doc)
	_validate_fee_invoices(doc)
	_validate_external_numbers(doc)
	sync_groups(doc)
	_adopt_ecomm_links(doc)
	_validate_debits(doc)
	for table in ("payments", "fees", "fee_debits", "deposits"):
		for row in doc.get(table):
			row.currency = doc.currency
	_set_totals(doc)
	_apply_row_customers(doc)
	_copy_reconciled_vouchers(doc)
	_set_bullets(doc)
	if doc.docstatus == 1:
		doc.status = "Reconciled" if register_is_reconciled(doc) else "Unreconciled"
	_link_fee_payments(doc)
	sync_reference_rows(doc)


def _keep_submitted_payment_rows(doc):
	if doc.docstatus != 1:
		return
	previous = doc.get_doc_before_save()
	if not previous or previous.docstatus != 1:
		return
	before = {row.name for row in previous.payments}
	after = {row.name for row in doc.payments}
	if before != after:
		frappe.throw(_("Payment rows cannot be added or removed after the register is submitted."))


def refresh_submitted_register(doc):
	if not doc.flags.get("skip_fee_invoice_payment"):
		_pay_fee_invoices(doc)
	_copy_reconciled_vouchers(doc)
	_set_bullets(doc)
	doc.status = "Reconciled" if register_is_reconciled(doc) else "Unreconciled"
	_link_fee_payments(doc)
	sync_reference_rows(doc)


def before_submit_register(doc):
	if doc.source == "MAIB Ecomm":
		_create_fee_entries(doc)
	_pay_fee_invoices(doc)
	_copy_reconciled_vouchers(doc)
	doc.status = "Reconciled" if register_is_reconciled(doc) else "Unreconciled"
	_set_bullets(doc)
	sync_reference_rows(doc)


def before_cancel_register(doc):
	doc.ignore_linked_doctypes = ("Journal Entry", "Payment Entry")
	_block_adopted_documents(doc)
	for row in doc.payments:
		if row.payment_created and row.payment_entry:
			_cancel_linked("Payment Entry", row.payment_entry)
		row.payment_entry = None
		row.sales_invoice = None
		row.payment_created = 0
	for row in doc.fees:
		if row.journal_created and row.journal_entry:
			_cancel_linked("Journal Entry", row.journal_entry)
		row.journal_entry = None
		row.journal_created = 0
	for row in doc.fee_debits:
		row.journal_entry = None
	for row in doc.deposits:
		row.payment_entry = None
		row.journal_entry = None
	sync_reference_rows(doc)


def refresh_registers_for_bank_transaction(bt, method=None):
	parents = set()
	for child in ("Settlement Register Fee Debit", "Settlement Register Deposit"):
		parents.update(frappe.get_all(child, filters={"bank_transaction": bt.name}, pluck="parent"))
	for name in parents:
		if frappe.db.get_value("Settlement Register", name, "docstatus") != 1:
			continue
		doc = frappe.get_doc("Settlement Register", name)
		for row in doc.deposits:
			if row.bank_transaction != bt.name:
				continue
			previous = (row.payment_entry, row.journal_entry)
			_copy_deposit_voucher(row)
			if (row.payment_entry, row.journal_entry) != previous:
				row.db_update()
		for row in doc.fee_debits:
			if row.bank_transaction != bt.name or row.journal_entry:
				continue
			journal_entry = _single_reconciled_journal_entry(bt.name)
			if not journal_entry:
				continue
			row.journal_entry = journal_entry
			row.db_update()
		_set_bullets(doc)
		for row in (*doc.payments, *doc.fees, *doc.deposits):
			frappe.db.set_value(row.doctype, row.name, "row_bullet", row.row_bullet, update_modified=False)
		sync_reference_rows(doc)
		_replace_reference_rows(doc)
		status = "Reconciled" if register_is_reconciled(doc) else "Unreconciled"
		if doc.status != status:
			frappe.db.set_value("Settlement Register", name, "status", status, update_modified=False)


def _replace_reference_rows(doc):
	frappe.db.delete("Settlement Register Reference", {"parent": doc.name})
	for index, row in enumerate(doc.reference_rows, start=1):
		row.parent = doc.name
		row.parenttype = "Settlement Register"
		row.parentfield = "reference_rows"
		row.docstatus = doc.docstatus
		row.idx = index
		if not row.name:
			set_new_name(row)
		row.db_insert()


def fill_payment_documents(doc):
	_adopt_ecomm_links(doc)
	settings = get_source_settings(doc.company, doc.source)
	if not settings or not cint(settings.search_payments):
		frappe.throw(_("Searching for payments is turned off for this source."))
	used_payments, used_invoices = _linked_documents(doc)
	reference_field = _invoice_reference_field() if doc.source == "MAIB POS" else None
	for row in doc.payments:
		if row.payment_entry or row.sales_invoice:
			continue
		candidates = _free_candidates(doc, row, reference_field, used_payments, used_invoices)
		if len(candidates) != 1:
			continue
		field, name = candidates[0]
		row.set(field, name)
		party = _document_customer(field, name)
		if party:
			row.customer = party
		(used_payments if field == "payment_entry" else used_invoices).add(name)
	_set_bullets(doc)


def fill_fee_debits(doc):
	if doc.source != "MAIB POS":
		return
	settings = _payout_settings(doc)
	used = _linked_bank_transactions(doc)
	for fee in doc.fees:
		existing = [
			row
			for row in doc.fee_debits
			if row.settlement_register_fee == fee.name and row.bank_transaction
		]
		existing_sum = sum(flt(row.amount) for row in existing)
		needed = flt(flt(fee.fee_amount, 2) - flt(existing_sum, 2), 2)
		if needed <= 0:
			continue
		for bt in _fee_debit_matches(doc, fee.credit_date, needed, settings.supplier, used):
			doc.append(
				"fee_debits",
				{
					"settlement_register_fee": fee.name,
					"bank_transaction": bt.name,
					"amount": flt(bt.withdrawal, 2),
				},
			)
			used.add(bt.name)
	_set_bullets(doc)


def fill_deposit_transactions(doc):
	_adopt_ecomm_links(doc)
	settings = _payout_settings(doc)
	description = settings.deposit_description
	used = _linked_bank_transactions(doc)
	for row in doc.deposits:
		if row.bank_transaction:
			continue
		matches = _deposit_matches(doc, row, description, settings.supplier, used)
		if len(matches) != 1:
			continue
		row.bank_transaction = matches[0].name
		used.add(matches[0].name)
		_copy_deposit_voucher(row)
	_set_bullets(doc)


def register_is_reconciled(doc):
	if not doc.payments or not doc.deposits:
		return False
	for row in doc.payments:
		if not row.payment_entry and not row.sales_invoice:
			return False
	for row in doc.deposits:
		if _bank_status(row.bank_transaction) != "Reconciled":
			return False
	if doc.source == "MAIB POS":
		return all(_debits_ready(doc, fee) for fee in doc.fees)
	return all(row.journal_entry or not flt(row.fee_amount) for row in doc.fees)


def sync_groups(doc):
	dates = []
	for row in doc.payments:
		if not row.transfer_date:
			frappe.throw(_("A payment row has no date."))
		credit_date = str(getdate(row.transfer_date))
		if credit_date not in dates:
			dates.append(credit_date)
	fees = _collapse_dated_rows(doc, "fees", "credit_date")
	deposits = _collapse_dated_rows(doc, "deposits", "credit_date")
	for credit_date in dates:
		amount = _sum_rows(doc.payments, credit_date, "fee_amount")
		transfer_field = "payment_amount" if doc.source == "MAIB POS" else "net_amount"
		transfer = _sum_rows(doc.payments, credit_date, transfer_field)
		fee = fees.get(credit_date)
		if not fee:
			fee = doc.append("fees", {"credit_date": credit_date})
			set_new_name(fee)
			fees[credit_date] = fee
		fee.fee_amount = amount
		if doc.source == "MAIB POS":
			fee.journal_entry = None
			fee.journal_created = 0
		deposit = deposits.get(credit_date)
		if not deposit:
			deposit = doc.append("deposits", {"credit_date": credit_date})
			set_new_name(deposit)
			deposits[credit_date] = deposit
		deposit.transfer_amount = transfer
		for row in doc.payments:
			if str(getdate(row.transfer_date)) != credit_date:
				continue
			row.settlement_register_fee = fee.name
			row.settlement_register_deposit = deposit.name
	for credit_date, row in list(fees.items()):
		if credit_date in dates:
			continue
		if any(debit.settlement_register_fee == row.name for debit in doc.fee_debits):
			frappe.throw(_("Fee {0} still has debits.").format(credit_date))
		doc.remove(row)
	for credit_date, row in list(deposits.items()):
		if credit_date in dates:
			continue
		if row.bank_transaction:
			frappe.throw(_("Deposit {0} still has a Bank Transaction.").format(credit_date))
		doc.remove(row)


def sync_reference_rows(doc):
	wanted = []
	seen = set()

	def add(field, value):
		if not value or (field, value) in seen:
			return
		seen.add((field, value))
		wanted.append((field, value))

	for row in doc.fees:
		add("journal_entry", row.journal_entry)
	for row in doc.fee_debits:
		add("journal_entry", row.journal_entry)
		add("bank_transaction", row.bank_transaction)
	for row in doc.deposits:
		add("journal_entry", row.journal_entry)
		add("payment_entry", row.payment_entry)
		add("bank_transaction", row.bank_transaction)
	for row in doc.payments:
		add("payment_entry", row.payment_entry)
		add("sales_invoice", row.sales_invoice)
	current = [_filled_reference(row) for row in doc.reference_rows]
	current = [item for item in current if item]
	if current == wanted:
		return
	for row in list(doc.reference_rows):
		doc.remove(row)
	for field, value in wanted:
		added = doc.append("reference_rows", {field: value})
		set_new_name(added)


def copy_source_settings(doc):
	row = get_source_settings(doc.company, doc.source)
	if not row:
		return
	for field in ("clearing_account", "fee_account", "bank_account", "mode_of_payment"):
		if not doc.get(field) and row.get(field):
			doc.set(field, row.get(field))


def get_source_settings(company, source):
	if not company or not source or not frappe.db.exists("DocType", "Settlements Source"):
		return None
	rows = frappe.get_all(
		"Settlements Source",
		filters={"parent": "Settlements Settings", "company": company, "source": source},
		fields=[
			"clearing_account",
			"fee_account",
			"bank_account",
			"mode_of_payment",
			"search_payments",
			"create_payment_if_missing",
			"default_customer",
			"supplier",
			"deposit_description",
		],
		limit=1,
	)
	return rows[0] if rows else None


def _attached_file(file_url):
	row = frappe.db.get_value("File", {"file_url": file_url}, ["name", "file_name"], as_dict=True)
	if not row:
		frappe.throw(_("Attach the supplier file before saving."))
	return frappe.get_doc("File", row.name).get_full_path(), row.file_name


def _only_company(source):
	if not frappe.db.exists("DocType", "Settlements Source"):
		frappe.throw(_("Set Settlements Settings for {0}.").format(source))
	companies = frappe.get_all(
		"Settlements Source",
		filters={"parent": "Settlements Settings", "source": source},
		pluck="company",
	)
	if len(companies) == 1:
		return companies[0]
	if not companies:
		frappe.throw(_("Set Settlements Settings for {0}.").format(source))
	frappe.throw(_("Select a company for {0}.").format(source))


def active_register_name(register_number):
	"""Return the draft or submitted register with this supplier number."""
	if not register_number:
		return None
	return frappe.db.get_value(
		"Settlement Register",
		{"register_number": register_number, "docstatus": ["<", 2]},
		"name",
	)


def _reject_duplicate_register(register_number):
	if active_register_name(register_number):
		frappe.throw(_("Register {0} already exists.").format(register_number))


def _validate_accounts(doc):
	for field in ("clearing_account", "fee_account"):
		account = doc.get(field)
		if account and frappe.db.get_value("Account", account, "company") != doc.company:
			frappe.throw(_("The account {0} belongs to another company.").format(account))
	if doc.bank_account and frappe.db.get_value("Bank Account", doc.bank_account, "company") != doc.company:
		frappe.throw(_("The bank account belongs to another company."))


def _validate_payment_links(doc):
	for row in doc.payments:
		if row.payment_entry and row.sales_invoice:
			frappe.throw(_("Payment row needs one link: Payment Entry or Sales Invoice."))
		if not row.payment_entry and not row.sales_invoice:
			continue
		if not doc.clearing_account:
			frappe.throw(_("Set the clearing account."))
		if row.payment_entry:
			_validate_linked_payment(doc, row)
		else:
			_validate_linked_invoice(doc, row)


def _validate_linked_payment(doc, row):
	payment = frappe.db.get_value(
		"Payment Entry",
		row.payment_entry,
		[
			"docstatus",
			"company",
			"payment_type",
			"party_type",
			"party",
			"paid_amount",
			"paid_to",
			"paid_to_account_currency",
		],
		as_dict=True,
	)
	if (
		not payment
		or payment.docstatus != 1
		or payment.company != doc.company
		or payment.payment_type != "Receive"
		or payment.party_type != "Customer"
	):
		frappe.throw(_("Payment Entry {0} cannot be linked to this register.").format(row.payment_entry))
	if row.customer and row.customer != payment.party:
		if doc.source == "MAIB POS":
			row.customer = payment.party
		else:
			frappe.throw(_("Payment Entry {0} belongs to another customer.").format(row.payment_entry))
	if flt(payment.paid_amount, 2) != flt(row.payment_amount, 2):
		frappe.throw(_("Payment Entry {0} amount does not match the payment row.").format(row.payment_entry))
	if payment.paid_to != doc.clearing_account:
		frappe.throw(_("Payment Entry {0} is not paid to the clearing account.").format(row.payment_entry))
	if payment.paid_to_account_currency != doc.currency:
		frappe.throw(_("Payment Entry {0} is in another currency.").format(row.payment_entry))


def _validate_linked_invoice(doc, row):
	invoice = frappe.db.get_value(
		"Sales Invoice",
		row.sales_invoice,
		["docstatus", "company", "customer", "is_pos", "currency"],
		as_dict=True,
	)
	if not invoice or invoice.docstatus != 1 or invoice.company != doc.company or not invoice.is_pos:
		frappe.throw(_("Sales Invoice {0} cannot be linked to this register.").format(row.sales_invoice))
	if row.customer and row.customer != invoice.customer:
		frappe.throw(_("Sales Invoice {0} belongs to another customer.").format(row.sales_invoice))
	if invoice.currency != doc.currency:
		frappe.throw(_("Sales Invoice {0} is in another currency.").format(row.sales_invoice))
	if not _invoice_has_payment(row.sales_invoice, row.payment_amount):
		frappe.throw(_("Sales Invoice {0} amount does not match the payment row.").format(row.sales_invoice))
	if not _invoice_has_payment(row.sales_invoice, row.payment_amount, account=doc.clearing_account):
		frappe.throw(_("Sales Invoice {0} is not paid to the clearing account.").format(row.sales_invoice))


def _validate_external_numbers(doc):
	seen = set()
	for row in doc.payments:
		if not row.external_number:
			continue
		if row.external_number in seen:
			frappe.throw(_("Payment {0} is already in this register.").format(row.external_number))
		seen.add(row.external_number)
		others = frappe.db.sql(
			"""
			select r.name, p.payment_amount, p.fee_amount, p.net_amount, p.transfer_date
			from `tabSettlement Register Payment` p
			inner join `tabSettlement Register` r on r.name = p.parent
			where p.external_number = %s and r.source = %s and r.docstatus < 2 and r.name != %s
			""",
			(row.external_number, doc.source, doc.name or ""),
			as_dict=True,
		)
		for other in others:
			if doc.source == "MAIB Ecomm" and _same_payment(row, other):
				continue
			frappe.throw(
				_("Payment {0} is already in register {1}.").format(row.external_number, other.name)
			)


def _adopt_ecomm_links(doc):
	if doc.source != "MAIB Ecomm":
		return
	payments, fees, deposits = _ecomm_siblings(doc)
	_adopt_payment_links(doc, payments)
	_adopt_day_links(doc, payments, fees, deposits)
	doc.coverage_gaps = _coverage_gaps(doc, payments)


def _ecomm_siblings(doc):
	if not doc.company:
		return [], [], []
	parent = doc.name or ""
	payments = frappe.db.sql(
		"""
		select r.name as register, p.external_number, p.transfer_date,
			p.payment_amount, p.fee_amount, p.net_amount,
			p.payment_entry, p.sales_invoice, p.customer, p.payment_created
		from `tabSettlement Register Payment` p
		inner join `tabSettlement Register` r on r.name = p.parent
		where r.source = 'MAIB Ecomm' and r.company = %s and r.docstatus < 2 and r.name != %s
		""",
		(doc.company, parent),
		as_dict=True,
	)
	fees = frappe.db.sql(
		"""
		select r.name as register, c.credit_date, c.fee_amount, c.journal_entry, c.journal_created
		from `tabSettlement Register Fee` c
		inner join `tabSettlement Register` r on r.name = c.parent
		where r.source = 'MAIB Ecomm' and r.company = %s and r.docstatus < 2 and r.name != %s
		""",
		(doc.company, parent),
		as_dict=True,
	)
	deposits = frappe.db.sql(
		"""
		select r.name as register, d.credit_date, d.transfer_amount, d.bank_transaction,
			d.payment_entry, d.journal_entry
		from `tabSettlement Register Deposit` d
		inner join `tabSettlement Register` r on r.name = d.parent
		where r.source = 'MAIB Ecomm' and r.company = %s and r.docstatus < 2 and r.name != %s
		""",
		(doc.company, parent),
		as_dict=True,
	)
	return payments, fees, deposits


def _adopt_payment_links(doc, payments):
	by_number = {}
	for other in payments:
		by_number.setdefault(other.external_number, []).append(other)
	for row in doc.payments:
		donors = [
			other
			for other in by_number.get(row.external_number, [])
			if _same_payment(row, other)
		]
		donors.sort(key=lambda other: (cint(other.payment_created), bool(other.payment_entry or other.sales_invoice)), reverse=True)
		for other in donors:
			if row.payment_entry or row.sales_invoice:
				break
			if other.payment_entry:
				row.payment_entry = other.payment_entry
				party = _document_customer("payment_entry", other.payment_entry)
				if party:
					row.customer = party
				break
			if other.sales_invoice:
				row.sales_invoice = other.sales_invoice
				party = _document_customer("sales_invoice", other.sales_invoice)
				if party:
					row.customer = party
				break
			if not row.customer and other.customer:
				row.customer = other.customer


def _adopt_day_links(doc, payments, fees, deposits):
	grouped = {}
	for other in payments:
		grouped.setdefault((other.register, _credit_date(other.transfer_date)), []).append(other)
	for credit_date, rows in _payments_by_date(doc).items():
		registers = _matching_days(rows, grouped)
		if not registers:
			continue
		register = _best_day_register(registers, credit_date, fees, deposits)
		fee = _row_for_date(doc.fees, credit_date)
		donor = _preferred_day_row(
			[row for row in fees if row.register == register and _credit_date(row.credit_date) == credit_date],
			"journal_created",
			"journal_entry",
		)
		if fee and donor and not fee.journal_entry and donor.journal_entry:
			if flt(donor.fee_amount, 2) == flt(fee.fee_amount, 2):
				fee.journal_entry = donor.journal_entry
		deposit = _row_for_date(doc.deposits, credit_date)
		donor = _preferred_day_row(
			[row for row in deposits if row.register == register and _credit_date(row.credit_date) == credit_date],
			None,
			"bank_transaction",
		)
		if not deposit or not donor or flt(donor.transfer_amount, 2) != flt(deposit.transfer_amount, 2):
			continue
		if not deposit.bank_transaction and donor.bank_transaction:
			deposit.bank_transaction = donor.bank_transaction
		if not deposit.payment_entry and donor.payment_entry:
			deposit.payment_entry = donor.payment_entry
		if not deposit.journal_entry and donor.journal_entry:
			deposit.journal_entry = donor.journal_entry


def _matching_days(rows, grouped):
	numbers = _number_set(rows)
	fee = flt(sum(flt(row.fee_amount) for row in rows), 2)
	net = flt(sum(flt(row.net_amount) for row in rows), 2)
	found = []
	for (register, _credit), others in grouped.items():
		if _number_set(others) != numbers:
			continue
		if flt(sum(flt(row.fee_amount) for row in others), 2) != fee:
			continue
		if flt(sum(flt(row.net_amount) for row in others), 2) != net:
			continue
		found.append(register)
	return found


def _best_day_register(registers, credit_date, fees, deposits):
	def rank(register):
		journal = any(
			row.register == register
			and _credit_date(row.credit_date) == credit_date
			and cint(row.journal_created)
			and row.journal_entry
			for row in fees
		)
		bank = any(
			row.register == register and _credit_date(row.credit_date) == credit_date and row.bank_transaction
			for row in deposits
		)
		return (journal, bank)

	return max(registers, key=rank)


def _coverage_gaps(doc, payments):
	if not doc.payments:
		return ""
	dates = [_credit_date(row.transfer_date) for row in doc.payments]
	start, end = min(dates), max(dates)
	own = {row.external_number for row in doc.payments if row.external_number}
	others = {}
	for row in payments:
		if not row.external_number:
			continue
		credit_date = _credit_date(row.transfer_date)
		if credit_date < start or credit_date > end:
			continue
		others.setdefault(row.external_number, set()).add(row.register)
	lines = []
	for number in sorted(set(others) - own):
		registers = ", ".join(sorted(others[number]))
		lines.append(_("{0} is in {1} and not in this register.").format(number, registers))
	for number in sorted(own - set(others)):
		lines.append(_("{0} is not in another MAIB Ecomm register.").format(number))
	return "\n".join(lines)


def _block_adopted_documents(doc):
	if doc.source != "MAIB Ecomm" or not doc.name:
		return
	_block_created_links(
		doc.name,
		[row.payment_entry for row in doc.payments if row.payment_created and row.payment_entry],
		"Settlement Register Payment",
		"payment_entry",
		"payment_created",
		_("Register {0} uses Payment Entry {1} from this register. Cancel {0} first."),
	)
	_block_created_links(
		doc.name,
		[row.journal_entry for row in doc.fees if row.journal_created and row.journal_entry],
		"Settlement Register Fee",
		"journal_entry",
		"journal_created",
		_("Register {0} uses Journal Entry {1} from this register. Cancel {0} first."),
	)


def _block_created_links(register, names, child_doctype, field, created_field, message):
	if not names:
		return
	rows = frappe.db.sql(
		f"""
		select r.name as register, child.`{field}` as document
		from `tab{child_doctype}` child
		inner join `tabSettlement Register` r on r.name = child.parent
		where child.`{field}` in %s and ifnull(child.`{created_field}`, 0) = 0
			and r.docstatus < 2 and r.name != %s
		limit 1
		""",
		(tuple(names), register),
		as_dict=True,
	)
	if rows:
		frappe.throw(message.format(rows[0].register, rows[0].document))


def _partial_ecomm_days(doc):
	if doc.source != "MAIB Ecomm":
		return set()
	payments, _fees, _deposits = _ecomm_siblings(doc)
	grouped = {}
	for other in payments:
		grouped.setdefault((other.register, _credit_date(other.transfer_date)), []).append(other)
	blocked = set()
	for credit_date, rows in _payments_by_date(doc).items():
		if credit_date not in {key[1] for key in grouped}:
			continue
		if not _matching_days(rows, grouped):
			blocked.add(credit_date)
	return blocked


def _same_payment(row, other):
	return (
		flt(row.payment_amount, 2) == flt(other.payment_amount, 2)
		and flt(row.fee_amount, 2) == flt(other.fee_amount, 2)
		and flt(row.net_amount, 2) == flt(other.net_amount, 2)
		and _credit_date(row.transfer_date) == _credit_date(other.transfer_date)
	)


def _payments_by_date(doc):
	grouped = {}
	for row in doc.payments:
		grouped.setdefault(_credit_date(row.transfer_date), []).append(row)
	return grouped


def _credit_date(value):
	return str(getdate(value))


def _number_set(rows):
	return tuple(sorted(row.external_number or "" for row in rows))


def _row_for_date(rows, credit_date):
	for row in rows:
		if _credit_date(row.credit_date) == credit_date:
			return row
	return None


def _preferred_day_row(rows, created_field, link_field):
	if not rows:
		return None

	def rank(row):
		created = cint(getattr(row, created_field, 0)) if created_field else 0
		return (created, bool(getattr(row, link_field, None)))

	return max(rows, key=rank)


def _validate_debits(doc):
	for row in list(doc.fee_debits):
		if not row.bank_transaction and not row.settlement_register_fee:
			doc.remove(row)
	if doc.source != "MAIB POS":
		if doc.fee_debits:
			frappe.throw(_("Fee debits are only used for MAIB POS."))
		return
	names = {row.name for row in doc.fees}
	seen = set()
	for row in list(doc.fee_debits):
		if not row.bank_transaction and not row.settlement_register_fee:
			doc.remove(row)
			continue
		if len(doc.fees) == 1 and not row.settlement_register_fee:
			row.settlement_register_fee = doc.fees[0].name
		if row.settlement_register_fee not in names:
			frappe.throw(_("A fee debit is not linked to a fee row."))
		if not row.bank_transaction:
			continue
		if row.bank_transaction in seen:
			frappe.throw(_("Bank Transaction {0} is already on this register.").format(row.bank_transaction))
		seen.add(row.bank_transaction)
		owner = _bank_transaction_owner(row.bank_transaction, doc.name)
		if owner:
			frappe.throw(_("Bank Transaction {0} is already on register {1}.").format(row.bank_transaction, owner))
		row.amount = flt(
			frappe.db.get_value("Bank Transaction", row.bank_transaction, "withdrawal"), 2
		)


def _copy_reconciled_vouchers(doc):
	_copy_fee_journal_entries(doc)
	for row in doc.deposits:
		_copy_deposit_voucher(row)


def _copy_fee_journal_entries(doc):
	if doc.source != "MAIB POS":
		return
	for fee in doc.fees:
		for row in _debits_for(doc, fee):
			row.journal_entry = (
				_single_reconciled_journal_entry(row.bank_transaction) if row.bank_transaction else None
			)


def find_fee_invoices(doc):
	if doc.source not in INVOICE_FEE_SOURCES:
		return
	settings = get_source_settings(doc.company, doc.source)
	if not settings or not settings.supplier:
		frappe.throw(_("Set the supplier for {0}.").format(doc.source))
	if not _invoice_has_efactura_link():
		frappe.msgprint(_("Purchase Invoice has no eFactura link."))
		return
	open_rows = [
		row
		for row in doc.fees
		if flt(row.fee_amount)
		and not row.purchase_invoice
		and row.credit_date
		and not _journal_pays_invoice(row.journal_entry)
	]
	months = {}
	for row in open_rows:
		months.setdefault(_month_key(row.credit_date), []).append(row)
	for key in months:
		rows = months[key]
		matches = _commission_invoices(doc, settings.supplier, key)
		label = formatdate(rows[0].credit_date, "MMM yyyy")
		if len(matches) != 1:
			frappe.msgprint(
				_("No single commission invoice matches {0}.").format(label)
				if not matches
				else _("More than one commission invoice matches {0}.").format(label)
			)
			continue
		invoice = matches[0]
		incoming = _money(sum(flt(row.fee_amount) for row in rows))
		if incoming > _invoice_room(doc, invoice):
			frappe.msgprint(_("Purchase Invoice {0} does not have room for {1}.").format(invoice, incoming))
			continue
		for row in rows:
			row.purchase_invoice = invoice


def _validate_fee_invoices(doc):
	if doc.source not in INVOICE_FEE_SOURCES:
		return
	previous = {}
	before = doc.get_doc_before_save()
	if before:
		previous = {row.name: row for row in before.fees}
	seen = set()
	for row in doc.fees:
		old = previous.get(row.name)
		if (
			old
			and _journal_pays_invoice(old.journal_entry)
			and (row.purchase_invoice or "") != (old.purchase_invoice or "")
		):
			frappe.throw(_("The fee for {0} is already paid.").format(_credit_date(row.credit_date)))
		if not row.purchase_invoice or not flt(row.fee_amount):
			continue
		_validate_fee_invoice(doc, row)
		if row.purchase_invoice not in seen:
			seen.add(row.purchase_invoice)
			_reject_over_allocation(doc, row.purchase_invoice)


def _validate_fee_invoice(doc, row):
	invoice = _invoice_record(row.purchase_invoice)
	if not invoice or invoice.docstatus != 1:
		frappe.throw(_("Purchase Invoice {0} is not submitted.").format(row.purchase_invoice))
	if invoice.company != doc.company:
		frappe.throw(_("Purchase Invoice {0} belongs to another company.").format(row.purchase_invoice))
	if invoice.currency != doc.currency:
		frappe.throw(_("Purchase Invoice {0} is in another currency.").format(row.purchase_invoice))
	settings = get_source_settings(doc.company, doc.source)
	if not settings or invoice.supplier != settings.supplier:
		frappe.throw(_("Purchase Invoice {0} belongs to another supplier.").format(row.purchase_invoice))
	delivery = _delivery_month(invoice)
	if delivery and _month_key(row.credit_date) != delivery:
		frappe.throw(
			_("Fee for {0} is outside the month of Purchase Invoice {1}.").format(
				_credit_date(row.credit_date), row.purchase_invoice
			)
		)


def _reject_over_allocation(doc, invoice):
	amount = _invoice_amount(_invoice_record(invoice))
	allocated = _money(sum(flt(row.fee_amount) for row in _linked_fee_rows(invoice, doc, submitted_only=False)))
	if allocated > amount:
		frappe.throw(
			_("Fees allocated to Purchase Invoice {0} cannot exceed {1}.").format(invoice, amount)
		)


def _pay_fee_invoices(doc):
	if doc.source not in INVOICE_FEE_SOURCES or doc.flags.get("skip_fee_invoice_payment"):
		return
	invoices = []
	for row in doc.fees:
		if not row.purchase_invoice or not flt(row.fee_amount) or row.purchase_invoice in invoices:
			continue
		if row.journal_entry and not _is_legacy_fee_journal(row):
			continue
		invoices.append(row.purchase_invoice)
	touched = []
	for invoice in invoices:
		touched.extend(_pay_one_fee_invoice(doc, invoice))
	for name in dict.fromkeys(touched):
		_refresh_paid_register(name)


def _pay_one_fee_invoice(doc, invoice):
	rows = _linked_fee_rows(invoice, doc, submitted_only=True)
	record = _invoice_record(invoice)
	total = _money(sum(flt(row.fee_amount) for row in rows))
	unpaid_rows = [
		row for row in rows if flt(row.fee_amount) and (not row.journal_entry or _is_legacy_fee_journal(row))
	]
	unpaid = _money(sum(flt(row.fee_amount) for row in unpaid_rows))
	amount = _invoice_amount(record)
	outstanding = _money(record.outstanding_amount)
	if total != amount:
		gap = _money(amount - total)
		if gap > 0:
			frappe.msgprint(_("Purchase Invoice {0} is short by {1}.").format(invoice, gap))
		elif unpaid:
			frappe.msgprint(_("Purchase Invoice {0} is not ready to be paid from the registers.").format(invoice))
		return []
	if not unpaid_rows:
		return []
	if unpaid > outstanding:
		frappe.msgprint(_("Purchase Invoice {0} is not ready to be paid from the registers.").format(invoice))
		return []
	if not doc.clearing_account:
		frappe.throw(_("Set the clearing account."))
	touched = []
	for row in unpaid_rows:
		if not row.clearing_account:
			frappe.throw(_("Set the clearing account."))
		_drop_legacy_fee_journal(doc, row)
		journal = _fee_payment_journal(row, record)
		if row.register == doc.name:
			live = next((fee for fee in doc.fees if fee.name == row.fee_name), None)
			if live:
				live.journal_entry = journal
				live.journal_created = 1
		else:
			frappe.db.set_value(
				"Settlement Register Fee",
				row.fee_name,
				{"journal_entry": journal, "journal_created": 1},
				update_modified=False,
			)
			touched.append(row.register)
	return touched


def _refresh_paid_register(name):
	other = frappe.get_doc("Settlement Register", name)
	other.flags.skip_fee_invoice_payment = True
	_set_bullets(other)
	other.status = "Reconciled" if register_is_reconciled(other) else "Unreconciled"
	_link_fee_payments(other)
	sync_reference_rows(other)
	other.save()


def _fee_payment_journal(row, invoice):
	from erpnext_moldova_settlements.moldova_settlements.journal_entry import ensure_settlement_register_field

	ensure_settlement_register_field()
	cost_center = frappe.get_cached_value("Company", invoice.company, "cost_center")
	journal = frappe.new_doc("Journal Entry")
	journal.voucher_type = "Journal Entry"
	journal.company = invoice.company
	journal.posting_date = invoice.posting_date
	journal.settlement_register = row.register
	journal.append(
		"accounts",
		{
			"account": invoice.credit_to,
			"party_type": "Supplier",
			"party": invoice.supplier,
			"debit_in_account_currency": row.fee_amount,
			"reference_type": "Purchase Invoice",
			"reference_name": invoice.name,
			"cost_center": cost_center,
		},
	)
	journal.append(
		"accounts",
		{
			"account": row.clearing_account,
			"credit_in_account_currency": row.fee_amount,
		},
	)
	journal.insert()
	journal.submit()
	return journal.name


def _linked_fee_rows(invoice, doc, submitted_only):
	status_sql = "parent.docstatus = 1" if submitted_only else "parent.docstatus < 2"
	rows = frappe.db.sql(
		f"""
		select child.name as fee_name, child.parent as register, child.fee_amount,
			child.journal_entry, child.journal_created, parent.clearing_account
		from `tabSettlement Register Fee` child
		inner join `tabSettlement Register` parent on parent.name = child.parent
		where child.purchase_invoice = %s and {status_sql} and parent.name != %s
		""",
		(invoice, doc.name or ""),
		as_dict=True,
	)
	if doc.docstatus < 2:
		for row in doc.fees:
			if row.purchase_invoice == invoice and flt(row.fee_amount):
				rows.append(
					frappe._dict(
						fee_name=row.name,
						register=doc.name,
						fee_amount=row.fee_amount,
						journal_entry=row.journal_entry,
						journal_created=row.journal_created,
						clearing_account=doc.clearing_account,
					)
				)
	return rows


def _commission_invoices(doc, supplier, month):
	rows = frappe.get_all(
		"Purchase Invoice",
		filters={
			"docstatus": 1,
			"company": doc.company,
			"supplier": supplier,
			"currency": doc.currency,
		},
		fields=["name", "purchase_efactura"],
	)
	matches = []
	for row in rows:
		if not row.purchase_efactura:
			continue
		record = _invoice_record(row.name)
		if _delivery_month(record) == month and _invoice_room(doc, row.name) > 0:
			matches.append(row.name)
	return matches


_LINK_AMOUNT = {
	"Payment Entry": ("paid_amount", {"paid_amount", "received_amount", "base_paid_amount", "base_received_amount"}),
	"Sales Invoice": (
		"grand_total",
		{"grand_total", "rounded_total", "base_grand_total", "outstanding_amount", "base_rounded_total", "base_outstanding_amount"},
	),
	"Bank Transaction": ("deposit", {"deposit", "withdrawal", "unallocated_amount"}),
}
_LINK_CURRENCY = {
	"Payment Entry": ("paid_to_account_currency", {"paid_from_account_currency", "paid_to_account_currency"}),
	"Sales Invoice": ("currency", {"currency"}),
	"Bank Transaction": ("currency", {"currency"}),
}
_TEXT_FIELDTYPES = {"Data", "Text", "Small Text", "Long Text", "Link", "Select", "Read Only", "Text Editor"}


def document_link_query(doctype, txt, searchfield, start, page_len, filters):
	"""Link search that keeps the usual columns and adds amount and currency."""
	if doctype not in _LINK_AMOUNT:
		return []
	from frappe.desk.search import get_std_fields_list

	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	meta = frappe.get_meta(doctype)
	shown = get_std_fields_list(meta, searchfield or "name")
	amount_field, amount_fields = _LINK_AMOUNT[doctype]
	currency_field, currency_fields = _LINK_CURRENCY[doctype]
	needed = list(shown)
	for field in (amount_field, currency_field, "deposit", "withdrawal"):
		if field and meta.has_field(field) and field not in needed:
			needed.append(field)
	or_filters = []
	if txt:
		for field in shown:
			field_meta = meta.get_field(field)
			if field == "name" or (field_meta and field_meta.fieldtype in _TEXT_FIELDTYPES):
				or_filters.append([doctype, field, "like", f"%{txt}%"])
	rows = frappe.get_list(
		doctype,
		filters=filters,
		or_filters=or_filters or None,
		fields=needed,
		start=cint(start),
		page_length=cint(page_len) or 20,
		order_by="modified desc",
	)
	found = []
	for row in rows:
		values = [row.get(field) for field in shown]
		if not amount_fields.intersection(shown):
			values.append(_link_amount(doctype, row))
		if not currency_fields.intersection(shown):
			values.append(row.get(currency_field) or "")
		found.append(tuple(values))
	return found


def _link_amount(doctype, row):
	if doctype == "Bank Transaction":
		amount = row.deposit or row.withdrawal or 0
	else:
		amount = row.get(_LINK_AMOUNT[doctype][0]) or 0
	return f"{flt(amount, 2):.2f}"


def commission_invoice_query(doctype, txt, searchfield, start, page_len, filters):
	del doctype, searchfield
	filters = frappe._dict(frappe.parse_json(filters) if isinstance(filters, str) else (filters or {}))
	settings = get_source_settings(filters.company, filters.source)
	if not settings or not settings.supplier or not filters.company or not filters.currency:
		return []
	return frappe.db.sql(
		"""
		select pi.name, pi.supplier_name,
			concat(format(pi.grand_total, 2), ' ', pi.currency),
			date_format(pi.posting_date, '%%Y-%%m-%%d')
		from `tabPurchase Invoice` pi
		where pi.docstatus = 1
			and pi.company = %(company)s
			and pi.supplier = %(supplier)s
			and pi.currency = %(currency)s
			and pi.name like %(txt)s
			and (
				select coalesce(sum(child.fee_amount), 0)
				from `tabSettlement Register Fee` child
				inner join `tabSettlement Register` parent on parent.name = child.parent
				where child.purchase_invoice = pi.name and parent.docstatus < 2
			) < pi.grand_total
		order by pi.posting_date desc, pi.name desc
		limit %(page_len)s offset %(start)s
		""",
		{
			"company": filters.company,
			"supplier": settings.supplier,
			"currency": filters.currency,
			"txt": f"%{txt or ''}%",
			"page_len": cint(page_len) or 20,
			"start": cint(start),
		},
	)


def _invoice_room(doc, invoice):
	allocated = _money(
		sum(flt(row.fee_amount) for row in _linked_fee_rows(invoice, doc, submitted_only=False))
	)
	return _money(_invoice_amount(_invoice_record(invoice)) - allocated)


def _invoice_record(name):
	fields = [
		"name",
		"docstatus",
		"company",
		"supplier",
		"currency",
		"grand_total",
		"outstanding_amount",
		"posting_date",
		"credit_to",
	]
	if _invoice_has_efactura_link():
		fields.append("purchase_efactura")
	return frappe.db.get_value("Purchase Invoice", name, fields, as_dict=True)


def _invoice_amount(invoice):
	return _money(invoice.grand_total)


def _journal_pays_invoice(journal_entry):
	if not journal_entry:
		return False
	return bool(
		frappe.db.exists(
			"Journal Entry Account",
			{"parent": journal_entry, "reference_type": "Purchase Invoice"},
		)
	)


def _is_legacy_fee_journal(row):
	return bool(row.journal_entry) and cint(row.journal_created) and not _journal_pays_invoice(row.journal_entry)


def _drop_legacy_fee_journal(doc, row):
	if not _is_legacy_fee_journal(row):
		return
	journal = row.journal_entry
	if row.register == doc.name:
		live = next((fee for fee in doc.fees if fee.name == row.fee_name), None)
		if live:
			live.journal_entry = None
			live.journal_created = 0
	else:
		frappe.db.set_value(
			"Settlement Register Fee",
			row.fee_name,
			{"journal_entry": None, "journal_created": 0},
			update_modified=False,
		)
	row.journal_entry = None
	row.journal_created = 0
	if not frappe.db.exists("Journal Entry", journal):
		return
	linked = frappe.get_doc("Journal Entry", journal)
	if linked.docstatus != 1:
		return
	linked.flags.ignore_links = True
	linked.flags.skip_settlement_release = True
	linked.cancel()


def _delivery_month(invoice):
	efactura = invoice.get("purchase_efactura") if invoice else None
	if not efactura or not frappe.db.exists("DocType", "Purchase eFactura"):
		return None
	delivery = frappe.db.get_value("Purchase eFactura", efactura, "delivery_date")
	if not delivery:
		return None
	return _month_key(delivery)


def _invoice_has_efactura_link():
	return frappe.get_meta("Purchase Invoice").has_field("purchase_efactura")


def _month_key(value):
	day = getdate(value)
	return (day.year, day.month)


def _money(value):
	return flt(value, 2)


def _create_fee_entries(doc):
	from erpnext_moldova_settlements.moldova_settlements.journal_entry import ensure_settlement_register_field

	ensure_settlement_register_field()
	cost_center = frappe.get_cached_value("Company", doc.company, "cost_center")
	partial_days = _partial_ecomm_days(doc)
	for row in doc.fees:
		if row.journal_entry or not flt(row.fee_amount):
			continue
		if _credit_date(row.credit_date) in partial_days:
			frappe.msgprint(
				_("Fee for {0} is not posted because that day differs from another MAIB Ecomm register.").format(
					_credit_date(row.credit_date)
				)
			)
			continue
		if not doc.fee_account or not doc.clearing_account:
			frappe.throw(_("Set the clearing account and the fee account."))
		journal_entry = frappe.new_doc("Journal Entry")
		journal_entry.voucher_type = "Journal Entry"
		journal_entry.company = doc.company
		journal_entry.posting_date = row.credit_date
		journal_entry.settlement_register = doc.name
		journal_entry.append(
			"accounts",
			{
				"account": doc.fee_account,
				"debit_in_account_currency": row.fee_amount,
				"cost_center": cost_center,
			},
		)
		journal_entry.append(
			"accounts",
			{
				"account": doc.clearing_account,
				"credit_in_account_currency": row.fee_amount,
			},
		)
		journal_entry.insert()
		journal_entry.submit()
		row.journal_entry = journal_entry.name
		row.journal_created = 1


def _payments_for_fee(doc, fee):
	linked = [row for row in doc.payments if row.settlement_register_fee == fee.name]
	if linked:
		return linked
	credit_date = _credit_date(fee.credit_date)
	return [row for row in doc.payments if row.transfer_date and _credit_date(row.transfer_date) == credit_date]


def _link_fee_payments(doc):
	for fee in doc.fees:
		rows = _payments_for_fee(doc, fee)
		numbers = []
		entries = []
		for row in rows:
			if row.external_number and row.external_number not in numbers:
				numbers.append(row.external_number)
			if row.payment_entry and row.payment_entry not in entries:
				entries.append(row.payment_entry)
		fee.external_number = ", ".join(numbers)
		fee.payment_entry = entries[0] if len(entries) == 1 else None


def _write_fee_journal(doc, fee):
	if not fee.journal_created or not fee.journal_entry:
		return
	if not frappe.db.exists("Journal Entry", fee.journal_entry):
		return
	frappe.db.set_value(
		"Journal Entry",
		fee.journal_entry,
		"settlement_register",
		doc.name,
		update_modified=False,
	)


def backfill_fee_links():
	from erpnext_moldova_settlements.moldova_settlements.journal_entry import ensure_settlement_register_field

	ensure_settlement_register_field()
	if not frappe.db.has_column("Settlement Register Fee", "external_number"):
		return
	for name in set(frappe.get_all("Settlement Register Fee", pluck="parent")):
		if frappe.db.get_value("Settlement Register", name, "docstatus") == 2:
			continue
		doc = frappe.get_doc("Settlement Register", name)
		_link_fee_payments(doc)
		for fee in doc.fees:
			frappe.db.set_value(
				"Settlement Register Fee",
				fee.name,
				{"external_number": fee.external_number, "payment_entry": fee.payment_entry},
				update_modified=False,
			)
			_write_fee_journal(doc, fee)


def create_payment_entries(doc):
	if doc.docstatus != 1:
		frappe.throw(_("Payments are created after the register is submitted."))
	settings = get_source_settings(doc.company, doc.source)
	if not settings or not cint(settings.create_payment_if_missing):
		frappe.throw(_("Creating payments is turned off for this source."))
	_create_missing_payments(doc)


def _create_missing_payments(doc):
	_adopt_ecomm_links(doc)
	settings = get_source_settings(doc.company, doc.source)
	if not settings or not cint(settings.create_payment_if_missing):
		return
	for row in doc.payments:
		if row.payment_entry or row.sales_invoice or _is_reversal(row):
			continue
		if not row.customer or not doc.clearing_account or not flt(row.payment_amount):
			continue
		payment = frappe.new_doc("Payment Entry")
		payment.payment_type = "Receive"
		payment.company = doc.company
		payment.posting_date = row.payment_date or row.transfer_date or doc.posting_date
		payment.party_type = "Customer"
		payment.party = row.customer
		payment.paid_amount = row.payment_amount
		payment.received_amount = row.payment_amount
		payment.mode_of_payment = doc.mode_of_payment
		payment.reference_no = row.external_number or doc.name
		payment.reference_date = row.payment_date or payment.posting_date
		payment.paid_to = doc.clearing_account
		payment.remarks = doc.name
		payment.setup_party_account_field()
		payment.set_missing_values()
		payment.mode_of_payment = doc.mode_of_payment
		payment.paid_to = doc.clearing_account
		payment.paid_amount = row.payment_amount
		payment.received_amount = row.payment_amount
		payment.insert()
		payment.submit()
		row.payment_entry = payment.name
		row.payment_created = 1


def _apply_row_customers(doc):
	settings = get_source_settings(doc.company, doc.source)
	default_customer = settings.default_customer if settings else None
	for row in doc.payments:
		if row.payment_entry or row.sales_invoice:
			if not row.customer:
				party = _document_customer(
					"payment_entry" if row.payment_entry else "sales_invoice",
					row.payment_entry or row.sales_invoice,
				)
				if party:
					row.customer = party
			continue
		if not row.customer and default_customer and not _is_reversal(row):
			row.customer = default_customer


def _document_customer(field, name):
	if field == "payment_entry":
		party_type, party = frappe.db.get_value("Payment Entry", name, ["party_type", "party"]) or (None, None)
		return party if party_type == "Customer" else None
	return frappe.db.get_value("Sales Invoice", name, "customer")


def _free_candidates(doc, row, reference_field, used_payments, used_invoices, ignore_customer=False):
	if doc.source == "MAIB POS":
		invoices = [
			item
			for item in _sales_invoice_candidates(doc, row, reference_field, ignore_customer)
			if item[1] not in used_invoices
		]
		if invoices:
			return invoices
		# Walk-in default on the row; Payment Entry may be for the billed party.
		return [
			item
			for item in _receive_payment_candidates(doc, row, True, _payment_match_date(row))
			if item[1] not in used_payments
		]
	return [
		item
		for item in _payment_candidates(doc, row, reference_field, ignore_customer)
		if item[1] not in (used_payments if item[0] == "payment_entry" else used_invoices)
	]


def _payment_candidates(doc, row, reference_field, ignore_customer=False):
	invoices = _sales_invoice_candidates(doc, row, reference_field, ignore_customer)
	if doc.source == "MAIB POS":
		if invoices:
			return invoices
		return _receive_payment_candidates(doc, row, True, _payment_match_date(row))
	return _receive_payment_candidates(doc, row, ignore_customer) + invoices


def _payment_match_date(row):
	paid_on = row.get("payment_date") or row.get("receipt_date") or row.get("transfer_date")
	return getdate(paid_on) if paid_on else None


def _receive_payment_candidates(doc, row, ignore_customer, posting_date=None):
	filters = {
		"company": doc.company,
		"docstatus": 1,
		"payment_type": "Receive",
		"paid_amount": flt(row.payment_amount, 2),
	}
	if doc.clearing_account:
		filters["paid_to"] = doc.clearing_account
	if doc.mode_of_payment:
		filters["mode_of_payment"] = doc.mode_of_payment
	if row.customer and not ignore_customer:
		filters["party"] = row.customer
	if doc.source == "MAIB POS" and doc.currency:
		filters["paid_to_account_currency"] = doc.currency
	if posting_date:
		# MAIB POS: till payments are often posted later; the card day is reference_date.
		filters["reference_date" if doc.source == "MAIB POS" else "posting_date"] = posting_date
	names = frappe.get_all("Payment Entry", filters=filters, pluck="name")
	if doc.source == "MAIB POS":
		# reference_no is often a till receipt, not the bank RRN — ignore it unless one PE equals the RRN.
		names = _prefer_unique_reference(names, "Payment Entry", "reference_no", row.external_number)
		if len(names) > 1:
			names = _closest_documents("Payment Entry", names, row.get("transaction_datetime"))
	return [("payment_entry", name) for name in names]


def _sales_invoice_candidates(doc, row, reference_field, ignore_customer):
	filters = {"company": doc.company, "docstatus": 1, "is_pos": 1}
	if doc.source == "MAIB POS" and doc.currency:
		filters["currency"] = doc.currency
	if row.customer and not ignore_customer:
		filters["customer"] = row.customer
	paid_on = _payment_match_date(row) if doc.source == "MAIB POS" else None
	if paid_on:
		filters["posting_date"] = paid_on
	mode = doc.mode_of_payment if doc.source == "MAIB POS" else None
	account = doc.clearing_account if doc.source == "MAIB POS" else None
	names = [
		name
		for name in frappe.get_all("Sales Invoice", filters=filters, pluck="name")
		if _invoice_has_payment(name, row.payment_amount, mode, account)
	]
	names = _documents_for_reference("Sales Invoice", names, reference_field, row.external_number)
	if doc.source == "MAIB POS" and len(names) > 1:
		names = _closest_documents("Sales Invoice", names, row.get("transaction_datetime"))
	return [("sales_invoice", name) for name in names]


def _documents_for_reference(doctype, names, field, number):
	if not field or not number or not names:
		return names
	rows = frappe.get_all(doctype, filters={"name": ["in", names]}, fields=["name", field])
	stored = {row.name: row.get(field) for row in rows}
	exact = [name for name in names if stored.get(name) == number]
	if exact:
		return exact
	return [name for name in names if not stored.get(name)]


def _prefer_unique_reference(names, doctype, field, number):
	"""Keep every candidate unless exactly one document stores this reference."""
	if not field or not number or len(names) <= 1:
		return names
	rows = frappe.get_all(doctype, filters={"name": ["in", names]}, fields=["name", field])
	exact = [row.name for row in rows if row.get(field) == number]
	return exact if len(exact) == 1 else names


def _closest_documents(doctype, names, transaction_datetime):
	if not transaction_datetime or len(names) <= 1:
		return names
	moment = get_datetime(transaction_datetime)
	scored = sorted((_document_distance(doctype, name, moment), name) for name in names)
	if scored[0][0] < scored[1][0]:
		return [scored[0][1]]
	return names


def _document_distance(doctype, name, moment):
	if doctype == "Sales Invoice":
		posting_date, posting_time = frappe.db.get_value(
			doctype, name, ["posting_date", "posting_time"]
		)
		posted = get_datetime(f"{getdate(posting_date)} {posting_time or '00:00:00'}")
	else:
		posted = get_datetime(frappe.db.get_value(doctype, name, "creation"))
	return abs((posted - moment).total_seconds())


def _invoice_has_payment(invoice, amount, mode_of_payment=None, account=None):
	filters = {"parent": invoice, "amount": flt(amount, 2)}
	if mode_of_payment:
		filters["mode_of_payment"] = mode_of_payment
	if account:
		filters["account"] = account
	return bool(frappe.db.exists("Sales Invoice Payment", filters))


def _invoice_reference_field():
	meta = frappe.get_meta("Sales Invoice")
	for fieldname in (REFERENCE_FIELD, f"custom_{REFERENCE_FIELD}"):
		if meta.has_field(fieldname):
			return fieldname
	return None


def _linked_documents(doc):
	payments, invoices = set(), set()
	for row in doc.payments:
		if row.payment_entry:
			payments.add(row.payment_entry)
		if row.sales_invoice:
			invoices.add(row.sales_invoice)
	if not doc.name:
		return payments, invoices
	rows = frappe.db.sql(
		"""
		select p.payment_entry, p.sales_invoice
		from `tabSettlement Register Payment` p
		inner join `tabSettlement Register` r on r.name = p.parent
		where r.docstatus < 2 and r.name != %s
		""",
		doc.name,
		as_dict=True,
	)
	for row in rows:
		if row.payment_entry:
			payments.add(row.payment_entry)
		if row.sales_invoice:
			invoices.add(row.sales_invoice)
	return payments, invoices


def _payout_settings(doc):
	settings = get_source_settings(doc.company, doc.source)
	if not settings or not settings.supplier or not settings.deposit_description:
		frappe.throw(_("Set the supplier and the deposit description."))
	if not doc.bank_account:
		frappe.throw(_("Set the bank account."))
	return settings


def _deposit_matches(doc, row, description, supplier, used):
	"""Match a payout by amount, starting on the statement date.

	MAIB pays a weekend or holiday as its own transfer on the next working day,
	so those sources keep looking one day at a time for up to ten days.
	MegaMega can pay long after the transfer date printed in the file. When the
	guest payment date is later, the search continues through ten days after it.
	The first day that has a match wins; several matches on that day stay unresolved.
	"""
	start = getdate(row.credit_date)
	for offset in range(_deposit_lookahead(doc, row) + 1):
		matches = _deposits_on_date(doc, add_days(start, offset), row.transfer_amount, description, supplier, used)
		if matches:
			return matches
	return []


def _deposit_lookahead(doc, row):
	if doc.source in MAIB_SOURCES:
		return PAYOUT_LOOKAHEAD_DAYS
	if doc.source != "MegaMega":
		return 0
	start = getdate(row.credit_date)
	latest = start
	for payment in doc.payments:
		if not payment.payment_date or not _payment_in_deposit(payment, row, start):
			continue
		paid = getdate(payment.payment_date)
		if paid > latest:
			latest = paid
	gap = (latest - start).days
	if gap <= 0:
		return 0
	return gap + PAYOUT_LOOKAHEAD_DAYS


def _payment_in_deposit(payment, row, start):
	if row.name and payment.settlement_register_deposit == row.name:
		return True
	return bool(payment.transfer_date) and str(getdate(payment.transfer_date)) == str(start)


def _fee_debit_matches(doc, credit_date, amount, supplier, used):
	"""Match fee withdrawals by amount, starting on the statement date.

	MAIB often posts several withdrawals for one fee day (by card type), and posts
	a weekend or holiday fee on the next working day. Look ahead one day at a time
	for up to ten days. The first day with exactly one unused subset that sums to
	the needed amount wins; several such subsets leave the fee unmatched.
	"""
	start = getdate(credit_date)
	for offset in range(PAYOUT_LOOKAHEAD_DAYS + 1):
		candidates = [
			bt
			for bt in _bank_transactions(
				doc, add_days(start, offset), CARD_FEE_DESCRIPTION, "withdrawal", supplier
			)
			if bt.name not in used
		]
		if not candidates:
			continue
		subsets = _withdrawal_subsets(candidates, amount)
		if len(subsets) == 1:
			return subsets[0]
		if len(subsets) > 1:
			return []
	return []


def _withdrawal_subsets(candidates, amount):
	target = flt(amount, 2)
	n = len(candidates)
	if not n or target <= 0:
		return []
	if n > 12:
		total = flt(sum(flt(bt.withdrawal) for bt in candidates), 2)
		return [list(candidates)] if total == target else []
	found = []
	for mask in range(1, 1 << n):
		subset = [candidates[i] for i in range(n) if mask & (1 << i)]
		if flt(sum(flt(bt.withdrawal) for bt in subset), 2) == target:
			found.append(subset)
	return found


def _deposits_on_date(doc, credit_date, amount, description, supplier, used):
	matches = [
		bt
		for bt in _bank_transactions(doc, credit_date, description, "deposit", supplier)
		if bt.name not in used and flt(bt.deposit, 2) == flt(amount, 2)
	]
	if "ecomm" not in _normalize(description):
		matches = [bt for bt in matches if "ecomm" not in _normalize(bt.description)]
	return matches


def _bank_transactions(doc, credit_date, description, amount_field, supplier):
	rows = frappe.get_all(
		"Bank Transaction",
		filters={
			"company": doc.company,
			"bank_account": doc.bank_account,
			"date": getdate(credit_date),
			"docstatus": 1,
			"status": ["!=", "Cancelled"],
		},
		fields=["name", "description", "withdrawal", "deposit", "party_type", "party"],
	)
	pattern = _normalize(description)
	return [
		row
		for row in rows
		if flt(row.get(amount_field)) > 0
		and pattern in _normalize(row.description)
		and row.party_type == "Supplier"
		and row.party == supplier
	]


def _linked_bank_transactions(doc):
	used = {row.bank_transaction for row in doc.fee_debits if row.bank_transaction}
	used.update(row.bank_transaction for row in doc.deposits if row.bank_transaction)
	if not doc.name:
		return used
	for child in ("Settlement Register Fee Debit", "Settlement Register Deposit"):
		for row in frappe.get_all(
			child,
			filters={"bank_transaction": ["is", "set"]},
			fields=["parent", "bank_transaction"],
		):
			if row.parent == doc.name:
				continue
			if frappe.db.get_value("Settlement Register", row.parent, "docstatus") != 2:
				used.add(row.bank_transaction)
	return used


def _bank_transaction_owner(bank_transaction, current):
	for child in ("Settlement Register Fee Debit", "Settlement Register Deposit"):
		for parent in frappe.get_all(child, filters={"bank_transaction": bank_transaction}, pluck="parent"):
			if parent == current:
				continue
			if frappe.db.get_value("Settlement Register", parent, "docstatus") != 2:
				return parent
	return None


def _is_submitted(doctype, name):
	return bool(name) and frappe.db.get_value(doctype, name, "docstatus") == 1


def _copy_deposit_voucher(row):
	if not row.bank_transaction:
		row.payment_entry = None
		row.journal_entry = None
		return
	if row.payment_entry or row.journal_entry:
		return
	entries = frappe.get_all(
		"Bank Transaction Payments",
		filters={"parent": row.bank_transaction},
		fields=["payment_document", "payment_entry"],
	)
	if any(entry.payment_document == "Sales Invoice" for entry in entries):
		return
	payments = [
		entry.payment_entry
		for entry in entries
		if entry.payment_document == "Payment Entry" and _is_submitted("Payment Entry", entry.payment_entry)
	]
	journals = [
		entry.payment_entry
		for entry in entries
		if entry.payment_document == "Journal Entry" and _is_submitted("Journal Entry", entry.payment_entry)
	]
	if len(payments) == 1 and not journals:
		row.payment_entry = payments[0]
	elif len(journals) == 1 and not payments:
		row.journal_entry = journals[0]


def _single_reconciled_journal_entry(bank_transaction):
	names = frappe.get_all(
		"Bank Transaction Payments",
		filters={"parent": bank_transaction, "payment_document": "Journal Entry"},
		pluck="payment_entry",
	)
	if len(names) == 1 and frappe.db.get_value("Journal Entry", names[0], "docstatus") == 1:
		return names[0]
	return None


def _debits_ready(doc, fee):
	debits = _debits_for(doc, fee)
	if not debits:
		return not flt(fee.fee_amount)
	if flt(sum(flt(row.amount) for row in debits), 2) != flt(fee.fee_amount, 2):
		return False
	return all(_bank_status(row.bank_transaction) == "Reconciled" for row in debits)


def _debits_for(doc, fee):
	return [row for row in doc.fee_debits if row.settlement_register_fee == fee.name]


def _bank_status(bank_transaction):
	if not bank_transaction:
		return None
	return frappe.db.get_value("Bank Transaction", bank_transaction, "status")


def _set_bullets(doc):
	settings = get_source_settings(doc.company, doc.source)
	create_payment = bool(settings and cint(settings.create_payment_if_missing))
	for row in doc.payments:
		if row.payment_entry or row.sales_invoice:
			row.row_bullet = "Green"
		elif (
			create_payment
			and row.customer
			and doc.clearing_account
			and flt(row.payment_amount)
			and not _is_reversal(row)
		):
			row.row_bullet = "Yellow"
		else:
			row.row_bullet = "Red"
	for row in doc.fees:
		if doc.source == "MAIB POS":
			row.row_bullet = "Green" if _debits_ready(doc, row) else "Red"
			continue
		if row.journal_entry or row.purchase_invoice or not flt(row.fee_amount):
			row.row_bullet = "Green"
		elif doc.source in INVOICE_FEE_SOURCES and row.credit_date and doc.clearing_account:
			row.row_bullet = "Yellow"
		elif row.credit_date and flt(row.fee_amount) and doc.clearing_account and doc.fee_account:
			row.row_bullet = "Yellow"
		else:
			row.row_bullet = "Red"
	for row in doc.deposits:
		row.row_bullet = "Green" if _bank_status(row.bank_transaction) == "Reconciled" else "Red"


def _set_totals(doc):
	doc.total_payment = sum(flt(row.payment_amount) for row in doc.payments)
	doc.total_fee = sum(flt(row.fee_amount) for row in doc.payments)
	doc.total_net = sum(flt(row.net_amount) for row in doc.payments)


def _collapse_dated_rows(doc, table, date_field):
	kept = {}
	for row in list(doc.get(table)):
		if not row.get(date_field):
			doc.remove(row)
			continue
		credit_date = str(getdate(row.get(date_field)))
		if credit_date not in kept:
			kept[credit_date] = row
			continue
		if table == "fees":
			for debit in doc.fee_debits:
				if debit.settlement_register_fee == row.name:
					debit.settlement_register_fee = kept[credit_date].name
		doc.remove(row)
	return kept


def _sum_rows(rows, credit_date, field):
	return sum(flt(row.get(field)) for row in rows if str(getdate(row.transfer_date)) == credit_date)


def _filled_reference(row):
	for field in ("journal_entry", "payment_entry", "bank_transaction", "sales_invoice"):
		if row.get(field):
			return field, row.get(field)
	return None


def _is_reversal(row):
	return any(flt(row.get(field)) for field in ("reversal_amount", "reversal_cash_amount", "reversed_fee"))


_CANCELLED_LINK_FIELDS = {
	"Journal Entry": "journal_entry",
	"Payment Entry": "payment_entry",
}
_LINK_CHILD_TABLES = (
	"Settlement Register Payment",
	"Settlement Register Fee",
	"Settlement Register Fee Debit",
	"Settlement Register Deposit",
	"Settlement Register Reference",
)


def release_cancelled_document(doctype, name):
	field = _CANCELLED_LINK_FIELDS[doctype]
	parents = set()
	for child in _LINK_CHILD_TABLES:
		if not frappe.get_meta(child).has_field(field):
			continue
		parents.update(
			frappe.get_all(
				child,
				filters={"parenttype": "Settlement Register", field: name},
				pluck="parent",
			)
		)
	if doctype == "Journal Entry":
		register = frappe.db.get_value("Journal Entry", name, "settlement_register")
		if register:
			parents.add(register)
	for register in parents:
		_release_register_link(register, field, name)


def release_journal_links(register, journal_entry):
	_release_register_link(register, "journal_entry", journal_entry)


def release_journal_register_link(register):
	"""Drop the reverse link before delete checks it.

	The fee journal keeps ``settlement_register`` after the register is
	cancelled. A static link blocks deletion even when that journal is cancelled.
	"""
	if not register or not frappe.get_meta("Journal Entry").has_field("settlement_register"):
		return
	frappe.db.set_value(
		"Journal Entry",
		{"settlement_register": register},
		"settlement_register",
		None,
		update_modified=False,
	)


def _release_register_link(register, field, name):
	if not register or frappe.db.get_value("Settlement Register", register, "docstatus") != 1:
		return
	if ("Settlement Register", register) in frappe.flags.currently_saving:
		_clear_stored_links(register, field, name)
		return
	doc = frappe.get_doc("Settlement Register", register)
	_clear_doc_links(doc, field, name)
	_link_fee_payments(doc)
	_set_bullets(doc)
	sync_reference_rows(doc)
	doc.status = "Reconciled" if register_is_reconciled(doc) else "Unreconciled"
	_store_released_register(doc)


def _clear_doc_links(doc, field, name):
	for row in doc.payments:
		if row.get(field) != name:
			continue
		row.set(field, None)
		if field == "payment_entry":
			row.payment_created = 0
	for row in doc.fees:
		if row.get(field) != name:
			continue
		row.set(field, None)
		if field == "journal_entry":
			row.journal_created = 0
	for row in (*doc.fee_debits, *doc.deposits, *doc.reference_rows):
		if row.get(field) == name:
			row.set(field, None)


def _clear_stored_links(register, field, name):
	for child in _LINK_CHILD_TABLES:
		if not frappe.get_meta(child).has_field(field):
			continue
		for row_name in frappe.get_all(
			child,
			filters={"parent": register, field: name},
			pluck="name",
		):
			values = {field: None}
			if child == "Settlement Register Payment" and field == "payment_entry":
				values["payment_created"] = 0
			if child == "Settlement Register Fee" and field == "journal_entry":
				values["journal_created"] = 0
			frappe.db.set_value(child, row_name, values, update_modified=False)


def _store_released_register(doc):
	for row in doc.payments:
		frappe.db.set_value(
			row.doctype,
			row.name,
			{
				"payment_entry": row.payment_entry,
				"sales_invoice": row.sales_invoice,
				"payment_created": row.payment_created,
				"row_bullet": row.row_bullet,
			},
			update_modified=False,
		)
	for row in doc.fees:
		frappe.db.set_value(
			row.doctype,
			row.name,
			{
				"journal_entry": row.journal_entry,
				"journal_created": row.journal_created,
				"payment_entry": row.payment_entry,
				"external_number": row.external_number,
				"row_bullet": row.row_bullet,
			},
			update_modified=False,
		)
	for row in doc.fee_debits:
		frappe.db.set_value(row.doctype, row.name, "journal_entry", row.journal_entry, update_modified=False)
	for row in doc.deposits:
		frappe.db.set_value(
			row.doctype,
			row.name,
			{
				"payment_entry": row.payment_entry,
				"journal_entry": row.journal_entry,
				"row_bullet": row.row_bullet,
			},
			update_modified=False,
		)
	_replace_reference_rows(doc)
	frappe.db.set_value("Settlement Register", doc.name, "status", doc.status, update_modified=False)


def _cancel_linked(doctype, name):
	if not frappe.db.exists(doctype, name):
		return
	linked = frappe.get_doc(doctype, name)
	if linked.docstatus == 1:
		linked.flags.ignore_links = True
		linked.cancel()


def _normalize(value):
	return "".join(str(value or "").split()).casefold()
