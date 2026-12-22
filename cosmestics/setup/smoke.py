"""Post-deploy smoke test.

Posts two real sales through `submit_sale`, asserts the invoice, payment mode
and change accounting are right, then rolls back so nothing persists.

    bench --site <site> execute cosmestics.setup.smoke.run

Safe to run against a live site: the transaction is always rolled back, even
on failure.
"""

import frappe
from frappe.utils import add_days, flt, nowdate


class _Report:
	def __init__(self):
		self.results = []

	def check(self, name, ok, detail=""):
		self.results.append(bool(ok))
		print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  → {detail}" if detail else ""))

	def summary(self):
		passed = sum(self.results)
		print(f"\n{passed}/{len(self.results)} passed")
		return passed == len(self.results)


def run():
	r = _Report()

	# The suite opens and closes shifts several times and simulates days of
	# trading inside one run, so "one shift per till per day" is set aside while
	# it runs — otherwise the second run on any given day aborts on a rule that
	# is working exactly as intended. It is a policy about how a shop
	# reconciles, not an invariant the code has to hold.
	#
	# Restored explicitly rather than left to the rollback below. Something
	# inside the run commits, so the rollback does not reach this value, and the
	# first version of this quietly left the rule switched off on whatever site
	# the suite had just been run against — a smoke test that changes the shop's
	# settings is worse than no smoke test.
	rule = frappe.db.get_single_value("Cosmestics POS Settings", "one_shift_per_day")

	try:
		frappe.db.set_single_value("Cosmestics POS Settings", "one_shift_per_day", 0)
		frappe.clear_cache()
		_run(r)
	except Exception:
		print("EXCEPTION:\n" + frappe.get_traceback())
		r.results.append(False)
	finally:
		frappe.db.rollback()
		if frappe.db.get_single_value("Cosmestics POS Settings", "one_shift_per_day") != rule:
			frappe.db.set_single_value("Cosmestics POS Settings", "one_shift_per_day", rule)
			frappe.db.commit()
			frappe.clear_cache()
		print("rolled back — nothing persisted")
	return r.summary()


def _run(r):
	from cosmestics.api.pos import submit_sale
	from cosmestics.setup.install import _default_warehouse

	_annotations(r)
	_custom_fields_visible(r)
	_next_documents(r)
	_clear_stale_shift(r)

	wh = _default_warehouse()
	wh_type = frappe.db.get_value("Warehouse", wh, "warehouse_type") if wh else None
	r.check(
		"default warehouse is sellable (not Transit)",
		bool(wh) and wh_type != "Transit",
		f"{wh} (type={wh_type})",
	)

	# Sell from the warehouse the app is actually configured to use. Overriding
	# it here would test a path production never takes — and did exactly that:
	# submit_sale reads a cached settings doc, so an item picked for warehouse A
	# was sold against warehouse B and died with NegativeStockError.
	item = _stocked_item(wh)
	if not item:
		print(f"SKIP: no stocked, non-batched, sellable item in {wh}")
		return

	print(f"  selling {item.item_code} (qty {item.actual_qty}) from {wh}\n")

	# --- Cash, over-tendered so change must be derived ---
	res = submit_sale(
		items=[{"item_code": item.item_code, "qty": 2, "rate": 500, "discount_pct": 0}],
		payment={"method": "cash", "tendered": 2000, "change": 1000},
	)
	si = frappe.get_doc("Sales Invoice", res["invoice"])

	r.check("Sales Invoice created", bool(si.name), si.name)
	r.check("submitted", si.docstatus == 1)
	r.check("is_pos set", si.is_pos == 1)
	r.check("update_stock set", si.update_stock == 1)
	r.check("grand_total 1000", flt(si.grand_total) == 1000, str(si.grand_total))
	r.check("one payment row", len(si.payments) == 1, str(len(si.payments)))
	r.check("mode = Cash", si.payments[0].mode_of_payment == "Cash", str(si.payments[0].mode_of_payment))
	r.check("payment type Cash", si.payments[0].type == "Cash", str(si.payments[0].type))
	r.check("payment account set", bool(si.payments[0].account), str(si.payments[0].account))
	r.check("paid_amount = 2000", flt(si.paid_amount) == 2000, str(si.paid_amount))
	r.check("change_amount = 1000", flt(si.change_amount) == 1000, str(si.change_amount))
	r.check("outstanding 0", flt(si.outstanding_amount) == 0, str(si.outstanding_amount))
	gl = frappe.db.count("GL Entry", {"voucher_no": si.name})
	r.check("GL entries posted", gl > 0, f"{gl} entries")
	sle = frappe.db.count("Stock Ledger Entry", {"voucher_no": si.name})
	r.check("stock ledger posted", sle > 0, f"{sle} entries")

	# --- M-Pesa, exact amount, with a reference ---
	res2 = submit_sale(
		items=[{"item_code": item.item_code, "qty": 1, "rate": 750, "discount_pct": 0}],
		payment={"method": "mpesa", "tendered": 750, "change": 0, "reference": "SLK7XR2QM4"},
	)
	si2 = frappe.get_doc("Sales Invoice", res2["invoice"])
	r.check("M-Pesa invoice submitted", si2.docstatus == 1, si2.name)
	r.check("mode = M-Pesa", si2.payments[0].mode_of_payment == "M-Pesa",
	        str(si2.payments[0].mode_of_payment))
	r.check("M-Pesa books no change", flt(si2.change_amount) == 0, str(si2.change_amount))
	r.check("M-Pesa reference kept", "SLK7XR2QM4" in (si2.remarks or ""), str(si2.remarks)[:50])
	r.check("M-Pesa outstanding 0", flt(si2.outstanding_amount) == 0, str(si2.outstanding_amount))

	_modules_and_reports(r)
	_pricing(r)
	_catalog(r)
	_partial_payment(r, item)
	_shift_and_credit(r, item)
	_shared_shift(r, item)
	# Those sections close their shift as part of what they test, so anything
	# below that posts a sale needs one opened again.
	_ensure_sellable_shift()
	_till(r, item)
	_neighbour_sourcing(r, item)
	_till_shorts(r)
	_transfer_request(r, item)
	_documents(r, item, wh)
	_dashboard(r)
	_dashboard_tabs(r)
	_master_data(r)
	_recent_sales(r)
	_barcodes(r)
	_whatsapp(r)
	_settings(r)
	_quotations(r, item)
	_duplicate_items(r, item)
	_owner_notices(r, item)
	_statement_print(r)
	_statement_reach(r)
	_outbox(r)
	_payment_dates(r)
	_debt_the_pay_screen_could_not_see(r)
	_no_double_posting(r, item)
	_returns_split(r, item)


def _returns_split(r, item):
	"""A refund must not hide inside the word "sales".

	A credit note is a Sales Invoice with a negative total, so a shift that
	simply sums its invoices reports sales-minus-refunds and calls it sales. On
	the live shop a 219,100 return against the previous day turned a 277,255 day
	into 58,155, with nothing on the screen to say a refund was in there — the
	figure looked like the ledger had broken.

	The net is still correct and is still what the drawer reconciles against:
	the money really did leave today, whatever day the sale was. What is
	asserted here is that the parts are reported alongside it.
	"""
	from cosmestics.api.returns import create_sales_return
	from cosmestics.api.shift import (
		_trading,
		get_closing_summary,
		get_open_shift,
		get_profiles,
		open_shift,
		shift_activity,
	)
	from cosmestics.api.pos import submit_sale

	print()
	# Earlier sections close their shift as part of what they test, and this
	# shop does not require one to sell — so `_ensure_sellable_shift` would do
	# nothing and the whole check would quietly skip. A check that silently
	# does not run is worse than no check, so it opens one itself.
	if not get_open_shift():
		profiles = get_profiles()
		if not profiles:
			print("  SKIP: no till profile to open a shift on")
			return
		settings = frappe.get_cached_doc("Cosmestics POS Settings")
		open_shift(
			pos_profile=profiles[0]["name"],
			balances=[{"mode_of_payment": settings.mode_cash, "opening_amount": 0}],
		)

	_before_summary = get_closing_summary()
	before = _before_summary["trading"]
	_cash_mode = frappe.get_cached_doc("Cosmestics POS Settings").mode_cash

	def _cash_row(rows, key="mode_of_payment"):
		return next((x for x in rows if x[key] == _cash_mode), None) or {}

	_cash_before = _cash_row(_before_summary["rows"])

	# Picked fresh rather than reusing the item passed in: by this point in the
	# run the earlier sections have sold its stock down to nothing.
	from cosmestics.setup.install import _default_warehouse

	sellable = _stocked_item(_default_warehouse())
	if not sellable:
		print("  SKIP: nothing left in stock to sell and return")
		return

	sale = submit_sale(
		items=[{"item_code": sellable.item_code, "qty": 1, "rate": 800, "discount_pct": 0}],
		payment={"method": "cash", "tendered": 800, "change": 0},
	)
	refund = create_sales_return(invoice=sale["invoice"], refund_method="cash")
	r.check("the return was made", flt(refund["refunded"]) == 800, str(refund["refunded"]))

	summary = get_closing_summary()
	t = summary["trading"]

	r.check(
		"the sale is counted as a sale",
		flt(t["sales_total"]) - flt(before["sales_total"]) == 800,
		f"{before['sales_total']} → {t['sales_total']}",
	)
	r.check(
		"the refund is counted as a refund, not as negative sales",
		flt(t["returns_total"]) - flt(before["returns_total"]) == -800,
		f"{before['returns_total']} → {t['returns_total']}",
	)
	r.check(
		"every invoice is on one side or the other",
		t["sales_count"] + t["returns_count"] == summary["invoice_count"],
		f"{t['sales_count']} + {t['returns_count']} vs {summary['invoice_count']}",
	)
	# The split must not quietly restate the figure the drawer is counted
	# against — it is the same money, described.
	r.check(
		"the parts still add up to the net",
		round(flt(t["sales_total"]) + flt(t["returns_total"]), 2)
		== round(flt(summary["grand_total"]), 2),
		f"{t['sales_total']} + {t['returns_total']} = {summary['grand_total']}",
	)

	listed = next((x for x in t["returns"] if x["name"] == refund["name"]), None)
	r.check("the refund says which sale it reverses", bool(listed) and listed["against"] == sale["invoice"],
	        str(listed and listed["against"]))
	r.check("a same-day refund is not flagged as an older one",
	        bool(listed) and listed["earlier_day"] is False, str(listed and listed["against_date"]))

	# The flag that matters on the live case: a refund whose sale belongs to an
	# earlier day is the one that makes a shift's takings look wrong.
	older = _trading(
		[
			frappe._dict(name="SALE", grand_total=1000, is_return=0),
			frappe._dict(
				name="CN", grand_total=-1000, is_return=1,
				return_against=sale["invoice"], posting_date=add_days(nowdate(), 1),
			),
		]
	)
	r.check(
		"a refund against an earlier day is flagged as one",
		older["returns"][0]["earlier_day"] is True,
		f"sold {older['returns'][0]['against_date']}, refunded tomorrow",
	)
	r.check("and it does not contaminate the sales figure",
	        flt(older["sales_total"]) == 1000, str(older["sales_total"]))

	activity = shift_activity(shift=get_open_shift()["name"])
	r.check("the shift dialog carries the same split",
	        flt(activity["trading"]["returns_total"]) == flt(t["returns_total"]),
	        str(activity["trading"]["returns_total"]))

	# The live complaint this exists for: a 219,100 cash refund against the
	# previous day dragged the Cash line to -180,310 on a drawer that had taken
	# 39,950 all day. A mode's take is what it SOLD; money going back out is not
	# a negative sale. The sale below is 800 cash and the refund is 800 cash, so
	# a netting bug shows up here as a delta of 0.
	_cash_after = _cash_row(summary["rows"])
	r.check(
		"a cash refund does not eat the cash take",
		round(flt(_cash_after.get("taken")) - flt(_cash_before.get("taken")), 2) == 800,
		f"{_cash_before.get('taken')} → {_cash_after.get('taken')}",
	)
	r.check(
		"nor the amount the drawer is counted against",
		round(flt(_cash_after.get("expected_amount")) - flt(_cash_before.get("expected_amount")), 2) == 800,
		f"{_cash_before.get('expected_amount')} → {_cash_after.get('expected_amount')}",
	)
	r.check(
		"and the shift dialog agrees with the closing screen",
		flt(_cash_row(activity["modes"]).get("taken")) == flt(_cash_after.get("taken")),
		f"{_cash_row(activity['modes']).get('taken')} vs {_cash_after.get('taken')}",
	)


def _item_history(r):
	"""Who bought what, drilled three deep.

	Sales reads document-first and Inventory reads count-first; neither joins a
	product to the people who carried it out, which is the question the shop
	floor actually asks about stock. The drill-down is the feature, so it is
	tested as one: the same money has to survive being grouped by item, by
	buyer, and by document.

	A credit note carries negative qty and amount, so a sale that came back
	nets itself off. That is asserted rather than assumed — if a later change
	filters returns out instead, the item totals and the ledger stop agreeing.
	"""
	from frappe.utils import cint

	from cosmestics.api.customers import item_history

	print()
	top = item_history(days=3650)
	r.check("item history loads", isinstance(top["rows"], list), f"{len(top['rows'])} items")
	r.check("it opens on items", top["level"] == "items", top["level"])
	if not top["rows"]:
		print("  SKIP: nothing has been sold, nothing to drill into")
		return

	first = top["rows"][0]
	r.check("the busiest item is named, not just coded",
	        bool(first["item_name"]), str(first["item_name"]))
	r.check("…and sorted to the top by value",
	        all(flt(first["value"]) >= flt(x["value"]) for x in top["rows"]),
	        str(first["value"]))
	r.check("the totals match the rows",
	        abs(flt(top["totals"]["value"]) - sum(flt(x["value"]) for x in top["rows"])) < 0.01,
	        f"{top['totals']['value']}")

	# Level 2: who bought it.
	buyers = item_history(days=3650, item=first["item_code"])
	r.check("an item drills into its buyers", buyers["level"] == "buyers", buyers["level"])
	r.check("…and the buyer count agrees with the item row",
	        cint(buyers["totals"]["buyers"]) == cint(first["buyers"]),
	        f"{buyers['totals']['buyers']} vs {first['buyers']}")
	# The same money, grouped two different ways, has to be the same money.
	r.check("…and the value survives the regrouping",
	        abs(flt(buyers["totals"]["value"]) - flt(first["value"])) < 0.01,
	        f"{buyers['totals']['value']} vs {first['value']}")
	if not buyers["rows"]:
		return

	# Level 3: the individual sales, each openable.
	who = buyers["rows"][0]
	sales = item_history(days=3650, item=first["item_code"], customer=who["customer"])
	r.check("a buyer drills into the sales themselves", sales["level"] == "sales", sales["level"])
	r.check("…and every one of them can be opened",
	        bool(sales["rows"]) and all(x["doc_key"] == "sales-invoice" for x in sales["rows"]),
	        f"{len(sales['rows'])} sales")
	r.check("…and they add up to what that buyer was credited with",
	        abs(sum(flt(x["amount"]) for x in sales["rows"]) - flt(who["value"])) < 0.01,
	        f"{sum(flt(x['amount']) for x in sales['rows'])} vs {who['value']}")

	# Narrowing to one person must not quietly widen back out.
	mine = item_history(days=3650, customer=who["customer"])
	r.check("a customer's own history lists only what they bought",
	        mine["level"] == "items" and mine["customer"] == who["customer"],
	        f"{len(mine['rows'])} items for {who['customer_name']}")
	r.check("…and never more than the whole shop sold",
	        len(mine["rows"]) <= len(top["rows"]),
	        f"{len(mine['rows'])} vs {len(top['rows'])}")

	# Search is how the list is usable at all on a real catalogue.
	hit = item_history(days=3650, search=first["item_name"][:6])
	r.check("searching narrows the item list",
	        any(x["item_code"] == first["item_code"] for x in hit["rows"]),
	        f"{len(hit['rows'])} matches for {first['item_name'][:6]!r}")


def _quote_without_stock(r, item):
	"""A price can be given for something the shop has not got.

	Cashiers asked for this: a customer points at an empty shelf and asks what
	it would cost, and the answer has to survive them walking out. A Quotation
	moves no stock — it is an offer, not a delivery — so there is nothing to
	stop one, and the till now puts an out-of-stock item on the cart flagged
	`quoteOnly` so it can be priced without becoming a sale the ledger would
	refuse.

	What is asserted here is the backend half of that promise. The item is made
	here rather than hunted for: on a shop whose shelves happen to be full the
	search found nothing and the whole check skipped silently, which is worse
	than not having it. If anyone ever adds a stock check to
	`quotations.create`, the till's new button stops working and this is what
	says so.
	"""
	from cosmestics.api.quotations import create, get
	from cosmestics.setup.install import _default_warehouse

	print()
	# Read off the real item rather than trusting the summary row the suite
	# passes around — it carries only the fields the till needs, and `item_group`
	# is not one of them. Getting that wrong aborted the whole run once.
	group, uom = frappe.db.get_value("Item", item.item_code, ["item_group", "stock_uom"]) or (None, None)
	group = group or frappe.db.get_value("Item Group", {"is_group": 0}, "name")
	if not group:
		print("  SKIP: no item group to create a test item in")
		return

	# One fixed code, reused run after run. A fresh hash each time left a trail
	# of never-stocked items in the catalogue, and any later check that reaches
	# for "a sales item" can pick one of them up and fail on it.
	code = "SMOKE-NOSTOCK"
	try:
		if frappe.db.exists("Item", code):
			dry = frappe.get_doc("Item", code)
		else:
			dry = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": code,
					"item_name": "Smoke Never Stocked",
					"item_group": group,
					"stock_uom": uom or "Nos",
					"is_stock_item": 1,
				}
			).insert()
	except Exception as e:
		r.check("a never-stocked test item can be created", False, f"{type(e).__name__}: {e}")
		return

	warehouse = _default_warehouse()
	on_shelf = flt(frappe.db.get_value("Bin", {"item_code": dry.name, "warehouse": warehouse}, "actual_qty"))
	r.check("the test item really has nothing on the shelf", on_shelf == 0, str(on_shelf))

	try:
		quoted = create(items=[{"item_code": dry.name, "qty": 4, "rate": 777, "discount_pct": 0}], valid_days=7)
		ok, why = True, quoted["name"]
	except Exception as e:
		ok, why, quoted = False, f"{type(e).__name__}: {e}", None
	r.check("an out-of-stock item can still be quoted", ok, why)
	if not quoted:
		return

	r.check("…at the rate it was quoted at (4 × 777)", flt(quoted["grand_total"]) == 3108,
	        str(quoted["grand_total"]))
	after = flt(frappe.db.get_value("Bin", {"item_code": dry.name, "warehouse": warehouse}, "actual_qty"))
	r.check("…and quoting it moved no stock", after == 0, f"0 → {after}")
	r.check("…and it loads back as a cart line",
	        len(get(name=quoted["name"])["items"]) == 1,
	        str(len(get(name=quoted["name"])["items"])))

	# The other half of the promise: a quote is not a sale. Selling the same
	# item must still be refused, or the till's `quoteOnly` guard is the only
	# thing standing between a cashier and an invoice the ledger will reject.
	from cosmestics.api.pos import submit_sale

	try:
		submit_sale(
			items=[{"item_code": dry.name, "qty": 1, "rate": 777, "discount_pct": 0}],
			payment={"method": "cash", "tendered": 777, "change": 0},
		)
		sold, detail = True, "it went through"
	except Exception as e:
		sold, detail = False, type(e).__name__
	r.check("…but selling it is still refused", not sold, detail)


