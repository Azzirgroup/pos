"""Customer lookup for the till.

Only needed for credit sales and loyalty; a cash sale stays anonymous. Kept
small on purpose — the search runs on every keystroke in the customer sheet.
"""

import frappe
from frappe import _
from frappe.utils import flt

from cosmestics.api.search import search_rows


@frappe.whitelist()
def search(query: str | None = None, limit: int = 20):
	"""Match on name or phone, with each customer's current balance owed.

	The balance is the number that matters at the counter: it is what tells the
	cashier whether to extend more credit.
	"""
	query = (query or "").strip()

	filters = {"disabled": 0}
	SEARCH_FIELDS = ["name", "customer_name", "mobile_no"]

	def _fetch(or_filters, page_length):
		return frappe.get_all(
			"Customer",
			filters=filters,
			or_filters=or_filters,
			fields=SEARCH_FIELDS,
			limit_page_length=page_length,
			order_by="modified desc",
		)

	rows = search_rows(_fetch, query, SEARCH_FIELDS, int(limit))

	# One query for every balance on screen. This used to run one per customer,
	# and the search behind it fires as the cashier types — twenty round trips
	# per keystroke, at a counter, on a shop's connection.
	owed = _outstanding_for([r["name"] for r in rows])
	for row in rows:
		row["outstanding"] = owed.get(row["name"], 0)

	return rows


def _outstanding_for(customers) -> dict:
	"""What each of several customers owes, in one query.

	Grouped in SQL rather than fetched per customer: the caller is a
	search-as-you-type box, so the per-customer version turned every keystroke
	into as many round trips as there were results.

	Customers with nothing outstanding are simply absent from the result — the
	caller defaults them to zero, which is the same answer without a row.
	"""
	if not customers:
		return {}

	placeholders = ", ".join(["%s"] * len(customers))
	rows = frappe.db.sql(
		f"""select customer, sum(outstanding_amount) as owed
		    from `tabSales Invoice`
		    where docstatus = 1 and outstanding_amount > 0
		      and customer in ({placeholders})
		    group by customer""",
		tuple(customers),
		as_dict=True,
	)
	return {r.customer: flt(r.owed) for r in rows}


def _outstanding(customer) -> float:
	"""Aggregated in raw SQL: Frappe rejects function strings like
	`sum(outstanding_amount)` in `get_all`/`get_value` fields, and a customer can
	have too many invoices to want them all pulled into Python."""
	value = frappe.db.sql(
		"""select sum(outstanding_amount) from `tabSales Invoice`
		   where customer = %s and docstatus = 1 and outstanding_amount > 0""",
		customer,
	)
	return flt(value[0][0] if value and value[0] else 0)


@frappe.whitelist(methods=["POST"])
def create(customer_name: str, mobile_no: str | None = None):
	"""Create a customer mid-sale, with as little ceremony as possible."""
	customer_name = (customer_name or "").strip()
	if not customer_name:
		frappe.throw(_("Customer name is required"))

	if frappe.db.exists("Customer", customer_name):
		return {"name": customer_name, "customer_name": customer_name, "outstanding": _outstanding(customer_name)}

	doc = frappe.new_doc("Customer")
	doc.customer_name = customer_name
	doc.customer_type = "Individual"
	doc.mobile_no = mobile_no

	group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
	if group:
		doc.customer_group = group
	territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
	if territory:
		doc.territory = territory

	doc.insert(ignore_permissions=True)

	return {
		"name": doc.name,
		"customer_name": doc.customer_name,
		"mobile_no": doc.mobile_no,
		"outstanding": 0.0,
	}


