"""Install-time setup.

Split into two very different jobs, deliberately:

* `setup_prerequisites` creates the structural records the app cannot work
  without (the neighbour Supplier Group, POS settings defaults). Always safe,
  always runs, idempotent.
* demo catalog seeding is a separate, guarded step — see `cosmestics.setup.demo`.
  Writing 62 products into somebody's live shop because they installed an app
  would be unforgivable, so it only happens on a site that has no items yet, or
  when explicitly asked for.
"""

import frappe
from frappe import _

NEIGHBOUR_GROUP = "Neighbour Shop"
DEFAULT_NEIGHBOUR = "Neighbour Shop (Walk-in)"
MPESA_MODE = "M-Pesa"

#: Set once, when the one-shift-per-day rule is first switched on for a site.
SHIFT_RULE_MARKER = "cosmestics_one_shift_per_day_applied"
OWNER_NOTICE_MARKER = "cosmestics_notify_sale_changes_applied"

# M-Pesa reaches a Kenyan shop three ways, and each one settles differently: a
# Send Money lands in the till's own wallet, a Paybill in the business account,
# and an agent Withdraw takes cash *out* of the drawer. They are three Modes of
# Payment rather than three labels on one, because a shift that cannot tell them
# apart cannot be reconciled against what is actually in each account.
MPESA_CHANNELS = (
	("mode_mpesa_send", "M-Pesa Send Money"),
	("mode_mpesa_paybill", "M-Pesa Paybill"),
	("mode_mpesa_withdraw", "M-Pesa Withdraw"),
)


def after_install():
	setup_prerequisites()
	from cosmestics.setup.demo import maybe_seed_demo

	maybe_seed_demo()
	frappe.db.commit()


def after_migrate():
	# Prerequisites only. Migrations must never invent transactional data.
	setup_prerequisites()
	frappe.db.commit()


def setup_prerequisites():
	ensure_roles()
	group = ensure_neighbour_supplier_group()
	ensure_neighbour_shop_field()
	ensure_hide_online_field()
	from cosmestics.setup.online_setup import setup_online_orders

	setup_online_orders()
	ensure_default_neighbour(group)
	ensure_mpesa_mode_of_payment()
	ensure_mpesa_channel_modes()
	apply_settings_defaults(group)
	# Must run after the settings map the till's buttons onto real modes.
	ensure_mode_of_payment_accounts()
	ensure_pos_profile_payment_methods()
	ensure_pos_settings()
	ensure_partial_payment_allowed()
	ensure_short_account_field()
	ensure_shift_cashier_field()
	ensure_pin_login_fields()
	ensure_quote_conversion_fields()
	ensure_sale_key_field()
	ensure_quote_sourcing_fields()
	ensure_purchase_landed_cost_fields()
	ensure_transfer_approval_fields()
	ensure_material_request_customer_field()
	ensure_one_shift_per_day_default()
	ensure_owner_notice_default()
	ensure_print_formats()
	ensure_notification_defaults()
	ensure_sale_notice_payment_line()
	ensure_app_icon()
	ensure_whatsapp_provider_default()
	# Must run after the field exists, and after `group` is known so a site
	# upgrading from the group-only scheme keeps its existing neighbours.
	backfill_neighbour_shop_flag(group)


def ensure_whatsapp_provider_default():
	"""Name the provider in the settings rather than leaving the box blank.

	A field added to an existing DocType does not get its default written into
	rows that already exist, so a shop that has been running since before the
	backup provider arrived opens POS Settings to an empty dropdown and cannot
	tell which app is carrying its messages. `whatsapp_providers.setting()`
	already reads a blank as Automatic, so this changes nothing about where
	messages go — it only makes the screen say so.
	"""
	# A Single has no table of its own, so `has_column` raises for it; the
	# field list is the only thing to ask.
	if not frappe.get_meta("Cosmestics POS Settings").has_field("whatsapp_provider"):
		return
	if not frappe.db.get_value("Cosmestics POS Settings", None, "whatsapp_provider"):
		frappe.db.set_value(
			"Cosmestics POS Settings", None, "whatsapp_provider", "Automatic"
		)


def ensure_roles():
	"""The app's own roles, so a shop can hand one out without handing out the desk.

	Created here rather than shipped as a fixture for the same reason every
	other structural record in this file is: a fixture is applied once at
	install and a role deleted by accident never comes back, whereas this runs
	on every migrate.

	`desk_access = 0` on all three. They exist to gate screens in the till app,
	not to let a shop assistant into ERPNext — a role that grants desk access is
	a role that puts the whole Purchase Invoice form in front of somebody whose
	entire job is counting cartons.
	"""
	from cosmestics.permissions import APP_ROLES

	for role in APP_ROLES:
		if frappe.db.exists("Role", role):
			continue
		doc = frappe.new_doc("Role")
		doc.role_name = role
		doc.desk_access = 0
		doc.insert(ignore_permissions=True)


def ensure_short_account_field():
	"""Give POS Profile somewhere to say where a till shortfall is charged.

	A Custom Field rather than a setting on this app's own doctype because the
	answer genuinely differs per till: a branch whose staff carry the loss and a
	branch that writes it off are the same shop with two POS Profiles, and one
	company-wide account cannot express that.

	Created here rather than shipped as a fixture so it survives a migrate on a
	site that already has the app — see `after_migrate`.
	"""
	if not frappe.db.exists("DocType", "POS Profile"):
		return

	if frappe.db.exists("Custom Field", {"dt": "POS Profile", "fieldname": "cosmestics_short_account"}):
		return

	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	create_custom_field(
		"POS Profile",
		{
			"fieldname": "cosmestics_short_account",
			"label": "Till Short Account",
			"fieldtype": "Link",
			"options": "Account",
			"insert_after": "write_off_account",
			"description": (
				"Where a shortfall a cashier is named for is charged — usually a "
				"receivable from staff. Anything nobody is named for goes to the "
				"Unattributed Short Account in Cosmetics POS Settings."
			),
		},
	)