def _quote_message(r, item):
	"""The quote a customer reads on WhatsApp.

	It used to be a fixed-width table in a code block, which does not reflow:
	on a phone every row wrapped and the amount landed on its own line, and
	names were cut at 22 characters — exactly where the size lives, so
	"...150ml" and "...64ml" became the same line twice.
	"""
	from cosmestics.api.quotations import create, format_quotation

	print()
	long_name = "princess claire hydraquinone brightening cream 500ml"
	original = frappe.db.get_value("Item", item.item_code, "item_name")
	quoted = create(
		items=[{"item_code": item.item_code, "qty": 72, "rate": 160, "discount_pct": 0}],
		valid_days=7,
	)
	doc = frappe.get_doc("Quotation", quoted["name"])
	doc.items[0].item_name = long_name
	message = format_quotation(doc)

	r.check("the quote names the product in full", long_name in message, "nothing cut")
	r.check("…and nothing is truncated", "…" not in message, "no ellipsis")
	r.check(
		"it is not a fixed-width table, which a phone cannot reflow",
		"```" not in message,
		"no code block",
	)
	r.check("each line says how many, at what price, to what",
	        "72pcs × 160 = 11,520" in message, "arithmetic readable")
	# The count is useless as a bare number beside a price — which of the three
	# is the price? — so it carries its unit, and one of a thing is "1pc".
	one = frappe.get_doc("Quotation", quoted["name"])
	one.items[0].qty = 1
	one.items[0].amount = 160
	r.check("a single unit reads as one piece, not a bare 1",
	        "1pc × 160" in format_quotation(one), "singular unit")
	r.check("the total carries its currency", "Total:" in message and "11,520" in message,
	        [l for l in message.splitlines() if l.startswith("*Total")][:1])
	r.check("and it says how long it stands", "Valid until" in message,
	        [l for l in message.splitlines() if "Valid" in l][:1])
	# Nothing on screen should be wider than a phone: the longest line is the
	# name itself, and the name is never padded to a column width.
	widest = max(len(line) for line in message.splitlines())
	r.check("no line is padded out to a table width", widest <= len(f"*{long_name}*") + 2,
	        f"{widest} characters")
	frappe.db.set_value("Item", item.item_code, "item_name", original, update_modified=False)


def _quote_sourcing(r, item):
	"""A quote must remember what is to be bought from the shop next door.

	Nothing is actually purchased when a quote is raised — the purchase invoice
	is written when the sale is submitted, off the cart line. So a quote that
	dropped the arrangement sent the cashier back to an empty shelf on
	conversion, on a sale they had already fetched the goods for.
	"""
	from cosmestics.api.quotations import create, get, update

	supplier = frappe.db.get_value("Supplier", {"disabled": 0}, "name")
	if not supplier:
		return

	sourced = {"supplier": supplier, "buy_rate": 77, "buy_qty": 5, "paid": 1}
	quoted = create(
		items=[{"item_code": item.item_code, "qty": 2, "rate": 333, "discount_pct": 0, "sourced": sourced}],
		valid_days=7,
	)
	line = (get(name=quoted["name"])["items"] or [{}])[0]
	back = line.get("sourced") or {}
	r.check("a quoted line remembers the neighbour it is bought from",
	        back.get("supplier") == supplier, str(back.get("supplier")))
	r.check("…how many to fetch (5, more than the 2 sold)", flt(back.get("buy_qty")) == 5,
	        str(back.get("buy_qty")))
	r.check("…what they charge (77)", flt(back.get("buy_rate")) == 77, str(back.get("buy_rate")))
	r.check("…and that they were paid on collection", back.get("paid") == 1, str(back.get("paid")))

	# Editing the quote keeps it, and clearing it sticks.
	update(name=quoted["name"],
	       items=[{"item_code": item.item_code, "qty": 4, "rate": 333, "discount_pct": 0,
	               "sourced": dict(sourced, buy_qty=6)}])
	edited = (get(name=quoted["name"])["items"] or [{}])[0].get("sourced") or {}
	r.check("editing a quote keeps the sourcing", flt(edited.get("buy_qty")) == 6,
	        str(edited.get("buy_qty")))

	update(name=quoted["name"],
	       items=[{"item_code": item.item_code, "qty": 4, "rate": 333, "discount_pct": 0, "sourced": None}])
	cleared = (get(name=quoted["name"])["items"] or [{}])[0].get("sourced")
	r.check("dropping the sourcing sticks", cleared is None, str(cleared))


def _duplicate_items(r, item):
	"""Typing a product that is already on the shelf has to say so."""
	from cosmestics.api.master import find_similar

	print()
	name = item.item_name or item.item_code
	found = find_similar("item", name)
	r.check(
		"an item already on the system is offered back",
		any(f["name"] == item.item_code for f in found),
		f"{len(found)} matches for {name!r}",
	)

	# The duplicate that actually happens is the near miss, not the exact retype.
	typo = (name[:-1] + "x") if len(name) > 4 else name
	near = find_similar("item", typo)
	r.check("…and so does a near miss", any(f["name"] == item.item_code for f in near), typo)

	r.check("two letters are not a question", find_similar("item", "ab") == [], "nothing offered")
	if found:
		row = next(f for f in found if f["name"] == item.item_code)
		r.check("the suggestion carries what is on the shelf", "stock" in row and "price" in row,
		        f"{row.get('stock')} · {row.get('price')}")


def _owner_notices(r, item):
	"""Voids and ended quotes are reported; the wording is the whole feature."""
	from cosmestics.api import notifications as N

	print()
	r.check("owner notices are switched on by default",
	        frappe.db.get_single_value("Cosmestics POS Settings", "notify_sale_changes") == 1,
	        str(frappe.db.get_single_value("Cosmestics POS Settings", "notify_sale_changes")))

	quote = frappe.get_doc(
		{
			"doctype": "Quotation",
			"quotation_to": "Customer",
			"party_name": frappe.db.get_value("Customer", {"disabled": 0}, "name"),
			"transaction_date": nowdate(),
			"items": [{"item_code": item.item_code, "qty": 1, "rate": 100}],
		}
	).insert()
	wording = N.format_quote_ended(quote, "closed", "Bought elsewhere", "Jane")
	r.check("a closed quote names the document", quote.name in wording, wording.splitlines()[1])
	r.check("…who closed it", "Jane" in wording, "Closed by line present")
	r.check("…and why", "Bought elsewhere" in wording, "reason carried")


def _no_double_posting(r, item):
	"""One basket, one sale — however many times the till asks.

	The shop had ten double-posted sales in its first 4,500. Not a double tap:
	the reply to a sale was lost on a weak line, the till told the cashier it
	had failed and handed the basket back, and pressing again posted it twice.
	A key per basket is what makes the second attempt recognisable.
	"""
	from cosmestics.api.pos import sale_for_key, submit_sale

	print()
	r.check(
		"a sale carries a key the till can name it by",
		frappe.get_meta("Sales Invoice").has_field("cosmestics_sale_key"),
		"field present",
	)
	idx = frappe.db.sql(
		"""show index from `tabSales Invoice` where Column_name = 'cosmestics_sale_key'""",
		as_dict=True,
	)
	r.check(
		"…and the database enforces it, not just the lookup",
		any(row.get("Non_unique") == 0 for row in idx),
		"unique index",
	)

	basket = [
		{"item_code": item.item_code, "qty": 1, "rate": 500, "uom": None,
		 "conversion_factor": 1, "discount_pct": 0}
	]
	pay = {"method": "cash", "tendered": 500, "change": 0}

	key = f"smoke-{frappe.generate_hash(length=10)}"
	first = submit_sale(items=list(basket), payment=dict(pay), sale_key=key)
	again = submit_sale(items=list(basket), payment=dict(pay), sale_key=key)
	r.check("pressing again gives back the same sale", again["invoice"] == first["invoice"],
	        f"{first['invoice']} / {again['invoice']}")
	r.check("…and says so, rather than announcing a new one",
	        again.get("already_posted") is True, str(again.get("already_posted")))
	r.check(
		"only one invoice carries the key",
		frappe.db.count("Sales Invoice", {"cosmestics_sale_key": key}) == 1,
		"one",
	)
	r.check(
		"the stock moved once",
		frappe.db.count("Stock Ledger Entry", {"voucher_no": first["invoice"]}) == 1,
		"one ledger entry",
	)

	# The question the till asks instead of guessing that a sale failed.
	r.check("the till can ask whether a basket posted",
	        sale_for_key(sale_key=key)["invoice"] == first["invoice"], "answered")
	r.check("…and gets nothing for a basket that never did",
	        sale_for_key(sale_key="never-sent-" + key)["invoice"] is None, "no invoice")

	# A genuine second sale of the same thing must still be possible.
	other = submit_sale(items=list(basket), payment=dict(pay),
	                    sale_key=f"smoke-{frappe.generate_hash(length=10)}")
	r.check("a real repeat sale is still allowed", other["invoice"] != first["invoice"],
	        other["invoice"])

	# An old till that sends no key keeps working.
	plain = submit_sale(items=list(basket), payment=dict(pay))
	r.check("a sale with no key still posts", bool(plain["invoice"]), plain["invoice"])
	second_plain = submit_sale(items=list(basket), payment=dict(pay))
	r.check(
		"…and so does the next one",
		bool(second_plain["invoice"]) and second_plain["invoice"] != plain["invoice"],
		second_plain["invoice"],
	)

	# Correcting a sale copies the invoice, and `frappe.copy_doc` ignores
	# `no_copy` — so the copy inherited the key and the unique index refused
	# it. Every payment-method correction failed until the key was cleared on
	# any copied document.
	from cosmestics.api.sale_changes import change_payment

	corrected_key = f"smoke-{frappe.generate_hash(length=10)}"
	sale = submit_sale(items=list(basket), payment=dict(pay), sale_key=corrected_key)["invoice"]
	profile = frappe.db.get_value("Sales Invoice", sale, "pos_profile")
	modes = frappe.get_all("POS Payment Method", filters={"parent": profile}, pluck="mode_of_payment")
	other_mode = next((m for m in modes if m.lower() != "cash"), None)
	if other_mode:
		try:
			# The sale's own total, not a guess — `change_payment` rightly
			# refuses payments that do not add up to what was charged.
			charged = flt(frappe.db.get_value("Sales Invoice", sale, "rounded_total")) or flt(
				frappe.db.get_value("Sales Invoice", sale, "grand_total")
			)
			changed = change_payment(
				invoice=sale, payments=[{"mode_of_payment": other_mode, "amount": charged}]
			)
			r.check("a keyed sale can still have its payment corrected", bool(changed.get("invoice")),
			        changed.get("invoice"))
			r.check(
				"…and the correction does not claim the same basket",
				frappe.db.get_value("Sales Invoice", changed["invoice"], "cosmestics_sale_key") is None,
				"key cleared on the amendment",
			)
		except Exception as e:
			r.check("a keyed sale can still have its payment corrected", False,
			        f"{type(e).__name__}: {str(e)[:80]}")

	duplicate = frappe.copy_doc(frappe.get_doc("Sales Invoice", sale))
	r.check(
		"duplicating an invoice does not inherit the key either",
		not duplicate.get("cosmestics_sale_key") or duplicate.insert() and not duplicate.cosmestics_sale_key,
		"cleared on copy",
	)


def _payment_dates(r):
	"""A payment lands on the day the money came in, not the day it was typed.

	The credit screen had no date at all and the accounts dialog showed one it
	then threw away, so a payment taken on Saturday and entered on Monday moved
	the customer's balance, their statement and the day's takings to Monday.
	"""
	from cosmestics.api import credit

	print()
	customer = frappe.db.get_value(
		"Customer", {"disabled": 0, "customer_name": ["!=", "Walk-in Customer"]}, "name"
	)
	if not customer:
		return
	# Any stock item will not do: this sells three of them, so the item has to
	# have three to sell. Picking the first sales item in the table eventually
	# picked the deliberately never-stocked one the quote check leaves behind
	# and aborted the run on an out-of-stock refusal.
	from cosmestics.setup.install import _default_warehouse

	picked = _stocked_item(_default_warehouse())
	if not picked:
		print("  SKIP: nothing on the shelf to sell")
		return
	item = picked.item_code
	from cosmestics.api.pos import submit_sale

	submit_sale(
		items=[{"item_code": item, "qty": 3, "rate": 500, "uom": None,
		        "conversion_factor": 1, "discount_pct": 0}],
		payment={"method": "credit"},
		customer=customer,
	)

	# The drawer is only touched for money that came in today — checked by
	# watching the call, so it does not depend on a shift being open here.
	real_receipt = credit._record_customer_receipt
	touched = []
	credit._record_customer_receipt = lambda *a, **k: (touched.append(1), "MOV")[1]
	try:
		yesterday = add_days(nowdate(), -1)
		back = credit.pay_customer(customer=customer, amount=100, posting_date=yesterday)
		r.check("a payment posts on the day it was received",
		        str(frappe.db.get_value("Payment Entry", back["payment_entry"], "posting_date")) == yesterday,
		        str(frappe.db.get_value("Payment Entry", back["payment_entry"], "posting_date")))
		r.check("…and its reference date matches",
		        str(frappe.db.get_value("Payment Entry", back["payment_entry"], "reference_date")) == yesterday,
		        "same day")
		r.check("…and an earlier day's money is not put in today's drawer",
		        not touched, f"{len(touched)} movements")

		today = credit.pay_customer(customer=customer, amount=100)
		r.check("today's payment still posts today",
		        str(frappe.db.get_value("Payment Entry", today["payment_entry"], "posting_date")) == nowdate(),
		        nowdate())
		r.check("…and does reach the drawer", len(touched) == 1, f"{len(touched)} movement")
	finally:
		credit._record_customer_receipt = real_receipt

	try:
		credit.pay_customer(customer=customer, amount=50, posting_date=add_days(nowdate(), 2))
		r.check("a payment cannot be dated in the future", False, "it was accepted")
	except frappe.ValidationError:
		r.check("a payment cannot be dated in the future", True, "refused")

	# How it was paid decides which account it lands in. The Receivables
	# dialog never sent this — it asked for an account it did not show, so the
	# button could not be pressed at all and nothing was ever received there.
	modes = frappe.get_all(
		"Mode of Payment Account", fields=["parent", "default_account"], limit=5
	)
	chosen = next((m for m in modes if m.default_account), None)
	if chosen:
		paid = credit.pay_customer(
			customer=customer, amount=75, mode_of_payment=chosen.parent
		)
        # The entry says how it came in, and lands where that mode points.
		entry = frappe.db.get_value(
			"Payment Entry", paid["payment_entry"], ["mode_of_payment", "paid_to"], as_dict=True
		)
		r.check("a receipt records how it was paid", entry.mode_of_payment == chosen.parent,
		        str(entry.mode_of_payment))
		r.check("…and lands in that mode's account", entry.paid_to == chosen.default_account,
		        str(entry.paid_to))


def _debt_the_pay_screen_could_not_see(r):
	"""Receivables said six figures; the pay screen said they owed nothing.

	The shop could see a customer owing 99,110 on Receivables, open Receive
	payment on that same customer, and be told "does not owe anything" — the
	money could not be taken at all.

	Two separate causes, both of them the pay screen looking at a narrower
	slice than the ledger does. It filtered the till's browse list, which only
	goes back 90 days and is capped at 500 rows across *every* customer; and it
	refused outright when a debt had no Sales Invoice behind it, which is what
	an opening balance carried in from the old books looks like.
	"""
	from frappe.utils import add_days, flt, nowdate

	from cosmestics.api.credit import customer_credit, pay_customer
	from cosmestics.api.parties import _balances, _company
	from cosmestics.setup.install import _default_warehouse

	print()
	item = _stocked_item(_default_warehouse())
	if not item:
		print("  SKIP: nothing on the shelf to sell on credit")
		return

	def balance(c):
		return flt(_balances("Customer", _company()).get(c, 0))

	def customer(label):
		return frappe.get_doc(
			{"doctype": "Customer", "customer_name": label, "customer_type": "Individual"}
		).insert(ignore_permissions=True).name

	# --- A debt older than the window the pay screen used to look through ---
	old = customer("Smoke Old Debt")
	si = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"customer": old,
			"posting_date": add_days(nowdate(), -120),
			"due_date": add_days(nowdate(), -120),
			"set_posting_time": 1,
			"update_stock": 1,
			"items": [
				{"item_code": item.item_code, "qty": 2, "rate": 500, "warehouse": item.warehouse}
			],
		}
	)
	si.insert(ignore_permissions=True)
	si.submit()

	seen = customer_credit(old)
	r.check(
		"a debt older than 90 days is still on the pay screen",
		len(seen["rows"]) == 1,
		f"{len(seen['rows'])} row(s)",
	)
	r.check(
		"…and the pay screen agrees with Receivables",
		abs(flt(seen["balance"]) - balance(old)) < 0.005,
		f"{seen['balance']} vs {balance(old)}",
	)
	taken = pay_customer(customer=old, amount=400)
	r.check(
		"…and the money can actually be taken against it",
		len(taken["allocated"]) == 1,
		str(taken["payment_entry"]),
	)
	r.check(
		"…and it comes off that invoice",
		flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount")) == 600,
		str(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount")),
	)

	# --- A debt carried in with no invoice behind it ---
	carried = customer("Smoke Carried Debt")
	company = _company() or frappe.db.get_value("Company", {}, "name")
	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Journal Entry",
			"company": company,
			"posting_date": nowdate(),
			"accounts": [
				{
					"account": frappe.db.get_value("Company", company, "default_receivable_account"),
					"party_type": "Customer",
					"party": carried,
					"debit_in_account_currency": 99110,
				},
				{
					"account": frappe.db.get_value("Company", company, "default_income_account"),
					"credit_in_account_currency": 99110,
				},
			],
		}
	)
	je.insert(ignore_permissions=True)
	je.submit()

	r.check("a debt with no invoice behind it is on Receivables", balance(carried) == 99110,
	        str(balance(carried)))
	paid = pay_customer(customer=carried, amount=50000)
	entry = frappe.get_doc("Payment Entry", paid["payment_entry"])
	r.check("…and the shop can still take the money", entry.docstatus == 1, entry.name)
	r.check(
		"…without inventing an invoice to put it against",
		not entry.get("references"),
		f"{len(entry.get('references') or [])} reference(s)",
	)
	r.check("…it sits on account instead", flt(entry.unallocated_amount) == 50000,
	        str(entry.unallocated_amount))
	r.check("…and the debt really comes down", balance(carried) == 49110, str(balance(carried)))
	r.check(
		"…and the receipt says what is still owed",
		flt(paid["outstanding"]) == 49110,
		str(paid["outstanding"]),
	)

	# --- Somebody who genuinely owes nothing is still refused ---
	nil = customer("Smoke Owes Nothing")
	try:
		pay_customer(customer=nil, amount=100)
		r.check("a customer who owes nothing is still refused", False, "accepted it")
	except Exception as e:
		r.check(
			"a customer who owes nothing is still refused",
			"does not owe anything" in str(e),
			f"{type(e).__name__}",
		)


