# Copyright (c) 2026, Evgheni Nemerenco and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils.file_manager import save_file

from erpnext_moldova_settlements.moldova_settlements.parsers.register_file import DEPOSIT_PATTERNS
from erpnext_moldova_settlements.moldova_settlements.parsers.sample_workbook import (
	ecomm_daily_file,
	megamega_file,
	novapay_file,
	pos_month_file,
)
from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register import (
	identify_payments,
)
from erpnext_moldova_settlements.moldova_settlements.register import (
	_invoice_reference_field,
	create_payment_entries,
	_deposit_matches,
	fill_deposit_transactions,
	fill_fee_debits,
	fill_payment_documents,
)

COMPANY = "_Settlements Co"
_ONE_PAYMENT = [{"payment": "100.00", "fee": "3.00", "net": "97.00", "external": "SHIP-1001"}]
_INVOICE_PDF = (
	b"%PDF-1.3\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<\n/Producer (pypdf)\n>>\nendobj\n"
	b"2 0 obj\n<<\n/Type /Pages\n/Count 1\n/Kids [ 4 0 R ]\n>>\nendobj\n"
	b"3 0 obj\n<<\n/Type /Catalog\n/Pages 2 0 R\n>>\nendobj\n"
	b"4 0 obj\n<<\n/Type /Page\n/Resources <<\n>>\n/MediaBox [ 0.0 0.0 72 72 ]\n/Parent 2 0 R\n>>\nendobj\n"
	b"xref\n0 5\n0000000000 65535 f \n0000000015 00000 n \n0000000054 00000 n \n"
	b"0000000113 00000 n \n0000000162 00000 n \ntrailer\n<<\n/Size 5\n/Root 3 0 R\n/Info 1 0 R\n>>\n"
	b"startxref\n254\n%%EOF\n"
)
test_ignore = [
	"Account",
	"Bank Account",
	"Bank Transaction",
	"Company",
	"Currency",
	"Customer",
	"Journal Entry",
	"Mode of Payment",
	"Payment Entry",
	"Purchase Invoice",
	"Purchase eFactura",
	"Sales Invoice",
	"Supplier",
	"Settlement Register",
	"Settlement Register Deposit",
	"Settlement Register Fee",
]