def ensure_shift_cashier_field():
	"""Give a till shift somewhere to say who is on it.

	ERPNext's POS Opening Entry names one cashier. A counter with two people
	behind it needs a list, so both POS entries get a `cosmestics_cashiers`
	table — the opening entry to declare the roster, the closing entry to keep a
	record of it on the document a manager actually reads.

	A Custom Field rather than a fork of the doctype, so ERPNext keeps owning its
	own schema and an upgrade cannot silently drop this. Created here rather than
	as a fixture so it survives a migrate on a site that already has the app —
	see `after_migrate`.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	targets = (
		(
			"POS Opening Entry",
			"Everyone selling against this shift. The first row owns it; the rest "
			"settle their sales on the same closing entry.",
		),
		(
			"POS Closing Entry",
			"Who was on the shift being closed. Copied from the opening entry; "
			"editing it here does not change whose sales are settled.",
		),
	)

	for doctype, description in targets:
		if not frappe.db.exists("DocType", doctype):
			continue

		if not frappe.db.exists("Custom Field", {"dt": doctype, "fieldname": "cosmestics_cashiers"}):
			create_custom_field(
				doctype,
				{
					"fieldname": "cosmestics_cashiers",
					"label": "Cashiers",
					"fieldtype": "Table",
					"options": "Cosmestics Shift Cashier",
					"insert_after": "user",
					# Writable after submit: a cashier who joins the counter
					# mid-shift is added to the open shift's roster as they sell —
					# see `shift.join_roster` — and the shift is submitted by then.
					"allow_on_submit": 1,
					"description": description,
				},
			)
		else:
			# Sites that got this field before it was writable after submit. Without
			# the flag nobody can be added to a shift already under way, which is
			# most of what the roster is for.
			frappe.db.set_value(
				"Custom Field",
				{"dt": doctype, "fieldname": "cosmestics_cashiers"},
				"allow_on_submit",
				1,
			)

		hide_single_cashier_field(doctype)


def ensure_quote_conversion_fields():
	"""Record which sale a quotation became.

	ERPNext has nowhere to put this. A quotation is marked Ordered from
	`Quotation Item.ordered_qty`, which only a Sales Order fills in — and this
	till posts Sales Invoices directly, with no order in between. `Sales Invoice
	Item` carries a `sales_order` link and nothing for a quotation, so a quote
	sold at the counter left no trace on itself and stayed Open for ever.

	So the link is stored here. `quotations.mark_converted` writes it and also
	fills `ordered_qty`, so ERPNext's own status rule reaches "Ordered" by
	itself rather than being overwritten with it.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	fields = [
		{
			"fieldname": "cosmestics_converted_invoice",
			"label": "Sold As",
			"fieldtype": "Link",
			"options": "Sales Invoice",
			"insert_after": "status",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
			"description": "The till sale this quotation became.",
		},
		{
			"fieldname": "cosmestics_converted_on",
			"label": "Sold On",
			"fieldtype": "Datetime",
			"insert_after": "cosmestics_converted_invoice",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
		},
	]
	for field in fields:
		if frappe.db.exists("Custom Field", {"dt": "Quotation", "fieldname": field["fieldname"]}):
			continue
		create_custom_field("Quotation", field)


def ensure_sale_key_field():
	"""Where a sale records which basket it came from.

	The till posts a sale, the reply is lost on a weak line, and the cashier is
	told it did not post and handed the basket back — so they press again and
	the shop has two invoices, two stock movements and a payment that never
	arrived. Ten of them in the first 4,500 sales.

	The fix is a key the till generates once per basket. `submit_sale` stamps it
	here, and a second attempt carrying the same key gets the first invoice back
	instead of making another.

	`unique = 1` matters more than the lookup does: two taps landing at the same
	moment both find nothing and both insert, and only the database can break
	that tie. A unique index on a nullable column leaves every existing invoice
	alone, since they all hold NULL.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	if frappe.db.exists("Custom Field", {"dt": "Sales Invoice", "fieldname": "cosmestics_sale_key"}):
		return

	create_custom_field(
		"Sales Invoice",
		{
			"fieldname": "cosmestics_sale_key",
			"label": "Till Basket Key",
			"fieldtype": "Data",
			"insert_after": "is_pos",
			"read_only": 1,
			"unique": 1,
			"no_copy": 1,
			"print_hide": 1,
			"description": "One basket, one key. Stops a retried sale posting twice.",
		},
	)


def ensure_quote_sourcing_fields():
	"""Where a quote remembers what has to be bought from next door.

	A cart line can be part- or wholly sourced from a neighbouring shop. Nothing
	is actually purchased until the sale is submitted — the purchase invoice is
	raised at that moment, from the cart line — so a quote that dropped the
	sourcing left the shop with a promise it could not fill: converting the
	quote weeks later found the shelf empty again and refused the line, with
	the cashier certain they had already arranged the goods.

	Kept on the row rather than in a blob on the parent so the store keeper can
	see, in the Quotation itself, which lines are coming from whom and at what
	cost. `allow_on_submit` because a quote is submitted the moment it is
	raised, and these are written straight after.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	fields = [
		{
			"fieldname": "cosmestics_source_supplier",
			"label": "Buy From",
			"fieldtype": "Link",
			"options": "Supplier",
			"insert_after": "warehouse",
			"allow_on_submit": 1,
			"no_copy": 1,
			"description": "Neighbouring shop this line is to be bought from when the quote becomes a sale.",
		},
		{
			"fieldname": "cosmestics_source_qty",
			"label": "Buy Qty",
			"fieldtype": "Float",
			"insert_after": "cosmestics_source_supplier",
			"allow_on_submit": 1,
			"no_copy": 1,
			"depends_on": "cosmestics_source_supplier",
			"description": "How many to fetch — may exceed the quantity sold when the neighbour only sells a carton.",
		},
		{
			"fieldname": "cosmestics_source_rate",
			"label": "Buy Rate",
			"fieldtype": "Currency",
			"insert_after": "cosmestics_source_qty",
			"allow_on_submit": 1,
			"no_copy": 1,
			"depends_on": "cosmestics_source_supplier",
		},
		{
			"fieldname": "cosmestics_source_paid",
			"label": "Paid On Collection",
			"fieldtype": "Check",
			"insert_after": "cosmestics_source_rate",
			"allow_on_submit": 1,
			"no_copy": 1,
			"depends_on": "cosmestics_source_supplier",
		},
	]
	for field in fields:
		if frappe.db.exists("Custom Field", {"dt": "Quotation Item", "fieldname": field["fieldname"]}):
			continue
		create_custom_field("Quotation Item", field)