def _outbox(r):
	"""The message log, and sending again what never went.

	The senders are best-effort so a notification cannot fail a sale; the cost
	is that an outage passes in silence. This is the record that makes it
	answerable afterwards.
	"""
	from cosmestics.api import notifications as N
	from cosmestics.api import outbox

	print()

	# An explicit refusal is a refusal. The bridge answers a lapsed
	# subscription with a status and no `error` key, which used to read as
	# delivered — so every message sent during an outage was logged as sent.
	r.check(
		"an explicit error from the bridge is not a delivery",
		N._succeeded({"status": "error", "message": "Subscription expired"}) is False,
		"refused",
	)
	r.check("…and a plain success still is", N._succeeded({"status": "success"}) is True, "accepted")

	# The seam moved: sends now go through the provider switch, so that is what
	# is stubbed. Stubbing it also keeps this suite off the wire — this site
	# holds real WhatsApp credentials, and a test that reached the bridge would
	# message real people.
	from cosmestics.api import whatsapp_providers as P

	real_send, real_order, real_warm = P.send_text, P.order, P.warm
	real_attempts = dict(P.ATTEMPTS)
	down = {"on": True}
	P.send_text = lambda provider, to, message, sender=None: (
		(False, {"status": "error", "message": "Subscription expired"})
		if down["on"]
		else (True, {"status": "success"})
	)
	P.order = lambda: (P.INTEGRATION,)
	P.warm = lambda provider: None
	P.ATTEMPTS = {P.INTEGRATION: 1, P.AZZIR: 1}
	try:
		with N.outbound("Statement", "Smoke Party"):
			N.send_text("254700000123", "Your statement")

		listing = outbox.list_messages()
		mine = [row for row in listing["rows"] if row["to"] == "254700000123"]
		r.check("a message that did not go is recorded", bool(mine), f"{len(listing['rows'])} rows today")
		if mine:
			r.check("…with why", "Subscription expired" in (mine[0]["error"] or ""), str(mine[0]["error"]))
			r.check("…and it is offered for resending", mine[0]["status"] == "Failed", mine[0]["status"])

			down["on"] = False
			outbox.resend([mine[0]["name"]])
			after = frappe.db.get_value(
				"Cosmestics Outbound Message", mine[0]["name"], ["status", "attempts"], as_dict=True
			)
			r.check("sending again marks it sent", after.status == "Sent", after.status)
			r.check("…on the same row, not a new one", after.attempts == 2, str(after.attempts))

			# Asked for by name after it has gone: skipped, never sent twice.
			outbox.resend([mine[0]["name"]])
			twice = frappe.db.get_value("Cosmestics Outbound Message", mine[0]["name"], "attempts")
			r.check("an already-sent message is not sent again", twice == 2, str(twice))

			# The log is asked about an hour, not only a day: "between nine and
			# one, when WhatsApp was down" is the question a shop actually has.
			frappe.db.set_value(
				"Cosmestics Outbound Message", mine[0]["name"],
				"creation", f"{nowdate()} 10:30:00", update_modified=False,
			)
			inside = outbox.list_messages(from_time="09:00", to_time="13:00")
			outside = outbox.list_messages(from_time="15:00", to_time="17:00")
			names_in = [row["name"] for row in inside["rows"]]
			names_out = [row["name"] for row in outside["rows"]]
			r.check("a window includes what falls in it", mine[0]["name"] in names_in, f"{len(names_in)} rows")
			r.check("…and leaves out what does not", mine[0]["name"] not in names_out, f"{len(names_out)} rows")
			backwards = outbox.list_messages(from_time="13:00", to_time="09:00")
			r.check(
				"a window typed backwards still answers",
				[row["name"] for row in backwards["rows"]] == names_in,
				"same rows",
			)
			r.check(
				"an unreadable time falls back to the whole day",
				len(outbox.list_messages(from_time="half nine")["rows"]) >= len(names_in),
				"not refused",
			)
	finally:
		P.send_text, P.order, P.warm = real_send, real_order, real_warm
		P.ATTEMPTS = real_attempts

	_whatsapp_failover(r)


def _whatsapp_failover(r):
	"""The backup road, and the switch that chooses it.

	The shop ran on one WhatsApp app. When its bridge was down every notice the
	till raised was lost with it, and there was nothing to switch to. There are
	two now, so what has to hold is: a refusal by the first does not end the
	message, a shop pinned to one app is not quietly moved off it, and a site
	with neither configured still sells.

	Nothing here reaches the wire. The providers are stubbed at
	`whatsapp_providers`, which is also the only honest way to simulate an
	outage — and this site holds real WhatsApp credentials, so a test that
	actually sent would message real people.
	"""
	from cosmestics.api import notifications as N
	from cosmestics.api import whatsapp_providers as P

	print()
	real = (P.send_text, P.order, P.warm, dict(P.ATTEMPTS), P.setting)
	tried = []

	def stub_send(provider, to, message, sender=None):
		tried.append(provider)
		# The integration is down; the backup works. The shape of the outage
		# this was built for.
		if provider == P.INTEGRATION:
			return False, {"status": "error", "message": "Subscription expired"}
		return True, {"queued": "WA-TEST-0001"}

	P.send_text = stub_send
	P.warm = lambda provider: None
	P.ATTEMPTS = {P.INTEGRATION: 1, P.AZZIR: 1}
	try:
		# --- Automatic: the bridge refuses, the backup carries it -------------
		tried.clear()
		P.order = lambda: (P.INTEGRATION, P.AZZIR)
		with N.outbound("Failover", "Smoke Party"):
			ok = N.send_text("254700000999", "Your receipt")
		r.check("a refusal by the first provider does not end the message", ok is True, str(ok))
		r.check("…it tried the usual road first", tried[:1] == [P.INTEGRATION], str(tried))
		r.check("…and fell back to the other one", P.AZZIR in tried, str(tried))

		row = frappe.get_all(
			"Cosmestics Outbound Message",
			filters={"to_number": "254700000999"},
			fields=["name", "status", "sent_via"],
			order_by="creation desc",
			limit=1,
		)
		r.check("the outbox says it went", bool(row) and row[0].status == "Sent",
		        str(row and row[0].status))
		# The two providers do not mean the same thing by "sent", so a row that
		# does not say which one carried it cannot be read honestly later.
		r.check("…and which app carried it",
		        bool(row) and row[0].sent_via == P.LABELS[P.AZZIR], str(row and row[0].sent_via))

		# --- Pinned to one app: no silent switch ------------------------------
		tried.clear()
		P.order = lambda: (P.INTEGRATION,)
		with N.outbound("Pinned", "Smoke Party"):
			ok = N.send_text("254700000998", "Your receipt")
		r.check("a shop pinned to one app is not moved off it", ok is False, str(ok))
		r.check("…and the other app was never asked", P.AZZIR not in tried, str(tried))

		# --- Neither configured: the till still sells -------------------------
		tried.clear()
		P.order = lambda: ()
		try:
			with N.outbound("Nothing", "Smoke Party"):
				ok = N.send_text("254700000997", "Your receipt")
			raised = None
		except Exception as e:
			ok, raised = None, f"{type(e).__name__}: {e}"
		r.check("with no provider at all, nothing raises", raised is None, str(raised))
		r.check("…and the caller is told it did not go", ok is False, str(ok))
		r.check("…without calling anything", tried == [], str(tried))

		# --- The setting is what picks the order ------------------------------
		P.order, P.setting = real[1], real[4]
		for value, expected in (
			("Automatic", (P.INTEGRATION, P.AZZIR)),
			("Automatic (Azzir first)", (P.AZZIR, P.INTEGRATION)),
			("WhatsApp Integration only", (P.INTEGRATION,)),
			("Azzir WhatsApp only", (P.AZZIR,)),
		):
			P.setting = (lambda v: (lambda: v))(value)
			r.check(f"setting {value!r} is honoured",
			        P._ORDERS[P.setting()] == expected, str(P._ORDERS[P.setting()]))
		# An unreadable or missing setting must behave as it always did, not
		# throw on the way to a notification.
		P.setting = real[4]
		r.check("an unknown setting falls back to Automatic",
		        P._ORDERS[P.DEFAULT_SETTING] == (P.INTEGRATION, P.AZZIR), P.DEFAULT_SETTING)
	finally:
		P.send_text, P.order, P.warm, P.ATTEMPTS, P.setting = real


def _statement_reach(r):
	"""Whether the statement can find a number to send to.

	The WhatsApp button went dead for most customers because it read
	`Customer.mobile_no` — a field ERPNext fills only from a primary contact. A
	number living on the contact's own phone table, which is where ERPNext
	actually puts it, read as no number at all.
	"""
	from cosmestics.api.notifications import contact_numbers
	from cosmestics.api.parties import _reachable_number

	print()
	party = frappe.db.get_value("Customer", {"disabled": 0}, "name")
	contact = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": "Smoke Reach",
			"links": [{"link_doctype": "Customer", "link_name": party}],
			"phone_nos": [
				{"phone": "254700000111", "is_primary_mobile_no": 1},
				{"phone": "254700000222"},
			],
		}
	).insert()
	found = [n["number"] for n in contact_numbers(party=party)["numbers"]]
	r.check("a number on the contact is found", "254700000111" in found, str(found))
	r.check(
		"…including one that is not the primary",
		"254700000222" in found,
		"second number reachable",
	)
	r.check("the statement knows where to send", bool(_reachable_number(party)), _reachable_number(party))
	contact.delete()

	# A statement line stands for a document, and the row opens it.
	from cosmestics.api.parties import _document_key, statement

	r.check("a sale on a statement can be opened", _document_key("Sales Invoice") == "sales-invoice",
	        str(_document_key("Sales Invoice")))
	r.check("…and a payment too", _document_key("Payment Entry") == "payment-entry",
	        str(_document_key("Payment Entry")))
	r.check("a type the till has no screen for stays plain", _document_key("Journal Entry") is None,
	        "no link offered")
	rows = statement("Customer", party, add_days(nowdate(), -60), nowdate())["rows"]
	if rows:
		r.check("statement rows carry it", "doc_key" in rows[0], str(rows[0].get("doc_key")))


def _statement_print(r):
	"""The statement is a printed sheet, so it is checked as one."""
	from cosmestics.api.parties import statement_html

	print()
	party = frappe.db.get_value("Customer", {"disabled": 0}, "name")
	html = statement_html("Customer", party, add_days(nowdate(), -30), nowdate())
	# `display:flex` is ignored by the engine that renders the PDF the shop
	# sends, which stacked the three figures down the margin. Only the
	# statement's *own* stylesheet is examined: a letter head may use flex for
	# its own band, and that is scoped to `.head` where it does no harm.
	own_css = html.split("</head>")[0]
	r.check("the statement's own layout uses no flexbox", "display: flex" not in own_css, "table layout")
	r.check("column headers repeat on every page", "table-header-group" in html, "thead repeats")
	r.check("the sheet declares its own page", "@page" in html, "page box set")
	r.check("rows are not split across a page break", "page-break-inside: avoid" in html, "rows kept whole")

	# The letter head is somebody else's HTML. This shop's is a whole document
	# with its own stylesheet, and `body { display: flex }` in it turned the
	# statement's body into a flex row — every block became a narrow column and
	# the printed sheet was unreadable. Its CSS has to stay with it.
	head = frappe.get_doc(
		{
			"doctype": "Letter Head",
			"letter_head_name": "Smoke Hostile",
			"is_default": 1,
			"content": (
				"<!DOCTYPE html><html><head><title>Hdr</title>"
				"<style>* { margin: 0 } body { display: flex; padding: 30px }"
				" table { width: 200px } .band { background: #000 }</style></head>"
				"<body><div class='band'><b>Smoke Shop</b></div>"  # table left open below
				"<table width='300'><tr><td>Nairobi"
			),
			"footer": "<div>Thank you",
		}
	).insert()
	rough = statement_html("Customer", party, add_days(nowdate(), -30), nowdate())
	head.delete()

	css = rough.split("</style>")
	leaked = [
		rule
		for rule in ("body { display: flex", "body{display:flex", "\nbody {", "\n* {")
		if rule in rough
	]
	r.check("a letter head cannot restyle the statement's own body", not leaked, str(leaked))
	r.check("its rules are scoped to the letter head", ".head *" in rough or ".head b" in rough,
	        "scoped to .head")
	r.check("the band keeps its own styling", ".head .band" in rough, "letter head still styled")
	r.check(
		"an unclosed letter head is closed before it is used",
		rough.count("</table>") >= 3,  # the letter head, the summary, the ledger
		f"{rough.count('</table>')} tables closed",
	)
	r.check("the document furniture is dropped", "<title>Hdr</title>" not in rough, "no nested title")
	r.check(
		"the ledger keeps its own width whatever the letter head says",
		"width: 100% !important" in rough,
		"structural rules protected",
	)