@frappe.whitelist()
def ledger(customer: str, days: int = 365) -> dict:
	"""One customer's account: what they were billed, what they paid, what is left.

	Read from GL Entry rather than from invoices, so a payment, a credit note, a
	journal adjustment and an opening balance all appear — anything that moved
	the customer's balance shows up here, which is the whole point of a ledger. A
	statement built from Sales Invoices alone silently omits the payments and
	then disagrees with the outstanding figure beside it.

	The running balance is carried forward from before the window, so the closing
	figure is the real one even when only the last month is shown.
	"""
	from frappe.utils import add_days, cint, flt, nowdate

	if not frappe.db.exists("Customer", customer):
		frappe.throw(_("{0} does not exist").format(customer), frappe.DoesNotExistError)

	days = cint(days)
	start = add_days(nowdate(), -days) if days > 0 else None

	conditions = ["gle.is_cancelled = 0", "gle.party_type = 'Customer'", "gle.party = %(customer)s"]
	values = {"customer": customer, "start": start}

	company = frappe.defaults.get_global_default("company")
	if company:
		conditions.append("gle.company = %(company)s")
		values["company"] = company

	where = " and ".join(conditions)

	# Everything before the window, collapsed into one opening figure.
	opening = 0.0
	if start:
		row = frappe.db.sql(
			f"""select sum(gle.debit) - sum(gle.credit) as balance
			    from `tabGL Entry` gle
			    where {where} and gle.posting_date < %(start)s""",
			values,
			as_dict=True,
		)[0]
		opening = flt(row.balance)

	rows = frappe.db.sql(
		f"""select gle.posting_date, gle.voucher_type, gle.voucher_no,
		           gle.debit, gle.credit, gle.remarks
		    from `tabGL Entry` gle
		    where {where} {"and gle.posting_date >= %(start)s" if start else ""}
		    order by gle.posting_date asc, gle.creation asc""",
		values,
		as_dict=True,
	)

	balance = opening
	entries = []
	for r in rows:
		balance += flt(r.debit) - flt(r.credit)
		entries.append(
			{
				"posting_date": str(r.posting_date),
				"voucher_type": r.voucher_type,
				"voucher_no": r.voucher_no,
				# Which registry key opens it, or None when this app has no
				# screen for that doctype — a Journal Entry posted from the desk
				# is a real ledger line with nothing here to show. The till
				# links only what it can actually open; see `_doc_key`.
				"doc_key": _doc_key(r.voucher_type),
				"billed": flt(r.debit),
				"paid": flt(r.credit),
				"balance": balance,
			}
		)

	return {
		"customer": customer,
		"customer_name": frappe.db.get_value("Customer", customer, "customer_name") or customer,
		"mobile_no": frappe.db.get_value("Customer", customer, "mobile_no"),
		"opening": opening,
		"closing": balance,
		"columns": [
			{"label": _("Date"), "key": "posting_date", "type": "text"},
			{"label": _("Type"), "key": "voucher_type", "type": "text"},
			{"label": _("Document"), "key": "voucher_no", "type": "text"},
			{"label": _("Billed"), "key": "billed", "type": "currency"},
			{"label": _("Paid"), "key": "paid", "type": "currency"},
			{"label": _("Balance"), "key": "balance", "type": "currency"},
		],
		"rows": entries,
		"period": {"from": str(start) if start else None, "to": nowdate(), "days": days},
	}


def _doc_key(doctype: str | None) -> str | None:
	"""The document registry key for a doctype, if this app has a screen for it.

	The ledger is built from GL Entry, which names its source as a doctype —
	"Sales Invoice" — while every screen in this app addresses documents by
	registry key — "sales-invoice". The two cannot be derived from one another
	by string munging: `Cosmestics Delivery Trip` is `delivery-trip`, and
	several doctypes that appear on a customer's ledger (Journal Entry among
	them) have no entry at all.

	Returning None for those is the point. `DataTable` says a link that opens
	nothing is worse than plain text, and this is what lets the ledger honour
	that per row rather than per column.
	"""
	if not doctype:
		return None
	from cosmestics.api.documents import DOCUMENTS

	for d in DOCUMENTS:
		if d.get("doctype") == doctype:
			return d.get("key")
	return None