def ensure_purchase_landed_cost_fields():
	"""Where a purchase keeps its landing costs until the store confirms it.

	A Landed Cost Voucher can only point at a *submitted* invoice, and a purchase
	here stays a draft until the store keeper counts it. So the charges the
	manager enters are held on the draft and turned into the voucher at the
	moment of confirmation — see `buying._apply_landed_costs`. Hidden: the
	desk has its own Landed Cost Voucher and these would only confuse it.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	fields = [
		{
			"fieldname": "cosmestics_landed_costs",
			"label": "Landing Costs (POS)",
			"fieldtype": "Long Text",
			"insert_after": "remarks",
			"hidden": 1,
			"description": "Charges to spread across the items when the purchase is confirmed.",
		},
		{
			"fieldname": "cosmestics_landed_basis",
			"label": "Spread Landing Costs By",
			"fieldtype": "Select",
			"options": "Qty\nAmount",
			"default": "Qty",
			"insert_after": "cosmestics_landed_costs",
			"hidden": 1,
		},
	]
	for field in fields:
		if frappe.db.exists("Custom Field", {"dt": "Purchase Invoice", "fieldname": field["fieldname"]}):
			continue
		create_custom_field("Purchase Invoice", field)


def ensure_transfer_approval_fields():
	"""Approval state for a request to move stock between stores.

	A transfer request is a claim on another store's shelf, so it waits for the
	store keeper: *Approve* moves the stock, *Reject* stops the request. The
	state is a field of its own rather than a Workflow, because the till raises
	and submits these in one step and a workflow would take that submit away.
	See `stock.approve_transfer`.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	fields = [
		{
			"fieldname": "cosmestics_approval",
			"label": "Approval",
			"fieldtype": "Select",
			"options": "\nPending\nApproved\nRejected",
			"insert_after": "material_request_type",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"in_list_view": 1,
			"in_standard_filter": 1,
			"description": "Transfers wait for the store keeper. Approve moves the stock; reject stops the request.",
		},
		{
			"fieldname": "cosmestics_approved_by",
			"label": "Approved / Rejected By",
			"fieldtype": "Link",
			"options": "User",
			"insert_after": "cosmestics_approval",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
		},
		{
			# Data, not Link: a Link here would stop anyone cancelling the Stock
			# Entry — Frappe refuses to cancel a document a submitted one points at.
			"fieldname": "cosmestics_moved_by",
			"label": "Moved By",
			"fieldtype": "Data",
			"insert_after": "cosmestics_approved_by",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
		},
	]
	# An earlier build made this a Link, which blocked cancelling the Stock Entry.
	old = frappe.db.get_value("Custom Field", {"dt": "Material Request", "fieldname": "cosmestics_stock_entry"})
	if old:
		frappe.delete_doc("Custom Field", old, ignore_permissions=True)

	for field in fields:
		if frappe.db.exists("Custom Field", {"dt": "Material Request", "fieldname": field["fieldname"]}):
			continue
		create_custom_field("Material Request", field)


def ensure_one_shift_per_day_default():
	"""Turn the day rule on for a shop that already had these settings.

	A `default` on a new field only applies to a document that has yet to be
	created, and this is a Single — the row exists on every site that has ever
	opened the settings screen, so the field would land there as 0 and the rule
	the shop asked for would silently be off.

	Written only when nothing has been chosen yet, so a shop that deliberately
	turns it back off keeps that decision through the next migrate.
	"""
	if not frappe.db.exists("DocType", "Cosmestics POS Settings"):
		return
	if not frappe.get_meta("Cosmestics POS Settings").get_field("one_shift_per_day"):
		return

	# A marker rather than "is it still unset". By the time this runs the Single
	# has already been saved by `apply_settings_defaults`, which writes 0 into
	# every untouched Check — so an unanswered question and a deliberate "no" are
	# indistinguishable in the field itself. The marker records that the default
	# was applied once, so a shop that turns the rule back off keeps it off
	# through every later migrate.
	if frappe.db.get_default(SHIFT_RULE_MARKER):
		return

	frappe.db.set_single_value("Cosmestics POS Settings", "one_shift_per_day", 1)
	frappe.db.set_default(SHIFT_RULE_MARKER, "1")


def ensure_owner_notice_default():
	"""Turn the void and closed-quote notices on for a shop that already exists.

	Same reason as `ensure_one_shift_per_day_default`: a `default` on a new
	field never reaches a Single whose row was written before the field existed,
	so the setting lands as 0 and the shop that asked to be told about voids is
	told nothing, with the box on screen showing exactly that and no clue why.

	Marked so a shop that switches it back off keeps that through every later
	migrate.
	"""
	if not frappe.db.exists("DocType", "Cosmestics POS Settings"):
		return
	if not frappe.get_meta("Cosmestics POS Settings").get_field("notify_sale_changes"):
		return
	if frappe.db.get_default(OWNER_NOTICE_MARKER):
		return

	frappe.db.set_single_value("Cosmestics POS Settings", "notify_sale_changes", 1)
	frappe.db.set_default(OWNER_NOTICE_MARKER, "1")


def ensure_material_request_customer_field():
	"""Who a request is being brought in for.

	Material Request already has a `customer` field, and it cannot be used for
	this: ERPNext blanks it on validate unless the type is exactly "Customer
	Provided" — see `validate_material_request_type`. A shop asking another
	branch to send over a shade somebody has asked for is raising a *Material
	Transfer*, so the name typed into that field would be silently discarded on
	save, which is worse than not offering the field at all.

	So the name is kept in a field of this app's own, which nothing else
	rewrites. Optional everywhere: most requests are for the shelf, not a person.
	"""
	if not frappe.db.exists("DocType", "Material Request"):
		return

	if frappe.db.exists("Custom Field", {"dt": "Material Request", "fieldname": "cosmestics_for_customer"}):
		return

	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	create_custom_field(
		"Material Request",
		{
			"fieldname": "cosmestics_for_customer",
			"label": "For Customer",
			"fieldtype": "Link",
			"options": "Customer",
			"insert_after": "customer",
			"allow_on_submit": 1,
			"description": (
				"Who this is being brought in for, on any request type. ERPNext's own "
				"Customer field only survives on a Customer Provided request."
			),
		},
	)