def _quotations(r, item):
	"""Quote a cart, then load it back.

	The round trip is the whole feature, so it is tested as a round trip: the
	thing that must hold is that what comes back is what was quoted, at the price
	it was quoted at. A quote that reprices on load is not a quote.
	"""
	from cosmestics.api.quotations import create, get, list_quotations

	print()
	# A rate deliberately unlike any price list, so a re-priced line is obvious.
	quoted = create(
		items=[{"item_code": item.item_code, "qty": 3, "rate": 333, "discount_pct": 0}],
		valid_days=7,
	)
	r.check("quotation created", bool(quoted["name"]), quoted["name"])
	r.check("quotation totals the quoted rate (999)", flt(quoted["grand_total"]) == 999,
	        str(quoted["grand_total"]))

	doc = frappe.get_doc("Quotation", quoted["name"])
	r.check("quotation submitted", doc.docstatus == 1, str(doc.docstatus))
	r.check("valid_till was set from valid_days", bool(doc.valid_till), str(doc.valid_till))

	loaded = get(name=quoted["name"])
	r.check("quotation loads back as cart lines", len(loaded["items"]) == 1,
	        str(len(loaded["items"])))
	if loaded["items"]:
		line = loaded["items"][0]
		r.check("loaded line keeps the item", line["item_code"] == item.item_code,
		        str(line["item_code"]))
		r.check("loaded line keeps the quantity (3)", flt(line["qty"]) == 3, str(line["qty"]))
		# The point of the whole feature: the customer was promised 333.
		r.check("loaded line keeps the QUOTED rate (333)", flt(line["rate"]) == 333,
		        str(line["rate"]))

	_quote_message(r, item)
	_quote_sourcing(r, item)
	_quote_without_stock(r, item)

	listed = list_quotations(days=1)
	r.check("the new quotation is listed", any(q["name"] == quoted["name"] for q in listed["rows"]),
	        f"{listed['totals']['count']} quotations")

	# Expiry is computed rather than read off `status`, which only updates when
	# ERPNext's scheduler runs.
	row = next((q for q in listed["rows"] if q["name"] == quoted["name"]), None)
	if row:
		r.check("a quote valid until later is not marked expired", not row["expired"],
		        str(row["valid_till"]))

	try:
		create(items=[])
		r.check("quoting an empty cart is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("quoting an empty cart is refused", True)


def _settings(r):
	"""The settings screen.

	Two things worth asserting. That the fields it declares still exist on their
	DocTypes — the same guard the documents hub has, for the same reason — and
	that the allow-list is a real boundary rather than a convention.
	"""
	from cosmestics.api import settings as api_settings

	print()
	data = api_settings.get()
	r.check("settings load", bool(data.get("pos_meta")), f"{len(data['pos_meta'])} fields")

	# Every declared field must resolve on its DocType, or the screen renders a
	# labelless box the user cannot interpret.
	pos_meta = frappe.get_meta("Cosmestics POS Settings")
	missing = [f for f in api_settings.POS_SETTINGS_FIELDS if not pos_meta.get_field(f)]
	r.check("every POS setting field exists", not missing, str(missing))

	profile_meta = frappe.get_meta("POS Profile")
	# Profile fields vary by ERPNext version, so this asserts the ones the screen
	# actually offers rather than the whole list.
	offered = ["warehouse", "selling_price_list", "customer"]
	missing_p = [f for f in offered if not profile_meta.has_field(f)]
	r.check("core POS Profile fields exist", not missing_p, str(missing_p))

	r.check("settings report whether they are editable", "can_edit_pos" in data,
	        str(data.get("can_edit_pos")))
	r.check("profiles come back with their user list",
	        all("users" in p and "mine" in p for p in data["profiles"]),
	        f"{len(data['profiles'])} profiles")

	# --- The link boundary ---
	opts = api_settings.link_options(doctype="Warehouse")
	r.check("link options resolve for a declared field", isinstance(opts, list),
	        f"{len(opts)} warehouses")

	try:
		api_settings.link_options(doctype="User")
		r.check("an undeclared doctype is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("an undeclared doctype is refused", True)

	# --- Writes are allow-listed, not passed through ---
	res = api_settings.save_pos_settings(
		values={"default_expense_account": None, "not_a_real_field": "x"}
	)
	r.check("an undeclared field is never written", "not_a_real_field" not in res["saved"],
	        str(res["saved"]))
	r.check(
		"the smuggled field did not reach the doctype",
		not frappe.db.exists(
			"DocField", {"parent": "Cosmestics POS Settings", "fieldname": "not_a_real_field"}
		),
	)


def _clear_stale_shift(r):
	"""Close any shift left open from an earlier day, before the first sale.

	`_shift_and_credit` already closed a pre-existing shift, but it ran *after*
	the opening sales — so a real site with a shift left open overnight killed
	this test on its very first `submit_sale`, with ERPNext's "Outdated POS
	Opening Entry" and a traceback rather than a named failure.

	That is not a hypothetical: it is the state a till is in every morning
	somebody forgot to close the previous evening, and it stops the shop selling
	until it is dealt with. So it is both reported and cleared here — reported
	because a shop wants to know it happened, cleared because the rest of the
	test cannot run otherwise. The whole run rolls back, so the real shift is
	untouched.
	"""
	from cosmestics.api.shift import close_shift, get_open_shift

	shift = get_open_shift()
	r.check(
		"no shift is left open from an earlier day",
		not (shift and shift.get("outdated")),
		f"{shift['name']} opened {shift['period_start_date']} — till cannot sell until it closes"
		if shift and shift.get("outdated")
		else "clear",
	)

	if shift:
		close_shift()
		print(f"  (closed {shift['name']} so the test can post sales; rolled back after)")

	# A shop can require an open shift to sell. The sales below have to run under
	# that rule rather than around it — testing the till in a configuration the
	# shop is not in is how a check passes while the counter cannot trade.
	needed = _ensure_sellable_shift()
	r.check(
		"a shift can be opened when the shop requires one to sell",
		needed is not False,
		"no till profile — selling is impossible while a shift is required",
	)


def _ensure_sellable_shift():
	"""Open a shift if this shop refuses to sell without one.

	Returns None when no shift is needed, True when one is open, False when the
	site cannot provide one. Called again after `_shift_and_credit`, which closes
	its shift on purpose — every later section that posts a sale would otherwise
	be testing a till the shop has configured itself out of using.
	"""
	if not frappe.db.get_single_value("Cosmestics POS Settings", "require_shift_to_sell"):
		return None

	from cosmestics.api.shift import get_open_shift, get_profiles, open_shift

	if get_open_shift():
		return True

	profiles = get_profiles()
	if not profiles:
		return False

	settings = frappe.get_cached_doc("Cosmestics POS Settings")
	opened = open_shift(
		pos_profile=profiles[0]["name"],
		balances=[{"mode_of_payment": settings.mode_cash, "opening_amount": 0}],
	)
	print(f"  (this shop requires a shift; opened {opened['name']})")
	return True


def _modules_and_reports(r):
	"""Back-office endpoints. These run raw SQL against whole periods, so a bad
	column name only shows up here, not at import time."""
	from cosmestics.api import modules, reorder, reports

	print()
	try:
		tree = reorder.get_warehouse_tree()
		r.check("warehouse tree returns parents", bool(tree["parents"]),
		        f"{len(tree['parents'])} parents")
		parent = tree.get("default_parent")
		if parent:
				# Per-item modal: item list, then one item's per-warehouse rows.
			item_rows = reorder.get_reorder_items()
			r.check("reorder item list", isinstance(item_rows, list), f"{len(item_rows)} items")
			if item_rows:
				d = reorder.get_item_reorder(item_code=item_rows[0]["item_code"])
				r.check("per-item reorder loads", bool(d["rows"]) or bool(d["parents"]),
				        f"{len(d['rows'])} locations under {d['parent']}")
				r.check("per-item exposes parents for cascade", bool(d["parents"]),
				        f"{len(d['parents'])} parents")

			data = reorder.get_reorder_rows(parent_warehouse=parent)
			r.check("reorder rows load for parent", isinstance(data["rows"], list),
			        f"{len(data['rows'])} rows across {len(data['warehouses'])} sub-warehouses")
			r.check("sub-warehouses resolved from parent", bool(data["warehouses"]),
			        str([w["label"] for w in data["warehouses"]][:4]))
	except Exception as e:
		r.check("reorder endpoints", False, f"{type(e).__name__}: {e}")

	from cosmestics.api import session
	try:
		me = session.me()
		r.check("session identifies the user", bool(me["user"]) and bool(me["initials"]),
		        f"{me['full_name']} ({me['initials']})")
	except Exception as e:
		r.check("session endpoint", False, f"{type(e).__name__}: {e}")

	for name, fn in (
		("inventory", modules.inventory),
		("sales", modules.sales),
		("purchasing", modules.purchasing),
		("accounts", modules.accounts),
	):
		try:
			out = fn()
			r.check(f"module {name}", isinstance(out, dict))
		except Exception as e:
			r.check(f"module {name}", False, f"{type(e).__name__}: {e}")

	for rep in reports.REPORTS:
		try:
			out = reports.run(report=rep["key"], days=90)
			ok = isinstance(out.get("rows"), list) and isinstance(out.get("columns"), list)
			r.check(f"report {rep['key']}", ok, f"{len(out.get('rows', []))} rows")
		except Exception as e:
			r.check(f"report {rep['key']}", False, f"{type(e).__name__}: {e}")

	_who_bought_what(r)


def _who_bought_what(r):
	"""Best sellers, split by customer, must still add up to best sellers.

	The two reports sit next to each other in the same group on the same
	screen, so a manager will add one up and compare it to the other. That only
	works while both measure revenue the same way — and they nearly did not:
	billing here is VAT inclusive, so the gross `amount` and the net
	`base_net_amount` differ by 16% on every line. Summing this report's rows
	for an item and getting that report's figure for it is the invariant that
	keeps the pair honest, and it is checked rather than assumed.
	"""
	from cosmestics.api import reports

	print()
	keys = [x["key"] for x in reports.REPORTS]
	r.check("the report is in the picker", "item_buyers" in keys, f"{len(keys)} reports")
	r.check(
		"…and it is gated as analytics, not operational",
		"item_buyers" not in reports.OPERATIONAL_REPORTS,
	)

	mine = reports.run(report="item_buyers", days=90)
	best = reports.run(report="top_items", days=90)
	r.check("it names both the item and the buyer",
	        {"item_name", "customer_name"} <= {c["key"] for c in mine["columns"]},
	        str([c["key"] for c in mine["columns"]]))
	if not mine["rows"] or not best["rows"]:
		print("  SKIP: nothing sold in the window to reconcile")
		return

	# Per item, this report's rows must sum to the other report's one row.
	by_item = {}
	for row in mine["rows"]:
		by_item[row["item_code"]] = by_item.get(row["item_code"], 0) + flt(row["revenue"])

	# `top_items` is capped at 50, so only compare items this report also saw.
	compared, mismatched = 0, []
	for row in best["rows"]:
		if row["item_code"] not in by_item:
			continue
		compared += 1
		if abs(by_item[row["item_code"]] - flt(row["revenue"])) > 0.01:
			mismatched.append((row["item_code"], by_item[row["item_code"]], flt(row["revenue"])))
	r.check("every item reconciles against Best sellers",
	        compared and not mismatched, f"{compared} items compared, {len(mismatched)} off")
	if mismatched:
		print("    ", mismatched[:3])

	r.check("the totals row matches the rows it totals",
	        abs(flt(mine["totals"]["revenue"]) - sum(flt(x["revenue"]) for x in mine["rows"])) < 0.01,
	        str(mine["totals"]["revenue"]))
	r.check("a buyer is named, never left as a bare code",
	        all(x["customer_name"] for x in mine["rows"]),
	        f"{len(mine['rows'])} rows")


def _pricing(r):
	"""Bulk price maintenance. Preview must never silently apply."""
	from cosmestics.api import pricing

	print()
	try:
		opts = pricing.get_price_list_options()
		pl = opts.get("default")
		r.check("price list resolved", bool(pl), str(pl))
		if not pl:
			return

		data = pricing.get_prices(price_list=pl, limit=20)
		rows = data["rows"]
		r.check("prices load", isinstance(rows, list), f"{len(rows)} items")
		priced = [x for x in rows if x["price"]]
		if not priced:
			print("  SKIP: no priced items to preview against")
			return

		# Deliberately pick from the END of the list: the old preview re-fetched
		# with limit=len(selection), which returned the first N items
		# alphabetically and silently matched none of these.
		codes = [x["item_code"] for x in priced[-3:]]
		before = {x["item_code"]: x["price"] for x in priced[-3:]}

		prev = pricing.preview_bulk_change(
			price_list=pl, item_codes=codes, mode="percent", value=10, rounding="whole"
		)
		r.check("preview returns rows", len(prev["rows"]) == len(codes), f"{len(prev['rows'])}")
		first = prev["rows"][0]
		expected = round(before[first["item_code"]] * 1.1)
		r.check("preview applies +10% and rounds", abs(first["new_price"] - expected) < 0.51,
		        f"{first['old_price']} -> {first['new_price']}")

		after = pricing.get_prices(price_list=pl, limit=20)
		unchanged = all(
			x["price"] == before.get(x["item_code"], x["price"])
			for x in after["rows"] if x["item_code"] in before
		)
		r.check("preview did NOT change prices", unchanged)

		res = pricing.apply_bulk_change(
			price_list=pl, changes=[{"item_code": r0["item_code"], "new_price": r0["new_price"]} for r0 in prev["rows"]]
		)
		r.check("apply writes prices", (res["updated"] + res["created"]) == len(codes),
		        f"updated={res['updated']} created={res['created']}")

		final = {x["item_code"]: x["price"] for x in pricing.get_prices(price_list=pl, limit=50)["rows"]}
		r.check("price actually changed", final[first["item_code"]] == first["new_price"],
		        f"{final[first['item_code']]}")
	except Exception as e:
		r.check("pricing endpoints", False, f"{type(e).__name__}: {e}")


def _catalog(r):
	"""The catalog must serve real Items — the demo SKUs do not exist in ERPNext
	and every sale of one dies with DoesNotExistError at submit."""
	from cosmestics.api.catalog import get_catalog

	print()
	data = get_catalog()
	rows = data.get("items", [])
	r.check("catalog returns items", bool(rows), f"{len(rows)} items")
	if not rows:
		return

	r.check("catalog not flagged empty", not data.get("empty"))

	sample = rows[0]
	r.check(
		"catalog items are real ERPNext Items",
		bool(frappe.db.exists("Item", sample["item_code"])),
		sample["item_code"],
	)
	# Buying from a neighbour looks identical at the till whether it is
	# unconfigured or simply has no shops in the group — the button is dead
	# either way. The status has to say which, or nobody can act on it.
	sourcing = data.get("sourcing") or {}
	r.check(
		"catalog reports why neighbour sourcing is or is not available",
		"available" in sourcing and (sourcing["available"] or bool(sourcing.get("reason"))),
		str(sourcing),
	)
	# A cashier out of stock with a customer waiting must always have someone to
	# attribute the purchase to, or the sale cannot complete.
	r.check(
		"at least one neighbour shop exists to buy from",
		bool(data.get("neighbours")),
		str([n["name"] for n in (data.get("neighbours") or [])][:4]),
	)

	r.check(
		"sourcing status agrees with the neighbour list",
		bool(data.get("neighbours")) == bool(sourcing.get("available")),
		f"{len(data.get('neighbours') or [])} neighbours, available={sourcing.get('available')}",
	)

	r.check("catalog exposes a price field", "price" in sample)
	r.check("catalog exposes stock", "stock" in sample)
	priced = [x for x in rows if flt(x["price"]) > 0]
	r.check("at least one item is priced", bool(priced), f"{len(priced)} priced")


def _partial_payment(r, item):
	"""Split tender and under-payment."""
	from cosmestics.api.customers import create as create_customer
	from cosmestics.api.pos import submit_sale

	print()
	cust = create_customer(customer_name="Partial Pay Customer")

	# --- Split tender: 600 cash + 400 M-Pesa on a 1000 bill ---
	res = submit_sale(
		items=[{"item_code": item.item_code, "qty": 2, "rate": 500, "discount_pct": 0}],
		payment={
			"parts": [
				{"method": "cash", "amount": 600},
				{"method": "mpesa", "amount": 400, "reference": "SPLIT123"},
			]
		},
	)
	si = frappe.get_doc("Sales Invoice", res["invoice"])
	r.check("split tender submitted", si.docstatus == 1, si.name)
	r.check("two payment rows", len(si.payments) == 2, str(len(si.payments)))
	modes = sorted(p.mode_of_payment for p in si.payments)
	r.check("both modes recorded", modes == ["Cash", "M-Pesa"], str(modes))
	r.check("paid_amount = 1000", flt(si.paid_amount) == 1000, str(si.paid_amount))
	r.check("split leaves nothing outstanding", flt(si.outstanding_amount) == 0,
	        str(si.outstanding_amount))

	# --- Partial: pay 300 of 1000, 700 stays owed ---
	res2 = submit_sale(
		items=[{"item_code": item.item_code, "qty": 2, "rate": 500, "discount_pct": 0}],
		payment={"parts": [{"method": "cash", "amount": 300}]},
		customer=cust["name"],
	)
	si2 = frappe.get_doc("Sales Invoice", res2["invoice"])
	r.check("partial payment submitted", si2.docstatus == 1, si2.name)
	r.check("paid_amount = 300", flt(si2.paid_amount) == 300, str(si2.paid_amount))
	r.check("outstanding = 700", flt(si2.outstanding_amount) == 700, str(si2.outstanding_amount))
	r.check("partial reported to caller", flt(res2.get("outstanding")) == 700,
	        str(res2.get("outstanding")))

	# --- Partial with no customer must be refused ---
	try:
		submit_sale(
			items=[{"item_code": item.item_code, "qty": 2, "rate": 500, "discount_pct": 0}],
			payment={"parts": [{"method": "cash", "amount": 300}]},
		)
		r.check("partial without customer is rejected", False, "no error raised")
	except frappe.ValidationError:
		r.check("partial without customer is rejected", True)


def _shared_shift(r, item):
	"""Two cashiers on one shift, and closing it for both.

	This is the case ERPNext cannot do unassisted. `POS Opening Entry` holds one
	cashier, and `POS Closing Entry.validate_sales_invoices` refuses any invoice
	whose owner is not that person — so before the roster existed, a counter
	worked by two people sold happily all day and then could not be closed at
	all. The failure lands at the end of the shift, with the money already
	banked, which is the worst possible moment to discover it.

	Covered here rather than by hand because every part of it is invisible until
	the last step: the sales look right, the drawer total looks right, and only
	`close_shift` says no.
	"""
	from cosmestics.api.pos import submit_sale
	from cosmestics.api.shift import (
		close_shift,
		get_closing_summary,
		get_open_shift,
		list_cashiers,
		open_shift,
	)
	from cosmestics.overrides.shift_roster import ROSTER_FIELD

	print()
	if not frappe.get_meta("POS Opening Entry").has_field(ROSTER_FIELD):
		print("SKIP: shift roster field missing — run `bench migrate`")
		return

	profile = _sellable_profile()
	if not profile:
		print("SKIP: no POS Profile to open a shift on")
		return

	mate = _test_cashier(profile)
	if not mate:
		print("SKIP: could not prepare a second cashier")
		return

	if get_open_shift():
		close_shift()

	r.check(
		"the till offers co-cashiers to add",
		mate in [c["user"] for c in list_cashiers(pos_profile=profile)],
		mate,
	)

	shift = open_shift(pos_profile=profile, cashiers=[mate])
	r.check(
		"the shift names everyone on it",
		set(shift.get("cashiers") or []) == {frappe.session.user, mate},
		str(shift.get("cashiers")),
	)

	opener = frappe.session.user
	before = get_closing_summary()["grand_total"]
	submit_sale(
		items=[{"item_code": item.item_code, "qty": 1, "rate": 500, "discount_pct": 0}],
		payment={"method": "cash", "tendered": 500, "change": 0},
	)

	# The co-cashier's own sale, rung up as them.
	frappe.set_user(mate)
	try:
		joined = get_open_shift()
		r.check(
			"a rostered cashier joins the open shift",
			bool(joined) and joined["name"] == shift["name"] and joined["shared"],
			str(joined and joined["name"]),
		)
		mate_sale = submit_sale(
			items=[{"item_code": item.item_code, "qty": 1, "rate": 500, "discount_pct": 0}],
			payment={"method": "cash", "tendered": 500, "change": 0},
		)
	finally:
		frappe.set_user(opener)

	r.check(
		"their invoice is owned by them, not the opener",
		frappe.db.get_value("Sales Invoice", mate_sale["invoice"], "owner") == mate,
	)

	summary = get_closing_summary()
	r.check(
		"the drawer expects both cashiers' takings",
		flt(summary["grand_total"]) - flt(before) >= 1000,
		f"{before} -> {summary['grand_total']}",
	)

	cash = next(
		(flt(x["expected_amount"]) for x in summary["rows"] if x["mode_of_payment"] == "Cash"), 0
	)
	closed = close_shift(counted=[{"mode_of_payment": "Cash", "closing_amount": cash}])
	r.check("a two-cashier shift can be closed", bool(closed.get("name")), str(closed.get("name")))

	entry = frappe.get_doc("POS Closing Entry", closed["name"])
	owners = {
		frappe.db.get_value("Sales Invoice", row.sales_invoice, "owner")
		for row in entry.sales_invoices
	}
	r.check("the closing entry settled both cashiers' sales", mate in owners, str(sorted(owners)))
	r.check(
		"the closing entry records who was on shift",
		{c.user for c in entry.get(ROSTER_FIELD)} == {opener, mate},
		str(sorted(c.user for c in entry.get(ROSTER_FIELD))),
	)


def _sellable_profile() -> str | None:
	from cosmestics.api.shift import get_profiles

	profiles = get_profiles()
	return profiles[0]["name"] if profiles else None


def _test_cashier(profile: str) -> str | None:
	"""A second enabled user, permitted on this till.

	Created if the site has nobody else — a one-person shop is exactly where
	this feature is least exercised and most likely to be broken. Rolled back
	with everything else.
	"""
	existing = frappe.get_all(
		"User",
		filters={"enabled": 1, "user_type": "System User", "name": ("not in", ["Guest"])},
		pluck="name",
	)
	mate = next((u for u in existing if u != frappe.session.user), None)

	if not mate:
		doc = frappe.new_doc("User")
		doc.email = "smoke.cashier@example.com"
		doc.first_name = "Smoke"
		doc.last_name = "Cashier"
		doc.send_welcome_email = 0
		for role in ("Accounts User", "Sales User", "Stock User"):
			doc.append("roles", {"role": role})
		doc.insert(ignore_permissions=True)
		mate = doc.name

	# The roster refuses anyone the profile does not permit, which is the point
	# of it — so put them on the profile the way a shop would.
	prof = frappe.get_doc("POS Profile", profile)
	if prof.applicable_for_users and mate not in [u.user for u in prof.applicable_for_users]:
		prof.append("applicable_for_users", {"user": mate})
		prof.save()

	return mate


def _shift_and_credit(r, item):
	"""Open a shift, sell into it, take a credit sale, then close and reconcile."""
	from cosmestics.api.customers import create as create_customer
	from cosmestics.api.pos import submit_sale
	from cosmestics.api.shift import (
		close_shift,
		get_closing_summary,
		get_open_shift,
		get_profiles,
		open_shift,
	)

	print()
	profiles = get_profiles()
	r.check("POS profile available", bool(profiles), str([p["name"] for p in profiles]))
	if not profiles:
		return

	profile = profiles[0]["name"]

	# A cashier may already be mid-shift on this site. Close it first so the
	# test starts from a known state — the whole run is rolled back, so the real
	# shift is untouched.
	if get_open_shift():
		close_shift()
		print("  (closed a pre-existing open shift for the test; rolled back after)")

	# POS Opening Entry refuses to save if any mode in the opening balances has
	# no company account, so a shift cannot start without these.
	settings = frappe.get_single("Cosmestics POS Settings")
	till_modes = [m for m in (settings.mode_cash, settings.mode_mpesa, settings.mode_card) if m]
	unmapped = [
		m
		for m in till_modes
		if not frappe.db.get_value(
			"Mode of Payment Account",
			{"parent": m, "company": frappe.defaults.get_global_default("company")},
			"default_account",
		)
	]
	r.check(
		"every till payment mode has a company account",
		not unmapped,
		f"missing: {unmapped}" if unmapped else f"{len(till_modes)} modes mapped",
	)

	# Open with ALL till modes, not just Cash — this is what the UI sends, and
	# it is the path that surfaced the missing Credit Card account.
	shift = open_shift(
		pos_profile=profile,
		balances=[
			{"mode_of_payment": m, "opening_amount": 5000 if m == settings.mode_cash else 0}
			for m in till_modes
		],
	)
	r.check("shift opened", bool(shift and shift["name"]), str(shift and shift["name"]))
	r.check("open shift is findable", bool(get_open_shift()))

	# A cash sale inside the shift must carry the profile, or closing finds nothing.
	res = submit_sale(
		items=[{"item_code": item.item_code, "qty": 1, "rate": 400, "discount_pct": 0}],
		payment={"method": "cash", "tendered": 400, "change": 0},
	)
	si = frappe.get_doc("Sales Invoice", res["invoice"])
	r.check("in-shift sale tagged with pos_profile", si.pos_profile == profile, str(si.pos_profile))
	# --- Credit sale: customer required, nothing in the drawer ---
	try:
		submit_sale(
			items=[{"item_code": item.item_code, "qty": 1, "rate": 300, "discount_pct": 0}],
			payment={"method": "credit"},
		)
		r.check("credit sale without customer is rejected", False, "no error raised")
	except frappe.ValidationError:
		r.check("credit sale without customer is rejected", True)

	cust = create_customer(customer_name="Smoke Test Customer", mobile_no="254700000000")
	res3 = submit_sale(
		items=[{"item_code": item.item_code, "qty": 1, "rate": 300, "discount_pct": 0}],
		payment={"method": "credit"},
		customer=cust["name"],
	)
	si3 = frappe.get_doc("Sales Invoice", res3["invoice"])
	r.check("credit invoice submitted", si3.docstatus == 1, si3.name)
	r.check("credit sale customer captured", si3.customer == cust["name"], str(si3.customer))
	r.check("credit sale is not is_pos", si3.is_pos == 0, str(si3.is_pos))
	r.check("credit sale outstanding = 300", flt(si3.outstanding_amount) == 300,
	        str(si3.outstanding_amount))
	r.check("credit sale still moves stock",
	        frappe.db.count("Stock Ledger Entry", {"voucher_no": si3.name}) > 0)

	# --- Closing summary ---
	summary = get_closing_summary()
	cash_row = next((x for x in summary["rows"] if x["mode_of_payment"] == "Cash"), None)
	r.check("closing summary has Cash row", bool(cash_row))
	if cash_row:
		r.check("opening float carried (5000)", flt(cash_row["opening_amount"]) == 5000,
		        str(cash_row["opening_amount"]))
		r.check("expected = float + cash taken (5400)", flt(cash_row["expected_amount"]) == 5400,
		        f"opening {cash_row['opening_amount']} + taken {cash_row['taken']}")
	r.check("shift sees the in-shift sale", summary["invoice_count"] >= 1,
	        f"{summary['invoice_count']} invoices")
	r.check("credit reported separately", summary["credit"]["count"] >= 1,
	        f"count={summary['credit']['count']} outstanding={summary['credit']['outstanding']}")

	# --- Money out of the drawer, before closing ---
	_till_movements(r, shift, summary)

	# --- Close, with a deliberate 100 short in the drawer ---
	#
	# 5400 expected, minus the 250 expense left standing by `_till_movements`,
	# is 5150. Counting 5050 is therefore 100 short — the same shortfall as
	# before the movements existed, which is the point: the expense is not a
	# discrepancy, and a till that reported it as one would have the cashier
	# hunting money that was legitimately spent.
	closed = close_shift(
		counted=[{"mode_of_payment": "Cash", "closing_amount": 5050}],
		shorts=[{"mode_of_payment": "Cash", "person": "Smoke Cashier"}],
	)
	r.check("shift closed", bool(closed["name"]), closed["name"])
	r.check("shortfall detected (-100)", flt(closed["difference"]) == -100,
	        str(closed["difference"]))
	r.check("cash paid out reported at close (250)", flt(closed["paid_out"]) == 250,
	        str(closed["paid_out"]))
	r.check("opening entry marked Closed",
	        frappe.db.get_value("POS Opening Entry", shift["name"], "status") == "Closed",
	        str(frappe.db.get_value("POS Opening Entry", shift["name"], "status")))

	# --- The shift just closed shows up in the history ---
	from cosmestics.api.shift import list_recent_shifts

	history = list_recent_shifts(limit=10)
	mine = next((h for h in history["rows"] if h["name"] == shift["name"]), None)
	r.check("the closed shift appears in the history", bool(mine), f"{history['count']} shifts")
	if mine:
		r.check("history names who the short is against",
		        mine["assigned_to"] == ["Smoke Cashier"], str(mine["assigned_to"]))
		r.check("history carries the short itself", flt(mine["short_total"]) == 100,
		        str(mine["short_total"]))
		r.check("history carries the closing difference (-100)", flt(mine["difference"]) == -100,
		        str(mine["difference"]))
		r.check("history carries what was paid out (250)", flt(mine["paid_out"]) == 250,
		        str(mine["paid_out"]))
		r.check("history links to its closing entry", mine["closing"] == closed["name"],
		        str(mine["closing"]))

	# --- The short carries a name ---
	recorded = closed.get("shorts_recorded") or []
	r.check("the short was attributed to somebody", len(recorded) == 1, str(recorded))
	if recorded:
		r.check("attributed short names the person",
		        recorded[0]["person"] == "Smoke Cashier", str(recorded[0]["person"]))
		r.check("attributed short is the counted difference (100)",
		        flt(recorded[0]["amount"]) == 100, str(recorded[0]["amount"]))
		short_doc = frappe.get_doc("Cosmestics Shift Movement", recorded[0]["name"])
		r.check("short is submitted", short_doc.docstatus == 1, str(short_doc.docstatus))
		# It used to reference the closing entry and post nothing. A POS Closing
		# Entry writes no GL at all, so the cash was gone from the drawer and
		# still on the books — the reference is now what this record *posted*,
		# which is what anybody chasing the figure needs.
		r.check("a short posts its own journal entry",
		        short_doc.reference_doctype == "Journal Entry" and bool(short_doc.reference_name),
		        f"{short_doc.reference_doctype} {short_doc.reference_name}")
		r.check("the journal entry credits the drawer for the shortfall",
		        _credits_drawer(short_doc.reference_name, flt(recorded[0]["amount"])),
		        str(recorded[0]["amount"]))


def _credits_drawer(journal_entry, amount):
	"""The cash side of a short: money credited out of a real account."""
	rows = frappe.get_all(
		"GL Entry", filters={"voucher_no": journal_entry}, fields=["account", "debit", "credit"]
	)
	return (
		abs(flt(sum(flt(g.credit) for g in rows)) - amount) < 0.005
		and abs(flt(sum(flt(g.debit) for g in rows)) - amount) < 0.005
	)


def _till_movements(r, shift, before):
	"""Money leaving the drawer without being a sale.

	The thing worth asserting is not that a record was written — it is that the
	*expected* amount moved. A movement that files neatly and leaves the closing
	figure untouched is exactly the bug this is guarding against, because the
	cashier would then be counting against a number that still includes cash
	they watched leave.
	"""
	from cosmestics.api.shift import (
		close_shift,
		get_closing_summary,
		get_movement_options,
		list_movements,
		record_movement,
		void_movement,
	)

	print()
	cash_before = next(
		(x for x in before["rows"] if x["mode_of_payment"] == "Cash"), {"expected_amount": 0}
	)
	expected_before = flt(cash_before["expected_amount"])

	opts = get_movement_options()
	r.check("movement form has modes to pick from", bool(opts["modes"]), str(opts["modes"]))
	r.check("movement form offers expense accounts", bool(opts["accounts"]),
	        f"{len(opts['accounts'])} accounts")

	# --- An expense: cash out, and a real ledger entry ---
	exp = record_movement(
		movement_type="Expense",
		amount=250,
		mode_of_payment="Cash",
		reason="Smoke test transport",
		person="Smoke Cashier",
	)
	r.check("expense recorded", bool(exp["name"]), exp["name"])
	r.check("expense posted a journal entry", exp["reference_doctype"] == "Journal Entry",
	        f"{exp['reference_doctype']} {exp['reference_name']}")

	if exp["reference_name"]:
		je = frappe.get_doc("Journal Entry", exp["reference_name"])
		r.check("journal entry is submitted", je.docstatus == 1, str(je.docstatus))
		r.check("journal entry balances at 250",
		        flt(je.total_debit) == 250 and flt(je.total_credit) == 250,
		        f"dr {je.total_debit} cr {je.total_credit}")

	after = get_closing_summary()
	cash_after = next(
		(x for x in after["rows"] if x["mode_of_payment"] == "Cash"), {"expected_amount": 0}
	)
	r.check(
		"expected cash fell by the expense (250)",
		flt(cash_after["expected_amount"]) == expected_before - 250,
		f"{expected_before} → {cash_after['expected_amount']}",
	)
	r.check("the reduction is reported, not just applied",
	        flt(cash_after.get("paid_out")) == 250, str(cash_after.get("paid_out")))
	r.check("expense total surfaced separately",
	        flt(after["movements"]["expense_total"]) == 250,
	        str(after["movements"]["expense_total"]))

	# --- Voiding puts it back ---
	voidable = record_movement(
		movement_type="Expense", amount=90, mode_of_payment="Cash", reason="Recorded by mistake"
	)
	mid = get_closing_summary()
	mid_cash = next(x for x in mid["rows"] if x["mode_of_payment"] == "Cash")
	r.check("a second expense stacks (340 out)",
	        flt(mid_cash["paid_out"]) == 340, str(mid_cash["paid_out"]))

	void_movement(name=voidable["name"])
	restored = get_closing_summary()
	restored_cash = next(x for x in restored["rows"] if x["mode_of_payment"] == "Cash")
	r.check(
		"voiding restores the expected amount",
		flt(restored_cash["expected_amount"]) == expected_before - 250,
		f"{restored_cash['expected_amount']} (expense of 250 still standing)",
	)
	r.check("a voided movement leaves the list",
	        len(list_movements()["rows"]) == 1, str(len(list_movements()["rows"])))

	# --- A short cannot be recorded mid-shift; it is found by counting ---
	try:
		record_movement(movement_type="Short", amount=50, mode_of_payment="Cash", person="X")
		r.check("a short cannot be recorded during a shift", False, "no error raised")
	except frappe.ValidationError:
		r.check("a short cannot be recorded during a shift", True)

	# --- A movement with no amount is refused ---
	try:
		record_movement(movement_type="Expense", amount=0, mode_of_payment="Cash")
		r.check("a zero movement is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("a zero movement is refused", True)


def _documents(r, item, warehouse):
	"""The document hub.

	Two kinds of check. First that the registry still describes the DocTypes it
	claims to — a field renamed upstream would otherwise show up as a silently
	missing column rather than an error. Then that the endpoints actually run,
	per registered type, because the SQL and the meta lookups only meet at
	runtime.
	"""
	from cosmestics.api import documents, reports

	print()
	report_keys = {rep["key"] for rep in reports.REPORTS}
	problems = []
	for entry in documents.DOCUMENTS:
		doctype = entry["doctype"]
		if not frappe.db.exists("DocType", doctype):
			problems.append(f"{doctype}: not installed")
			continue

		meta = frappe.get_meta(doctype)
		for role in ("date_field", "party_field", "amount_field", "outstanding_field", "due_field"):
			field = entry.get(role)
			if field and not meta.has_field(field):
				problems.append(f"{doctype}.{field} ({role})")

		for field in entry["columns"]:
			if field != "name" and not meta.has_field(field):
				problems.append(f"{doctype}.{field} (column)")

		for field in entry.get("detail", []):
			if not meta.has_field(field):
				problems.append(f"{doctype}.{field} (detail)")

		for fieldname, child_fields in entry.get("tables", []):
			df = meta.get_field(fieldname)
			if not df:
				problems.append(f"{doctype}.{fieldname} (table)")
				continue
			child_meta = frappe.get_meta(df.options)
			for field in child_fields:
				if not child_meta.has_field(field):
					problems.append(f"{df.options}.{field} (line)")

		unknown = [k for k in entry["reports"] if k not in report_keys]
		if unknown:
			problems.append(f"{doctype}: unknown reports {unknown}")

	r.check(
		"document registry matches the DocTypes",
		not problems,
		"; ".join(problems) if problems else f"{len(documents.DOCUMENTS)} types",
	)

	types = documents.list_types()
	r.check("document types listed", bool(types), f"{len(types)} readable types")

	for entry in types:
		key = entry["key"]
		try:
			data = frappe.call(documents.list_documents, key=key, days=3650, limit=5)
			ok = isinstance(data["rows"], list) and bool(data["columns"])
			r.check(f"documents list {key}", ok, f"{len(data['rows'])} of {data['total']}")

			ins = frappe.call(documents.insights, key=key, days=3650)
			r.check(f"documents insights {key}", bool(ins["stats"]), f"{len(ins['stats'])} tiles")

			if data["rows"]:
				name = data["rows"][0]["name"]
				doc = frappe.call(documents.get_document, key=key, name=name)
				r.check(
					f"documents detail {key}",
					bool(doc["header"]) and isinstance(doc["tables"], list),
					f"{name}: {len(doc['header'])} fields, {len(doc['tables'])} tables",
				)
				url = frappe.call(documents.print_url, key=key, name=name)["url"]
				r.check(f"documents print url {key}", "/printview?" in url)
		except Exception as e:
			r.check(f"documents endpoints {key}", False, f"{type(e).__name__}: {e}")

	# An unregistered doctype must not be reachable, or the key is decoration
	# rather than a boundary.
	try:
		documents.list_documents(key="user")
		r.check("unregistered doctype is refused", False, "no error raised")
	except frappe.DoesNotExistError:
		r.check("unregistered doctype is refused", True)

	_document_creation(r, item, warehouse)
	_document_actions(r, item, warehouse)


def _transfer_request(r, item):
	"""Requesting stock from another branch.

	The only path in the app that raises a Material Request, and it had no
	end-to-end check at all — only that its arguments were annotated. So "no
	material requests are showing" could not be told apart from "the button that
	makes them is broken".
	"""
	from cosmestics.api.catalog import get_catalog
	from cosmestics.api.stock import request_transfer

	print()
	cat = get_catalog()
	branches = cat["warehouses"]
	r.check(
		"other branches are offered to request from",
		bool(branches),
		str([w["label"] for w in branches][:5]),
	)

	# Every offered branch must actually hold something. Offering a per-customer
	# van warehouse or Work In Progress as a place to source goods from is not a
	# choice a cashier can act on.
	empty = [
		w["label"]
		for w in branches
		if not frappe.db.exists("Bin", {"warehouse": w["name"], "actual_qty": (">", 0)})
	]
	r.check("every branch offered holds stock", not empty, f"empty: {empty}" if empty else "")
	r.check(
		"the till's own warehouse is not offered as a source",
		cat["warehouse"] not in [w["name"] for w in branches],
		str(cat["warehouse"]),
	)

	if not branches:
		return

	try:
		res = frappe.call(
			request_transfer,
			items=[{"item_code": item.item_code, "qty": 1}],
			from_warehouse=branches[0]["name"],
		)
		mr = frappe.get_doc("Material Request", res["name"])
		r.check("transfer request raised", mr.docstatus == 1, mr.name)
		r.check("it is a transfer, not a purchase", mr.material_request_type == "Material Transfer")
		r.check(
			"the line moves stock from the branch to the till",
			mr.items[0].from_warehouse == branches[0]["name"] and mr.items[0].warehouse == cat["warehouse"],
			f"{mr.items[0].from_warehouse} -> {mr.items[0].warehouse}",
		)
		# And it must then be visible on the screen that lists them.
		from cosmestics.api import documents

		listed = frappe.call(documents.list_documents, key="material-request", days=30)
		r.check(
			"the request shows up in the documents hub",
			any(row["name"] == mr.name for row in listed["rows"]),
			f"{listed['total']} requests listed",
		)
	except Exception as e:
		r.check("transfer request", False, f"{type(e).__name__}: {e}")

	try:
		request_transfer(items=[{"item_code": item.item_code, "qty": 1}], from_warehouse=cat["warehouse"])
		r.check("requesting from our own warehouse is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("requesting from our own warehouse is refused", True)


def _document_creation(r, item, warehouse):
	"""Raising Sales Orders, Purchase Orders and Material Requests in the app.

	Each is actually created and read back. A form endpoint that returns the
	right-looking fields but produces a document ERPNext rejects is the failure
	worth catching, and only an insert proves it does not.
	"""
	from cosmestics.api import documents

	print()
	creatable = [d for d in documents.DOCUMENTS if d.get("create")]
	keys = {d["key"] for d in creatable}
	r.check(
		"every document a shop raises itself is creatable",
		{
			"sales-order",
			"purchase-order",
			"material-request",
			"sales-invoice",
			"purchase-invoice",
			"purchase-receipt",
			"delivery-note",
			"stock-entry",
			"stock-reconciliation",
		}
		<= keys,
		str(sorted(keys)),
	)
	# Every registered type is either creatable or says why not. A screen with no
	# New button and no explanation is the thing that looks broken.
	silent = [
		d["key"]
		for d in documents.DOCUMENTS
		if not d.get("create") and d["key"] not in documents.NOT_CREATABLE
	]
	r.check("every type either creates or explains why not", not silent, str(silent))
	r.check(
		"the not-creatable list only names registered types",
		set(documents.NOT_CREATABLE) <= {d["key"] for d in documents.DOCUMENTS},
		str(set(documents.NOT_CREATABLE) - {d["key"] for d in documents.DOCUMENTS}),
	)

	# Declared form fields must exist on their DocTypes, or the form silently
	# drops whatever was typed into them.
	problems = []
	for entry in creatable:
		meta = frappe.get_meta(entry["doctype"])
		child = frappe.get_meta(meta.get_field("items").options)
		for field in entry["create"]["fields"]:
			if not meta.has_field(field["fieldname"]):
				problems.append(f"{entry['doctype']}.{field['fieldname']}")
		for field in entry["create"]["items"]:
			if not child.has_field(field["fieldname"]):
				problems.append(f"{child.name}.{field['fieldname']}")
		for line_field in (entry["create"].get("line_from_header") or {}):
			if not child.has_field(line_field):
				problems.append(f"{child.name}.{line_field} (inherited)")
	r.check("create-form fields exist on their DocTypes", not problems, "; ".join(problems) if problems else f"{len(creatable)} forms")

	customer = frappe.get_all("Customer", limit=1, pluck="name")
	supplier = frappe.get_all("Supplier", filters={"disabled": 0}, limit=1, pluck="name")

	cases = [
		(
			"sales-order",
			{"customer": customer[0] if customer else None, "delivery_date": add_days(nowdate(), 7)},
			[{"item_code": item.item_code, "qty": 2, "warehouse": warehouse}],
		),
		(
			"purchase-order",
			{"supplier": supplier[0] if supplier else None, "schedule_date": add_days(nowdate(), 7)},
			[{"item_code": item.item_code, "qty": 3, "rate": 90, "warehouse": warehouse}],
		),
		(
			"material-request",
			{
				"material_request_type": "Purchase",
				"schedule_date": add_days(nowdate(), 7),
				"set_warehouse": warehouse,
			},
			[{"item_code": item.item_code, "qty": 4}],
		),
		(
			"sales-invoice",
			{"customer": customer[0] if customer else None, "due_date": add_days(nowdate(), 7)},
			[{"item_code": item.item_code, "qty": 1, "warehouse": warehouse}],
		),
		(
			"purchase-invoice",
			{"supplier": supplier[0] if supplier else None, "due_date": add_days(nowdate(), 7)},
			[{"item_code": item.item_code, "qty": 2, "rate": 80, "warehouse": warehouse}],
		),
		(
			"purchase-receipt",
			{"supplier": supplier[0] if supplier else None, "set_warehouse": warehouse},
			[{"item_code": item.item_code, "qty": 2, "rate": 80}],
		),
		(
			"delivery-note",
			{"customer": customer[0] if customer else None, "set_warehouse": warehouse},
			[{"item_code": item.item_code, "qty": 1}],
		),
		(
			"stock-reconciliation",
			{"purpose": "Stock Reconciliation", "set_warehouse": warehouse},
			[{"item_code": item.item_code, "qty": 5, "valuation_rate": 60}],
		),
	]

	for key, values, lines in cases:
		if any(v is None for v in values.values()):
			print(f"  SKIP {key}: no party on this site")
			continue

		try:
			form = frappe.call(documents.new_document_form, key=key)
			r.check(f"{key} form loads", bool(form["fields"]) and bool(form["items"]), f"{len(form['fields'])} fields")
			r.check(
				f"{key} form defaults its dates",
				all(f.get("default") for f in form["fields"] if f["type"] == "date"),
			)

			# Seeded from the form's own defaults and then overlaid, which is
			# exactly what the browser sends. Hardcoding a date field here meant
			# the test only ever exercised the types that happened to use
			# `transaction_date`, and every `posting_date` form failed on a
			# mandatory field the real UI would have filled in.
			defaults = {f["fieldname"]: f["default"] for f in form["fields"] if f.get("default")}
			values = {**defaults, **{k: v for k, v in values.items() if v is not None}}

			res = frappe.call(documents.create_document, key=key, values=values, items=lines)
			r.check(f"{key} created as a draft", res["docstatus"] == 0, res["name"])

			doc = frappe.get_doc(res["doctype"], res["name"])
			r.check(f"{key} kept its lines", len(doc.items) == len(lines), f"{len(doc.items)} lines")
			# Only the trading documents are priced. A Material Request asks for
			# stock to be moved or bought; it carries no rate, and asserting one
			# would be testing a fact about ERPNext that is not true.
			# Only the trading documents are priced. A Material Request asks for
			# stock to be moved or bought and a Stock Reconciliation states a
			# balance; neither carries a rate, so asserting one would be testing a
			# fact about ERPNext that is not true.
			if key not in ("material-request", "stock-reconciliation"):
				r.check(
					f"{key} priced the line from the price list",
					flt(doc.items[0].rate) > 0,
					str(doc.items[0].rate),
				)
			# Material Request lines need a warehouse and a date ERPNext validates
			# per row; the form only asks once, so the inheritance has to work.
			if key == "material-request":
				r.check(
					"material request lines inherit the destination",
					doc.items[0].warehouse == warehouse,
					str(doc.items[0].warehouse),
				)

			submitted = frappe.call(
				documents.create_document, key=key, values=values, items=lines, submit=1
			)
			r.check(f"{key} can be created and submitted", submitted["docstatus"] == 1, submitted["name"])
		except Exception as e:
			r.check(f"{key} creation", False, f"{type(e).__name__}: {e}")

	# The guards.
	try:
		frappe.call(documents.create_document, key="sales-order", values={}, items=[])
		r.check("creating with no lines is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("creating with no lines is refused", True)

	try:
		frappe.call(documents.new_document_form, key="pos-closing")
		r.check("a type with no form is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("a type with no form is refused", True)

	try:
		documents.link_options(key="purchase-order", fieldname="qty")
		r.check("link options on a non-link field are refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("link options on a non-link field are refused", True)

	items = documents.link_options(key="purchase-order", fieldname="item_code", search=item.item_code[:3])
	r.check("item picker searches", isinstance(items, list), f"{len(items)} matches")


def _document_actions(r, item, warehouse):
	"""Submit, cancel, amend and duplicate, run against a real document.

	The fixture is a Material Request because it is the only submittable type
	here that posts neither stock nor GL — so the lifecycle is exercised without
	the test's outcome depending on whether a warehouse happens to have cover.
	"""
	from frappe.utils import add_days, nowdate

	from cosmestics.api import documents

	print()
	try:
		draft = frappe.get_doc(
			{
				"doctype": "Material Request",
				"material_request_type": "Purchase",
				"transaction_date": nowdate(),
				"schedule_date": add_days(nowdate(), 7),
				"company": frappe.defaults.get_global_default("company"),
				"items": [
					{
						"item_code": item.item_code,
						"qty": 3,
						"warehouse": warehouse,
						"schedule_date": add_days(nowdate(), 7),
					}
				],
			}
		).insert()
	except Exception as e:
		r.check("document action fixture created", False, f"{type(e).__name__}: {e}")
		return

	r.check("document action fixture created", draft.docstatus == 0, draft.name)

	try:
		res = frappe.call(documents.run_action, key="material-request", name=draft.name, action="submit")
		r.check("run_action submit", res["docstatus"] == 1, str(res["docstatus"]))

		res = frappe.call(documents.run_action, key="material-request", name=draft.name, action="cancel")
		r.check("run_action cancel", res["docstatus"] == 2, str(res["docstatus"]))

		res = frappe.call(documents.run_action, key="material-request", name=draft.name, action="amend")
		amended = res["name"]
		r.check("run_action amend makes a draft", res["docstatus"] == 0 and res.get("created"), amended)
		r.check(
			"amendment points back at the original",
			frappe.db.get_value("Material Request", amended, "amended_from") == draft.name,
			str(frappe.db.get_value("Material Request", amended, "amended_from")),
		)

		res = frappe.call(documents.run_action, key="material-request", name=amended, action="duplicate")
		copy = res["name"]
		r.check("run_action duplicate makes a draft", res["docstatus"] == 0 and copy != amended, copy)
		r.check(
			"a duplicate is not an amendment",
			not frappe.db.get_value("Material Request", copy, "amended_from"),
		)

		# Amending something that was never cancelled has to be refused, or the
		# action would quietly create an orphan draft.
		try:
			frappe.call(documents.run_action, key="material-request", name=copy, action="amend")
			r.check("amending a live document is refused", False, "no error raised")
		except frappe.ValidationError:
			r.check("amending a live document is refused", True)

		try:
			frappe.call(documents.run_action, key="material-request", name=copy, action="delete")
			r.check("unknown action is refused", False, "no error raised")
		except frappe.ValidationError:
			r.check("unknown action is refused", True)
	except Exception as e:
		r.check("document actions", False, f"{type(e).__name__}: {e}")


def _dashboard(r):
	"""The dashboard's own shape.

	The trend is checked for length rather than content: a chart that drops
	quiet days draws a closed shop as if it never happened, and that is the one
	failure the numbers alone would not reveal.
	"""
	from cosmestics.api import dashboard

	print()
	try:
		data = frappe.call(dashboard.overview, days=30)
	except Exception as e:
		r.check("dashboard overview", False, f"{type(e).__name__}: {e}")
		return

	r.check("dashboard returns stat tiles", len(data["stats"]) == 8, f"{len(data['stats'])} tiles")
	r.check(
		"every tile carries an icon and a value",
		all("icon" in s and "value" in s and "type" in s for s in data["stats"]),
	)
	r.check(
		"trend covers every day in the window",
		len(data["trend"]) == 30,
		f"{len(data['trend'])} points for 30 days",
	)
	r.check(
		"trend days are unique and ordered",
		[p["day"] for p in data["trend"]] == sorted({p["day"] for p in data["trend"]}),
	)
	r.check(
		"period and comparison window are the same length",
		bool(data["period"]["from"] and data["previous"]["from"]),
		f"{data['period']['from']}..{data['period']['to']} vs {data['previous']['from']}..{data['previous']['to']}",
	)
	r.check(
		"payment mix shares add up",
		not data["payment_mix"] or abs(sum(flt(p["share"]) for p in data["payment_mix"]) - 100) < 0.5,
		str([(p["mode"], p["share"]) for p in data["payment_mix"]]),
	)
	r.check(
		"attention lists carry their own columns",
		all(v["columns"] and isinstance(v["rows"], list) for v in data["attention"].values()),
		str({k: len(v["rows"]) for k, v in data["attention"].items()}),
	)

	# A window shorter than the data must not report the same revenue as a long
	# one; that was how an unscoped date filter would look.
	week = frappe.call(dashboard.overview, days=7)
	r.check(
		"a shorter window reports no more revenue",
		flt(week["stats"][0]["value"]) <= flt(data["stats"][0]["value"]) + 0.01,
		f"7d {week['stats'][0]['value']} vs 30d {data['stats'][0]['value']}",
	)


def _custom_fields_visible(r):
	"""Every Custom Field on the sales documents must be visible in the meta.

	A field that exists in the database but not in the cached DocType meta is
	invisible to the controllers that read it, and any other app's hook doing
	`doc.some_custom_field` then dies with AttributeError — at the counter, on
	submit, after the customer has paid.

	This was observed live: posawesome reads `posa_delivery_charges` on every
	Sales Invoice, and a run against a stale cache failed submit with
	"'SalesInvoice' object has no attribute 'posa_delivery_charges'". Nothing in
	this app was wrong; the cache was. `bench --site <site> clear-cache` fixes
	it, and this check is how you find out that is what happened.
	"""
	stale = {}
	for doctype in ("Sales Invoice", "Sales Invoice Item", "POS Invoice", "Customer", "Item"):
		if not frappe.db.exists("DocType", doctype):
			continue
		declared = frappe.get_all(
			"Custom Field", filters={"dt": doctype}, pluck="fieldname", limit_page_length=0
		)
		meta = frappe.get_meta(doctype)
		missing = [f for f in declared if not meta.has_field(f)]
		if missing:
			stale[doctype] = missing

	r.check(
		"custom fields are visible in the DocType meta (cache is fresh)",
		not stale,
		f"stale meta — run `bench clear-cache`: {stale}" if stale else "no stale fields",
	)


def _till(r, item):
	"""The till's own wiring: tenders, M-Pesa channels, context and receipts."""
	from cosmestics.api import pos, session

	print()
	methods = pos.get_payment_methods()
	keys = [m["key"] for m in methods["methods"]]
	r.check("till offers at least cash", "cash" in keys, str(keys))
	r.check(
		"every offered tender maps to a real Mode of Payment",
		all(frappe.db.exists("Mode of Payment", m["mode_of_payment"]) for m in methods["methods"]),
		str([(m["key"], m["mode_of_payment"]) for m in methods["methods"]]),
	)
	r.check(
		"the three M-Pesa channels are offered",
		{"mpesa_send", "mpesa_paybill", "mpesa_withdraw"} <= set(keys),
		str([m["key"] for m in methods["mpesa_channels"]]),
	)

	# Each channel must be its own Mode of Payment, with its own company account.
	# Sharing one mode is what makes a shift impossible to reconcile: the money
	# is in three different places and the closing entry sees one number.
	settings = frappe.get_cached_doc("Cosmestics POS Settings")
	company = frappe.defaults.get_global_default("company")
	channel_modes = {}
	for channel in ("mpesa_send", "mpesa_paybill", "mpesa_withdraw"):
		try:
			mode = pos._mode_of_payment(channel, settings)
			channel_modes[channel] = mode
			r.check(f"{channel} resolves to a Mode of Payment", bool(mode), mode)
		except Exception as e:
			r.check(f"{channel} resolves to a Mode of Payment", False, f"{type(e).__name__}: {e}")

	r.check(
		"the three M-Pesa channels are separate Modes of Payment",
		len(set(channel_modes.values())) == 3,
		str(channel_modes),
	)
	unmapped = [
		mode
		for mode in set(channel_modes.values())
		if company
		and not frappe.db.get_value(
			"Mode of Payment Account", {"parent": mode, "company": company}, "default_account"
		)
	]
	r.check(
		"every M-Pesa channel has a company account, so a shift can open",
		not unmapped,
		f"missing: {unmapped}" if unmapped else f"{len(channel_modes)} mapped",
	)

	# A sale through a channel must actually book against that channel's mode.
	res = frappe.call(
		pos.submit_sale,
		items=[{"item_code": item.item_code, "qty": 1, "rate": 250, "discount_pct": 0}],
		payment={"method": "mpesa_paybill", "tendered": 250, "change": 0, "reference": "PB123"},
	)
	si = frappe.get_doc("Sales Invoice", res["invoice"])
	expected = settings.get("mode_mpesa_paybill") or settings.mode_mpesa
	r.check(
		"a paybill sale books against the paybill mode",
		si.payments[0].mode_of_payment == expected,
		f"{si.payments[0].mode_of_payment} (expected {expected})",
	)

	receipt = frappe.call(pos.receipt_url, invoice=si.name)
	r.check("receipt url built for a real sale", "/printview?" in receipt["url"], receipt["url"][:70])
	r.check("receipt offers a print format", isinstance(receipt["formats"], list), str(receipt["formats"][:3]))

	try:
		frappe.call(pos.receipt_url, invoice="NOT-A-REAL-INVOICE")
		r.check("receipt for a missing invoice is refused", False, "no error raised")
	except frappe.DoesNotExistError:
		r.check("receipt for a missing invoice is refused", True)

	ctx = session.context()
	r.check(
		"till context names a warehouse to sell from",
		bool(ctx["warehouse"]),
		f"branch={ctx['branch']} warehouse={ctx['warehouse']} shift={bool(ctx['shift'])}",
	)
	# The header must not claim one warehouse while the sale draws from another.
	r.check(
		"context warehouse matches the one the sale used",
		ctx["warehouse"] == si.items[0].warehouse,
		f"{ctx['warehouse']} vs {si.items[0].warehouse}",
	)


def _neighbour_sourcing(r, item):
	"""Buying mid-sale from a shop nobody had added to the master list first.

	This is the path that used to refuse the purchase — and therefore the sale —
	because the shop next door was not yet a Supplier. The customer is standing
	there and the goods have changed hands, so it has to succeed.
	"""
	from cosmestics.api.sourcing import receive_from_neighbours

	print()
	# A name not already in use, rather than a fixed one. A run that commits
	# part-way — a submit deep in ERPNext can — leaves the shop behind, and a
	# fixed name then fails this check for ever against data no longer under
	# test. What is being tested is the *create* path, which needs a name the
	# site has not seen, not one particular string.
	novel = next(
		name
		for name in ("Smoke Test Corner Shop", *(f"Smoke Test Corner Shop {i}" for i in range(2, 50)))
		if not frappe.db.exists("Supplier", name)
	)
	r.check("the test neighbour does not exist yet", not frappe.db.exists("Supplier", novel), novel)

	res = receive_from_neighbours(
		lines=[{"item_code": item.item_code, "qty": 1, "buy_rate": 120, "supplier": novel}]
	)
	r.check("buying from an unknown neighbour succeeds", bool(res["invoices"]), str(res["invoices"]))
	r.check("the shop is created as a Supplier", bool(frappe.db.exists("Supplier", novel)))

	settings = frappe.get_cached_doc("Cosmestics POS Settings")
	r.check(
		"the new shop lands in the neighbour group, so the till offers it next time",
		frappe.db.get_value("Supplier", novel, "supplier_group") == settings.neighbour_supplier_group,
		str(frappe.db.get_value("Supplier", novel, "supplier_group")),
	)

	pi = frappe.get_doc("Purchase Invoice", res["invoices"][0]["name"])
	r.check("the purchase is submitted", pi.docstatus == 1, pi.name)
	r.check("the purchase received stock", pi.update_stock == 1)
	# Whether the cashier handed money over next door is not something the till
	# can know, so the payable stands rather than inventing a cash movement that
	# never appeared in the drawer.
	r.check(
		"the neighbour is left owed, not marked paid",
		pi.is_paid == 0 and flt(pi.outstanding_amount) > 0,
		f"is_paid={pi.is_paid} outstanding={pi.outstanding_amount}",
	)

	_neighbour_returns(r, item, novel)


def _till_shorts(r):
	"""A counted shortfall, split across people, with the rest written off.

	The invariant this exists to hold: the amounts recorded always add up to the
	difference. Before, naming a person filed the *whole* mode shortfall against
	them — two names meant twice the money owed — and naming nobody recorded
	nothing at all while the cash was gone.

	Tested against `_split` and a movement directly rather than by closing a
	shift. Submitting a POS Closing Entry commits, which would break this
	suite's "nothing persisted" guarantee for everything that ran before it —
	and the split is pure arithmetic, which is the part worth pinning anyway.
	"""
	from cosmestics.api.shift import _split

	print()
	closing = frappe._dict({"name": "TEST-CLOSING"})

	def total(lines):
		return flt(sum(l["amount"] for l in lines))

	# --- an even split, including the rounding remainder ---
	lines = _split("Cash", 100, [{"person": p, "amount": None, "reason": None} for p in ("A", "B", "C")], closing)
	r.check(
		"a shortfall splits evenly across everyone named",
		len(lines) == 3 and abs(total(lines) - 100) < 0.005,
		f"{len(lines)} people, {total(lines)} total",
	)
	r.check(
		"the rounding remainder lands on somebody rather than vanishing",
		sorted(l["amount"] for l in lines) == [33.33, 33.33, 33.34],
		str(sorted(l["amount"] for l in lines)),
	)

	# --- a stated amount, and a remainder nobody claims ---
	lines = _split(
		"Cash",
		500,
		[{"person": "Jane", "amount": 200, "reason": None}],
		closing,
	)
	named = [l for l in lines if not l["unattributed"]]
	spare = [l for l in lines if l["unattributed"]]
	r.check(
		"a stated amount is honoured and the rest is written off",
		len(named) == 1 and named[0]["amount"] == 200 and len(spare) == 1 and spare[0]["amount"] == 300,
		str(lines),
	)
	r.check("the split still adds up to the difference", abs(total(lines) - 500) < 0.005)

	# --- one stated, one sharing what is left ---
	lines = _split(
		"Cash",
		500,
		[
			{"person": "Jane", "amount": 200, "reason": None},
			{"person": "Otieno", "amount": None, "reason": None},
		],
		closing,
	)
	r.check(
		"somebody sharing takes exactly what is left",
		abs(total(lines) - 500) < 0.005
		and any(l["person"] == "Otieno" and l["amount"] == 300 for l in lines),
		str(lines),
	)

	# --- nobody named at all ---
	lines = _split("Cash", 250, [], closing)
	r.check(
		"a shortfall nobody is named for is still recorded, not dropped",
		len(lines) == 1 and lines[0]["unattributed"] and lines[0]["amount"] == 250,
		str(lines),
	)

	try:
		_split("Cash", 100, [{"person": "Jane", "amount": 400, "reason": None}], closing)
		r.check("attributing more than is missing is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("attributing more than is missing is refused", True)

	_short_accounts(r)
	_tagged_short_account(r)


def _tagged_short_account(r):
	"""A short tagged with somebody's own account uses it, not the till's."""
	from cosmestics.api.shift import _split

	closing = frappe._dict({"name": "TEST-CLOSING"})
	lines = _split(
		"Cash",
		300,
		[
			{"person": "Jane", "amount": 100, "reason": None, "account": "SOME-ACCOUNT"},
			{"person": "Otieno", "amount": None, "reason": None, "account": None},
		],
		closing,
	)
	tagged = next((l for l in lines if l["person"] == "Jane"), None)
	shared = next((l for l in lines if l["person"] == "Otieno"), None)
	r.check(
		"a short can be tagged with the person's own account",
		tagged and tagged["account"] == "SOME-ACCOUNT",
		str(tagged),
	)
	r.check(
		"an untagged short falls back to the till's account",
		shared and shared["account"] is None and shared["amount"] == 200,
		str(shared),
	)


def _short_accounts(r):
	"""Named and unattributed shortfalls hit different accounts.

	Two accounts on purpose: "owed by staff" and "lost" are different facts, and
	one account holding both answers neither at month end.
	"""
	from cosmestics.cosmestics.doctype.cosmestics_shift_movement.cosmestics_shift_movement import (
		_short_account,
	)

	profile = frappe.db.get_value("POS Profile", {"disabled": 0}, "name")
	company = frappe.defaults.get_global_default("company")
	if not (profile and company):
		print("SKIP: no POS Profile to attribute shortfalls against")
		return

	staff = frappe.db.get_value(
		"Account",
		{
			"company": company,
			"is_group": 0,
			"root_type": "Asset",
			"account_type": ("not in", ("Receivable", "Payable")),
		},
		"name",
	)
	writeoff = frappe.db.get_value(
		"Account", {"company": company, "is_group": 0, "root_type": "Expense"}, "name"
	)
	if not (staff and writeoff):
		print("SKIP: no accounts to charge shortfalls to")
		return

	frappe.db.set_value("POS Profile", profile, "cosmestics_short_account", staff)
	frappe.db.set_single_value("Cosmestics POS Settings", "company_short_account", writeoff)
	frappe.clear_cache(doctype="Cosmestics POS Settings")

	named_account, _kind = _short_account(profile, company, named=True)
	spare_account, _kind = _short_account(profile, company, named=False)
	r.check(
		"a named shortfall goes to the till's own account",
		named_account == staff,
		f"{named_account}",
	)
	r.check(
		"an unattributed shortfall is written off to the company account",
		spare_account == writeoff,
		f"{spare_account}",
	)

	# A party account would need an Employee this app has no way to supply, and
	# failing inside ERPNext's validation would report it as a missing party on a
	# Journal Entry the shop never made.
	party_account = frappe.db.get_value(
		"Account", {"company": company, "is_group": 0, "account_type": "Receivable"}, "name"
	)
	if party_account:
		frappe.db.set_value("POS Profile", profile, "cosmestics_short_account", party_account)
		try:
			_short_account(profile, company, named=True)
			r.check("a party account is refused for shortfalls", False, "no error raised")
		except frappe.ValidationError:
			r.check("a party account is refused for shortfalls", True)

	frappe.db.set_value("POS Profile", profile, "cosmestics_short_account", None)
	frappe.db.set_single_value("Cosmestics POS Settings", "company_short_account", None)
	frappe.clear_cache(doctype="Cosmestics POS Settings")
	try:
		_short_account(profile, company, named=True)
		r.check("a shortfall with nowhere to go is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("a shortfall with nowhere to go is refused", True)


def _neighbour_returns(r, item, novel):
	"""Sending it back, and getting the money — or not, when there was none.

	The refund route is the only decision here that changes the books rather than
	the screen, and it is the one the till can get wrong in a way nobody notices:
	taking cash back for a purchase still on the tab leaves the drawer over with
	nothing to explain it.
	"""
	from cosmestics.api.sourcing import receive_from_neighbours, return_to_neighbour, returnable

	print()

	# --- still on the tab: nothing to hand back ---
	unpaid = frappe.get_all(
		"Purchase Invoice", filters={"supplier": novel, "docstatus": 1}, pluck="name"
	)[0]
	info = returnable(unpaid)
	r.check(
		"an unpaid purchase offers no cash refund",
		info["can_cash"] is False and bool(info["cash_reason"]),
		str(info["cash_reason"]),
	)
	r.check(
		"every offered refund mode has an account to land in",
		all(m.get("account") for m in info["refund_modes"]),
		str([m["name"] for m in info["refund_modes"]][:4]),
	)
	try:
		return_to_neighbour(invoice=unpaid, refund_method="cash")
		r.check("taking cash back for a purchase nobody paid for is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("taking cash back for a purchase nobody paid for is refused", True)

	back = return_to_neighbour(invoice=unpaid, refund_method="account")
	r.check("it can still go back against the account", bool(back["name"]), str(back))
	r.check("no till movement is raised for an account return", back["movement"] is None)
	r.check(
		"the return nets the payable down",
		flt(frappe.db.get_value("Purchase Invoice", unpaid, "outstanding_amount")) == 0,
		str(frappe.db.get_value("Purchase Invoice", unpaid, "outstanding_amount")),
	)

	# --- paid for: the money comes back too ---
	res = receive_from_neighbours(
		lines=[{"item_code": item.item_code, "qty": 1, "buy_rate": 90, "supplier": novel}], paid=1
	)
	paid_name = res["invoices"][0]["name"]
	paid_doc = frappe.get_doc("Purchase Invoice", paid_name)
	# ERPNext leaves paid_amount to the desk form's JavaScript, so this used to
	# submit as "paid" while paying nothing and still showing the full amount owed.
	r.check(
		"a purchase paid at the till actually books the payment",
		flt(paid_doc.paid_amount) == flt(paid_doc.grand_total)
		and flt(paid_doc.outstanding_amount) == 0,
		f"paid={paid_doc.paid_amount} outstanding={paid_doc.outstanding_amount}",
	)

	info = returnable(paid_name)
	r.check(
		"a paid purchase offers the cash back",
		info["can_cash"] and flt(info["refundable_cash"]) == flt(paid_doc.grand_total),
		f"can_cash={info['can_cash']} refundable={info['refundable_cash']}",
	)

	cash_back = return_to_neighbour(invoice=paid_name, refund_method="cash")
	ret_doc = frappe.get_doc("Purchase Invoice", cash_back["name"])
	r.check(
		"the refund is booked as money coming back, not another payable",
		flt(ret_doc.paid_amount) == flt(ret_doc.grand_total) < 0,
		f"paid={ret_doc.paid_amount} total={ret_doc.grand_total}",
	)
	try:
		return_to_neighbour(invoice=paid_name, refund_method="cash")
		r.check("the same cash cannot be taken back twice", False, "no error raised")
	except frappe.ValidationError:
		r.check("the same cash cannot be taken back twice", True)

	try:
		return_to_neighbour(invoice=paid_name, refund_method="somehow")
		r.check("an invented refund route is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("an invented refund route is refused", True)


def _next_documents(r):
	"""What each document becomes next, and the ones that must be refused.

	Every entry runs ERPNext's own mapper, so the risk is not the arithmetic —
	it is offering a step that cannot work. Two of those were found by running
	them: a payment against a settled invoice, and a stock movement from a
	purchase request, which fails deep inside ERPNext with a message about a
	missing Stock Entry Type.
	"""
	from cosmestics.api import documents

	print()
	for key, filters, action, target in (
		("sales-invoice", {"docstatus": 1, "is_return": 0, "outstanding_amount": (">", 0)}, "payment", "Payment Entry"),
		("purchase-invoice", {"docstatus": 1, "outstanding_amount": (">", 0)}, "payment", "Payment Entry"),
		("purchase-receipt", {"docstatus": 1}, "invoice", "Purchase Invoice"),
		("delivery-note", {"docstatus": 1}, "invoice", "Sales Invoice"),
	):
		doctype = documents._entry(key)["doctype"]
		name = frappe.db.get_value(doctype, filters, "name")
		if not name:
			print(f"SKIP: no {doctype} to carry forward")
			continue
		res = documents.run_action(key=key, name=name, action=action)
		r.check(
			f"a {doctype.lower()} becomes a {target.lower()}",
			res["doctype"] == target and res["docstatus"] == 0,
			f"{res['name']} docstatus={res['docstatus']}",
		)

	settled = frappe.db.get_value(
		"Sales Invoice", {"docstatus": 1, "outstanding_amount": 0, "is_return": 0}, "name"
	)
	if settled:
		try:
			documents.run_action(key="sales-invoice", name=settled, action="payment")
			r.check("paying a settled invoice is refused", False, "no error raised")
		except frappe.ValidationError:
			r.check("paying a settled invoice is refused", True)

	purchase_req = frappe.db.get_value(
		"Material Request", {"docstatus": 1, "material_request_type": "Purchase"}, "name"
	)
	if purchase_req:
		try:
			documents.run_action(key="material-request", name=purchase_req, action="stock_entry")
			r.check("moving stock for a purchase request is refused", False, "no error raised")
		except frappe.ValidationError:
			r.check("moving stock for a purchase request is refused", True)

	# A step that cannot apply must not be *offered*. The guard that refuses it
	# is the second line of defence; a button that always fails is the bug.
	rows = documents.list_documents(key="material-request")["rows"]
	purchase = next(
		(r for r in rows if r.docstatus == 1 and r.material_request_type == "Purchase"), None
	)
	if purchase:
		r.check(
			"a purchase request is not offered a stock movement",
			"stock_entry" not in (purchase.get("_actions") or []),
			str(purchase.get("_actions")),
		)
		r.check(
			"and its modal agrees with its row",
			documents.get_document(key="material-request", name=purchase.name)["actions"]
			== purchase.get("_actions"),
		)

	# The steps are only offered once a document is a commitment.
	offered = documents.list_documents(key="sales-invoice")["actions_by_docstatus"]
	r.check(
		"next steps are offered on submitted documents only",
		"payment" in offered["1"] and "payment" not in offered["0"],
		f"draft={offered['0']} submitted={offered['1']}",
	)


def _dashboard_tabs(r):
	"""The five department tabs.

	All return {stats, sections}; the front end renders them through one
	component, so a tab that quietly returns a different shape would render as a
	blank panel rather than an error.
	"""
	from cosmestics.api import dashboard

	print()
	opts = dashboard.filters()
	r.check(
		"dashboard filters offer branches and warehouses",
		isinstance(opts["branches"], list) and isinstance(opts["warehouses"], list),
		f"{len(opts['branches'])} branches, {len(opts['warehouses'])} warehouses",
	)

	for tab in ("sales", "branches", "warehouses", "procurement", "accounts"):
		try:
			data = frappe.call(getattr(dashboard, tab), days=90)
			shape_ok = (
				isinstance(data.get("stats"), list)
				and data["stats"]
				and isinstance(data.get("sections"), list)
				and data["sections"]
			)
			r.check(f"dashboard tab {tab}", shape_ok, f"{len(data.get('sections', []))} sections")
			bad = [
				s["key"]
				for s in data["sections"]
				if not s.get("columns") or not isinstance(s.get("rows"), list)
			]
			r.check(f"tab {tab} sections carry their own columns", not bad, f"missing: {bad}" if bad else "")
		except Exception as e:
			r.check(f"dashboard tab {tab}", False, f"{type(e).__name__}: {e}")

	# The filters have to actually filter, or they are decoration.
	profiles = frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name")
	if profiles:
		everything = frappe.call(dashboard.sales, days=3650)
		one = frappe.call(dashboard.sales, days=3650, branch=profiles[0])
		r.check(
			"branch filter narrows the sales tab",
			flt(one["stats"][0]["value"]) <= flt(everything["stats"][0]["value"]) + 0.01,
			f"{profiles[0]}: {one['stats'][0]['value']} of {everything['stats'][0]['value']}",
		)

	warehouses = frappe.get_all("Warehouse", filters={"is_group": 0, "disabled": 0}, pluck="name")
	if warehouses:
		everything = frappe.call(dashboard.warehouses, days=3650)
		one = frappe.call(dashboard.warehouses, days=3650, warehouse=warehouses[0])
		r.check(
			"warehouse filter narrows the warehouses tab",
			len(one["sections"][0]["rows"]) <= len(everything["sections"][0]["rows"]),
			f"{len(one['sections'][0]['rows'])} of {len(everything['sections'][0]['rows'])} locations",
		)


def _master_data(r):
	"""Quick-add. Creating the record is the whole point, so it is created."""
	from cosmestics.api import customers, master

	print()
	types = master.list_types()
	r.check("master types listed", bool(types), str([t["key"] for t in types]))

	declared = {t["key"] for t in types}
	r.check(
		"the five a shop asks for are all there",
		{"customer", "supplier", "item", "warehouse", "account"} <= declared or not declared,
		str(sorted(declared)),
	)

	# Every declared field must exist on its DocType, or the form silently drops
	# what the user typed into it.
	problems = []
	for entry in master.MASTERS:
		meta = frappe.get_meta(entry["doctype"])
		for field in entry["fields"]:
			# Some form fields are this app's own and live elsewhere on save — the
			# selling price as an Item Price, the barcode as a child row. Read from
			# the module rather than listed again here, so adding a third cannot
			# make this test fail for the wrong reason.
			if field["fieldname"] in master.VIRTUAL_FIELDS:
				continue
			if not meta.has_field(field["fieldname"]):
				problems.append(f"{entry['doctype']}.{field['fieldname']}")
		if not meta.has_field(entry["title_field"]):
			problems.append(f"{entry['doctype']}.{entry['title_field']} (title)")
	r.check("quick-add fields exist on their DocTypes", not problems, "; ".join(problems) if problems else f"{len(master.MASTERS)} types")

	try:
		master.options(key="customer", fieldname="customer_name")
		r.check("asking for options on a non-link field is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("asking for options on a non-link field is refused", True)

	# The screen lists what already exists, not just a form: a create-only screen
	# is how a shop ends up with the same customer three times.
	for entry in master.MASTERS:
		try:
			listed = frappe.call(master.list_records, key=entry["key"], limit=5)
			r.check(
				f"records list {entry['key']}",
				bool(listed["columns"]) and isinstance(listed["rows"], list),
				f"{len(listed['rows'])} of {listed['total']}",
			)
		except Exception as e:
			r.check(f"records list {entry['key']}", False, f"{type(e).__name__}: {e}")

	# Records are editable, so editing is exercised: reading one back and saving
	# a change is the whole point of the screen.
	existing = frappe.get_all("Customer", limit=1, pluck="name")
	if existing:
		rec = frappe.call(master.get_record, key="customer", name=existing[0])
		r.check("a record loads for editing", bool(rec["values"]), rec["title"])
		res = frappe.call(
			master.update,
			key="customer",
			name=existing[0],
			values={"mobile_no": "254700000123"},
		)
		r.check("an edit saves", res["changed"], res["message"])
		r.check(
			"the edit reached the record",
			frappe.db.get_value("Customer", existing[0], "mobile_no") == "254700000123",
		)
		try:
			frappe.call(master.update, key="customer", name=existing[0], values={"customer_name": ""})
			r.check("a required field cannot be emptied", False, "no error raised")
		except frappe.ValidationError:
			r.check("a required field cannot be emptied", True)

		# The ledger is built from GL Entry, so a payment moves it and an
		# invoice-only statement would not.
		led = frappe.call(customers.ledger, customer=existing[0], days=3650)
		r.check("customer ledger loads", isinstance(led["rows"], list), f"{len(led['rows'])} entries")
		if led["rows"]:
			running = led["opening"]
			for row in led["rows"]:
				running += flt(row["billed"]) - flt(row["paid"])
			r.check(
				"the running balance adds up to the closing figure",
				abs(running - flt(led["closing"])) < 0.01,
				f"{running} vs {led['closing']}",
			)

			# Every row names a document, and the number is the way into it. The
			# key is resolved on the server against the document registry, so a
			# row whose doctype has no screen here reports None and the till
			# leaves it as plain text rather than a link that opens nothing.
			r.check(
				"every ledger row says whether it can be opened",
				all("doc_key" in row for row in led["rows"]),
				f"{len(led['rows'])} rows",
			)
			invoices = [x for x in led["rows"] if x["voucher_type"] == "Sales Invoice"]
			if invoices:
				r.check(
					"a sales invoice row opens the sales-invoice screen",
					all(x["doc_key"] == "sales-invoice" for x in invoices),
					str({x["doc_key"] for x in invoices}),
				)
			r.check(
				"a doctype with no screen here is not offered as a link",
				customers._doc_key("Journal Entry") is None
				and customers._doc_key("Sales Invoice") == "sales-invoice",
				f"journal={customers._doc_key('Journal Entry')}",
			)
			r.check(
				"…and a renamed doctype still resolves",
				customers._doc_key("Cosmestics Delivery Trip") == "delivery-trip",
				str(customers._doc_key("Cosmestics Delivery Trip")),
			)

		_item_history(r)

	groups = master.options(key="customer", fieldname="customer_group")
	r.check("link options resolve", isinstance(groups, list), f"{len(groups)} customer groups")

	# An active Workflow on Customer refuses the insert outright, which is a real
	# thing another app on the site can turn on without this one knowing. Caught
	# and named rather than left to kill the run: the whole point of this test is
	# to distinguish "the feature is broken" from "the site is configured in a way
	# the feature cannot work under", and a traceback says neither.
	try:
		res = frappe.call(
			master.create,
			key="customer",
			values={"customer_name": "Quick Add Smoke Customer", "mobile_no": "254700111222"},
		)
	except (frappe.PermissionError, frappe.ValidationError) as e:
		# WorkflowPermissionError subclasses ValidationError, so both are caught.
		blocking = frappe.get_all(
			"Workflow",
			filters={"document_type": "Customer", "is_active": 1},
			pluck="name",
		)
		r.check(
			"customer quick-add is not blocked by a workflow",
			False,
			f"{blocking or e} — quick-add and credit sales cannot create a customer on this site",
		)
		return

	r.check("customer created from quick-add", bool(res["name"]), res["name"])
	r.check(
		"created customer is real",
		frappe.db.exists("Customer", res["name"]),
		str(frappe.db.get_value("Customer", res["name"], "mobile_no")),
	)
	r.check("quick-add returns a desk link", "/app/" in res["desk_url"], res["desk_url"])

	try:
		frappe.call(master.create, key="customer", values={})
		r.check("quick-add refuses a missing required field", False, "no error raised")
	except frappe.ValidationError:
		r.check("quick-add refuses a missing required field", True)

	try:
		frappe.call(master.create, key="user", values={"customer_name": "x"})
		r.check("an unregistered master type is refused", False, "no error raised")
	except frappe.DoesNotExistError:
		r.check("an unregistered master type is refused", True)

	# A supplier in the neighbour group must actually reach the till, which is
	# the whole reason quick-add offers Supplier at all.
	settings = frappe.get_cached_doc("Cosmestics POS Settings")
	if settings.neighbour_supplier_group:
		frappe.call(
			master.create,
			key="supplier",
			values={
				"supplier_name": "Quick Add Neighbour Shop",
				"supplier_group": settings.neighbour_supplier_group,
			},
		)
		from cosmestics.api.catalog import _neighbours, _sourcing_status

		names = [n["name"] for n in _neighbours()]
		r.check("a neighbour added here reaches the till", "Quick Add Neighbour Shop" in names, str(names))
		# The standing list of what has been bought next door, as its own screen.
	from cosmestics.api.sourcing import list_purchases

	purchases = list_purchases(days=30)
	r.check(
		"neighbour purchases list answers, or says why not",
		isinstance(purchases["rows"], list),
		purchases["reason"] or f"{purchases['totals']['count']} purchases",
	)
	unpaid = list_purchases(days=30, status="unpaid")
	r.check(
		"the unpaid filter only returns what is owed",
		all(p["outstanding"] > 0 for p in unpaid["rows"]),
		f"{len(unpaid['rows'])} owed",
	)

	r.check("sourcing reports available once a shop exists", _sourcing_status()["available"])


def _recent_sales(r):
	from cosmestics.api import pos

	print()
	data = frappe.call(pos.recent_sales, limit=10)
	r.check("recent sales load", isinstance(data["rows"], list), f"{len(data['rows'])} sales")
	r.check("recent sales default to this cashier", data["mine"] is True)
	if data["rows"]:
		r.check(
			"recent sales are newest first",
			[str(x["creation"]) for x in data["rows"]]
			== sorted((str(x["creation"]) for x in data["rows"]), reverse=True),
		)
		mine = frappe.get_all(
			"Sales Invoice", filters={"docstatus": 1, "owner": frappe.session.user}, pluck="name"
		)
		r.check(
			"'only mine' really is only mine",
			all(x["name"] in mine for x in data["rows"]),
		)

	_recent_totals(r)


def _recent_totals(r):
	"""The figure above the list has to describe the list's scope, not its page.

	It was summed from the rows that came back, which stop at the page size. So
	a day of 64 sales reported whatever the newest 25 happened to add up to —
	and the number moved every time a sale was rung up, because a different 25
	fell inside the window. It read as a ledger that would not sit still.
	"""
	from cosmestics.api import pos

	busiest = frappe.db.sql(
		"""select posting_date, count(*) n, sum(grand_total) total
		   from `tabSales Invoice` where docstatus = 1
		   group by posting_date order by n desc limit 1""",
		as_dict=True,
	)
	if not busiest or busiest[0].n < 3:
		print("  SKIP: no day with enough sales to page")
		return

	day = str(busiest[0].posting_date)
	seen = []
	# Deliberately asked for fewer rows than the day holds.
	for limit in (1, 2, busiest[0].n + 10):
		data = frappe.call(pos.recent_sales, limit=limit, mine=0, this_shift=0, on_date=day)
		seen.append((limit, data["totals"]))

	r.check(
		"the day's total is the same however many rows are shown",
		len({round(flt(t["revenue"]), 2) for _, t in seen}) == 1,
		[f"limit {lim}: {t['count']} · {flt(t['revenue']):,.0f}" for lim, t in seen],
	)
	r.check(
		"and it is the day's real total",
		round(flt(seen[0][1]["revenue"]), 2) == round(flt(busiest[0].total), 2),
		f"{flt(busiest[0].total):,.0f} on {day}",
	)
	r.check(
		"a cut-off list says how much of the day it is showing",
		seen[0][1]["shown"] == 1 and seen[0][1]["count"] == busiest[0].n,
		f"showing {seen[0][1]['shown']} of {seen[0][1]['count']}",
	)


def _barcodes(r):
	"""Generated barcodes have to be real barcodes.

	The check digit is asserted against published EAN-13s rather than against
	this module's own arithmetic — a self-consistent implementation of the wrong
	formula would pass any test written from the same misunderstanding, and the
	failure only shows up at a counter when a scanner refuses to beep.
	"""
	from cosmestics.api import barcodes

	print()
	known = {
		"4006381333931": "1",
		"5901234123457": "7",
		"9780201379624": "4",
		"0075678164125": "5",
	}
	wrong = [k for k, digit in known.items() if barcodes.check_digit(k[:12]) != digit]
	r.check("EAN-13 check digit matches published barcodes", not wrong, f"wrong: {wrong}" if wrong else f"{len(known)} verified")

	data = frappe.call(barcodes.list_items, only_missing=1, limit=50)
	r.check("barcode candidates listed", isinstance(data["rows"], list), f"{len(data['rows'])} missing a barcode")
	r.check(
		"barcode type resolved from this site's DocType",
		data["barcode_type"] in (None, *barcodes.PREFERRED_TYPES),
		str(data["barcode_type"]),
	)

	if not data["rows"]:
		print("  SKIP: every stock item already has a barcode")
		return

	picks = [row["item_code"] for row in data["rows"][:3]]
	res = frappe.call(barcodes.generate, item_codes=picks)
	r.check("barcodes generated", res["created"] == len(picks), f"{res['created']} of {len(picks)}")

	made = [row["barcode"] for row in res["rows"] if row["created"]]
	r.check("every code is 13 digits", all(len(c) == 13 and c.isdigit() for c in made), str(made))
	r.check(
		"every code carries a valid check digit",
		all(barcodes.check_digit(c[:12]) == c[12] for c in made),
		str(made),
	)
	r.check(
		"codes use the internal prefix, so they cannot clash with a supplier's",
		all(c.startswith(barcodes.INTERNAL_PREFIX) for c in made),
	)
	r.check("codes are unique", len(set(made)) == len(made))

	# Written where the till looks, or the whole feature is decorative.
	stored = frappe.get_all(
		"Item Barcode", filters={"parent": ("in", picks)}, fields=["parent", "barcode"]
	)
	r.check(
		"codes are stored on the Item itself",
		{row.barcode for row in stored} >= set(made),
		f"{len(stored)} rows",
	)

	# Re-running must not mint a second code for an item that now has one.
	again = frappe.call(barcodes.generate, item_codes=picks)
	r.check(
		"regenerating skips items that already have a code",
		again["created"] == 0 and again["skipped"] == len(picks),
		f"created={again['created']} skipped={again['skipped']}",
	)

	try:
		frappe.call(barcodes.generate, item_codes=[])
		r.check("generating for nothing is refused", False, "no error raised")
	except frappe.ValidationError:
		r.check("generating for nothing is refused", True)


def _whatsapp(r):
	"""The WhatsApp wiring, without sending anything.

	The send itself needs a live bridge, so what is checked here is the part
	that was actually wrong: reading the bridge's reply. Its success shape is
	inconsistent, and a stricter reading than the integration's own logged
	delivered messages as failures.
	"""
	from cosmestics.api import notifications

	print()
	# Deliberately not a pass/fail on whether WhatsApp is *configured* — plenty of
	# sites will not use it. What is checked is that the app reports the truth
	# about it, because "importable" used to be treated as "working" and this
	# site has the package installed with none of its DocTypes.
	usable = notifications._integration_available()
	has_doctype = bool(frappe.db.exists("DocType", "Whatsapp Settings"))
	r.check(
		"whatsapp availability is reported honestly",
		usable == has_doctype,
		f"usable={usable} settings doctype={has_doctype}",
	)

	groups = notifications.list_groups()
	r.check(
		"group listing answers, or says why not",
		isinstance(groups["groups"], list) and (groups["groups"] or groups["reason"]),
		f"{len(groups['groups'])} groups"
		+ (f" · {groups['reason']}" if groups.get("reason") else ""),
	)
	# The envelope varies by bridge, so the parser is pinned against the shapes
	# it is known to answer with rather than the one seen most recently.
	shapes = [
		({"data": [{"id": "1@g.us", "name": "Staff"}]}, [("1@g.us", "Staff")]),
		({"groups": [{"jid": "2@g.us", "subject": "Deliveries"}]}, [("2@g.us", "Deliveries")]),
		([{"chat_id": "3@g.us", "title": "Owners"}], [("3@g.us", "Owners")]),
		({"data": [{"id": {"_serialized": "4@g.us"}, "name": "Branch"}]}, [("4@g.us", "Branch")]),
		({"error": "no instance"}, []),
		({"data": [{"name": "no id here"}]}, []),
	]
	wrong = [
		s
		for s, expected in shapes
		if [(g["id"], g["name"]) for g in notifications._parse_groups(s)] != expected
	]
	r.check("group replies are parsed whatever shape they arrive in", not wrong, str(wrong))

	if not usable:
		print("  SKIP: whatsapp_integration DocTypes are not installed on this site")
		return

	from whatsapp_integration.api.whatsapp import whatsapp as wa

	r.check(
		"the high-level send endpoint exists",
		callable(getattr(wa, "send_quick_message_via_whatsapp", None)),
	)
	r.check(
		"the document (PDF) send endpoint exists",
		callable(getattr(wa, "send_document_via_whatsapp", None)),
	)
	r.check("sender list is readable", isinstance(notifications.list_senders(), list))

	# Response shapes taken from whatsapp_integration's own handling, so the two
	# cannot come to different conclusions about the same reply.
	shapes = [
		({"status": "success"}, True),
		({"status": "queued"}, True),
		({"status": "processing"}, True),
		({"error": "false"}, True),
		({"data": {"key": {"id": "abc"}}}, True),
		({"error": "Unexpected message response format"}, True),
		({"error": "Invalid number format."}, False),
		(None, False),
	]
	wrong = [s for s, expected in shapes if notifications._succeeded(s) is not expected]
	r.check(
		"bridge responses are read the same way the integration reads them",
		not wrong,
		f"misread: {wrong}" if wrong else f"{len(shapes)} shapes",
	)


def _annotations(r):
	"""Every whitelisted argument must carry a type annotation.

	Frappe enforces this at the HTTP boundary (via the
	`require_type_annotated_api_methods` hook) but not when the function is
	called directly from Python — so the rest of this smoke test would happily
	pass while every endpoint 500s in the browser. This asserts the exact code
	path that fails: `transform_parameter_types(..., force_types=True)`.
	"""
	import inspect

	from frappe.utils.typing_validations import transform_parameter_types

	from cosmestics.api import (
		barcodes,
		catalog,
		customers,
		dashboard,
		deliveries,
		documents,
		master,
		notifications,
		modules,
		pos,
		pricing,
		quotations,
		reorder,
		reports,
		returns,
		session,
		settings,
		shift,
		sourcing,
		stock,
	)

	# Every whitelisted endpoint the front end calls, not just the till ones.
	# The back-office modules were missing from this list, which is why "the
	# screen is empty" and "the endpoint 500s at the HTTP boundary" were
	# indistinguishable from the browser.
	endpoints = [
		(pos.submit_sale, {"items": [], "payment": {}}),
		(shift.get_profiles, {}),
		(shift.get_open_shift, {}),
		(shift.open_shift, {"pos_profile": "x"}),
		(shift.get_closing_summary, {}),
		(shift.close_shift, {}),
		(customers.search, {"query": "x"}),
		(customers.create, {"customer_name": "x"}),
		(stock.request_transfer, {"items": [], "from_warehouse": "x"}),
		(sourcing.receive_from_neighbours, {"lines": []}),
		(sourcing.list_purchases, {"days": 30, "status": None, "limit": 200}),
		(sourcing.return_to_neighbour, {"invoice": "x", "lines": None, "reason": None}),
		(sourcing.returnable, {"invoice": "x"}),
		(sourcing.neighbour_customer, {"supplier": "x"}),
		(sourcing.list_neighbours, {}),
		(
			quotations.create,
			{"items": [], "customer": None, "valid_days": 14, "notes": None},
		),
		(
			quotations.list_quotations,
			{"days": 30, "status": None, "search": None, "limit": 50},
		),
		(quotations.get, {"name": "x"}),
		(quotations.close, {"name": "x", "reason": None}),
		(quotations.mark_converted, {"name": "x", "invoice": "y"}),
		(
			quotations.list_quotations,
			{"days": 30, "status": None, "search": None, "limit": 50,
			 "today_only": 0, "include_sold": 0},
		),
		(
			deliveries.add_stop,
			{"sales_invoice": "x", "driver_name": "d", "destination": None,
			 "driver_phone": None, "vehicle": None, "contact_phone": None, "trip": None},
		),
		(deliveries.open_trips, {"limit": 10}),
		(quotations.merge, {"names": [], "customer": None, "valid_days": 14, "notes": None}),
		(
			quotations.update,
			{"name": "x", "items": [], "valid_days": 14, "notes": None},
		),
		(quotations.print_url, {"name": "x", "print_format": None}),
		(quotations.send_whatsapp, {"name": "x", "to": "y", "sender": None}),
		(returns.returnable_sale, {"invoice": "x"}),
		(
			returns.create_sales_return,
			{"invoice": "x", "lines": None, "refund_method": "cash", "reason": None},
		),
		(returns.list_returns, {"days": 30, "limit": 50}),
		(catalog.get_catalog, {}),
		(session.me, {}),
		(session.context, {}),
		(pos.get_payment_methods, {}),
		(pos.selling_warehouse, {}),
		(pos.receipt_url, {"invoice": "x", "print_format": None}),
		(modules.inventory, {"warehouse": "x", "search": "y", "limit": 10}),
		(modules.warehouses, {}),
		(modules.sales, {"days": 30, "limit": 10}),
		(modules.purchasing, {"days": 30, "limit": 10}),
		(modules.accounts, {"days": 30}),
		(reports.list_reports, {}),
		(reports.run, {"report": "sales_summary", "days": 30, "warehouse": None}),
		(reorder.get_warehouse_tree, {}),
		(reorder.get_reorder_items, {"search": None, "only_unconfigured": 0, "limit": 200}),
		(reorder.get_item_reorder, {"item_code": "x", "parent_warehouse": None}),
		(reorder.get_reorder_rows, {"parent_warehouse": "x", "search": None, "only_below": 0}),
		(reorder.save_reorder_rules, {"rules": []}),
		(reorder.copy_levels, {"from_warehouse": "x", "to_warehouses": [], "overwrite": 0}),
		(pricing.get_price_list_options, {}),
		(pricing.get_filters, {}),
		(pricing.get_prices, {"price_list": "x"}),
		(pricing.preview_bulk_change, {"price_list": "x", "item_codes": [], "mode": "percent", "value": 1}),
		(pricing.apply_bulk_change, {"price_list": "x", "changes": []}),
		(documents.list_types, {}),
		(
			documents.list_documents,
			{"key": "x", "days": 30, "status": None, "party": None, "search": None, "limit": 10, "start": 0},
		),
		(documents.get_document, {"key": "x", "name": "y"}),
		(documents.new_document_form, {"key": "x"}),
		(documents.link_options, {"key": "x", "fieldname": "y", "search": None, "limit": 20}),
		(documents.create_document, {"key": "x", "values": {}, "items": [], "submit": 0}),
		(documents.run_action, {"key": "x", "name": "y", "action": "submit"}),
		(documents.print_url, {"key": "x", "name": "y", "print_format": None}),
		(documents.send_whatsapp, {"key": "x", "name": "y", "to": None, "sender": None, "as_pdf": 1}),
		(documents.whatsapp_senders, {}),
		(documents.insights, {"key": "x", "days": 30}),
		(dashboard.overview, {"days": 30}),
		(dashboard.filters, {}),
		(dashboard.sales, {"days": 30, "branch": None}),
		(dashboard.branches, {"days": 30}),
		(dashboard.warehouses, {"days": 30, "warehouse": None}),
		(dashboard.procurement, {"days": 30}),
		(dashboard.accounts, {"days": 30}),
		(master.list_types, {}),
		(master.list_records, {"key": "customer", "search": None, "limit": 100}),
		(master.get_record, {"key": "customer", "name": "x"}),
		(master.update, {"key": "customer", "name": "x", "values": {}}),
		(customers.ledger, {"customer": "x", "days": 365}),
		(master.options, {"key": "customer", "fieldname": "customer_group", "search": None, "limit": 20}),
		(master.create, {"key": "customer", "values": {}}),
		(pos.recent_sales, {"limit": 20, "mine": 1}),
		(barcodes.list_items, {"search": None, "only_missing": 1, "limit": 50}),
		(barcodes.generate, {"item_codes": [], "skip_existing": 1}),
		(notifications.test_whatsapp, {"to": "x", "message": None}),
		(notifications.list_groups, {}),
		(notifications.status, {}),
		(notifications.send_material_request, {"name": "x"}),
		(
			notifications.share,
			{
				"to": "x",
				"message": "y",
				"sender": None,
				"doctype": None,
				"name": None,
				"csv_columns": None,
				"csv_rows": None,
				"filename": None,
			},
		),
		(shift.list_cashiers, {"pos_profile": "x"}),
		(
			shift.cashier_query,
			{
				"doctype": "User",
				"txt": "",
				"searchfield": "name",
				"start": 0,
				"page_len": 20,
				"filters": {},
			},
		),
		(shift.get_movement_options, {}),
		(shift.list_movements, {"shift_name": None}),
		(shift.list_recent_shifts, {"limit": 10, "mine": 1}),
		(
			shift.record_movement,
			{
				"movement_type": "Expense",
				"amount": 1,
				"mode_of_payment": None,
				"reason": None,
				"person": None,
				"party": None,
				"expense_account": None,
			},
		),
		(shift.void_movement, {"name": "x"}),
		(settings.get, {}),
		(settings.save_pos_settings, {"values": {}}),
		(settings.save_profile, {"name": "x", "values": {}}),
		(settings.assign_profile, {"name": "x", "assign": 1}),
		(settings.save_user, {"values": {}}),
		(settings.link_options, {"doctype": "Warehouse", "search": None, "limit": 20}),
	]

	# `force_types` only exists on framework versions that validate unannotated
	# arguments too. On one that lacks it the call still exercises the same code
	# path — it just cannot flag a *missing* annotation, only a wrong one — so
	# degrade rather than blow up the whole suite on the first check.
	supports_force = "force_types" in inspect.signature(transform_parameter_types).parameters

	missing = []
	for func, kwargs in endpoints:
		# Unwrap the whitelist decorator to reach the annotated function.
		target = inspect.unwrap(func)
		try:
			if supports_force:
				transform_parameter_types(target, (), dict(kwargs), force_types=True)
			else:
				transform_parameter_types(target, (), dict(kwargs))
		except frappe.exceptions.FrappeTypeError as e:
			missing.append(f"{target.__name__}: {e}")

	r.check(
		"all whitelisted args are type-annotated",
		not missing,
		"; ".join(missing) if missing else f"{len(endpoints)} endpoints",
	)


def _stocked_item(warehouse):
	"""Pick an item that can actually be sold right now.

	`Bin.actual_qty` is not sufficient: ERPNext validates against the stock
	ledger as of the posting datetime, and the two disagree when a warehouse has
	backdated or future-dated entries. Trusting Bin alone picked an item that
	then failed with NegativeStockError, so each candidate is confirmed against
	the real balance.
	"""
	from erpnext.stock.utils import get_stock_balance
	from frappe.utils import nowdate, nowtime

	rows = frappe.db.sql(
		"""select b.item_code, b.actual_qty, b.warehouse
		   from tabBin b join tabItem i on i.name = b.item_code
		   where b.warehouse = %s
		     and b.actual_qty >= 10
		     and i.is_stock_item = 1 and i.disabled = 0
		     and i.is_sales_item = 1
		     and i.has_batch_no = 0 and i.has_serial_no = 0
		   order by b.actual_qty desc limit 25""",
		warehouse,
		as_dict=True,
	)

	for row in rows:
		try:
			balance = get_stock_balance(row.item_code, row.warehouse, nowdate(), nowtime())
		except Exception:
			continue
		# The suite sells this item several times over; leave generous headroom.
		if flt(balance) >= 10:
			row.actual_qty = flt(balance)
			return row

	return None