class TestSettlementRegister(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		_ensure_currency()
		_ensure_company()
		cls.clearing = _ledger(COMPANY, "Asset", "_Settlements Clearing", "Bank")
		cls.other_bank = _ledger(COMPANY, "Asset", "_Settlements Other Bank", "Bank")
		cls.fee = _ledger(COMPANY, "Expense", "_Settlements Fee")
		cls.income = _ledger(COMPANY, "Income", "_Settlements Income", "Income Account")
		cls.customer = _customer("_Settlements Customer")
		cls.other_customer = _customer("_Settlements Other Customer")
		cls.supplier = _supplier("_Settlements Payer")
		cls.other_supplier = _supplier("_Settlements Other Payer")
		cls.mode = _mode_of_payment(cls.clearing)
		cls.bank_account = _bank_account(cls.clearing)
		cls.item = _item()
		_fiscal_year()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self._settings(create_payment_if_missing=1, search_payments=1)

	def test_same_file_does_not_create_a_second_register(self):
		first = self.from_file(novapay_file("10000000011", _ONE_PAYMENT))
		self.assertEqual(first.register_number, "NP-10000000011")
		self.assertTrue(first.name.startswith("STR-"))
		self.assertEqual(len(first.payments), 1)
		second = frappe.new_doc("Settlement Register")
		second.source_file = first.source_file
		second.company = COMPANY
		self.assertRaises(frappe.ValidationError, second.insert)
		self.assertEqual(
			frappe.db.count(
				"Settlement Register",
				{"register_number": "NP-10000000011", "docstatus": ["<", 2]},
			),
			1,
		)

	def test_file_amounts_are_stored_as_read(self):
		doc = self.from_file(novapay_file("10000000012", _ONE_PAYMENT))
		row = doc.payments[0]
		self.assertEqual(round(row.payment_amount, 2), 100)
		self.assertEqual(round(row.fee_amount, 2), 3)
		self.assertEqual(round(row.net_amount, 2), 97)
		self.assertEqual(len(doc.fees), 1)
		self.assertEqual(round(doc.fees[0].fee_amount, 2), 3)
		self.assertEqual(round(doc.deposits[0].transfer_amount, 2), 97)

		mega = self.from_file(megamega_file())
		self.assertEqual(len(mega.fees), 1)
		self.assertEqual(round(mega.payments[0].fee_amount, 2), 13)
		self.assertEqual(round(mega.payments[0].net_amount, 2), 87)
		self.assertEqual(round(mega.deposits[0].transfer_amount, 2), 87)

	def test_submit_posts_one_fee_journal_and_no_payment(self):
		doc = self.from_file(novapay_file("10000000013", _ONE_PAYMENT))
		payment = self.payment(doc.payments[0].payment_amount)
		doc.submit()
		doc.reload()
		self.assertEqual(doc.status, "Unreconciled")
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertEqual(len(doc.fees), 1)
		self.assertFalse(doc.fees[0].journal_entry)
		self.assertEqual(doc.fees[0].journal_created, 0)
		self.assertEqual(
			frappe.db.count("Journal Entry", {"settlement_register": doc.name, "docstatus": 1}),
			0,
		)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment, "docstatus"), 1)

	def test_cancelled_register_can_be_imported_again(self):
		source = novapay_file("10000000014", _ONE_PAYMENT)
		doc = self.from_file(source)
		doc.submit()
		self.assertFalse(doc.fees[0].journal_entry)
		doc.cancel()
		again = self.from_file(source)
		self.assertEqual(again.register_number, "NP-10000000014")
		self.assertEqual(doc.register_number, "NP-10000000014")
		self.assertNotEqual(again.name, doc.name)
		self.assertTrue(again.name.startswith("STR-"))
		self.assertEqual(again.docstatus, 0)
		self.assertEqual(doc.docstatus, 2)
		third = frappe.new_doc("Settlement Register")
		third.source_file = again.source_file
		third.company = COMPANY
		self.assertRaises(frappe.ValidationError, third.insert)

	def test_deleted_draft_is_replaced_when_the_inbox_handler_runs_again(self):
		mail = self._inbox_with_register_file(novapay_file("10000000015", _ONE_PAYMENT))
		first = self._run_inbox_handler(mail)
		self.assertEqual(frappe.db.get_value("Settlement Register", first, "docstatus"), 0)
		frappe.delete_doc("Settlement Register", first)
		self.assertFalse(frappe.db.exists("Settlement Register", first))
		queued = self._inbox_handler_row(mail)
		self.assertEqual(queued.status, "Queued")
		self.assertFalse(queued.reference_name)
		second = self._run_inbox_handler(mail)
		self.assertEqual(frappe.db.get_value("Settlement Register", second, "docstatus"), 0)
		self.assertEqual(frappe.db.get_value("Settlement Register", second, "supplier_inbox_email"), mail)
		row = self._inbox_handler_row(mail)
		self.assertEqual(row.status, "Processed")
		self.assertEqual(row.reference_doctype, "Settlement Register")
		self.assertEqual(row.reference_name, second)

	def test_cancelled_register_is_replaced_when_the_inbox_handler_runs_again(self):
		mail = self._inbox_with_register_file(novapay_file("10000000016", _ONE_PAYMENT))
		first = self._run_inbox_handler(mail)
		frappe.get_doc("Settlement Register", first).submit()
		frappe.get_doc("Settlement Register", first).cancel()
		self.assertEqual(frappe.db.get_value("Settlement Register", first, "docstatus"), 2)
		queued = self._inbox_handler_row(mail)
		self.assertEqual(queued.status, "Queued")
		self.assertEqual(queued.reference_name, first)
		second = self._run_inbox_handler(mail)
		self.assertNotEqual(second, first)
		self.assertEqual(frappe.db.get_value("Settlement Register", second, "docstatus"), 0)
		self.assertEqual(frappe.db.get_value("Settlement Register", second, "supplier_inbox_email"), mail)
		row = self._inbox_handler_row(mail)
		self.assertEqual(row.status, "Processed")
		self.assertEqual(row.reference_name, second)

	def test_cancelled_register_can_be_deleted_while_its_journal_entry_remains(self):
		doc = self.from_file(novapay_file("10000000017", _ONE_PAYMENT))
		doc.submit()
		doc = self.allocate_invoice(doc, self.commission_invoice(3))
		journal = doc.fees[0].journal_entry
		self.assertTrue(journal)
		doc.cancel()
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "settlement_register"), doc.name)
		frappe.delete_doc("Settlement Register", doc.name)
		self.assertFalse(frappe.db.exists("Settlement Register", doc.name))
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 2)
		self.assertFalse(frappe.db.get_value("Journal Entry", journal, "settlement_register"))

	def test_journal_entry_can_be_cancelled_while_the_register_points_at_it(self):
		from frappe.desk.form.linked_with import get_submitted_linked_docs

		doc = self.from_file(novapay_file("10000000018", _ONE_PAYMENT))
		doc.submit()
		doc = self.allocate_invoice(doc, self.commission_invoice(3))
		journal = doc.fees[0].journal_entry
		linked = get_submitted_linked_docs("Settlement Register", doc.name)["docs"]
		self.assertIn({"doctype": "Journal Entry", "name": journal, "docstatus": 1}, linked)
		ignored = get_submitted_linked_docs(
			"Settlement Register", doc.name, ["Journal Entry", "Payment Entry"]
		)["docs"]
		self.assertFalse(any(row["doctype"] == "Journal Entry" for row in ignored))
		frappe.get_doc("Journal Entry", journal).cancel()
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 2)
		self.assertFalse(frappe.db.get_value("Settlement Register Fee", {"parent": doc.name}, "journal_entry"))
		doc.reload()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.status, "Unreconciled")
		self.assertFalse(doc.fees[0].journal_entry)
		self.assertEqual(doc.fees[0].journal_created, 0)
		doc.cancel()
		self.assertEqual(doc.docstatus, 2)

	def test_manual_payment_link_must_match_amount_account_and_currency(self):
		doc = self.register(
			"NovaPay",
			"NP-manual-amount",
			[self.row(100, 3, 97, "SHMD-AMOUNT")],
		)
		wrong_amount = self.payment(90)
		doc.payments[0].payment_entry = wrong_amount
		self.assertRaises(frappe.ValidationError, doc.save)
		self.assertRaises(frappe.ValidationError, doc.submit)

		doc = self.register(
			"NovaPay",
			"NP-manual-account",
			[self.row(100, 3, 97, "SHMD-ACCOUNT")],
		)
		wrong_account = self.payment(100, paid_to=self.other_bank)
		doc.payments[0].payment_entry = wrong_account
		self.assertRaises(frappe.ValidationError, doc.save)

		doc = self.register(
			"NovaPay",
			"NP-manual-currency",
			[self.row(100, 3, 97, "SHMD-CURRENCY")],
		)
		other_currency = self.payment(100)
		frappe.db.set_value("Payment Entry", other_currency, "paid_to_account_currency", "USD")
		doc.payments[0].payment_entry = other_currency
		self.assertRaises(frappe.ValidationError, doc.save)

		doc = self.register(
			"NovaPay",
			"NP-manual-ok",
			[self.row(100, 3, 97, "SHMD-OK")],
		)
		doc.payments[0].payment_entry = self.payment(100)
		doc.save()
		self.assertEqual(doc.payments[0].customer, self.customer)

	def test_manual_invoice_link_must_match_amount_and_clearing_account(self):
		invoice = self.pos_invoice(100)
		doc = self.register(
			"MAIB POS",
			"MAIB-manual-invoice",
			[self.row(80, 2, 78, "RRN-WRONG")],
		)
		doc.payments[0].sales_invoice = invoice
		self.assertRaises(frappe.ValidationError, doc.save)

		doc = self.register(
			"MAIB POS",
			"MAIB-manual-invoice-ok",
			[self.row(100, 2.5, 97.5, "RRN-OK")],
		)
		doc.payments[0].sales_invoice = invoice
		doc.save()
		self.assertEqual(doc.payments[0].sales_invoice, invoice)

	def test_search_fills_an_empty_row_and_keeps_a_manual_link(self):
		kept = self.payment(100)
		self.payment(100)
		doc = self.register(
			"NovaPay",
			"NP-search",
			[
				self.row(100, 3, 97, "SHMD-KEPT", customer=self.customer),
				self.row(40, 1, 39, "SHMD-EMPTY"),
			],
		)
		doc.payments[0].payment_entry = kept
		self.payment(40)
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].payment_entry, kept)
		self.assertEqual(doc.payments[0].customer, self.customer)
		self.assertTrue(doc.payments[1].payment_entry)
		self.assertNotEqual(doc.payments[1].payment_entry, kept)
		self.assertEqual(doc.payments[1].customer, self.customer)

	def test_identify_payments_fills_the_response_and_leaves_the_register(self):
		self._settings(create_payment_if_missing=1, search_payments=1)
		self.payment(40)
		doc = self.register(
			"NovaPay",
			"NP-identify-form",
			[self.row(40, 1, 39, "SHMD-FORM")],
		)
		modified = frappe.db.get_value("Settlement Register", doc.name, "modified")
		result = identify_payments(doc.as_dict())
		doc.reload()
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertEqual(frappe.db.get_value("Settlement Register", doc.name, "modified"), modified)
		self.assertEqual(result["payments"][0]["name"], doc.payments[0].name)
		self.assertTrue(result["payments"][0]["payment_entry"])
		self.assertEqual(result["payments"][0]["customer"], self.customer)

	def test_selected_customer_is_not_replaced(self):
		self.payment(100)
		doc = self.register(
			"NovaPay",
			"NP-customer",
			[self.row(100, 3, 97, "SHMD-OTHER", customer=self.other_customer)],
		)
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].customer, self.other_customer)
		self.assertFalse(doc.payments[0].payment_entry)

	def test_register_submits_without_a_customer(self):
		self._settings(create_payment_if_missing=1, search_payments=1)
		settings = frappe.get_single("Settlements Settings")
		for row in settings.sources:
			if row.company == COMPANY and row.source == "NovaPay":
				row.default_customer = None
		settings.save()
		doc = self.register(
			"NovaPay",
			"NP-no-customer",
			[self.row(100, 3, 97, "SHMD-NOCUST")],
		)
		self.assertFalse(doc.payments[0].customer)
		doc.submit()
		doc.reload()
		self.assertEqual(doc.docstatus, 1)
		self.assertFalse(doc.payments[0].customer)
		self.assertEqual(doc.status, "Unreconciled")
		self.assertFalse(doc.fees[0].journal_entry)

	def test_customer_can_be_changed_after_submit(self):
		doc = self.register(
			"NovaPay",
			"NP-change-customer",
			[self.row(100, 3, 97, "SHMD-CHANGE")],
		)
		doc.submit()
		doc.reload()
		self.assertEqual(doc.payments[0].customer, self.customer)
		doc.payments[0].customer = self.other_customer
		doc.save()
		doc.reload()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.payments[0].customer, self.other_customer)
		self.assertFalse(doc.payments[0].payment_entry)

	def test_cancelling_a_created_payment_leaves_the_register_submitted(self):
		doc = self.register(
			"NovaPay",
			"NP-cancel-payment",
			[self.row(100, 3, 97, "SHMD-CANCEL-PE")],
		)
		doc.submit()
		create_payment_entries(doc)
		doc.save()
		doc.reload()
		payment = doc.payments[0].payment_entry
		bank_transaction = self.bank_transaction(
			deposit=97,
			description="PLATA PENTRU RAMBURS",
			supplier=self.supplier,
		)
		frappe.db.set_value("Bank Transaction", bank_transaction, "status", "Reconciled")
		doc.deposits[0].bank_transaction = bank_transaction
		doc.save()
		doc.reload()
		self.assertEqual(doc.status, "Reconciled")
		frappe.get_doc("Payment Entry", payment).cancel()
		self.assertEqual(frappe.db.get_value("Payment Entry", payment, "docstatus"), 2)
		doc.reload()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.status, "Unreconciled")
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertEqual(doc.payments[0].payment_created, 0)
		self.assertFalse(any(row.payment_entry == payment for row in doc.reference_rows))
		self.assertFalse(doc.fees[0].journal_entry)

	def test_submit_does_not_search_or_create_a_payment(self):
		doc = self.register(
			"NovaPay",
			"NP-no-search",
			[self.row(100, 3, 97, "SHMD-NOSRCH")],
		)
		self.payment(100)
		doc.submit()
		doc.reload()
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertEqual(doc.status, "Unreconciled")
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": "SHMD-NOSRCH"}), 0)

	def test_create_payment_uses_the_row_amount_and_mode(self):
		row = self.row(100, 3, 97, "SHMD-CREATE")
		row["payment_date"] = "2026-09-01"
		doc = self.register("NovaPay", "NP-create", [row])
		doc.submit()
		create_payment_entries(doc)
		doc.save()
		doc.reload()
		payment = frappe.get_doc("Payment Entry", doc.payments[0].payment_entry)
		self.assertEqual(payment.paid_amount, 100)
		self.assertEqual(payment.paid_to, self.clearing)
		self.assertEqual(payment.mode_of_payment, self.mode)
		self.assertEqual(payment.party, self.customer)
		self.assertEqual(str(payment.posting_date), "2026-09-01")
		self.assertEqual(str(payment.reference_date), "2026-09-01")
		self.assertEqual(doc.payments[0].payment_created, 1)
		create_payment_entries(doc)
		doc.save()
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": "SHMD-CREATE"}), 1)

	def test_found_payment_is_not_created_again(self):
		doc = self.register(
			"NovaPay",
			"NP-found",
			[self.row(100, 3, 97, "SHMD-FOUND")],
		)
		existing = self.payment(100)
		doc.payments[0].payment_entry = existing
		doc.submit()
		create_payment_entries(doc)
		doc.save()
		self.assertEqual(doc.payments[0].payment_entry, existing)
		self.assertEqual(doc.payments[0].payment_created, 0)

	def test_disabled_creation_leaves_the_register_unreconciled(self):
		self._settings(create_payment_if_missing=0, search_payments=1)
		doc = self.register(
			"NovaPay",
			"NP-nocreate",
			[self.row(100, 3, 97, "SHMD-NOCREATE")],
		)
		doc.submit()
		doc.reload()
		self.assertEqual(doc.status, "Unreconciled")
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertRaises(frappe.ValidationError, lambda: create_payment_entries(doc))

	def test_maib_pos_groups_by_transfer_date_and_posts_no_fee_journal(self):
		doc = self.from_file(pos_month_file("aDetailPayRep_lunar_autorizat20261002_Sample SmartPOS.xlsx"))
		self.assertEqual(len(doc.fees), 2)
		self.assertEqual(len(doc.deposits), 2)
		self.assertEqual(round(sum(row.transfer_amount for row in doc.deposits), 2), 140)
		self.assertEqual(round(sum(row.fee_amount for row in doc.fees), 2), 2)
		doc.submit()
		doc.reload()
		self.assertEqual(doc.status, "Unreconciled")
		self.assertTrue(all(not row.journal_entry for row in doc.fees))
		self.assertFalse(frappe.db.exists("Journal Entry", {"settlement_register": doc.name}))

	def test_daily_ecomm_adopts_the_monthly_documents_without_creating_new_ones(self):
		daily = self.from_file(ecomm_daily_file("aDetailPayEcommRep_decontat20260909_Ecomm Sample.xlsx"))
		monthly = self.register(
			"MAIB Ecomm",
			"MAIB-E1000001-2026-09-01-2026-09-30",
			[
				{
					"transfer_date": "2026-09-09",
					"payment_date": "2026-09-08",
					"payment_amount": 100,
					"fee_amount": 3,
					"net_amount": 97,
					"external_number": "RRN-SAMPLE-1",
				}
			],
		)
		bank = self.bank_transaction(
			deposit=monthly.deposits[0].transfer_amount,
			description="Transfer pentru operatiuni de acceptare a cardurilor la plata Ecomm",
			supplier=self.supplier,
		)
		monthly.deposits[0].bank_transaction = bank
		monthly.save()
		monthly.submit()
		create_payment_entries(monthly)
		monthly.save()
		payment = monthly.payments[0].payment_entry
		journal = monthly.fees[0].journal_entry
		self.assertTrue(payment)
		self.assertTrue(journal)

		daily.reload()
		self.assertFalse(daily.payments[0].payment_entry)
		self.assertFalse(daily.fees[0].journal_entry)
		self.assertFalse(daily.deposits[0].bank_transaction)
		payments_before = frappe.db.count("Payment Entry")
		journals_before = frappe.db.count("Journal Entry")

		found = identify_payments(daily.as_dict())
		self.assertEqual(found["payments"][0]["payment_entry"], payment)
		self.assertEqual(found["fees"][0]["journal_entry"], journal)
		self.assertEqual(found["deposits"][0]["bank_transaction"], bank)
		daily.reload()
		self.assertFalse(daily.payments[0].payment_entry)
		self.assertEqual(frappe.db.count("Payment Entry"), payments_before)
		self.assertEqual(frappe.db.count("Journal Entry"), journals_before)

		daily.save()
		daily.reload()
		self.assertEqual(daily.payments[0].payment_entry, payment)
		self.assertEqual(daily.payments[0].payment_created, 0)
		self.assertEqual(daily.fees[0].journal_entry, journal)
		self.assertEqual(daily.fees[0].journal_created, 0)
		self.assertEqual(daily.deposits[0].bank_transaction, bank)
		self.assertFalse(daily.coverage_gaps)

		daily.submit()
		daily.reload()
		self.assertEqual(daily.fees[0].journal_entry, journal)
		self.assertEqual(daily.fees[0].journal_created, 0)
		self.assertEqual(frappe.db.count("Journal Entry", {"settlement_register": daily.name}), 0)
		self.assertEqual(frappe.db.count("Payment Entry"), payments_before)
		create_payment_entries(daily)
		daily.save()
		daily.reload()
		self.assertEqual(daily.payments[0].payment_entry, payment)
		self.assertEqual(daily.payments[0].payment_created, 0)
		self.assertEqual(frappe.db.count("Payment Entry"), payments_before)

	def test_maib_ecomm_posts_one_fee_journal_without_a_reference_number(self):
		doc = self.from_file(ecomm_daily_file("aDetailPayEcommRep_decontat20260909_Ecomm Sample.xlsx"))
		self.assertEqual(round(doc.deposits[0].transfer_amount, 2), 97)
		doc.submit()
		doc.reload()
		journal = frappe.get_doc("Journal Entry", doc.fees[0].journal_entry)
		self.assertFalse(journal.cheque_no)
		fee_debit = [row.debit_in_account_currency for row in journal.accounts if row.account == self.fee]
		self.assertEqual([round(amount, 2) for amount in fee_debit], [3])

	def test_novapay_deposit_search_links_the_net_payout(self):
		doc = self.register(
			"NovaPay",
			"NP-payout",
			[self.row(100, 3, 97, "SHMD-PAYOUT")],
		)
		description = (
			"PLATA PENTRU RAMBURS PRIMIT CONFORM CONTRACT NR 100 DIN 01.01.2026"
			"A. TO TAL 97 MDL, FARA TVA"
		)
		match = self.bank_transaction(deposit=97, description=description, supplier=self.supplier)
		self.bank_transaction(deposit=100, description=description, supplier=self.supplier)
		self.bank_transaction(deposit=97, description="Incasare din alta sursa", supplier=self.supplier)
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, match)
		self.assertEqual(round(doc.deposits[0].transfer_amount, 2), 97)

	def test_novapay_deposit_search_does_not_replace_a_chosen_payout(self):
		doc = self.register(
			"NovaPay",
			"NP-kept-payout",
			[self.row(100, 3, 97, "SHMD-KEPT")],
		)
		chosen = self.bank_transaction(deposit=10, description="manual")
		doc.deposits[0].bank_transaction = chosen
		self.bank_transaction(
			deposit=97,
			description="PLATA PENTRU RAMBURS PRIMIT CONFORM CONTRACT NR 100",
			supplier=self.supplier,
		)
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, chosen)

	def test_novapay_deposit_search_leaves_the_row_empty_when_two_payouts_match(self):
		doc = self.register(
			"NovaPay",
			"NP-two-payouts",
			[self.row(100, 3, 97, "SHMD-TWO")],
		)
		description = "PLATA PENTRU RAMBURS PRIMIT"
		self.bank_transaction(deposit=97, description=description, supplier=self.supplier)
		self.bank_transaction(deposit=97, description=description, supplier=self.supplier)
		fill_deposit_transactions(doc)
		self.assertFalse(doc.deposits[0].bank_transaction)

	def test_maib_ecomm_deposit_search_links_the_net_payout(self):
		doc = self.register(
			"MAIB Ecomm",
			"MAIB-E-payout",
			[self.row(100, 10, 90, "RRN-SAMPLE-1")],
		)
		description = (
			"Transfer pentru operatiuni de accep tare a cardurilor la plata Ecomm "
			"SAMPLE MERCHANT S.R.L. ( MDL 90.00 )"
		)
		match = self.bank_transaction(deposit=90, description=description, supplier=self.supplier)
		self.bank_transaction(
			deposit=90,
			description="Transfer pentru operatiuni de acceptare a cardurilor",
			supplier=self.supplier,
		)
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, match)
		self.assertEqual(round(doc.deposits[0].transfer_amount, 2), 90)

	def test_maib_pos_deposit_search_skips_an_ecomm_payout(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-pos-not-ecomm",
			[self.row(90, 0, 90, "RRN-POS-NET")],
		)
		self.bank_transaction(
			deposit=90,
			description=(
				"Transfer pentru operatiuni de acceptare a cardurilor la plata Ecomm "
				"SAMPLE MERCHANT S.R.L. ( MDL 90.00 )"
			),
			supplier=self.supplier,
		)
		match = self.bank_transaction(
			deposit=90,
			description="Transfer pentru operatiuni de acceptare a cardurilor",
			supplier=self.supplier,
		)
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, match)

	def test_maib_pos_weekend_payouts_link_on_the_next_working_day(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-weekend",
			[
				self.row(41.07, 0, 41.07, "RRN-SAT", transfer_date="2026-09-05"),
				self.row(42.08, 0, 42.08, "RRN-SUN", transfer_date="2026-09-06"),
			],
		)
		description = "Transfer pentru operatiuni de acceptare a cardurilor"
		saturday = self.bank_transaction(
			deposit=41.07, description=description, supplier=self.supplier, date="2026-09-07"
		)
		sunday = self.bank_transaction(
			deposit=42.08, description=description, supplier=self.supplier, date="2026-09-07"
		)
		fill_deposit_transactions(doc)
		by_date = {str(frappe.utils.getdate(row.credit_date)): row.bank_transaction for row in doc.deposits}
		self.assertEqual(by_date["2026-09-05"], saturday)
		self.assertEqual(by_date["2026-09-06"], sunday)

	def test_maib_deposit_search_reaches_ten_days_and_stops(self):
		description = "Transfer pentru operatiuni de acceptare a cardurilor"
		ecomm = (
			"Transfer pentru operatiuni de acceptare a cardurilor la plata Ecomm "
			"SAMPLE MERCHANT S.R.L. ( MDL 44.44 )"
		)
		match = self.bank_transaction(
			deposit=44.44, description=ecomm, supplier=self.supplier, date="2026-07-11"
		)
		self.bank_transaction(deposit=44.45, description=description, supplier=self.supplier, date="2026-07-12")
		doc = self._payout_search_doc("MAIB Ecomm")
		row = frappe._dict(credit_date="2026-07-01", transfer_amount=44.44)
		self.assertEqual(_deposit_matches(doc, row, ecomm, self.supplier, set())[0].name, match)
		later = frappe._dict(credit_date="2026-07-01", transfer_amount=44.45)
		self.assertFalse(_deposit_matches(doc, later, description, self.supplier, set()))
		novapay = self._payout_search_doc("NovaPay")
		self.bank_transaction(
			deposit=44.46,
			description="PLATA PENTRU RAMBURS PRIMIT CONFORM CONTRACT NR 100",
			supplier=self.supplier,
			date="2026-07-02",
		)
		self.assertFalse(
			_deposit_matches(
				novapay,
				frappe._dict(credit_date="2026-07-01", transfer_amount=44.46),
				"PLATA PENTRU RAMBURS PRIMIT",
				self.supplier,
				set(),
			)
		)

	def test_maib_deposit_search_keeps_the_statement_date(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-same-day-first",
			[self.row(62.22, 0, 62.22, "RRN-SAME-DAY", transfer_date="2026-08-02")],
		)
		description = "Transfer pentru operatiuni de acceptare a cardurilor"
		same_day = self.bank_transaction(
			deposit=62.22, description=description, supplier=self.supplier, date="2026-08-02"
		)
		self.bank_transaction(deposit=62.22, description=description, supplier=self.supplier, date="2026-08-03")
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, same_day)

	def test_maib_deposit_search_does_not_skip_an_ambiguous_day(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-ambiguous-day",
			[self.row(61.11, 0, 61.11, "RRN-AMBIGUOUS", transfer_date="2026-08-01")],
		)
		description = "Transfer pentru operatiuni de acceptare a cardurilor"
		self.bank_transaction(deposit=61.11, description=description, supplier=self.supplier, date="2026-08-01")
		self.bank_transaction(deposit=61.11, description=description, supplier=self.supplier, date="2026-08-01")
		self.bank_transaction(deposit=61.11, description=description, supplier=self.supplier, date="2026-08-02")
		fill_deposit_transactions(doc)
		self.assertFalse(doc.deposits[0].bank_transaction)

	def test_megamega_deposit_search_links_the_net_payout(self):
		doc = self.register(
			"MegaMega",
			"MM-payout",
			[self.row(100, 18.6, 81.4, "MM-1")],
		)
		match = self.bank_transaction(
			deposit=81.4,
			description="Conform contractul nr 100 din 01.01.2026",
			supplier=self.supplier,
		)
		self.bank_transaction(
			deposit=81.4,
			description="Conform contractul nr 100 din 01.01.2026",
			supplier=self.other_supplier,
		)
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, match)

	def test_megamega_deposit_search_follows_a_payment_that_arrives_later(self):
		doc = self.register(
			"MegaMega",
			"MM-late-payout",
			[self.row(183, 34.04, 148.96, "MM-LATE", transfer_date="2026-11-03")],
		)
		doc.payments[0].payment_date = "2026-11-23"
		doc.save()
		description = "Conform contractul"
		match = self.bank_transaction(
			deposit=148.96, description=description, supplier=self.supplier, date="2026-11-24"
		)
		self.bank_transaction(
			deposit=148.96, description=description, supplier=self.supplier, date="2026-12-04"
		)
		fill_deposit_transactions(doc)
		self.assertEqual(doc.deposits[0].bank_transaction, match)

	def test_megamega_deposit_search_stays_on_the_transfer_date_when_it_is_later(self):
		doc = self.register(
			"MegaMega",
			"MM-transfer-day",
			[self.row(100, 13, 87, "MM-DAY", transfer_date="2026-07-06")],
		)
		doc.payments[0].payment_date = "2026-06-17"
		doc.save()
		self.bank_transaction(
			deposit=87,
			description="Conform contractul nr 100",
			supplier=self.supplier,
			date="2026-07-07",
		)
		fill_deposit_transactions(doc)
		self.assertFalse(doc.deposits[0].bank_transaction)

	def test_fee_debit_search_adds_missing_rows_and_keeps_existing_ones(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-debits",
			[self.row(100, 3, 97, "RRN-DEBIT")],
		)
		description = "Retinerea comisionului-operatiunile acceptare card"
		first = self.bank_transaction(withdrawal=1, description=description, supplier=self.supplier)
		second = self.bank_transaction(withdrawal=2, description=description, supplier=self.supplier)
		doc.append(
			"fee_debits",
			{"settlement_register_fee": doc.fees[0].name, "bank_transaction": first, "amount": 1},
		)
		fill_fee_debits(doc)
		debits = [row.bank_transaction for row in doc.fee_debits]
		self.assertEqual(debits, [first, second])

	def test_fee_debit_search_takes_a_card_type_subset(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-fee-subset",
			[self.row(100, 3.03, 96.97, "RRN-FEE-SUBSET", transfer_date="2026-04-14")],
		)
		description = "Retinerea comisionului-operatiunile acceptare card"
		first = self.bank_transaction(
			withdrawal=1.21, description=description, supplier=self.supplier, date="2026-04-14"
		)
		second = self.bank_transaction(
			withdrawal=1.82, description=description, supplier=self.supplier, date="2026-04-14"
		)
		extra = self.bank_transaction(
			withdrawal=4.55, description=description, supplier=self.supplier, date="2026-04-14"
		)
		fill_fee_debits(doc)
		debits = {row.bank_transaction for row in doc.fee_debits}
		self.assertEqual(debits, {first, second})
		self.assertNotIn(extra, debits)

	def test_fee_debit_search_links_weekend_fees_on_the_next_working_day(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-fee-weekend",
			[
				self.row(100, 1.21, 98.79, "RRN-FEE-SAT", transfer_date="2026-04-18"),
				self.row(100, 2.53, 97.47, "RRN-FEE-SUN", transfer_date="2026-04-19"),
			],
		)
		description = "Retinerea comisionului-operatiunile acceptare card"
		saturday = self.bank_transaction(
			withdrawal=1.21, description=description, supplier=self.supplier, date="2026-04-20"
		)
		sunday_a = self.bank_transaction(
			withdrawal=1.01, description=description, supplier=self.supplier, date="2026-04-20"
		)
		sunday_b = self.bank_transaction(
			withdrawal=1.52, description=description, supplier=self.supplier, date="2026-04-20"
		)
		fill_fee_debits(doc)
		by_fee = {
			str(frappe.utils.getdate(row.credit_date)): [
				debit.bank_transaction
				for debit in doc.fee_debits
				if debit.settlement_register_fee == row.name
			]
			for row in doc.fees
		}
		self.assertEqual(by_fee["2026-04-18"], [saturday])
		self.assertEqual(sorted(by_fee["2026-04-19"]), sorted([sunday_a, sunday_b]))

	def test_fee_debit_search_leaves_an_ambiguous_day_alone(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-fee-ambiguous",
			[self.row(100, 3.07, 96.93, "RRN-FEE-AMBIG", transfer_date="2026-04-21")],
		)
		description = "Retinerea comisionului-operatiunile acceptare card"
		self.bank_transaction(
			withdrawal=3.07, description=description, supplier=self.supplier, date="2026-04-21"
		)
		self.bank_transaction(
			withdrawal=1.53, description=description, supplier=self.supplier, date="2026-04-21"
		)
		self.bank_transaction(
			withdrawal=1.54, description=description, supplier=self.supplier, date="2026-04-21"
		)
		fill_fee_debits(doc)
		self.assertFalse(doc.fee_debits)

	def test_reconciled_fee_debit_copies_its_journal_entry(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-reconciled-fee",
			[self.row(100, 3, 97, "RRN-FEE")],
		)
		bank_transaction = self.bank_transaction(
			withdrawal=3,
			description="Retinerea comisionului-operatiunile acceptare card",
		)
		doc.append(
			"fee_debits",
			{"settlement_register_fee": doc.fees[0].name, "bank_transaction": bank_transaction, "amount": 3},
		)
		doc.save()
		self.assertFalse(doc.fee_debits[0].journal_entry)
		journal = self.journal(3)
		bank = frappe.get_doc("Bank Transaction", bank_transaction)
		bank.append(
			"payment_entries",
			{"payment_document": "Journal Entry", "payment_entry": journal, "allocated_amount": 3},
		)
		bank.save()
		doc.save()
		doc.reload()
		self.assertEqual(doc.fee_debits[0].journal_entry, journal)
		self.assertFalse(doc.fees[0].journal_created)

	def test_link_search_shows_amount_and_currency(self):
		from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register import (
			document_link_query,
		)

		payment = self.payment(141.15)
		invoice = self.pos_invoice(141.16)
		bank_transaction = self.bank_transaction(deposit=141.17)
		payment_row = document_link_query("Payment Entry", payment, "name", 0, 20, {"name": payment})[0]
		invoice_row = document_link_query("Sales Invoice", invoice, "name", 0, 20, {"name": invoice})[0]
		bank_row = document_link_query(
			"Bank Transaction", bank_transaction, "name", 0, 20, {"name": bank_transaction}
		)[0]
		self.assertIn("141.15", [str(value) for value in payment_row])
		self.assertIn("MDL", [str(value) for value in payment_row])
		self.assertIn("MDL", [str(value) for value in invoice_row])
		self.assertIn("141.17", [str(value) for value in bank_row])
		self.assertIn("MDL", [str(value) for value in bank_row])

	def test_maib_pos_search_links_one_pos_invoice(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-pos-invoice",
			[self.row(137.41, 2.5, 134.91, "RRN-SEARCH")],
		)
		self.payment(137.41)
		invoice = self.pos_invoice(137.41, reference="RRN-SEARCH")
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].sales_invoice, invoice)
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertEqual(doc.payments[0].customer, self.customer)

	def test_maib_pos_search_leaves_two_pos_invoices_empty(self):
		doc = self.register(
			"MAIB POS",
			"MAIB-two-invoices",
			[self.row(137.42, 2.5, 134.92, "RRN-AMBIGUOUS")],
		)
		self.payment(137.42)
		self.pos_invoice(137.42)
		self.pos_invoice(137.42)
		fill_payment_documents(doc)
		self.assertFalse(doc.payments[0].sales_invoice)
		self.assertFalse(doc.payments[0].payment_entry)

	def test_maib_pos_search_links_one_payment_when_no_invoice(self):
		row = self.row(137.44, 2.5, 134.94, "RRN-PE")
		row["payment_date"] = "2026-09-07"
		doc = self.register("MAIB POS", "MAIB-payment-entry", [row])
		payment = self.payment(137.44, reference="RRN-PE", reference_date="2026-09-07")
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].payment_entry, payment)
		self.assertFalse(doc.payments[0].sales_invoice)
		self.assertEqual(doc.payments[0].customer, self.customer)

	def test_maib_pos_search_ignores_a_payment_on_another_date(self):
		row = self.row(137.45, 2.5, 134.95, "RRN-OTHER-DAY")
		row["payment_date"] = "2026-09-08"
		doc = self.register("MAIB POS", "MAIB-other-day", [row])
		self.payment(
			137.45,
			posting_date="2026-09-08",
			reference="RRN-OTHER-DAY",
			reference_date="2026-09-07",
		)
		fill_payment_documents(doc)
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertFalse(doc.payments[0].sales_invoice)

	def test_maib_pos_search_uses_the_reference_when_the_payment_stores_it(self):
		row = self.row(141.3, 2.5, 138.8, "RRN-PE-MATCH")
		row["payment_date"] = "2026-09-07"
		doc = self.register("MAIB POS", "MAIB-payment-reference", [row])
		self.payment(141.3, reference="RRN-OTHER", reference_date="2026-09-07")
		payment = self.payment(141.3, reference="RRN-PE-MATCH", reference_date="2026-09-07")
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].payment_entry, payment)

	def test_maib_pos_search_picks_the_payment_closest_to_the_card_transaction(self):
		row = self.row(141.31, 2.5, 138.81, "RRN-PE-TIME")
		row["payment_date"] = "2026-09-08"
		row["transaction_datetime"] = "2026-09-08 18:39:44"
		doc = self.register("MAIB POS", "MAIB-payment-time", [row])
		early = self.payment(141.31, posting_date="2026-09-18", reference_date="2026-09-08")
		payment = self.payment(141.31, posting_date="2026-09-18", reference_date="2026-09-08")
		frappe.db.set_value("Payment Entry", early, "reference_no", "", update_modified=False)
		frappe.db.set_value("Payment Entry", payment, "reference_no", "", update_modified=False)
		frappe.db.set_value(
			"Payment Entry", early, "creation", "2026-09-08 10:00:00", update_modified=False
		)
		frappe.db.set_value(
			"Payment Entry", payment, "creation", "2026-09-08 18:39:50", update_modified=False
		)
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].payment_entry, payment)

	def test_maib_pos_search_leaves_two_payments_empty(self):
		row = self.row(141.32, 2.5, 138.82, "RRN-PE-TWO")
		row["payment_date"] = "2026-09-07"
		doc = self.register("MAIB POS", "MAIB-two-payments", [row])
		first = self.payment(141.32, reference_date="2026-09-07")
		second = self.payment(141.32, reference_date="2026-09-07")
		frappe.db.set_value("Payment Entry", first, "reference_no", "", update_modified=False)
		frappe.db.set_value("Payment Entry", second, "reference_no", "", update_modified=False)
		fill_payment_documents(doc)
		self.assertFalse(doc.payments[0].payment_entry)
		self.assertFalse(doc.payments[0].sales_invoice)

	def test_maib_pos_search_links_a_payment_for_another_customer(self):
		row = self.row(141.33, 2.5, 138.83, "RRN-PE-OTHER")
		row["payment_date"] = "2026-09-07"
		row["customer"] = self.customer
		doc = self.register("MAIB POS", "MAIB-payment-other-customer", [row])
		payment = self.payment(
			141.33, party=self.other_customer, reference="3", reference_date="2026-09-07"
		)
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].payment_entry, payment)
		self.assertEqual(doc.payments[0].customer, self.other_customer)

	def test_maib_pos_search_links_a_payment_by_reference_date(self):
		row = self.row(141.34, 2.5, 138.84, "RRN-PE-REF-DATE")
		row["payment_date"] = "2026-09-08"
		row["transaction_datetime"] = "2026-09-08 12:45:58"
		doc = self.register("MAIB POS", "MAIB-payment-ref-date", [row])
		payment = self.payment(
			141.34,
			posting_date="2026-09-18",
			reference="3",
			reference_date="2026-09-08",
		)
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].payment_entry, payment)

	def test_maib_pos_search_ignores_posting_date_for_payments(self):
		row = self.row(141.35, 2.5, 138.85, "RRN-PE-POSTING")
		row["payment_date"] = "2026-09-08"
		doc = self.register("MAIB POS", "MAIB-payment-posting", [row])
		self.payment(
			141.35,
			posting_date="2026-09-08",
			reference="3",
			reference_date="2026-09-07",
		)
		fill_payment_documents(doc)
		self.assertFalse(doc.payments[0].payment_entry)

	def test_maib_pos_search_matches_the_invoice_posted_on_the_payment_date(self):
		row = self.row(141.2, 2.5, 138.7, "RRN-DAY")
		row["payment_date"] = "2026-09-08"
		row["transaction_datetime"] = "2026-09-08 18:39:44"
		doc = self.register("MAIB POS", "MAIB-invoice-day", [row])
		self.pos_invoice(141.2, posting_date="2026-09-07", posting_time="18:39:53")
		invoice = self.pos_invoice(141.2, posting_date="2026-09-08", posting_time="18:39:53")
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].sales_invoice, invoice)

	def test_maib_pos_search_picks_the_invoice_closest_to_the_card_transaction(self):
		row = self.row(141.21, 2.5, 138.71, "RRN-TIME")
		row["payment_date"] = "2026-09-08"
		row["transaction_datetime"] = "2026-09-08 18:39:44"
		doc = self.register("MAIB POS", "MAIB-invoice-time", [row])
		self.pos_invoice(141.21, posting_date="2026-09-08", posting_time="10:00:00")
		invoice = self.pos_invoice(141.21, posting_date="2026-09-08", posting_time="18:39:53")
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].sales_invoice, invoice)

	def test_maib_pos_search_uses_the_reference_when_the_invoice_stores_it(self):
		if not _invoice_reference_field():
			self.skipTest("Sales Invoice has no transaction reference")
		doc = self.register(
			"MAIB POS",
			"MAIB-reference",
			[self.row(137.43, 2.5, 134.93, "RRN-SEARCH")],
		)
		self.pos_invoice(137.43, reference="RRN-OTHER")
		invoice = self.pos_invoice(137.43, reference="RRN-SEARCH")
		fill_payment_documents(doc)
		self.assertEqual(doc.payments[0].sales_invoice, invoice)

	def _inbox_with_register_file(self, path):
		if not frappe.db.exists("DocType", "Supplier Inbox Email"):
			self.skipTest("Supplier Inbox is not installed")
		if frappe.db.exists("DocType", "Supplier Inbox Settings"):
			frappe.db.set_single_value("Supplier Inbox Settings", "enabled", 1)
		settings = frappe.get_single("Settlements Settings")
		settings.sources = [
			row for row in settings.sources if row.source != "NovaPay" or row.company == COMPANY
		]
		settings.save()
		mail = frappe.get_doc({"doctype": "Supplier Inbox Email"}).insert(ignore_permissions=True)
		attached = save_file(path.name, path.read_bytes(), "Supplier Inbox Email", mail.name, is_private=1)
		if attached.file_name != path.name:
			frappe.db.set_value("File", attached.name, "file_name", path.name, update_modified=False)
		frappe.db.delete(
			"Supplier Inbox Email Handler",
			{"parent": mail.name, "handler": "erpnext_moldova_settlements.inbox.handle_inbound_email"},
		)
		mail.reload()
		mail.append(
			"handlers",
			{
				"handler": "erpnext_moldova_settlements.inbox.handle_inbound_email",
				"status": "Queued",
			},
		)
		mail.save(ignore_permissions=True)
		return mail.name

	def _run_inbox_handler(self, mail):
		from erpnext_moldova_inbox.moldova_supplier_inbox.dispatch import run_handler

		run_handler(mail, "erpnext_moldova_settlements.inbox.handle_inbound_email")
		row = self._inbox_handler_row(mail)
		self.assertEqual(row.status, "Processed", row.error)
		return row.reference_name

	def _inbox_handler_row(self, mail):
		return frappe.db.get_value(
			"Supplier Inbox Email Handler",
			{"parent": mail, "handler": "erpnext_moldova_settlements.inbox.handle_inbound_email"},
			["status", "reference_doctype", "reference_name", "error"],
			as_dict=True,
		)

	def test_invoice_pdf_is_skipped_by_the_inbox_handler(self):
		if not frappe.db.exists("DocType", "Supplier Inbox Email"):
			self.skipTest("Supplier Inbox is not installed")
		if frappe.db.exists("DocType", "Supplier Inbox Settings"):
			frappe.db.set_single_value("Supplier Inbox Settings", "enabled", 1)
		mail = frappe.get_doc({"doctype": "Supplier Inbox Email"}).insert(ignore_permissions=True)
		attached = save_file(
			"ARAX-IMPEX-INVOICE.pdf", _INVOICE_PDF, "Supplier Inbox Email", mail.name, is_private=1
		)
		if attached.file_name != "ARAX-IMPEX-INVOICE.pdf":
			frappe.db.set_value(
				"File", attached.name, "file_name", "ARAX-IMPEX-INVOICE.pdf", update_modified=False
			)
		frappe.db.delete(
			"Supplier Inbox Email Handler",
			{"parent": mail.name, "handler": "erpnext_moldova_settlements.inbox.handle_inbound_email"},
		)
		mail.reload()
		mail.append(
			"handlers",
			{
				"handler": "erpnext_moldova_settlements.inbox.handle_inbound_email",
				"status": "Queued",
			},
		)
		mail.save(ignore_permissions=True)
		from erpnext_moldova_inbox.moldova_supplier_inbox.dispatch import run_handler

		run_handler(mail.name, "erpnext_moldova_settlements.inbox.handle_inbound_email")
		row = self._inbox_handler_row(mail.name)
		self.assertEqual(row.status, "Skipped", row.error)
		self.assertFalse(row.reference_name)

	def test_invoice_pdf_does_not_block_a_register_on_the_same_email(self):
		path = novapay_file(
			"10000000020",
			[{"payment": "100.00", "fee": "3.00", "net": "97.00", "external": "SHIP-1020"}],
		)
		mail = self._inbox_with_register_file(path)
		attached = save_file(
			"ARAX-IMPEX-INVOICE.pdf", _INVOICE_PDF, "Supplier Inbox Email", mail, is_private=1
		)
		if attached.file_name != "ARAX-IMPEX-INVOICE.pdf":
			frappe.db.set_value(
				"File", attached.name, "file_name", "ARAX-IMPEX-INVOICE.pdf", update_modified=False
			)
		name = self._run_inbox_handler(mail)
		self.assertEqual(
			frappe.db.get_value("Settlement Register", name, "register_number"), "NP-10000000020"
		)

	def test_megamega_submit_does_not_post_a_fee_journal(self):
		doc = self.from_file(megamega_file())
		doc.submit()
		doc.reload()
		self.assertFalse(doc.fees[0].journal_entry)
		self.assertFalse(frappe.db.exists("Journal Entry", {"settlement_register": doc.name}))

	def test_fee_invoices_pay_the_purchase_invoice_when_the_total_matches(self):
		first = self.register("NovaPay", "NP-fee-a", [self.row(100, 3, 97, "SHMD-FEE-A")])
		second = self.register("NovaPay", "NP-fee-b", [self.row(100, 3, 97, "SHMD-FEE-B")])
		first.submit()
		second.submit()
		invoice = self.commission_invoice(6)
		first = self.allocate_invoice(first, invoice)
		self.assertFalse(first.fees[0].journal_entry)
		self.assertEqual(round(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"), 2), 6)
		second = self.allocate_invoice(second, invoice)
		first.reload()
		self.assertTrue(first.fees[0].journal_entry)
		self.assertEqual(first.fees[0].journal_created, 1)
		self.assertTrue(second.fees[0].journal_entry)
		journal = frappe.get_doc("Journal Entry", first.fees[0].journal_entry)
		self.assertEqual(str(journal.posting_date), "2026-11-10")
		self.assertEqual(journal.settlement_register, first.name)
		debit = [row for row in journal.accounts if row.debit]
		credit = [row for row in journal.accounts if row.credit]
		self.assertEqual(debit[0].account, self.payable_account())
		self.assertEqual(debit[0].party, self.supplier)
		self.assertEqual(debit[0].reference_type, "Purchase Invoice")
		self.assertEqual(debit[0].reference_name, invoice)
		self.assertEqual(round(debit[0].debit, 2), 3)
		self.assertEqual(credit[0].account, self.clearing)
		self.assertEqual(round(credit[0].credit, 2), 3)
		self.assertEqual(round(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"), 2), 0)
		self.assertIn(invoice, [row.purchase_invoice for row in first.fees])

	def test_fee_allocation_cannot_exceed_the_purchase_invoice(self):
		first = self.register("NovaPay", "NP-fee-cap", [self.row(100, 3, 97, "SHMD-FEE-CAP")])
		first.submit()
		invoice = self.commission_invoice(3)
		self.allocate_invoice(first, invoice)
		extra = self.register("NovaPay", "NP-fee-over", [self.row(100, 3, 97, "SHMD-FEE-OVER")])
		extra.submit()
		extra.fees[0].purchase_invoice = invoice
		self.assertRaises(frappe.ValidationError, extra.save)

	def test_commission_invoice_must_belong_to_the_source_supplier(self):
		doc = self.register("NovaPay", "NP-fee-supplier", [self.row(100, 3, 97, "SHMD-FEE-SUP")])
		doc.submit()
		invoice = self.commission_invoice(3, supplier=self.other_supplier)
		doc.fees[0].purchase_invoice = invoice
		self.assertRaises(frappe.ValidationError, doc.save)

	def test_identify_commission_invoices_uses_the_efactura_month(self):
		if not frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
			self.skipTest("Purchase Invoice has no eFactura link")
		invoice = self.commission_invoice(3, delivery_date="2026-09-30")
		october = self.commission_invoice(3, delivery_date="2026-10-31")
		doc = self.register("NovaPay", "NP-fee-find", [self.row(100, 3, 97, "SHMD-FEE-FIND")])
		doc.submit()
		from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register import (
			identify_fee_invoices,
		)

		found = identify_fee_invoices(doc.as_dict())
		self.assertEqual(found["fees"][0]["purchase_invoice"], invoice)
		doc.reload()
		self.assertFalse(doc.fees[0].purchase_invoice)
		doc.fees[0].purchase_invoice = october
		self.assertRaises(frappe.ValidationError, doc.save)

	def test_legacy_fee_journal_still_matches_the_commission_invoice(self):
		if not frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
			self.skipTest("Purchase Invoice has no eFactura link")
		doc = self.register("NovaPay", "NP-fee-legacy", [self.row(100, 3, 97, "SHMD-FEE-LEGACY")])
		doc.submit()
		legacy = self.journal(3)
		frappe.db.set_value("Journal Entry", legacy, "settlement_register", doc.name, update_modified=False)
		frappe.db.set_value(
			"Settlement Register Fee",
			doc.fees[0].name,
			{"journal_entry": legacy, "journal_created": 1},
			update_modified=False,
		)
		doc.reload()
		invoice = self.commission_invoice(3, delivery_date="2026-09-30")
		from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register import (
			identify_fee_invoices,
		)

		found = identify_fee_invoices(doc.as_dict())
		self.assertEqual(found["fees"][0]["purchase_invoice"], invoice)
		doc.fees[0].purchase_invoice = invoice
		doc.save()
		doc.reload()
		self.assertEqual(doc.fees[0].purchase_invoice, invoice)
		self.assertEqual(frappe.db.get_value("Journal Entry", legacy, "docstatus"), 2)
		self.assertTrue(doc.fees[0].journal_entry)
		self.assertNotEqual(doc.fees[0].journal_entry, legacy)
		self.assertEqual(round(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"), 2), 0)
		payment = frappe.get_doc("Journal Entry", doc.fees[0].journal_entry)
		debit = [row for row in payment.accounts if row.debit and row.reference_name == invoice]
		self.assertEqual(round(debit[0].debit, 2), 3)

	def test_full_commission_invoices_are_hidden_from_search_and_the_list(self):
		if not frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
			self.skipTest("Purchase Invoice has no eFactura link")
		open_invoice = self.commission_invoice(3, delivery_date="2026-09-30")
		full = self.commission_invoice(3, delivery_date="2026-09-30")
		other = self.commission_invoice(3, supplier=self.other_supplier, delivery_date="2026-09-30")
		holder = self.register("NovaPay", "NP-fee-full", [self.row(100, 3, 97, "SHMD-FEE-FULL")])
		holder.submit()
		self.allocate_invoice(holder, full)
		doc = self.register("NovaPay", "NP-fee-open", [self.row(100, 3, 97, "SHMD-FEE-OPEN")])
		doc.submit()
		from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register import (
			commission_invoice_query,
			identify_fee_invoices,
		)

		rows = commission_invoice_query(
			"Purchase Invoice",
			"",
			"name",
			0,
			20,
			{"company": COMPANY, "source": "NovaPay", "currency": "MDL"},
		)
		names = [row[0] for row in rows]
		self.assertIn(open_invoice, names)
		self.assertNotIn(full, names)
		self.assertNotIn(other, names)
		shown = next(row for row in rows if row[0] == open_invoice)
		self.assertEqual(shown[1], frappe.db.get_value("Purchase Invoice", open_invoice, "supplier_name"))
		self.assertEqual(shown[2], "3.00 MDL")
		self.assertEqual(shown[3], "2026-11-10")
		found = identify_fee_invoices(doc.as_dict())
		self.assertEqual(found["fees"][0]["purchase_invoice"], open_invoice)

	def test_identify_commission_invoices_leaves_a_row_when_the_invoice_has_no_room(self):
		if not frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
			self.skipTest("Purchase Invoice has no eFactura link")
		self.commission_invoice(2, delivery_date="2026-09-30")
		doc = self.register("NovaPay", "NP-fee-room", [self.row(100, 3, 97, "SHMD-FEE-ROOM")])
		doc.submit()
		from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register import (
			identify_fee_invoices,
		)

		found = identify_fee_invoices(doc.as_dict())
		self.assertFalse(found["fees"][0]["purchase_invoice"])

	def test_cancelling_a_register_reopens_its_share_of_the_purchase_invoice(self):
		first = self.register("NovaPay", "NP-fee-cancel-a", [self.row(100, 3, 97, "SHMD-FEE-CA")])
		second = self.register("NovaPay", "NP-fee-cancel-b", [self.row(100, 3, 97, "SHMD-FEE-CB")])
		first.submit()
		second.submit()
		invoice = self.commission_invoice(6)
		self.allocate_invoice(first, invoice)
		second = self.allocate_invoice(second, invoice)
		first.reload()
		journal = first.fees[0].journal_entry
		first.cancel()
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Journal Entry", second.fees[0].journal_entry, "docstatus"), 1)
		self.assertEqual(round(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"), 2), 3)
		replacement = self.register("NovaPay", "NP-fee-cancel-c", [self.row(100, 3, 97, "SHMD-FEE-CC")])
		replacement.submit()
		replacement = self.allocate_invoice(replacement, invoice)
		self.assertTrue(replacement.fees[0].journal_entry)
		self.assertEqual(round(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"), 2), 0)

	def test_register_dashboard_links_purchase_invoices(self):
		from erpnext_moldova_settlements.moldova_settlements.doctype.settlement_register.settlement_register_dashboard import (
			get_data,
		)
		from erpnext_moldova_settlements.moldova_settlements.purchase_invoice import (
			get_dashboard_data,
		)

		register = get_data()
		self.assertIn("Purchase Invoice", register["transactions"][0]["items"])
		self.assertEqual(register["internal_links"]["Purchase Invoice"], ["fees", "purchase_invoice"])
		invoice = get_dashboard_data(
			{"transactions": [{"label": "Payment", "items": ["Payment Entry"]}], "fieldname": "purchase_invoice"}
		)
		self.assertIn("Settlement Register", invoice["transactions"][0]["items"])

	def from_file(self, path):
		attached = save_file(path.name, path.read_bytes(), None, None, is_private=1)
		if attached.file_name != path.name:
			frappe.db.set_value("File", attached.name, "file_name", path.name, update_modified=False)
		doc = frappe.new_doc("Settlement Register")
		doc.company = COMPANY
		doc.source_file = attached.file_url
		doc.insert()
		return frappe.get_doc(doc.doctype, doc.name)

	def register(self, source, number, rows):
		doc = frappe.new_doc("Settlement Register")
		doc.company = COMPANY
		doc.source = source
		doc.register_number = number
		doc.posting_date = rows[0]["transfer_date"]
		doc.currency = "MDL"
		doc.clearing_account = self.clearing
		doc.fee_account = self.fee
		doc.bank_account = self.bank_account
		doc.mode_of_payment = self.mode
		for row in rows:
			doc.append("payments", row)
		doc.insert()
		return doc

	def row(self, payment, fee, net, external_number, customer=None, transfer_date="2026-09-07"):
		values = {
			"transfer_date": transfer_date,
			"payment_amount": payment,
			"fee_amount": fee,
			"net_amount": net,
			"external_number": external_number,
		}
		if customer:
			values["customer"] = customer
		return values

	def payment(
		self,
		amount,
		paid_to=None,
		posting_date="2026-09-07",
		reference=None,
		party=None,
		reference_date=None,
	):
		payment = frappe.new_doc("Payment Entry")
		payment.payment_type = "Receive"
		payment.company = COMPANY
		payment.posting_date = posting_date
		payment.mode_of_payment = self.mode
		payment.party_type = "Customer"
		payment.party = party or self.customer
		payment.paid_amount = amount
		payment.received_amount = amount
		payment.paid_to = paid_to or self.clearing
		payment.reference_no = reference if reference is not None else frappe.generate_hash(length=10)
		payment.reference_date = reference_date or posting_date
		payment.setup_party_account_field()
		payment.set_missing_values()
		payment.paid_to = paid_to or self.clearing
		payment.paid_amount = amount
		payment.received_amount = amount
		payment.mode_of_payment = self.mode
		payment.reference_no = reference if reference is not None else payment.reference_no
		payment.reference_date = reference_date or posting_date
		payment.insert()
		payment.submit()
		return payment.name

	def pos_invoice(self, amount, reference=None, posting_date="2026-09-07", posting_time=None):
		invoice = frappe.new_doc("Sales Invoice")
		invoice.company = COMPANY
		invoice.customer = self.customer
		invoice.is_pos = 1
		invoice.currency = "MDL"
		invoice.set_posting_time = 1
		invoice.posting_date = posting_date
		if posting_time:
			invoice.posting_time = posting_time
		invoice.append(
			"items",
			{
				"item_code": self.item,
				"qty": 1,
				"rate": amount,
				"income_account": self.income,
				"cost_center": frappe.get_cached_value("Company", COMPANY, "cost_center"),
			},
		)
		invoice.append(
			"payments",
			{"mode_of_payment": self.mode, "amount": amount, "account": self.clearing},
		)
		field = _invoice_reference_field()
		if reference and field:
			invoice.set(field, reference)
		invoice.insert()
		invoice.submit()
		return invoice.name

	def _payout_search_doc(self, source):
		doc = frappe.new_doc("Settlement Register")
		doc.company = COMPANY
		doc.source = source
		doc.bank_account = self.bank_account
		return doc

	def bank_transaction(self, withdrawal=0, deposit=0, description="", supplier=None, date="2026-09-07"):
		doc = frappe.new_doc("Bank Transaction")
		doc.date = date
		doc.company = COMPANY
		doc.bank_account = self.bank_account
		doc.currency = "MDL"
		doc.withdrawal = withdrawal
		doc.deposit = deposit
		doc.description = description
		doc.reference_number = frappe.generate_hash(length=10)
		if supplier:
			doc.party_type = "Supplier"
			doc.party = supplier
		doc.insert()
		doc.submit()
		return doc.name

	def allocate_invoice(self, doc, invoice):
		doc.reload()
		for row in doc.fees:
			row.purchase_invoice = invoice
		doc.save()
		doc.reload()
		return doc

	def commission_invoice(self, amount, posting_date="2026-11-10", supplier=None, delivery_date=None):
		efactura = self.efactura(delivery_date) if delivery_date else None
		invoice = frappe.new_doc("Purchase Invoice")
		invoice.company = COMPANY
		invoice.supplier = supplier or self.supplier
		invoice.currency = "MDL"
		invoice.set_posting_time = 1
		invoice.posting_date = posting_date
		invoice.credit_to = self.payable_account()
		invoice.append(
			"items",
			{
				"item_code": self.item,
				"qty": 1,
				"rate": amount,
				"expense_account": self.fee,
				"cost_center": frappe.get_cached_value("Company", COMPANY, "cost_center"),
			},
		)
		invoice.set_missing_values()
		invoice.credit_to = self.payable_account()
		invoice.taxes_and_charges = None
		invoice.set("taxes", [])
		row = invoice.items[0]
		row.qty = 1
		row.rate = amount
		row.price_list_rate = amount
		row.expense_account = self.fee
		row.cost_center = frappe.get_cached_value("Company", COMPANY, "cost_center")
		invoice.insert()
		invoice.submit()
		if efactura and frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
			frappe.db.set_value(
				"Purchase Invoice", invoice.name, "purchase_efactura", efactura, update_modified=False
			)
		return invoice.name

	def efactura(self, delivery_date):
		if not frappe.db.exists("DocType", "Purchase eFactura"):
			self.skipTest("Purchase eFactura is not installed")
		doc = frappe.new_doc("Purchase eFactura")
		doc.flags.ignore_validate = True
		doc.flags.ignore_mandatory = True
		doc.flags.from_efactura_sync = True
		doc.company = COMPANY
		doc.currency = "MDL"
		doc.ef_currency = "MDL"
		doc.ef_series = "EBO"
		doc.ef_number = frappe.generate_hash(length=8)
		doc.delivery_date = delivery_date
		doc.naming_series = "ACC-PEF-.YYYY.-"
		doc.insert(ignore_permissions=True, ignore_mandatory=True)
		return doc.name

	def payable_account(self):
		account = frappe.db.get_value("Company", COMPANY, "default_payable_account")
		if account:
			return account
		return _ledger(COMPANY, "Liability", "_Settlements Payable", "Payable")

	def journal(self, amount):
		journal = frappe.new_doc("Journal Entry")
		journal.voucher_type = "Journal Entry"
		journal.company = COMPANY
		journal.posting_date = "2026-09-07"
		journal.append(
			"accounts",
			{
				"account": self.fee,
				"debit_in_account_currency": amount,
				"cost_center": frappe.get_cached_value("Company", COMPANY, "cost_center"),
			},
		)
		journal.append(
			"accounts",
			{"account": self.clearing, "credit_in_account_currency": amount},
		)
		journal.insert()
		journal.submit()
		return journal.name

	def _settings(self, create_payment_if_missing, search_payments):
		settings = frappe.get_single("Settlements Settings")
		settings.sources = [row for row in settings.sources if row.company != COMPANY]
		for row in settings.sources:
			if not row.supplier:
				row.supplier = self.supplier
			if not row.deposit_description:
				row.deposit_description = DEPOSIT_PATTERNS.get(row.source) or "Settlement"
		for source in ("NovaPay", "MegaMega", "MAIB POS", "MAIB Ecomm"):
			settings.append(
				"sources",
				{
					"company": COMPANY,
					"source": source,
					"clearing_account": self.clearing,
					"fee_account": self.fee,
					"bank_account": self.bank_account,
					"mode_of_payment": self.mode,
					"default_customer": self.customer,
					"supplier": self.supplier,
					"search_payments": search_payments,
					"create_payment_if_missing": create_payment_if_missing if source != "MAIB POS" else 0,
				},
			)
		settings.save()


def _ensure_currency():
	if frappe.db.exists("Currency", "MDL"):
		frappe.db.set_value("Currency", "MDL", "enabled", 1)
		return
	frappe.get_doc(
		{
			"doctype": "Currency",
			"currency_name": "MDL",
			"enabled": 1,
			"fraction": "Ban",
			"fraction_units": 100,
			"smallest_currency_fraction_value": 0.01,
			"symbol": "L",
		}
	).insert(ignore_permissions=True)


def _ensure_company():
	if frappe.db.exists("Company", COMPANY):
		return
	frappe.get_doc(
		{
			"doctype": "Company",
			"company_name": COMPANY,
			"abbr": "STL",
			"default_currency": "MDL",
			"country": "Moldova, Republic of",
		}
	).insert(ignore_permissions=True)


def _ledger(company, root_type, account_name, account_type=None):
	existing = frappe.db.get_value("Account", {"company": company, "account_name": account_name}, "name")
	if existing:
		return existing
	parent = frappe.db.get_value(
		"Account",
		{"company": company, "root_type": root_type, "is_group": 1},
		"name",
		order_by="lft asc",
	)
	account = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": account_name,
			"parent_account": parent,
			"company": company,
			"root_type": root_type,
			"account_type": account_type,
			"is_group": 0,
		}
	)
	account.insert(ignore_permissions=True)
	return account.name


def _supplier(name):
	existing = frappe.db.get_value("Supplier", {"supplier_name": name}, "name")
	if existing:
		return existing
	supplier = frappe.get_doc(
		{
			"doctype": "Supplier",
			"supplier_name": name,
			"supplier_group": "All Supplier Groups",
		}
	)
	supplier.insert(ignore_permissions=True)
	return supplier.name


def _customer(name):
	existing = frappe.db.get_value("Customer", {"customer_name": name}, "name")
	if existing:
		frappe.db.set_value("Customer", existing, "customer_type", "Individual", update_modified=False)
		return existing
	group = _leaf(
		"Customer Group",
		"_Settlements Customer Group",
		"All Customer Groups",
		"customer_group_name",
		"parent_customer_group",
	)
	territory = _leaf(
		"Territory",
		"_Settlements Territory",
		"All Territories",
		"territory_name",
		"parent_territory",
	)
	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": name,
			"customer_type": "Individual",
			"customer_group": group,
			"territory": territory,
		}
	)
	customer.insert(ignore_permissions=True)
	return customer.name


def _mode_of_payment(account):
	name = "_Settlements Card"
	if frappe.db.exists("Mode of Payment", name):
		mode = frappe.get_doc("Mode of Payment", name)
	else:
		mode = frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": name, "type": "Bank"})
	if not any(row.company == COMPANY for row in mode.accounts):
		mode.append("accounts", {"company": COMPANY, "default_account": account})
	mode.save(ignore_permissions=True)
	return mode.name


def _bank_account(account):
	bank = "_Settlements Bank"
	if not frappe.db.exists("Bank", bank):
		frappe.get_doc({"doctype": "Bank", "bank_name": bank}).insert(ignore_permissions=True)
	existing = frappe.db.get_value("Bank Account", {"account": account, "company": COMPANY}, "name")
	if existing:
		return existing
	doc = frappe.get_doc(
		{
			"doctype": "Bank Account",
			"account_name": "_Settlements Clearing Bank",
			"bank": bank,
			"account": account,
			"company": COMPANY,
			"is_company_account": 1,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def _item():
	code = "_Settlements Item"
	if frappe.db.exists("Item", code):
		return code
	group = _leaf(
		"Item Group",
		"_Settlements Item Group",
		"All Item Groups",
		"item_group_name",
		"parent_item_group",
	)
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": code,
			"item_group": group,
			"stock_uom": "Nos",
			"is_stock_item": 0,
		}
	).insert(ignore_permissions=True)
	return code


def _leaf(doctype, name, root_name, name_field, parent_field):
	existing = frappe.db.get_value(doctype, {"is_group": 0}, "name")
	if existing:
		return existing
	if not frappe.db.exists(doctype, root_name):
		root = frappe.get_doc({"doctype": doctype, name_field: root_name, "is_group": 1})
		root.insert(ignore_permissions=True)
	leaf = frappe.get_doc(
		{"doctype": doctype, name_field: name, parent_field: root_name, "is_group": 0}
	)
	leaf.insert(ignore_permissions=True)
	return leaf.name


def _fiscal_year():
	from erpnext.accounts.utils import get_fiscal_year

	try:
		get_fiscal_year("2026-09-07", company=COMPANY, verbose=0)
		return
	except Exception:
		pass
	if frappe.db.exists("Fiscal Year", "2026"):
		year = frappe.get_doc("Fiscal Year", "2026")
		if not any(row.company == COMPANY for row in year.companies):
			year.append("companies", {"company": COMPANY})
			year.save(ignore_permissions=True)
		return
	frappe.get_doc(
		{
			"doctype": "Fiscal Year",
			"year": "2026",
			"year_start_date": "2026-01-01",
			"year_end_date": "2026-12-31",
			"companies": [{"company": COMPANY}],
		}
	).insert(ignore_permissions=True)