#: Print formats this app owns, as {Print Format name: (doctype, html)}. Built
#: rather than shipped as fixtures so a shop that has edited one keeps their
#: edit — see `ensure_print_formats`.
MATERIAL_REQUEST_FORMAT = "Cosmetics Stock Request"
DELIVERY_LABEL_FORMAT = "Cosmetics Delivery Label"

#: The request, as the shop would have written it on paper.
#:
#: Leads with the items, because the reader is being asked to fetch something
#: and the reference number only matters once they have agreed to. The operator
#: and the customer account sit under the table for the same reason the WhatsApp
#: message puts them there — they answer "who do I give this to", which is a
#: question you only have after deciding to act.
_MATERIAL_REQUEST_HTML = """
<div class="cosmetics-print">
	<h2 style="margin:0 0 2px 0">Stock request</h2>
	<div style="color:#666;font-size:12px;margin-bottom:12px">
		{{ doc.name }} &middot; {{ doc.material_request_type }}
		&middot; {{ frappe.format(doc.transaction_date, {"fieldtype": "Date"}) }}
	</div>

	<table class="table table-bordered" style="width:100%;font-size:13px">
		<thead>
			<tr>
				<th style="width:8%">#</th>
				<th style="width:44%">Item</th>
				<th style="width:14%;text-align:right">Qty</th>
				<th style="width:10%">UOM</th>
				<th style="width:24%">To</th>
			</tr>
		</thead>
		<tbody>
			{% for row in doc.items %}
			<tr>
				<td>{{ loop.index }}</td>
				<td>
					<b>{{ row.item_name or row.item_code }}</b>
					{% if row.item_name and row.item_name != row.item_code %}
					<div style="color:#888;font-size:11px">{{ row.item_code }}</div>
					{% endif %}
				</td>
				<td style="text-align:right">{{ frappe.format(row.qty, {"fieldtype": "Float"}) }}</td>
				<td>{{ row.uom or "" }}</td>
				<td>{{ row.warehouse or "" }}</td>
			</tr>
			{% endfor %}
		</tbody>
	</table>

	<table style="width:100%;font-size:12px;margin-top:12px">
		<tr>
			<td style="width:50%;vertical-align:top">
				<div><b>Requested by:</b> {{ frappe.get_fullname(doc.owner) }}</div>
				{% if doc.get("cosmestics_for_customer") or doc.get("customer") %}
				<div><b>For customer:</b>
					{{ doc.get("cosmestics_for_customer") or doc.get("customer") }}</div>
				{% endif %}
			</td>
			<td style="width:50%;vertical-align:top">
				{% if doc.set_from_warehouse %}
				<div><b>Comes from:</b> {{ doc.set_from_warehouse }}</div>
				{% endif %}
				<div><b>Needed by:</b>
					{{ frappe.format(doc.schedule_date, {"fieldtype": "Date"}) or "as soon as possible" }}</div>
			</td>
		</tr>
	</table>
</div>
"""

#: The slip that gets taped to the carton.
#:
#: Big, and mostly address. It exists to replace somebody writing a name and a
#: phone number on the box in marker pen, so the two things a rider reads at
#: arm's length — where it goes and who to ring — are the two things set in
#: large type. Everything else is a caption.
_DELIVERY_LABEL_HTML = """
<div class="cosmetics-print" style="font-size:14px">
	<table style="width:100%;border-bottom:2px solid #000;padding-bottom:6px">
		<tr>
			<td><h2 style="margin:0">DELIVERY</h2></td>
			<td style="text-align:right">
				<div style="font-size:18px;font-weight:600">{{ doc.name }}</div>
				<div style="color:#666;font-size:12px">
					{{ frappe.format(doc.delivery_date, {"fieldtype": "Date"}) }}
					&middot; {{ doc.status }}
				</div>
			</td>
		</tr>
	</table>

	<div style="margin-top:14px">
		<div style="color:#666;font-size:11px;text-transform:uppercase">Deliver to</div>
		<div style="font-size:22px;font-weight:700">{{ doc.customer_name or doc.customer or "" }}</div>
		<div style="font-size:20px;font-weight:600">{{ doc.contact_phone or "" }}</div>
	</div>

	<div style="margin-top:12px">
		<div style="color:#666;font-size:11px;text-transform:uppercase">Address</div>
		<div style="font-size:18px;line-height:1.35">{{ doc.address or "" }}</div>
		{% if doc.landmark %}
		<div style="font-size:16px">{{ doc.landmark }}</div>
		{% endif %}
		{% if doc.map_location %}
		<div style="font-size:12px;color:#666">Pin: {{ doc.map_location }}</div>
		{% endif %}
	</div>

	{% if doc.delivery_instructions %}
	<div style="margin-top:12px;border:2px solid #000;padding:8px">
		<div style="color:#666;font-size:11px;text-transform:uppercase">Handling</div>
		<div style="font-size:17px;font-weight:600">{{ doc.delivery_instructions }}</div>
	</div>
	{% endif %}

	<table style="width:100%;margin-top:14px;font-size:13px;border-top:1px solid #999;padding-top:8px">
		<tr>
			<td style="vertical-align:top">
				<div style="color:#666;font-size:11px;text-transform:uppercase">Rider</div>
				<div style="font-weight:600">{{ doc.rider_name or doc.rider or "" }}</div>
				<div>{{ doc.rider_phone or "" }}</div>
				{% if doc.courier %}<div>{{ doc.courier }}</div>{% endif %}
				{% if doc.vehicle %}<div>{{ doc.vehicle }}</div>{% endif %}
			</td>
			<td style="vertical-align:top;text-align:right">
				<div style="color:#666;font-size:11px;text-transform:uppercase">Order</div>
				<div>{{ doc.sales_invoice or "" }}</div>
				<div style="font-weight:600">
					{{ frappe.format(doc.amount, {"fieldtype": "Currency"}) }}
				</div>
			</td>
		</tr>
	</table>

	<div style="margin-top:22px;border-top:1px dashed #999;padding-top:8px;font-size:12px">
		Received by ______________________________
		&nbsp;&nbsp; Date __________________
	</div>
</div>
"""