@frappe.whitelist()
def item_history(
	days: int = 90,
	item: str | None = None,
	customer: str | None = None,
	search: str | None = None,
	limit: int = 300,
) -> dict:
	"""Who bought what — the shelf read backwards.

	The customer list answers "what does this person owe". This answers the
	question the shop floor actually asks about stock: *this* tub is selling,
	who is buying it, and would they take another one? There was nowhere to
	find that: Sales shows documents and Inventory shows counts, and neither
	joins a product to the people who carried it out.

	Three levels, because that is the shape of the question being asked:

	* nothing given      — every item sold in the window, by value
	* `item`             — the customers who bought that item
	* `item` + `customer`— the individual sales, so one can be opened

	Returns are not filtered out. A credit note carries a negative `qty` and a
	negative `amount`, so summing nets them off on their own: an item bought
	and brought back shows as the nothing it was, rather than as a sale that
	never really happened. That is also why `buyers` counts distinct customers
	rather than rows — a customer who bought and returned is still someone who
	once wanted it.
	"""
	from frappe.utils import add_days, cint, flt, nowdate

	days = cint(days)
	start = add_days(nowdate(), -days) if days > 0 else None

	where = ["si.docstatus = 1"]
	values: dict = {"limit": max(1, min(cint(limit) or 300, 2000))}

	if start:
		where.append("si.posting_date >= %(start)s")
		values["start"] = start

	company = frappe.defaults.get_global_default("company")
	if company:
		where.append("si.company = %(company)s")
		values["company"] = company

	if item:
		where.append("sii.item_code = %(item)s")
		values["item"] = item
	if customer:
		where.append("si.customer = %(customer)s")
		values["customer"] = customer
	if search and not item:
		where.append("(sii.item_code like %(q)s or sii.item_name like %(q)s)")
		values["q"] = f"%{search.strip()}%"

	clause = " and ".join(where)
	frm = """from `tabSales Invoice Item` sii
	         join `tabSales Invoice` si on si.name = sii.parent"""

	period = {"from": str(start) if start else None, "to": nowdate(), "days": days}

	# --- level 3: the individual sales -------------------------------------
	if item and customer:
		rows = frappe.db.sql(
			f"""select si.name as voucher_no, si.posting_date, sii.qty, sii.rate, sii.amount
			    {frm} where {clause}
			    order by si.posting_date desc, si.creation desc
			    limit %(limit)s""",
			values,
			as_dict=True,
		)
		return {
			"level": "sales",
			"item": item,
			"item_name": frappe.db.get_value("Item", item, "item_name") or item,
			"customer": customer,
			"customer_name": frappe.db.get_value("Customer", customer, "customer_name") or customer,
			"columns": [
				{"label": _("Date"), "key": "posting_date", "type": "text"},
				{"label": _("Document"), "key": "voucher_no", "type": "text"},
				{"label": _("Qty"), "key": "qty", "type": "number"},
				{"label": _("Rate"), "key": "rate", "type": "currency"},
				{"label": _("Value"), "key": "amount", "type": "currency"},
			],
			"rows": [
				{
					"posting_date": str(r.posting_date),
					"voucher_no": r.voucher_no,
					# Every one of these is a Sales Invoice, so it always opens.
					"doc_key": "sales-invoice",
					"qty": flt(r.qty),
					"rate": flt(r.rate),
					"amount": flt(r.amount),
				}
				for r in rows
			],
			"period": period,
		}

	# --- level 2: who bought this item -------------------------------------
	if item:
		rows = frappe.db.sql(
			f"""select si.customer, max(si.customer_name) as customer_name,
			           sum(sii.qty) as qty, sum(sii.amount) as value,
			           count(distinct si.name) as sales,
			           max(si.posting_date) as last_bought
			    {frm} where {clause}
			    group by si.customer
			    order by value desc
			    limit %(limit)s""",
			values,
			as_dict=True,
		)
		return {
			"level": "buyers",
			"item": item,
			"item_name": frappe.db.get_value("Item", item, "item_name") or item,
			"columns": [
				{"label": _("Customer"), "key": "customer_name", "type": "text"},
				{"label": _("Qty"), "key": "qty", "type": "number"},
				{"label": _("Value"), "key": "value", "type": "currency"},
				{"label": _("Sales"), "key": "sales", "type": "number"},
				{"label": _("Last bought"), "key": "last_bought", "type": "text"},
			],
			"rows": [
				{
					"customer": r.customer,
					"customer_name": r.customer_name or r.customer,
					"qty": flt(r.qty),
					"value": flt(r.value),
					"sales": cint(r.sales),
					"last_bought": str(r.last_bought) if r.last_bought else None,
				}
				for r in rows
			],
			"totals": {
				"qty": flt(sum(flt(r.qty) for r in rows)),
				"value": flt(sum(flt(r.value) for r in rows)),
				"buyers": len(rows),
			},
			"period": period,
		}

	# --- level 1: what has been selling ------------------------------------
	rows = frappe.db.sql(
		f"""select sii.item_code, max(sii.item_name) as item_name,
		           sum(sii.qty) as qty, sum(sii.amount) as value,
		           count(distinct si.customer) as buyers,
		           max(si.posting_date) as last_sold
		    {frm} where {clause}
		    group by sii.item_code
		    order by value desc
		    limit %(limit)s""",
		values,
		as_dict=True,
	)
	return {
		"level": "items",
		"customer": customer,
		"customer_name": (
			frappe.db.get_value("Customer", customer, "customer_name") or customer if customer else None
		),
		"columns": [
			{"label": _("Item"), "key": "item_name", "type": "text"},
			{"label": _("Qty"), "key": "qty", "type": "number"},
			{"label": _("Value"), "key": "value", "type": "currency"},
			{"label": _("Buyers"), "key": "buyers", "type": "number"},
			{"label": _("Last sold"), "key": "last_sold", "type": "text"},
		],
		"rows": [
			{
				"item_code": r.item_code,
				"item_name": r.item_name or r.item_code,
				"qty": flt(r.qty),
				"value": flt(r.value),
				"buyers": cint(r.buyers),
				"last_sold": str(r.last_sold) if r.last_sold else None,
			}
			for r in rows
		],
		"totals": {
			"qty": flt(sum(flt(r.qty) for r in rows)),
			"value": flt(sum(flt(r.value) for r in rows)),
			"items": len(rows),
		},
		"period": period,
	}