def ensure_print_formats():
	"""The two documents this app hands to a person on paper.

	Created once and then left alone. A shop that has adjusted the wording or
	the layout of its own delivery label has done so deliberately, and an app
	that overwrites that on every migrate is an app whose print formats nobody
	can customise. Only a format this app created and that nobody has since
	touched is refreshed — and even that is judged by existence, not by diffing
	HTML, because a whitespace change is not a reason to reset somebody's work.
	"""
	formats = [
		(MATERIAL_REQUEST_FORMAT, "Material Request", _MATERIAL_REQUEST_HTML),
		(DELIVERY_LABEL_FORMAT, "Cosmestics Delivery", _DELIVERY_LABEL_HTML),
	]

	for name, doctype, html in formats:
		if not frappe.db.exists("DocType", doctype):
			continue
		if frappe.db.exists("Print Format", name):
			continue

		frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": name,
				"doc_type": doctype,
				"module": "Cosmestics",
				"print_format_type": "Jinja",
				# Not standard: a standard format is read from a file on disk and
				# cannot be edited in the desk, which is the opposite of what a
				# shop needs from a delivery label.
				"standard": "No",
				"custom_format": 1,
				"disabled": 0,
				"html": html.strip(),
			}
		).insert(ignore_permissions=True)


def ensure_notification_defaults():
	"""Point the notifications at something sensible on a fresh install.

	Only ever fills blanks. Every field here is one a shop is expected to change
	— which print format, which manager — and a migrate that resets them would
	silently redirect a shop's messages back to whatever this file says.
	"""
	settings = frappe.get_single("Cosmestics POS Settings")
	changed = False

	defaults = {
		"material_request_print_format": (
			MATERIAL_REQUEST_FORMAT if frappe.db.exists("Print Format", MATERIAL_REQUEST_FORMAT) else None
		),
		"delivery_print_format": (
			DELIVERY_LABEL_FORMAT if frappe.db.exists("Print Format", DELIVERY_LABEL_FORMAT) else None
		),
	}

	for field, value in defaults.items():
		if value and settings.meta.has_field(field) and not settings.get(field):
			settings.set(field, value)
			changed = True

	if changed:
		settings.save(ignore_permissions=True)


#: What the shop's "New Sale" template used for the payment line. It names only
#: the first payment row, so a split sale was announced as whichever tender
#: happened to be entered first.
FIRST_PAYMENT_ONLY = r"\{\{\s*doc\.payments\[0\]\.mode_of_payment\s*\}\}"


def ensure_sale_notice_payment_line():
	"""Point Sales Invoice notifications at every tender, not just the first.

	Rewrites exactly `{{ doc.payments[0].mode_of_payment }}` to
	`{{ payment_summary(doc) }}` and nothing else in the template, so the shop's
	own wording is kept. Idempotent — once replaced there is nothing to match.
	"""
	import re

	for row in frappe.get_all(
		"Notification", filters={"document_type": "Sales Invoice"}, fields=["name", "message"]
	):
		message = row.message or ""
		updated = re.sub(FIRST_PAYMENT_ONLY, "{{ payment_summary(doc) }}", message)
		if updated != message:
			frappe.db.set_value("Notification", row.name, "message", updated, update_modified=False)
			frappe.clear_document_cache("Notification", row.name)


def ensure_app_icon():
	"""Keep the desk's app icon pointing where `add_to_apps_screen` says.

	The icon on the desk is a **Desktop Icon row**, written once when the app is
	installed. The hook only seeds it — editing the hook afterwards changes what a
	*fresh* install gets and leaves every existing site clicking through to the
	old destination, with nothing on screen to suggest why.

	That is exactly what happened here: the tile kept opening the till long after
	the hook said dashboard, and the title stayed on a name the app no longer
	used. So the row is reconciled against the hook on every migrate.

	Only the fields the hook owns are touched. Anything a shop has changed itself
	— where the icon sits, whether it is hidden — is left alone.
	"""
	if not frappe.db.exists("DocType", "Desktop Icon"):
		return

	entries = frappe.get_hooks("add_to_apps_screen", app_name="cosmestics") or []
	if not entries:
		return
	wanted = entries[0]

	title = wanted.get("title")

	for name in frappe.get_all("Desktop Icon", filters={"app": "cosmestics"}, pluck="name"):
		# Desktop Icon is `autoname: field:label`, so the label *is* the primary
		# key. Assigning it and saving looks like it works and silently reverts —
		# the only way to retitle one is to rename the document.
		if title and name != title and not frappe.db.exists("Desktop Icon", title):
			frappe.rename_doc("Desktop Icon", name, title, force=True)
			name = title

		icon = frappe.get_doc("Desktop Icon", name)
		changed = False
		for field, value in (("link", wanted.get("route")), ("logo_url", wanted.get("logo"))):
			if value and icon.get(field) != value:
				icon.set(field, value)
				changed = True
		if changed:
			icon.save(ignore_permissions=True)

	# The desk reads icons from a cache keyed per user, not from the table.
	from frappe.desk.doctype.desktop_icon.desktop_icon import clear_desktop_icons_cache

	frappe.cache.delete_key("desktop_icons")
	frappe.cache.delete_key("bootinfo")
	clear_desktop_icons_cache()


def ensure_pin_login_fields():
	"""Let a cashier be given a four-digit PIN for the till.

	Three fields, and the split matters. `cosmestics_pin` is only ever typed
	into — `cosmestics.api.pin.hash_user_pin` hashes it and blanks it before the
	document is saved, so the digits are never written anywhere. The hash lives
	in its own read-only field, and the checkbox is a separate deliberate act:
	setting a PIN and permitting its use are two decisions, and a shop should be
	able to revoke the second without destroying the first.
	"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	fields = [
		{
			"fieldname": "cosmestics_pin_section",
			"label": "Till PIN",
			"fieldtype": "Section Break",
			"insert_after": "username",
			"collapsible": 1,
		},
		{
			"fieldname": "cosmestics_pin_login",
			"label": "Allow PIN sign-in at the till",
			"fieldtype": "Check",
			"insert_after": "cosmestics_pin_section",
			"description": (
				"Lets this person sign in at the POS with their PIN instead of a "
				"password. Signs them in as themselves — it grants nothing extra."
			),
		},
		{
			"fieldname": "cosmestics_pin",
			"label": "PIN (4 digits)",
			"fieldtype": "Password",
			"insert_after": "cosmestics_pin_login",
			"depends_on": "eval:doc.cosmestics_pin_login",
			"description": (
				"Type four digits and save. The PIN is hashed immediately and cannot "
				"be read back — to change it, type a new one."
			),
		},
		{
			"fieldname": "cosmestics_pin_hash",
			"label": "PIN Hash",
			"fieldtype": "Data",
			"insert_after": "cosmestics_pin",
			"hidden": 1,
			"read_only": 1,
			"no_copy": 1,
			# Never a search key, never in a report, never exported by accident.
			"print_hide": 1,
		},
	]

	for field in fields:
		if frappe.db.exists("Custom Field", {"dt": "User", "fieldname": field["fieldname"]}):
			continue
		create_custom_field("User", field)


def hide_single_cashier_field(doctype: str):
	"""Take ERPNext's one-cashier field off the form.

	It cannot be deleted — `user` is `reqd`, and the closing entry, the
	cancellation guard and every standard POS report read it. But leaving it
	beside the Cashiers table puts two controls on screen asking the same
	question, with nothing saying which one decides. That is a worse form than
	either control alone.

	So it is hidden and derived: the table is what a person fills in, and
	`before_validate` on the entry keeps `user` equal to the first row (see
	`cosmestics.overrides.pos_opening_entry`). The value is still there, still
	correct, and still exactly what ERPNext expects to find.

	A Property Setter rather than an edit to the DocType, so ERPNext keeps owning
	its own schema and this is one row to delete if the shop ever wants the field
	back.
	"""
	frappe.make_property_setter(
		{
			"doctype": doctype,
			"fieldname": "user",
			"property": "hidden",
			"value": 1,
			"property_type": "Check",
		},
		is_system_generated=True,
		validate_fields_for_doctype=False,
	)


def ensure_hide_online_field():
	"""Let the shop keep an item off the public catalog at /shop.

	Opt-out rather than opt-in: a shop with two thousand items is not going to
	tick two thousand boxes, and an online shop that starts empty is not one.
	Hidden items stay sellable at the till — this is only about the website.
	"""
	if not frappe.db.exists("DocType", "Item"):
		return

	if frappe.db.exists("Custom Field", {"dt": "Item", "fieldname": "cosmestics_hide_online"}):
		return

	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	create_custom_field(
		"Item",
		{
			"fieldname": "cosmestics_hide_online",
			"label": "Hide from Online Shop",
			"fieldtype": "Check",
			"insert_after": "is_sales_item",
			"description": "Keep this item off the public shop at /shop. It can still be sold at the till.",
		},
	)


def ensure_neighbour_shop_field():
	"""Give Supplier its own way to say "this is a shop we buy from mid-sale".

	A Custom Field rather than the Supplier Group, which is what this used to
	be inferred from: a shop's group is its own real classification (a
	wholesaler is still a wholesaler), and forcing every neighbour into one
	particular group to make it discoverable at the till overwrote whatever
	that classification should have been. This is independent of it — a
	neighbour can carry any group, or none.

	Created here rather than shipped as a fixture so it survives a migrate on
	a site that already has the app — see `after_migrate`.
	"""
	if not frappe.db.exists("DocType", "Supplier"):
		return

	if frappe.db.exists("Custom Field", {"dt": "Supplier", "fieldname": "cosmestics_is_neighbour_shop"}):
		return

	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	create_custom_field(
		"Supplier",
		{
			"fieldname": "cosmestics_is_neighbour_shop",
			"label": "Neighbour Shop",
			"fieldtype": "Check",
			"insert_after": "supplier_group",
			"description": (
				"Offered as a source when a cashier runs out of stock mid-sale. "
				"Independent of Supplier Group — check this regardless of what "
				"group the shop is otherwise classified under."
			),
		},
	)


def backfill_neighbour_shop_flag(group: str | None):
	"""One-time migration for a site upgrading from the group-only scheme.

	Every existing supplier in the (now legacy) neighbour group is flagged,
	once, so switching the till's own lookups over to the new field does not
	silently drop shops that were already working. Idempotent: only ever sets
	the flag, never clears it, so a shop that unchecked it on purpose stays
	unchecked on the next migrate.
	"""
	if not group or not frappe.db.exists("DocType", "Supplier"):
		return
	if not frappe.db.has_column("Supplier", "cosmestics_is_neighbour_shop"):
		return

	frappe.db.set_value(
		"Supplier",
		{"supplier_group": group, "cosmestics_is_neighbour_shop": 0},
		"cosmestics_is_neighbour_shop",
		1,
	)


def ensure_pos_settings():
	"""Keep POS Settings on Sales Invoice.

	ERPNext's `validate_created_using_pos` hard-throws "Transactions using Sales
	Invoice in POS are disabled" when this is set to POS Invoice — which would
	break every sale this app makes, since it posts Sales Invoices by design.
	"""
	if not frappe.db.exists("DocType", "POS Settings"):
		return

	if frappe.db.get_single_value("POS Settings", "invoice_type") != "Sales Invoice":
		frappe.db.set_single_value("POS Settings", "invoice_type", "Sales Invoice")


def ensure_partial_payment_allowed():
	"""Let the till take part-payments.

	Without this ERPNext raises PartialPaymentValidationError on any sale where
	paid_amount is under the total. The balance still lands on the customer's
	account as outstanding, so nothing is written off.
	"""
	if not frappe.db.exists("DocType", "POS Profile"):
		return

	for name in frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name"):
		if not frappe.db.get_value("POS Profile", name, "allow_partial_payment"):
			frappe.db.set_value("POS Profile", name, "allow_partial_payment", 1)


def ensure_mode_of_payment_accounts():
	"""Give every till payment mode a company account.

	POS Opening Entry refuses to save if any mode in its opening balances lacks
	a Mode of Payment Account for the company, so a shift cannot be started
	otherwise. ERPNext ships Cash and Credit Card with no account mapped on a
	fresh company, which is exactly the case that breaks.
	"""
	if not frappe.db.exists("DocType", "Mode of Payment"):
		return

	company = frappe.defaults.get_global_default("company")
	if not company:
		return

	settings = frappe.get_single("Cosmestics POS Settings")
	fields = ["mode_cash", "mode_mpesa", "mode_card", *[f for f, _label in MPESA_CHANNELS]]
	modes = {settings.get(f) for f in fields if settings.get(f)}

	for mode in modes:
		_ensure_mode_account(mode, company)


def _ensure_mode_account(mode: str, company: str):
	existing = frappe.db.get_value(
		"Mode of Payment Account", {"parent": mode, "company": company}, "default_account"
	)
	if existing:
		return

	account = _account_for_mode(mode, company)
	if not account:
		return

	doc = frappe.get_doc("Mode of Payment", mode)
	doc.append("accounts", {"company": company, "default_account": account})
	doc.save(ignore_permissions=True)


def _account_for_mode(mode: str, company: str) -> str | None:
	"""Route by mode type. Card settlements land in a bank account, not the
	drawer, so mapping everything to cash would misstate both."""
	mode_type = frappe.db.get_value("Mode of Payment", mode, "type")
	cash = frappe.db.get_value("Company", company, "default_cash_account")
	bank = frappe.db.get_value("Company", company, "default_bank_account")

	if mode_type == "Cash":
		return cash or bank
	return bank or cash


def ensure_mpesa_mode_of_payment() -> str | None:
	"""ERPNext ships Cash, Credit Card, Cheque, Wire Transfer and Bank Draft, but
	no M-Pesa — which is how most Kenyan retail actually gets paid.

	Type is "Bank", not "Cash": that is accurate for mobile money, and it also
	stops ERPNext offering change on an M-Pesa payment (change is only computed
	for Cash-type rows).
	"""
	if not frappe.db.exists("DocType", "Mode of Payment"):
		return None

	if frappe.db.exists("Mode of Payment", MPESA_MODE):
		return MPESA_MODE

	doc = frappe.new_doc("Mode of Payment")
	doc.mode_of_payment = MPESA_MODE
	doc.type = "Bank"
	doc.enabled = 1
	doc.insert(ignore_permissions=True)
	# The company account is mapped by ensure_mode_of_payment_accounts(), which
	# handles every till mode uniformly rather than special-casing this one.
	return doc.name


def ensure_mpesa_channel_modes() -> list:
	"""Create a Mode of Payment per M-Pesa channel.

	All "Bank" type, like the generic M-Pesa mode: that is accurate for mobile
	money and it stops ERPNext offering change on them, since change is only
	computed for Cash-type rows.

	Withdraw is the odd one — an agent withdrawal hands physical cash across the
	counter — but it is still money moving through the M-Pesa float rather than
	through the drawer's own takings, so it is tracked with the other two and
	against its own account.
	"""
	if not frappe.db.exists("DocType", "Mode of Payment"):
		return []

	created = []
	for _field, label in MPESA_CHANNELS:
		if frappe.db.exists("Mode of Payment", label):
			continue
		doc = frappe.new_doc("Mode of Payment")
		doc.mode_of_payment = label
		doc.type = "Bank"
		doc.enabled = 1
		doc.insert(ignore_permissions=True)
		created.append(doc.name)

	return created


def ensure_pos_profile_payment_methods():
	"""Offer every till mode on the POS Profile.

	The opening-float screen is seeded from the profile's payment methods, so a
	channel missing here is a channel the cashier is never asked to count — and
	its takings then land in the closing entry as an unexplained difference.
	"""
	if not frappe.db.exists("DocType", "POS Payment Method"):
		return

	settings = frappe.get_single("Cosmestics POS Settings")
	fields = ["mode_cash", "mode_mpesa", "mode_card", *[f for f, _label in MPESA_CHANNELS]]
	wanted = [settings.get(f) for f in fields if settings.get(f)]
	if not wanted:
		return

	for name in frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name"):
		profile = frappe.get_doc("POS Profile", name)
		existing = {row.mode_of_payment for row in profile.payments}
		missing = [m for m in wanted if m not in existing]
		if not missing:
			continue

		for mode in missing:
			profile.append("payments", {"mode_of_payment": mode, "default": 0})

		# A profile with no default payment refuses to save, and one of ours may
		# be the first row it has ever had.
		if not any(row.default for row in profile.payments):
			profile.payments[0].default = 1

		profile.save(ignore_permissions=True)


def ensure_neighbour_supplier_group() -> str | None:
	"""Create the Supplier Group that neighbouring shops belong to.

	Returns the group name, or None when ERPNext is absent (the Link field then
	simply stays empty rather than blowing up the install).
	"""
	if not frappe.db.exists("DocType", "Supplier Group"):
		return None

	if frappe.db.exists("Supplier Group", NEIGHBOUR_GROUP):
		return NEIGHBOUR_GROUP

	parent = _supplier_group_root()

	doc = frappe.new_doc("Supplier Group")
	doc.supplier_group_name = NEIGHBOUR_GROUP
	if parent:
		doc.parent_supplier_group = parent
	doc.is_group = 0
	doc.insert(ignore_permissions=True)

	return doc.name


def ensure_default_neighbour(group: str | None) -> str | None:
	"""One real Supplier to attribute a mid-sale purchase to.

	The group on its own is not enough. A cashier who is out of stock with a
	customer waiting has to pick *a supplier* — and if none exists, the purchase
	is refused and the sale cannot complete. That is the worst possible moment to
	discover a setup gap, so a generic shop is created up front and can be
	renamed, or ignored once real neighbours are added.
	"""
	if not group or not frappe.db.exists("DocType", "Supplier"):
		return None

	if frappe.db.exists("Supplier", DEFAULT_NEIGHBOUR):
		return DEFAULT_NEIGHBOUR

	# Only seed when there is genuinely no neighbour yet: a shop that has
	# already added its real ones does not want a placeholder beside them.
	if frappe.db.count("Supplier", {"cosmestics_is_neighbour_shop": 1, "disabled": 0}):
		return None

	doc = frappe.new_doc("Supplier")
	doc.supplier_name = DEFAULT_NEIGHBOUR
	doc.supplier_group = group
	doc.supplier_type = "Company"
	if frappe.db.has_column("Supplier", "cosmestics_is_neighbour_shop"):
		doc.cosmestics_is_neighbour_shop = 1
	doc.insert(ignore_permissions=True)
	return doc.name


def _supplier_group_root() -> str | None:
	"""Find the tree root by structure, not by name.

	Two traps here, both verified against a live site:

	1. The root's name is translated ("All Supplier Groups"), and for Warehouse
	   it is company-suffixed ("All Warehouses - A"), so matching on the name is
	   unreliable.
	2. The parent field is NULL on some trees and '' on others. A filter of
	   `("in", ("", None))` silently misses the NULL case, because SQL `IN`
	   never matches NULL. `("is", "not set")` compiles to `IFNULL(f,'')=''`
	   and catches both.
	"""
	return frappe.db.get_value(
		"Supplier Group",
		{"is_group": 1, "parent_supplier_group": ("is", "not set")},
		"name",
	)


def apply_settings_defaults(group: str | None):
	"""Fill in POS settings that could not be expressed as field defaults.

	`neighbour_supplier_group` is a Link, and a Link default naming a record
	that does not exist yet fails validation on every save — which is exactly
	the LinkValidationError this function exists to prevent.
	"""
	settings = frappe.get_single("Cosmestics POS Settings")
	dirty = False

	if group and not settings.neighbour_supplier_group:
		settings.neighbour_supplier_group = group
		dirty = True

	# Also self-heals: an earlier build could store a Transit warehouse here, and
	# selling out of goods-in-transit is silently wrong rather than loudly wrong.
	if not settings.default_source_warehouse or not _is_sellable_warehouse(
		settings.default_source_warehouse, None
	):
		warehouse = _default_warehouse()
		if warehouse:
			settings.default_source_warehouse = warehouse
			dirty = True

	# Map the till's buttons onto real Modes of Payment. Configurable rather than
	# hardcoded so a shop can point "Card" at its own acquirer, or aim a channel
	# at an account it already reconciles against.
	for field, mode in (
		("mode_cash", "Cash"),
		("mode_mpesa", MPESA_MODE),
		("mode_card", "Credit Card"),
		*MPESA_CHANNELS,
	):
		if not settings.get(field) and frappe.db.exists("Mode of Payment", mode):
			settings.set(field, mode)
			dirty = True

	if not settings.selling_price_list:
		price_list = frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name")
		if price_list:
			settings.selling_price_list = price_list
			dirty = True

	if dirty:
		settings.save(ignore_permissions=True)


def _default_warehouse() -> str | None:
	"""Pick a warehouse the till can actually sell out of.

	Naively taking the first non-group warehouse picks "Goods In Transit" on a
	standard ERPNext chart (verified on a live site) — stock the shop does not
	physically have. Prefer the configured stock default, then a normal storage
	warehouse, and never a Transit one.
	"""
	if not frappe.db.exists("DocType", "Warehouse"):
		return None

	company = frappe.defaults.get_global_default("company")

	# Asked for only when the field is really there. ERPNext dropped
	# `default_warehouse` from Stock Settings after v16.50, and reading a field a
	# Single does not have throws rather than returning nothing — so on a newer
	# ERPNext this raised during install and migrate instead of falling through
	# to the search below, which finds a perfectly good warehouse by itself.
	configured = None
	if frappe.get_meta("Stock Settings").has_field("default_warehouse"):
		configured = frappe.db.get_single_value("Stock Settings", "default_warehouse")
	if configured and _is_sellable_warehouse(configured, company):
		return configured

	# Then this shop's own answer, before guessing at one.
	#
	# When ERPNext removed `default_warehouse` it took the stored value with it,
	# so a site that had been configured for months came back with nothing and
	# fell through to the name-matching below — which picks "Stores" on a shop
	# that sells off "Shop Floor" and holds no stock in Stores at all. Both of
	# these are the shop saying, in its own records, which warehouse it sells
	# from; neither is a guess.
	for doctype, field in (
		("Cosmestics POS Settings", "default_source_warehouse"),
		("POS Profile", "warehouse"),
	):
		if not frappe.db.exists("DocType", doctype):
			continue
		if doctype == "POS Profile":
			found = frappe.db.get_value(
				"POS Profile", {"disabled": 0, **({"company": company} if company else {})}, "warehouse"
			)
		else:
			found = frappe.db.get_single_value(doctype, field)
		if found and _is_sellable_warehouse(found, company):
			return found

	filters = {"is_group": 0, "disabled": 0}
	if company:
		filters["company"] = company

	# Transit is excluded in Python, not SQL. `warehouse_type != 'Transit'` as a
	# filter drops every row where the type is NULL — which is most of them —
	# because a NULL comparison is NULL, not true. Same trap as the tree roots.
	candidates = [
		w
		for w in frappe.get_all(
			"Warehouse", filters=filters, fields=["name", "warehouse_name", "warehouse_type"]
		)
		if w.warehouse_type != "Transit"
	]
	if not candidates:
		return None

	# "Stores" is ERPNext's conventional on-hand warehouse.
	for w in candidates:
		if w.warehouse_name == "Stores":
			return w.name

	return candidates[0].name


def _is_sellable_warehouse(name, company) -> bool:
	row = frappe.db.get_value(
		"Warehouse", name, ["is_group", "disabled", "warehouse_type", "company"], as_dict=True
	)
	if not row or row.is_group or row.disabled or row.warehouse_type == "Transit":
		return False
	return not company or row.company == company
