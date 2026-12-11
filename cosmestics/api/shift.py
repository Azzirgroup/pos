"""Opening and closing a till shift.

Uses ERPNext's own POS Opening Entry / POS Closing Entry rather than a custom
doctype, so the shift shows up in standard reports and the accounting team sees
what they expect.

This works with `is_pos=1` Sales Invoices because ERPNext's `get_invoices`
always queries Sales Invoice (POS Invoice is only added when POS Settings says
so). The catch is `build_invoice_query`, which filters on `owner`, `is_pos`,
*and* `pos_profile` — so every invoice the till writes must carry the profile of
the shift it belongs to, or the closing entry will find nothing.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime, nowdate


@frappe.whitelist()
def get_profiles():
	"""POS Profiles this user is allowed to open a shift on.

	Falls back to every enabled profile for the company when no explicit user
	mapping exists — a one-till shop should not have to configure that.
	"""
	user = frappe.session.user
	company = frappe.defaults.get_user_default("Company")

	allowed = frappe.get_all(
		"POS Profile User", filters={"user": user, "parenttype": "POS Profile"}, pluck="parent"
	)

	filters = {"disabled": 0}
	if company:
		filters["company"] = company
	if allowed:
		filters["name"] = ("in", allowed)

	profiles = frappe.get_all("POS Profile", filters=filters, fields=["name", "company"])

	# Every tender each till accepts, so the opening screen collects a float for
	# the same list the closing screen will ask the cashier to count. They used
	# to disagree: opening offered three hard-coded modes, closing offered
	# whatever the profile actually accepts — so a float counted into M-Pesa
	# Paybill at eight in the morning had nowhere to be declared, and the till
	# closed short by exactly that amount with no explanation on the screen.
	for profile in profiles:
		profile["modes"] = _profile_modes(profile["name"])

	return profiles


def _profile_modes(pos_profile: str) -> list:
	"""The modes a till accepts, in the order the profile lists them.

	Deduplicated for the same reason `_till_modes` is: on a shop that has not
	split the M-Pesa channels they all resolve to the generic mode, and asking a
	cashier to count one drawer three times is worse than not asking.
	"""
	return [b["mode_of_payment"] for b in _default_balances(pos_profile)]


def _user_profiles() -> list:
	"""POS Profiles this user can transact against.

	A profile that lists users is a profile the shop has made a decision about,
	so membership is required. One that lists nobody is open to anyone at the
	company — a one-till shop should not have to configure that.

	The test is deliberately *per profile*, not per user. It used to be "does
	this user have any POS Profile User rows anywhere" — which meant a user with
	no rows at all fell through to every enabled profile on the site, including
	tills whose cashiers had been listed precisely to keep other people off them.
	A new employee therefore got access to every counter, and the more carefully
	a shop configured its tills the more wrong the answer became.
	"""
	user = frappe.session.user
	company = frappe.defaults.get_user_default("Company")

	filters = {"disabled": 0}
	if company:
		filters["company"] = company
	profiles = frappe.get_all("POS Profile", filters=filters, pluck="name")
	if not profiles:
		return []

	# One query for every profile's user list, rather than one per profile.
	listed = {}
	for row in frappe.get_all(
		"POS Profile User",
		filters={"parent": ("in", profiles), "parenttype": "POS Profile"},
		fields=["parent", "user"],
		limit_page_length=0,
	):
		listed.setdefault(row.parent, set()).add(row.user)

	return [p for p in profiles if user in listed.get(p, set()) or p not in listed]


def _shared_open_shift():
	"""The open shift this user may transact against, opened by somebody else.

	ERPNext allows only one open `POS Opening Entry` per profile at a time
	(`check_open_pos_exists`), regardless of who opened it. So a counter has
	exactly one open shift, belonging to whichever cashier started it, and
	everyone else has to sell against that same one rather than being locked out
	until it closes.

	Who "everyone else" is has two answers, in order:

	1. **The shift's own roster** (`cosmestics_cashiers`), when it has one. That
	   is the shop stating who is on this counter today, which is a different and
	   better answer than what the profile happens to permit in general — a
	   cashier allowed on a till is not the same as a cashier working it.
	2. **The POS Profile**, when the shift names nobody. Shifts opened before the
	   roster existed have no rows, and they must keep working exactly as they
	   did.
	"""
	profiles = _user_profiles()
	if not profiles:
		return None

	name = frappe.db.get_value(
		"POS Opening Entry",
		{"pos_profile": ("in", profiles), "docstatus": 1, "status": "Open"},
		"name",
	)
	if not name:
		return None

	# The roster does not lock anybody out.
	#
	# It used to: a shift naming its cashiers refused everyone else, so the
	# second person on the counter could neither sell nor open a shift of their
	# own — the till simply told them the drawer was taken. That is the opposite
	# of what a shared shift is for, and it made the roster a worse version of
	# the profile's own list rather than an addition to it.
	#
	# Permission still comes from the POS Profile above (`_user_profiles`), which
	# is the shop's actual statement about who may work this till. The roster
	# records who *did* — see `join_roster`, which adds a cashier the first time
	# they ring something up, so the closing entry names everyone who sold.
	return name


def join_roster(shift_name: str, user: str | None = None) -> bool:
	"""Put a cashier on an open shift's roster, if they are not on it already.

	Called when somebody actually sells against a shift somebody else opened.
	The shift is submitted by then, so the row is written directly rather than
	through a save — `cosmestics_cashiers` is `allow_on_submit`, and re-saving a
	submitted POS Opening Entry to append one name would re-run every validation
	on a document nobody is otherwise touching.

	Never raises. Failing to record who was on the counter is a worse record, not
	a reason to refuse a sale that has already been paid for.
	"""
	user = user or frappe.session.user
	try:
		from cosmestics.overrides.shift_roster import ROSTER_FIELD

		existing = frappe.get_all(
			"Cosmestics Shift Cashier",
			filters={"parent": shift_name, "parenttype": "POS Opening Entry", "parentfield": ROSTER_FIELD},
			pluck="user",
		)
		if user in existing:
			return False

		row = frappe.get_doc(
			{
				"doctype": "Cosmestics Shift Cashier",
				"parent": shift_name,
				"parenttype": "POS Opening Entry",
				"parentfield": ROSTER_FIELD,
				"user": user,
				"idx": len(existing) + 1,
			}
		)
		row.flags.ignore_permissions = True
		row.insert(ignore_permissions=True)
		return True
	except Exception:
		frappe.log_error(
			f"Could not add {user} to the roster of {shift_name}: {frappe.get_traceback()}",
			"Cosmetics POS",
		)
		return False


@frappe.whitelist()
def get_open_shift():
	"""The shift this user is transacting against, with its opening floats.

	Their own, if they started one. Otherwise the shift they share with
	someone else on the same POS Profile (see `_shared_open_shift`). None if
	neither.
	"""
	name = (
		frappe.db.get_value(
			"POS Opening Entry",
			{"user": frappe.session.user, "docstatus": 1, "status": "Open"},
			"name",
		)
		or _shared_open_shift()
	)
	if not name:
		return None

	from cosmestics.overrides.shift_roster import roster_users

	doc = frappe.get_doc("POS Opening Entry", name)
	cashiers = sorted(roster_users(doc))
	return {
		"name": doc.name,
		"pos_profile": doc.pos_profile,
		"company": doc.company,
		"user": doc.user,
		# Everyone on the counter, opener included, so the till can say who it is
		# reconciling for rather than naming only whoever unlocked the drawer.
		"cashiers": cashiers,
		# So the till can say whose shift it is when it is not the viewer's own.
		"shared": doc.user != frappe.session.user,
		"period_start_date": str(doc.period_start_date),
		# ERPNext refuses to post an `is_pos` invoice against an opening entry
		# from an earlier day — `validate_pos_opening_entry` throws "Outdated POS
		# Opening Entry". Reported here so the till can say so before a sale is
		# attempted: found at checkout, it fails *after* the customer has paid,
		# with a message that does not name the fix.
		"outdated": getdate(doc.period_start_date) < getdate(nowdate()),
		"balances": [
			{"mode_of_payment": b.mode_of_payment, "opening_amount": flt(b.opening_amount)}
			for b in doc.balance_details
		],
	}


def _shift_on_till(pos_profile: str):
	"""Any open shift on this counter, ignoring who may see it.

	Deliberately unfiltered by roster or permission: this answers "is the drawer
	already open", which is a fact about the till and not about the person
	asking. `_shared_open_shift` answers the different question of which shift
	somebody may *sell* against, and must keep hiding shifts they are not on.
	"""
	return frappe.db.get_value(
		"POS Opening Entry",
		{"pos_profile": pos_profile, "docstatus": 1, "status": "Open"},
		["name", "user", "period_start_date"],
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def open_shift(
	pos_profile: str,
	balances: list | str | None = None,
	cashiers: list | str | None = None,
):
	"""Start a shift with the cash float already in the drawer.

	`cashiers` is everyone else working this counter — the person opening it is
	always on the shift and never needs listing. Their sales settle on this
	shift's closing entry; see `cosmestics.overrides.pos_closing_entry` for what
	that takes.
	"""
	if isinstance(balances, str):
		balances = frappe.parse_json(balances)
	if isinstance(cashiers, str):
		cashiers = frappe.parse_json(cashiers)

	# Whatever is open on this counter, whether or not this cashier is allowed to
	# see it. `get_open_shift` deliberately hides a shift the viewer is not
	# rostered on, which left them looking at an empty till, pressing Open, and
	# being told by ERPNext to "cancel the existing POS Opening Entry" — advice
	# that destroys somebody else's shift and its takings with it. A shop that
	# follows it, or that cancels and reopens to get selling again, ends the day
	# with two closing entries covering one drawer. See `_shift_on_till`.
	on_till = _shift_on_till(pos_profile)

	existing = get_open_shift()
	if existing and existing.get("shared"):
		frappe.throw(
			_(
				"{0} already has an open shift ({1}), started by {2}. Sell against that "
				"shift instead of opening a new one."
			).format(existing["pos_profile"], existing["name"], existing.get("user"))
		)
	if existing:
		frappe.throw(
			_("You already have an open shift ({0}). Close it before starting another.").format(
				existing["name"]
			)
		)

	if on_till:
		frappe.throw(
			_(
				"{0} already has an open shift ({1}), opened by {2} at {3}. A till has one "
				"shift at a time so the drawer reconciles once — ask to be added to that "
				"shift, or close it first. Do not cancel it: its sales would be left with "
				"nothing to settle against."
			).format(
				pos_profile,
				on_till["name"],
				on_till["user"],
				frappe.utils.format_datetime(on_till["period_start_date"], "d MMM, HH:mm"),
			)
		)

	company = frappe.db.get_value("POS Profile", pos_profile, "company")
	if not company:
		frappe.throw(_("{0} is not a valid POS Profile").format(pos_profile))

	doc = frappe.new_doc("POS Opening Entry")
	doc.pos_profile = pos_profile
	doc.company = company
	doc.user = frappe.session.user
	doc.period_start_date = now_datetime()
	doc.posting_date = nowdate()

	_set_roster(doc, cashiers, pos_profile)

	for row in balances or _default_balances(pos_profile):
		doc.append(
			"balance_details",
			{
				"mode_of_payment": row["mode_of_payment"],
				"opening_amount": flt(row.get("opening_amount")),
			},
		)

	if not doc.balance_details:
		frappe.throw(_("Add at least one payment mode to open a shift"))

	doc.insert()
	doc.submit()

	return get_open_shift()


def _set_roster(doc, cashiers, pos_profile):
	"""Write the shift's cashiers, opener first, having checked they belong.

	`cashiers` is everyone *else* the till named — the opener is added here
	rather than asked for, because they are on the shift by opening it and a
	picker that offers you your own name invites a duplicate row.

	Opener first is load-bearing, not cosmetic: `before_validate` on the entry
	sets ERPNext's single `user` field from the first row, so row order is what
	decides who owns the shift.

	Validated server-side rather than trusted from the browser. A roster row is
	what lets somebody's sales settle on this drawer, so an unchecked list would
	let a caller put any user on the site onto a counter they were never
	permitted on — and then close it for them.
	"""
	from cosmestics.overrides.shift_roster import ROSTER_FIELD

	if not doc.meta.has_field(ROSTER_FIELD):
		# The Custom Field is created by `setup_prerequisites`. Missing means a
		# site mid-upgrade. Silently dropping the roster would open a shift the
		# named cashiers cannot actually sell on, so say so instead.
		if cashiers:
			frappe.throw(
				_("This site cannot record extra cashiers yet. Run `bench migrate` and try again.")
			)
		return

	permitted = set(_profile_users(pos_profile))

	for user in dict.fromkeys([frappe.session.user, *(cashiers or [])]):
		if not user:
			continue
		if user != frappe.session.user:
			account = frappe.db.get_value(
				"User", user, ["name", "enabled", "user_type"], as_dict=True
			)
			if not account:
				frappe.throw(_("{0} is not a user on this site").format(user))
			problem = _cashier_problem(account)
			if problem:
				frappe.throw(_("{0} cannot be put on a shift — {1}").format(user, problem))
			if permitted and user not in permitted:
				frappe.throw(
					_(
						"{0} is not allowed on {1}. Add them under Applicable for Users on "
						"the POS Profile first."
					).format(user, pos_profile)
				)
		doc.append(ROSTER_FIELD, {"user": user})


def _profile_users(pos_profile: str) -> list:
	"""Users the POS Profile lists. Empty means the till is open to anyone —
	the same convention `_user_profiles` reads it by."""
	return frappe.get_all(
		"POS Profile User",
		filters={"parent": pos_profile, "parenttype": "POS Profile"},
		pluck="user",
	)


def _users_on_open_shifts() -> dict:
	"""user -> the till they are already working, for every open shift.

	Both halves of a shift's roster count: whoever opened it, and everyone listed
	on it. ERPNext's own `check_user_already_assigned` only knows about the first,
	which is why the roster override widens it — this is the same question asked
	ahead of time so the till can grey them out instead of failing on save.
	"""
	from cosmestics.overrides.shift_roster import ROSTER_FIELD

	openings = frappe.get_all(
		"POS Opening Entry",
		filters={"docstatus": 1, "status": "Open"},
		fields=["name", "user", "pos_profile"],
	)
	if not openings:
		return {}

	busy = {o.user: o.pos_profile for o in openings if o.user}

	by_shift = {o.name: o.pos_profile for o in openings}
	for row in frappe.get_all(
		"Cosmestics Shift Cashier",
		filters={
			"parent": ("in", list(by_shift)),
			"parenttype": "POS Opening Entry",
			"parentfield": ROSTER_FIELD,
		},
		fields=["parent", "user"],
	):
		busy.setdefault(row.user, by_shift[row.parent])

	return busy


def _cashier_problem(user) -> str | None:
	"""Why this account cannot work a till, or None if it can.

	One place, so the picker and `_set_roster` cannot give different answers to
	the same question — which is how somebody ends up offered a name that is
	then refused on save.
	"""
	if not user.enabled:
		return _("Account is disabled")
	if user.user_type != "System User":
		# A Website User cannot be given the roles that posting a Sales Invoice
		# needs, so they could be added to a shift and still not be able to sell.
		return _("Website User — needs to be a System User to sell")
	return None


@frappe.whitelist()
def list_cashiers(pos_profile: str) -> list:
	"""Who may be put on a shift at this till, and who may not, with reasons.

	The profile's own `applicable_for_users` where it has them. Where it has
	none the till is open to anyone, so this offers every user rather than
	nobody — an empty picker on a till that in fact permits everyone reads as
	"this feature is broken".

	**Accounts that cannot sell are returned too, marked `eligible: False`.**
	They used to be filtered out server-side, which meant somebody added a
	Website User to the POS Profile, opened this picker, and found them simply
	absent — no row, no reason, nothing to act on. A name with "needs to be a
	System User" beside it is a thing a manager can fix; a missing name is a
	bug report.

	Excludes the caller: they are on the shift by opening it, and offering to add
	yourself invites a duplicate row that means nothing. Guest is excluded
	because it is not a person.
	"""
	if not frappe.db.exists("POS Profile", pos_profile):
		frappe.throw(_("{0} is not a valid POS Profile").format(pos_profile))

	names = _profile_users(pos_profile)
	filters = {"name": ("in", names)} if names else {}

	rows = frappe.get_all(
		"User",
		filters=filters,
		fields=["name", "full_name", "enabled", "user_type"],
		order_by="full_name asc",
		limit_page_length=0,
	)

	# Anyone already standing at another counter. Reported here because the till
	# pre-selects everyone eligible: silently ticking somebody who is mid-shift
	# elsewhere would fail on save with ERPNext's "Cashier is currently assigned
	# to another POS", which names neither the person nor the other till.
	busy = _users_on_open_shifts()

	# Administrator is deliberately *not* filtered out: on a small shop it is
	# often the owner's own login, and removing it would make the person who set
	# the site up unaddable to their own counter.
	out = []
	for r in rows:
		if r.name in (frappe.session.user, "Guest"):
			continue
		problem = _cashier_problem(r)
		if not problem and r.name in busy:
			problem = _("Already on an open shift at {0}").format(busy[r.name])
		out.append(
			{
				"user": r.name,
				"label": r.full_name or r.name,
				"eligible": not problem,
				"reason": problem,
			}
		)

	# Selectable names first, so a long list does not bury them under accounts
	# nobody can pick.
	out.sort(key=lambda c: (not c["eligible"], c["label"].lower()))
	return out


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def cashier_query(
	doctype: str,
	txt: str | None = None,
	searchfield: str | None = None,
	start: int = 0,
	page_len: int = 20,
	filters: dict | str | None = None,
):
	"""Link-field search for the Cashiers table, scoped to the chosen till.

	Without this the desk offers every User on the site — Guest and the support
	login included — for a field whose whole purpose is to say who may settle
	money against this drawer. The picker should not be able to suggest an answer
	the server will then refuse, which is exactly what `_set_roster` does to
	anyone the profile does not permit.

	A search query rather than a static `filters` list because the desk expects
	one for typing and paging, and a pre-fetched list would go stale the moment
	the POS Profile field changed.
	"""
	# The desk usually sends filters as a dict, but the same endpoint is reachable
	# with a JSON string, and `.get` on a string is an AttributeError rather than
	# an empty picker.
	if isinstance(filters, str):
		filters = frappe.parse_json(filters)

	profile = (filters or {}).get("pos_profile")

	conditions = {"enabled": 1, "user_type": "System User", "name": ("!=", "Guest")}

	# A profile that lists nobody is open to anyone at the company — the same
	# convention `_user_profiles` reads it by. Only narrow when it actually said.
	permitted = _profile_users(profile) if profile else []
	if permitted:
		conditions["name"] = ("in", permitted)

	return frappe.get_all(
		"User",
		filters=conditions,
		or_filters=(
			{"name": ("like", f"%{txt}%"), "full_name": ("like", f"%{txt}%")} if txt else None
		),
		fields=["name", "full_name"],
		order_by="full_name asc",
		start=start,
		page_length=page_len,
		as_list=True,
	)


def _default_balances(pos_profile):
	"""Seed the opening screen from the profile's configured payment modes."""
	modes = frappe.get_all(
		"POS Payment Method", filters={"parent": pos_profile}, pluck="mode_of_payment"
	)
	if not modes:
		from cosmestics.api.pos import _mode_map

		settings = frappe.get_cached_doc("Cosmestics POS Settings")
		# Deduplicated: the M-Pesa channels fall back to the generic mode on a
		# site that has not split them out, and asking a cashier to count the
		# same drawer three times is worse than not asking at all.
		modes = list(dict.fromkeys(m for m in _mode_map(settings).values() if m))
	return [{"mode_of_payment": m, "opening_amount": 0} for m in modes]


@frappe.whitelist()
def get_closing_summary():
	"""What the till *should* hold right now, per payment mode.

	Expected = opening float + everything *sold* on that mode this shift, less
	what was paid out of the drawer. Refunds are deliberately not netted in: a
	credit note is not a negative sale, and letting one eat a mode's take turns
	a day's trading into a figure nobody at the counter recognises.
	"""
	shift = get_open_shift()
	if not shift:
		frappe.throw(_("No open shift"))

	end = now_datetime()
	data = _shift_invoices(shift["pos_profile"], shift["period_start_date"], end)

	opening = {b["mode_of_payment"]: flt(b["opening_amount"]) for b in shift["balances"]}
	taken = {}
	for p in data.get("sale_payments", []):
		taken[p["mode_of_payment"]] = flt(taken.get(p["mode_of_payment"], 0)) + flt(p["amount"])
	# Money that left the drawer without being a sale — a till expense, or cash
	# handed to the shop next door. Same arithmetic as the two terms above, in
	# the opposite direction.
	movements = _movements(shift["name"])
	paid_out = _paid_out_by_mode(movements)

	rows = []
	# Every mode the till can take money through, not only the ones that did.
	# A mode with no float and no sales still has to be counted — otherwise a
	# cashier who took one Paybill payment on a mode the shift never listed has
	# nowhere to declare it, and the drawer reconciles against a figure that
	# quietly excludes it.
	for mode in {*opening, *taken, *paid_out, *_till_modes(shift)}:
		open_amt = opening.get(mode, 0)
		out_amt = paid_out.get(mode, 0)
		rows.append(
			{
				"mode_of_payment": mode,
				"opening_amount": open_amt,
				"taken": taken.get(mode, 0),
				"paid_out": out_amt,
				"expected_amount": open_amt + taken.get(mode, 0) - out_amt,
			}
		)
	rows.sort(key=lambda r: r["mode_of_payment"])

	invoices = data.get("invoices", [])

	return {
		"shift": shift,
		"period_end": str(end),
		"rows": rows,
		"invoice_count": len(invoices),
		"grand_total": sum(flt(i.get("grand_total")) for i in invoices),
		"total_quantity": sum(flt(i.get("total_qty")) for i in invoices),
		# What that net figure is made of. The cashier counting the drawer is the
		# first person who can catch a refund that should not have been in cash.
		"trading": _trading(invoices),
		# Credit sales never touch the drawer, so they are excluded from the
		# expected amounts above and reported separately for visibility.
		"credit": _credit_summary(shift["period_start_date"], end),
		# Already subtracted above; listed so the cashier can see what the
		# reduction is made of rather than being handed a smaller number.
		"movements": _movement_summary(movements),
		# Goods that arrived from next door during this shift. The unpaid ones are
		# a debt opened at this counter and are the reason this block exists.
		"neighbour": _neighbour_summary(shift["period_start_date"], end),
	}


def _trading(invoices) -> dict:
	"""Sales and returns, told apart.

	A credit note is a Sales Invoice with a negative total, so summing a shift's
	invoices gives one net number — and that number is then reported as "sales".
	A refund eats into it silently, and a refund of a sale from an earlier day
	eats into a figure that is supposed to describe *this* day's trading. A
	219,100 return against yesterday once turned a 277,255 day into 58,155 with
	nothing on the screen to say why.

	The arithmetic is unchanged: net is still what the drawer is reconciled
	against, because the money really did leave today. The split is only so the
	person reading it can see what the net is made of.

	`against_date` is the original sale's own day, which is the part that makes
	a return confusing: it is the one figure on the screen that belongs to some
	other day's trading.
	"""
	sales = [i for i in invoices if not i.get("is_return")]
	returns = [i for i in invoices if i.get("is_return")]

	originals = {}
	wanted = [r.get("return_against") for r in returns if r.get("return_against")]
	if wanted:
		originals = dict(
			frappe.get_all(
				"Sales Invoice",
				filters={"name": ("in", wanted)},
				fields=["name", "posting_date"],
				as_list=True,
			)
		)

	listed = []
	for r in returns:
		against = r.get("return_against")
		against_date = originals.get(against)
		listed.append(
			{
				"name": r.get("name"),
				"amount": flt(r.get("grand_total")),
				"against": against,
				"against_date": str(against_date) if against_date else None,
				# The whole point of showing the date: a return of something sold
				# today is ordinary, a return of an older sale is the one that
				# makes a day's figures look wrong.
				"earlier_day": bool(against_date and getdate(against_date) < getdate(r.get("posting_date"))),
			}
		)
	listed.sort(key=lambda r: r["amount"])

	return {
		"sales_count": len(sales),
		"sales_total": flt(sum(flt(i.get("grand_total")) for i in sales)),
		"returns_count": len(returns),
		# Negative, as it is on the documents — this is a reduction, and writing
		# it positive would invite someone to add it to the sales figure.
		"returns_total": flt(sum(flt(i.get("grand_total")) for i in returns)),
		"returns": listed,
	}


def _till_modes(shift) -> list:
	"""Every Mode of Payment this till accepts.

	Read from the shift's own POS Profile, which is what the shop said this
	counter takes — including the M-Pesa channels split out separately, which is
	the whole reason they were split. Falling back to the configured modes keeps
	a site with no profile payment methods working.

	Deduplicated: on a shop that has not split the channels they all resolve to
	the generic M-Pesa mode, and asking a cashier to count the same drawer three
	times is worse than not asking at all.
	"""
	modes = frappe.get_all(
		"POS Payment Method",
		filters={"parent": shift.get("pos_profile")},
		pluck="mode_of_payment",
	)

	if not modes:
		from cosmestics.api.pos import _mode_map

		settings = frappe.get_cached_doc("Cosmestics POS Settings")
		modes = [m for m in _mode_map(settings).values() if m]

	return list(dict.fromkeys(modes))


def _movements(shift_name):
	"""Submitted till movements for one shift, newest first."""
	return _movements_for([shift_name]).get(shift_name, [])


def _movements_for(shift_names):
	"""Movements for several shifts at once, grouped by shift.

	One query rather than one per shift. `list_recent_shifts` returns up to
	fifty, and calling the single-shift version in that loop meant fifty round
	trips to answer a screen that shows a table — the page took visibly longer
	the more history a shop had, which is exactly backwards.
	"""
	if not shift_names:
		return {}

	rows = frappe.get_all(
		"Cosmestics Shift Movement",
		filters={"shift": ("in", list(shift_names)), "docstatus": 1},
		fields=[
			"shift",
			"name",
			"movement_type",
			"mode_of_payment",
			"amount",
			"person",
			"party",
			"reason",
			"expense_account",
			"reference_doctype",
			"reference_name",
			"creation",
		],
		order_by="creation desc",
	)

	grouped = {}
	for row in rows:
		grouped.setdefault(row.shift, []).append(row)
	return grouped


def _paid_out_by_mode(movements):
	"""Per mode, the *net* these movements took out of the drawer.

	Net, because money moves both ways: a Neighbour Refund is cash handed back
	over the counter when goods went next door, so it counts against what was
	paid out. Returned as one figure rather than two because every caller wants
	the same thing — how much less than the sales the drawer should hold — and
	both the closing summary and `close_shift` read it from here, so the two can
	never disagree about it.

	A mode can end up negative, which is correct: refund more than you paid out
	on that mode and the drawer should hold more than the sales alone say.

	Shorts are excluded: a short is found by counting, so subtracting it from
	the expectation would make the count agree with itself and the discrepancy
	would vanish exactly when it is being recorded.
	"""
	from cosmestics.cosmestics.doctype.cosmestics_shift_movement.cosmestics_shift_movement import (
		CASH_IN_TYPES,
		PAID_OUT_TYPES,
	)

	out = {}
	for m in movements:
		if m.movement_type in PAID_OUT_TYPES:
			sign = 1
		elif m.movement_type in CASH_IN_TYPES:
			sign = -1
		else:
			continue
		out[m.mode_of_payment] = out.get(m.mode_of_payment, 0) + sign * flt(m.amount)
	return out


def _movement_summary(movements):
	from cosmestics.cosmestics.doctype.cosmestics_shift_movement.cosmestics_shift_movement import (
		CASH_IN_TYPES,
		PAID_OUT_TYPES,
	)

	rows = [
		{
			"name": m.name,
			"movement_type": m.movement_type,
			"mode_of_payment": m.mode_of_payment,
			"amount": flt(m.amount),
			"person": m.person,
			"party": m.party,
			"reason": m.reason,
			"reference_doctype": m.reference_doctype,
			"reference_name": m.reference_name,
			"at": str(m.creation),
		}
		for m in movements
	]
	paid_out = [r for r in rows if r["movement_type"] in PAID_OUT_TYPES]
	cash_in = [r for r in rows if r["movement_type"] in CASH_IN_TYPES]
	shorts = [r for r in rows if r["movement_type"] == "Short"]

	return {
		"rows": rows,
		"count": len(rows),
		# Net, to match the expected amounts: a refund from next door is cash
		# that came back, so a screen showing gross paid-out beside a netted
		# expectation would look like the two disagreed.
		"paid_out_total": flt(
			sum(r["amount"] for r in paid_out) - sum(r["amount"] for r in cash_in)
		),
		"cash_in_total": flt(sum(r["amount"] for r in cash_in)),
		"expense_total": flt(sum(r["amount"] for r in rows if r["movement_type"] == "Expense")),
		"neighbour_cash_total": flt(
			sum(r["amount"] for r in rows if r["movement_type"] == "Neighbour Purchase")
		),
		"neighbour_refund_total": flt(
			sum(r["amount"] for r in rows if r["movement_type"] == "Neighbour Refund")
		),
		"credit_payment_total": flt(
			sum(r["amount"] for r in rows if r["movement_type"] == "Credit Payment")
		),
		"shorts": shorts,
		"short_total": flt(sum(r["amount"] for r in shorts)),
	}


def _neighbour_summary(start, end):
	"""Purchases from neighbouring shops during this shift.

	Windowed on `creation` for the same reason as `_credit_summary`: posting_date
	is a date and cannot tell two shifts on the same day apart.

	Split by whether the neighbour has been paid. An unpaid purchase is a real
	liability opened at this counter and nothing else in the app surfaces it
	again; a paid one is cash out of the drawer, already subtracted from the
	expected amounts through its movement record.
	"""
	suppliers = frappe.get_all("Supplier", filters={"cosmestics_is_neighbour_shop": 1}, pluck="name")
	if not suppliers:
		return {"count": 0, "unpaid_count": 0, "unpaid": 0, "paid": 0, "invoices": []}

	rows = frappe.get_all(
		"Purchase Invoice",
		filters={
			"supplier": ("in", suppliers),
			"docstatus": 1,
			# Scoped to this cashier, as `_credit_summary` is. A shift belongs to
			# one person, and another till's purchase from the same shop is not
			# something this drawer has to answer for.
			"owner": frappe.session.user,
			"creation": ("between", [start, end]),
		},
		fields=["name", "supplier", "grand_total", "outstanding_amount", "is_paid"],
		order_by="creation desc",
	)

	return {
		"count": len(rows),
		"unpaid_count": len([r for r in rows if flt(r.outstanding_amount) > 0]),
		"unpaid": flt(sum(flt(r.outstanding_amount) for r in rows)),
		"paid": flt(sum(flt(r.grand_total) - flt(r.outstanding_amount) for r in rows)),
		"invoices": [
			{
				"name": r.name,
				"supplier": r.supplier,
				"total": flt(r.grand_total),
				"outstanding": flt(r.outstanding_amount),
			}
			for r in rows
		],
	}


def _credit_summary(start, end):
	"""Unpaid sales taken during this shift.

	Aggregated in Python rather than SQL: Frappe rejects function strings like
	`count(name)` in `get_all` fields, and a shift has few enough credit sales
	that fetching them is cheaper than fighting the query builder.

	Windowed on `creation`, not `posting_date` — posting_date is a date, so it
	cannot distinguish two shifts on the same day.
	"""
	rows = frappe.get_all(
		"Sales Invoice",
		filters={
			"owner": frappe.session.user,
			"docstatus": 1,
			"is_pos": 0,
			"creation": ("between", [start, end]),
		},
		fields=["name", "customer", "grand_total", "outstanding_amount"],
	)

	return {
		"count": len(rows),
		"total": flt(sum(flt(r.grand_total) for r in rows)),
		"outstanding": flt(sum(flt(r.outstanding_amount) for r in rows)),
		"invoices": [
			{"name": r.name, "customer": r.customer, "outstanding": flt(r.outstanding_amount)}
			for r in rows
		],
	}


def _shift_invoices(pos_profile, start, end):
	"""Every sale tied to this shift's profile in the window, any cashier.

	ERPNext's own `get_invoices` scopes to one `owner`, on the assumption that
	a shift belongs to whoever opened it. That breaks the moment a shift is
	shared (`_shared_open_shift`): only one `POS Opening Entry` is ever open
	per profile, so a sale tagged with that profile during this window belongs
	to this shift by construction, whoever rang it up. Mirrors ERPNext's own
	`build_invoice_query`, with the `owner` condition dropped.
	"""
	from frappe.query_builder import functions as fn
	from frappe.query_builder.custom import ConstantColumn

	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_payments, get_taxes

	invoice_doctype = frappe.db.get_single_value("POS Settings", "invoice_type")

	def _query(doctype):
		dt = frappe.qb.DocType(doctype)
		q = (
			frappe.qb.from_(dt)
			.select(
				dt.name,
				dt.customer,
				dt.posting_date,
				dt.grand_total,
				dt.net_total,
				dt.total_qty,
				dt.total_taxes_and_charges,
				dt.change_amount,
				dt.account_for_change_amount,
				dt.is_return,
				dt.return_against,
				fn.Timestamp(dt.posting_date, dt.posting_time).as_("timestamp"),
				ConstantColumn(doctype).as_("doctype"),
			)
			.where(
				(dt.docstatus == 1)
				& (dt.is_pos == 1)
				& (dt.pos_profile == pos_profile)
				& (
					(fn.Timestamp(dt.posting_date, dt.posting_time) >= start)
					& (fn.Timestamp(dt.posting_date, dt.posting_time) <= end)
				)
			)
		)
		if doctype == "POS Invoice":
			q = q.where(fn.IfNull(dt.consolidated_invoice, "").eq(""))
		else:
			q = q.where((dt.is_created_using_pos == 1) & fn.IfNull(dt.pos_closing_entry, "").eq(""))
		return q

	query = _query("Sales Invoice")
	if invoice_doctype == "POS Invoice":
		query = query + _query("POS Invoice")
	query = query.orderby(query.timestamp)
	invoices = query.run(as_dict=1)

	# `payments` nets refunds in and must stay that way: it is what the POS
	# Closing Entry is built from, and ERPNext reconciles that document against
	# the ledger. `sale_payments` is the same arithmetic over sales only, for the
	# screens that report what a till took. A refund is money leaving the drawer,
	# not a smaller sale, and netting it into a mode's take reads as if the shop
	# had sold that much less that day.
	sales_only = [i for i in invoices if not i.get("is_return")]
	return {
		"invoices": invoices,
		"payments": get_payments(invoices),
		"sale_payments": get_payments(sales_only) if sales_only else [],
		"taxes": get_taxes(invoices),
	}


def _build_closing_entry(opening, data, end):
	"""Same shape as ERPNext's `make_closing_entry_from_opening`, built from
	`data` already scoped to the shift's profile rather than to one user —
	see `_shift_invoices`. Reimplemented rather than called: the ERPNext
	helper's own invoice lookup is hardwired to `owner == opening_entry.user`,
	which is exactly wrong for a shift shared between cashiers.
	"""
	closing_entry = frappe.new_doc("POS Closing Entry")
	closing_entry.pos_opening_entry = opening.name
	closing_entry.period_start_date = opening.period_start_date
	closing_entry.period_end_date = end
	closing_entry.pos_profile = opening.pos_profile
	# Still the opener. ERPNext's `user` is one field and one person, and the
	# roster below is what actually decides whose sales may be settled here —
	# see `cosmestics.overrides.pos_closing_entry`.
	closing_entry.user = opening.user
	closing_entry.company = opening.company
	closing_entry.grand_total = 0
	closing_entry.net_total = 0
	closing_entry.total_quantity = 0
	closing_entry.total_taxes_and_charges = 0

	pos_invoices = []
	sales_invoices = []
	taxes = [
		frappe._dict({"account_head": tx.account_head, "amount": tx.tax_amount})
		for tx in data.get("taxes")
	]
	payments = [
		frappe._dict(
			{"mode_of_payment": p.mode_of_payment, "opening_amount": 0, "expected_amount": p.amount}
		)
		for p in data.get("payments")
	]

	for d in data.get("invoices"):
		invoice = "pos_invoice" if d.doctype == "POS Invoice" else "sales_invoice"
		invoice_data = frappe._dict(
			{
				invoice: d.name,
				"posting_date": d.posting_date,
				"grand_total": d.grand_total,
				"customer": d.customer,
				"is_return": d.is_return,
				"return_against": d.return_against,
			}
		)
		(pos_invoices if d.doctype == "POS Invoice" else sales_invoices).append(invoice_data)

		closing_entry.grand_total += flt(d.grand_total)
		closing_entry.net_total += flt(d.net_total)
		closing_entry.total_quantity += flt(d.total_qty)
		closing_entry.total_taxes_and_charges += flt(d.total_taxes_and_charges)

	closing_entry.set("pos_invoices", pos_invoices)
	closing_entry.set("sales_invoices", sales_invoices)
	closing_entry.set("payment_reconciliation", payments)
	closing_entry.set("taxes", taxes)

	return closing_entry


@frappe.whitelist(methods=["POST"])
def roll_over(counted: list | str | None = None) -> dict:
	"""Close yesterday's shift and start today's, in one step.

	A shift left open overnight stops the whole shop selling: ERPNext refuses
	today's `is_pos` invoices against it. The recovery has always been possible —
	close, then open — but it is two screens and a drawer count at the moment a
	queue has formed, and the error the cashier saw named neither.

	The float carries over: whatever the old shift expected to be holding becomes
	the new shift's opening balance, because the money did not move overnight.
	Counting it is still the right thing to do, and `counted` accepts that when
	somebody has; without it the expectation is trusted, which is the same
	assumption `close_shift` already makes for an untouched mode.

	The roster carries over too — the same people are on the counter this morning
	unless somebody says otherwise.
	"""
	shift = get_open_shift()
	if not shift:
		frappe.throw(_("No shift is open"))

	profile = shift["pos_profile"]
	# Read before closing: the roster lives on the entry being closed.
	cashiers = [c for c in (shift.get("cashiers") or []) if c != frappe.session.user]

	summary = get_closing_summary()
	floats = [
		{"mode_of_payment": r["mode_of_payment"], "opening_amount": flt(r["expected_amount"])}
		for r in summary["rows"]
	]

	closed = close_shift(counted=counted)
	opened = open_shift(pos_profile=profile, balances=floats, cashiers=cashiers or None)

	return {
		"closed": closed["name"],
		"opened": opened["name"],
		"carried_over": floats,
		"cashiers": opened.get("cashiers"),
		"message": _("{0} closed and {1} started — the drawer carried over.").format(
			closed["name"], opened["name"]
		),
	}


@frappe.whitelist(methods=["POST"])
def close_shift(counted: list | str | None = None, shorts: list | str | None = None):
	"""Close the shift against what the cashier physically counted.

	`counted` is [{mode_of_payment, closing_amount}]. Anything not counted is
	assumed to match expectation, so a quiet till closes in one tap.

	`shorts` is [{mode_of_payment, person, amount, reason}] — who each shortfall
	is against, and how much of it each. `amount` is optional; people named
	without one share what is left evenly. Whatever nobody is named for is
	recorded as an unattributed short rather than dropped, so the amounts always
	add up to the difference — see `_record_shorts`.

	ERPNext's closing entry books the difference on the document and posts
	nothing to the ledger, so each short raises its own Journal Entry. Recorded
	after the entry submits, so a rejected close leaves no orphan attribution
	behind.
	"""
	if isinstance(counted, str):
		counted = frappe.parse_json(counted)
	if isinstance(shorts, str):
		shorts = frappe.parse_json(shorts)

	shift = get_open_shift()
	if not shift:
		frappe.throw(_("No open shift"))

	counted_map = {c["mode_of_payment"]: flt(c.get("closing_amount")) for c in (counted or [])}
	# Cash already taken out of the drawer this shift. The builder below only
	# knows about sales, so without this the expected amount would ask the
	# cashier to produce money that was legitimately spent hours ago.
	paid_out = _paid_out_by_mode(_movements(shift["name"]))

	# Gathers the shift's invoices, totals, taxes and per-mode payment rows —
	# scoped to the profile rather than to whoever opened it, so a co-cashier's
	# sales on a shared shift are not silently dropped from the close.
	opening = frappe.get_doc("POS Opening Entry", shift["name"])
	end = now_datetime()
	data = _shift_invoices(opening.pos_profile, opening.period_start_date, end)
	doc = _build_closing_entry(opening, data, end)
	doc.posting_date = nowdate()
	doc.posting_time = end.strftime("%H:%M:%S")

	# It leaves opening_amount at 0, so the floats are overlaid here. ERPNext's
	# convention (pos_closing_entry.js) is expected = opening + taken.
	floats = {b.mode_of_payment: flt(b.opening_amount) for b in opening.balance_details}
	rows = {r.mode_of_payment: r for r in doc.payment_reconciliation}

	for mode in {*floats, *paid_out}:
		if mode not in rows:
			# A mode with a float, or money paid out of it, still has to be
			# counted even if nothing was sold on it.
			rows[mode] = doc.append(
				"payment_reconciliation",
				{"mode_of_payment": mode, "opening_amount": 0, "expected_amount": 0},
			)

	for mode, row in rows.items():
		row.opening_amount = floats.get(mode, 0)
		row.expected_amount = flt(row.expected_amount) + row.opening_amount - paid_out.get(mode, 0)
		row.closing_amount = counted_map.get(mode, row.expected_amount)
		row.difference = flt(row.closing_amount) - flt(row.expected_amount)

	doc.insert()
	doc.submit()

	attributed = _record_shorts(shift, doc, shorts)

	return {
		"name": doc.name,
		"status": doc.status,
		"grand_total": flt(doc.grand_total),
		"difference": sum(flt(r.difference) for r in doc.payment_reconciliation),
		"paid_out": flt(sum(paid_out.values())),
		"shorts_recorded": attributed,
	}


def _record_shorts(shift, closing, shorts):
	"""Account for every shortfall, in full, against whoever carries it.

	## The invariant

	For each mode that came up short, the amounts recorded here add up to
	*exactly* the difference. Not "as much as somebody was named for" — the whole
	thing. What nobody is named for becomes one unattributed short, which books
	to the company's account instead of a person's.

	That invariant is the point of the rewrite. Before it, naming a person filed
	the *entire* mode shortfall against them — so two people named on one mode
	were each charged the full amount, and 500 missing became 1,000 owed. Naming
	nobody recorded nothing at all, and the money left the drawer having never
	existed on the books.

	## Splitting

	`shorts` is [{mode_of_payment, person, amount, reason}]. `amount` is
	optional: entries without one share whatever is left on that mode evenly,
	which is the common case — two people on the counter, nobody knows which of
	them, so they split it. Entries with an amount are honoured first, because
	somebody who says "it was my 200" has given information an even split would
	throw away.

	Over-attribution is refused rather than scaled down. If the named amounts
	come to more than the shortfall, one of them is wrong, and quietly shrinking
	them to fit would hide which.
	"""
	by_mode = {
		r.mode_of_payment: abs(flt(r.difference))
		for r in closing.payment_reconciliation
		if flt(r.difference) < 0
	}
	if not by_mode:
		return []

	claims = {}
	for entry in shorts or []:
		mode = entry.get("mode_of_payment")
		if mode not in by_mode:
			# A name against a mode that then balanced. Dropped rather than filed
			# as a debt that does not exist.
			continue
		person = (entry.get("person") or "").strip()
		if not person:
			continue
		claims.setdefault(mode, []).append(
			{
				"person": person,
				"amount": flt(entry.get("amount")) if entry.get("amount") not in (None, "") else None,
				"reason": entry.get("reason"),
				# Whose account this one lands in. Optional: without it the short
				# goes to the till's own short account, which is the right answer
				# for a shop that keeps one "owed by staff" account. A shop that
				# keeps an account per person tags it here.
				"account": entry.get("account") or None,
			}
		)

	recorded = []
	for mode, shortfall in by_mode.items():
		for row in _split(mode, shortfall, claims.get(mode, []), closing):
			recorded.append(_write_short(shift, closing, mode, row))

	return recorded


def _split(mode, shortfall, claims, closing):
	"""Turn "these people, this much missing" into lines that add up.

	Returns [{person, amount, reason, unattributed}] summing to `shortfall`.
	"""
	stated = [c for c in claims if c["amount"] is not None]
	unstated = [c for c in claims if c["amount"] is None]

	claimed = flt(sum(c["amount"] for c in stated))
	if claimed > shortfall + 0.005:
		frappe.throw(
			_("{0} attributed on {1} is more than the {2} actually missing").format(
				frappe.format_value(claimed, {"fieldtype": "Currency"}),
				mode,
				frappe.format_value(shortfall, {"fieldtype": "Currency"}),
			)
		)

	lines = [
		{
			"person": c["person"],
			"amount": flt(c["amount"]),
			"reason": c["reason"],
			"account": c.get("account"),
			"unattributed": 0,
		}
		for c in stated
		if flt(c["amount"]) > 0
	]

	remaining = flt(shortfall - claimed, 2)

	if unstated and remaining > 0:
		# An even split, with the rounding remainder on the first person rather
		# than lost. Three people and 100 missing is 33.34 / 33.33 / 33.33, and
		# the total is still 100 — which is the whole invariant.
		each = flt(remaining / len(unstated), 2)
		for i, c in enumerate(unstated):
			amount = each if i else flt(remaining - each * (len(unstated) - 1), 2)
			if amount <= 0:
				continue
			lines.append(
				{
					"person": c["person"],
					"amount": amount,
					"reason": c["reason"],
					"account": c.get("account"),
					"unattributed": 0,
				}
			)
		remaining = 0

	if remaining > 0.005:
		# Nobody named for this part. Recorded anyway, and said out loud — a
		# shortfall that is written off is a fact the shop should be able to see
		# and add up, not an absence of records.
		lines.append(
			{
				"person": None,
				"amount": remaining,
				"reason": _("Shortfall on {0} nobody was named for").format(closing.name),
				# Never tagged: nobody is named, so there is no "their account" to
				# tag. It goes to the company's write-off account by definition.
				"account": None,
				"unattributed": 1,
			}
		)

	return lines


def _write_short(shift, closing, mode, row):
	doc = frappe.new_doc("Cosmestics Shift Movement")
	doc.shift = shift["name"]
	doc.movement_type = "Short"
	doc.mode_of_payment = mode
	doc.amount = row["amount"]
	doc.person = row["person"]
	doc.unattributed = row["unattributed"]
	# Reuses the movement's existing account field, which is "where this books
	# to" for an expense and means exactly the same thing here. A second Link to
	# Account holding the same idea would be one more field to keep in step.
	doc.expense_account = row.get("account")
	doc.reason = row["reason"] or _("Shortfall on {0}").format(closing.name)
	doc.insert()
	doc.submit()

	return {
		"name": doc.name,
		"mode_of_payment": mode,
		"amount": flt(doc.amount),
		"person": doc.person,
		"unattributed": bool(doc.unattributed),
		"account": doc.expense_account,
		# What it posted, which is new — a short used to be a note with no ledger
		# entry behind it.
		"journal_entry": doc.reference_name,
	}


# ---------------------------------------------------------------------------
# Money out of the drawer during the shift
# ---------------------------------------------------------------------------


@frappe.whitelist()
def list_recent_shifts(limit: int = 10, mine: int = 1, include_open: int = 1) -> dict:
	"""Previous shifts — one row per submitted POS Closing Entry, newest first.

	The shift screen could only ever show the one in front of you, so "what did
	I close at yesterday?" — asked at the start of most days — meant leaving the
	till for the desk.

	**Driven from the closing entry, not the opening one.** An opening marked
	Closed whose closing entry was later cancelled would otherwise appear here as
	a shift that took nothing and balanced perfectly, which is a fabricated row.
	Starting from the closing entry means every row on this screen is a real
	close that still stands.

	Shifts still open are listed too, from the opening side, because a manager
	asking "whose till is still running" is asking this screen. They carry
	`open: true` and no closing figures — a shift that has not been counted has
	no difference and no shorts, and inventing zeroes for them would put a
	perfectly balanced row next to real ones.

	Defaults to this cashier's own, as `pos.recent_sales` does: a shift belongs
	to a person, and everyone else's closings bury the one being looked for.
	"""
	filters = {"docstatus": 1}
	if int(mine or 0):
		filters["user"] = frappe.session.user

	closings = frappe.get_all(
		"POS Closing Entry",
		filters=filters,
		fields=[
			"name",
			"pos_opening_entry",
			"user",
			"pos_profile",
			"period_start_date",
			"period_end_date",
			"grand_total",
			"net_total",
			"total_quantity",
		],
		order_by="period_end_date desc, creation desc",
		limit=min(int(limit or 10), 50),
	)
	if not closings:
		return {
			"rows": [],
			"count": 0,
			"totals": {"shifts": 0, "taken": 0, "paid_out": 0, "short": 0, "unbalanced": 0},
		}

	# Summed in Python rather than SQL: Frappe rejects function strings like
	# `sum(difference)` in `get_all` fields, and this is at most fifty rows.
	differences = {}
	for d in frappe.get_all(
		"POS Closing Entry Detail",
		filters={"parent": ("in", [c.name for c in closings])},
		fields=["parent", "difference"],
	):
		differences[d.parent] = differences.get(d.parent, 0) + flt(d.difference)

	# One query for every shift's movements, not one per shift.
	movements = _movements_for([c.pos_opening_entry for c in closings])

	rows = []
	for c in closings:
		summary = _movement_summary(movements.get(c.pos_opening_entry, []))

		rows.append(
			{
				"name": c.pos_opening_entry,
				"open": False,
				"closing": c.name,
				"user": c.user,
				"pos_profile": c.pos_profile,
				"opened": str(c.period_start_date) if c.period_start_date else None,
				"closed": str(c.period_end_date) if c.period_end_date else None,
				"grand_total": flt(c.grand_total),
				"total_quantity": flt(c.total_quantity),
				"difference": flt(differences.get(c.name)),
				# What left the drawer that shift, so a closing that looks short
				# can be read against what was legitimately spent.
				"paid_out": summary["paid_out_total"],
				"expenses": summary["expense_total"],
				# The whole reason a short is recorded here rather than left on the
				# closing entry: it carries a name.
				"shorts": summary["shorts"],
				"short_total": summary["short_total"],
				"assigned_to": sorted({s["person"] for s in summary["shorts"] if s["person"]}),
			}
		)

	if int(include_open or 0):
		rows = _open_shift_rows(int(mine or 0)) + rows

	return {
		"rows": rows,
		"count": len(rows),
		"totals": {
			"shifts": len(rows),
			"open": len([r for r in rows if r["open"]]),
			"taken": flt(sum(r["grand_total"] for r in rows)),
			"paid_out": flt(sum(r["paid_out"] for r in rows)),
			"short": flt(sum(r["short_total"] for r in rows)),
			"unbalanced": len([r for r in rows if abs(r["difference"]) >= 0.005]),
		},
	}


def _open_shift_rows(mine: int) -> list:
	"""Shifts still running, in the same shape as the closed ones.

	Taken from the opening entry with no closing figures, because there are
	none: nothing has been counted. What *is* known — who is on it, since when,
	and what has come out of the drawer — is the part a manager wants.
	"""
	filters = {"docstatus": 1, "status": "Open"}
	if mine:
		filters["user"] = frappe.session.user

	openings = frappe.get_all(
		"POS Opening Entry",
		filters=filters,
		fields=["name", "user", "pos_profile", "period_start_date"],
		order_by="period_start_date desc",
		limit=20,
	)
	if not openings:
		return []

	movements = _movements_for([o.name for o in openings])

	rows = []
	for o in openings:
		summary = _movement_summary(movements.get(o.name, []))
		rows.append(
			{
				"name": o.name,
				"open": True,
				"closing": None,
				"user": o.user,
				"pos_profile": o.pos_profile,
				"opened": str(o.period_start_date) if o.period_start_date else None,
				"closed": None,
				# Nothing has been counted, so there is nothing to report as taken
				# or short. The activity view has the real figures for an open
				# shift; a row here would be a guess.
				"grand_total": 0,
				"total_quantity": 0,
				"difference": 0,
				"paid_out": summary["paid_out_total"],
				"expenses": summary["expense_total"],
				"shorts": [],
				"short_total": 0,
				"assigned_to": [],
				"_tone": "warn",
			}
		)
	return rows


@frappe.whitelist()
def shift_activity(shift: str) -> dict:
	"""Everything that happened on one shift, open or closed.

	The list answers "which shift"; this answers "what happened on it" — every
	tender taken, every movement out of the drawer, the credit sales, the
	neighbour purchases and, when it has been closed, what was counted against
	what was expected.

	Works for a shift that is still running, which is the case the closing entry
	cannot serve: there is no closing document to read, so the figures come from
	the same `get_invoices` the live closing screen uses.
	"""
	opening = frappe.get_doc("POS Opening Entry", shift)
	end = opening.period_end_date or now_datetime()

	# The same call the live closing screen makes, scoped to the profile rather
	# than to whoever opened it — a manager reading a shared shift must see
	# every cashier's invoices on it, not just the opener's.
	data = _shift_invoices(opening.pos_profile, opening.period_start_date, end)
	movements = _movements(opening.name)
	summary = _movement_summary(movements)

	taken = {}
	for p in data.get("sale_payments", []):
		taken[p["mode_of_payment"]] = flt(taken.get(p["mode_of_payment"], 0)) + flt(p["amount"])

	paid_out = _paid_out_by_mode(movements)
	opening_amounts = {b.mode_of_payment: flt(b.opening_amount) for b in opening.balance_details}

	# What was actually counted, when it has been counted at all.
	closing = frappe.db.get_value(
		"POS Closing Entry", {"pos_opening_entry": shift, "docstatus": 1}, "name"
	)
	counted = {}
	if closing:
		for d in frappe.get_all(
			"POS Closing Entry Detail",
			filters={"parent": closing},
			fields=["mode_of_payment", "closing_amount", "expected_amount", "difference"],
		):
			counted[d.mode_of_payment] = {
				"closing_amount": flt(d.closing_amount),
				"difference": flt(d.difference),
			}

	modes = []
	for mode in {*opening_amounts, *taken, *paid_out, *counted}:
		expected = opening_amounts.get(mode, 0) + taken.get(mode, 0) - paid_out.get(mode, 0)
		row = counted.get(mode) or {}
		modes.append(
			{
				"mode_of_payment": mode,
				"opening_amount": opening_amounts.get(mode, 0),
				"taken": taken.get(mode, 0),
				"paid_out": paid_out.get(mode, 0),
				"expected_amount": expected,
				"counted": row.get("closing_amount"),
				"difference": row.get("difference"),
			}
		)
	modes.sort(key=lambda r: r["mode_of_payment"])

	invoices = data.get("invoices", [])
	trading = _trading(invoices)
	return {
		"shift": {
			"name": opening.name,
			"user": opening.user,
			"pos_profile": opening.pos_profile,
			"company": opening.company,
			"opened": str(opening.period_start_date),
			"closed": str(opening.period_end_date) if opening.period_end_date else None,
			"open": opening.status == "Open",
			"closing": closing,
		},
		"modes": modes,
		"invoice_count": len(invoices),
		"grand_total": flt(sum(flt(i.get("grand_total")) for i in invoices)),
		"trading": trading,
		"movements": summary,
		"credit": _credit_summary(opening.period_start_date, end),
		"neighbour": _neighbour_summary(opening.period_start_date, end),
	}


@frappe.whitelist()
def get_movement_options() -> dict:
	"""What the "money out" form needs to draw itself.

	Expense accounts are read from the chart of accounts rather than typed: a
	cashier should be choosing between "Transport" and "Repairs", not composing
	an account name that has to match one.
	"""
	shift = get_open_shift()
	company = (shift or {}).get("company") or frappe.defaults.get_user_default("Company")

	accounts = []
	if company:
		accounts = frappe.get_all(
			"Account",
			filters={
				"company": company,
				"is_group": 0,
				"disabled": 0,
				"root_type": "Expense",
			},
			fields=["name", "account_name"],
			order_by="account_name asc",
			limit=100,
		)

	modes = [b["mode_of_payment"] for b in (shift or {}).get("balances", [])]
	if not modes:
		modes = frappe.get_all(
			"Mode of Payment", filters={"enabled": 1}, pluck="name", order_by="name asc"
		)

	settings = frappe.get_cached_doc("Cosmestics POS Settings")
	neighbours = frappe.get_all(
		"Supplier", filters={"cosmestics_is_neighbour_shop": 1}, pluck="name", order_by="name asc"
	)

	return {
		"shift": shift,
		"company": company,
		"modes": modes,
		"accounts": [{"name": a.name, "label": a.account_name or a.name} for a in accounts],
		"neighbours": neighbours,
		"default_expense_account": settings.default_expense_account,
	}


@frappe.whitelist()
def list_movements(shift_name: str | None = None) -> dict:
	"""Till movements for a shift — the open one unless another is named."""
	if not shift_name:
		shift = get_open_shift()
		if not shift:
			return {"rows": [], "count": 0, "paid_out_total": 0}
		shift_name = shift["name"]

	return _movement_summary(_movements(shift_name))


@frappe.whitelist()
def list_expenses(
	from_date: str | None = None,
	to_date: str | None = None,
	expense_account: str | None = None,
	limit: int = 200,
) -> dict:
	"""Money taken out of the drawer over a period, whatever shift it was on.

	`list_movements` answers a different question — what has left the drawer on
	the shift being reconciled right now — and the Expenses screen was built on
	it, so it showed nothing at all whenever no shift was open and could never
	show yesterday. A shop asking "what have we been spending on transport" is
	not asking about one shift.

	Filtered by date and by expense account because those are the two ways the
	question is actually asked: what went out this month, and what went out on
	*this*. Shorts are excluded — a till shortfall is a discrepancy found by
	counting, not money anybody spent, and listing it as an expense would double
	it against the account it is already written off to.
	"""
	# `creation`, because a till movement has no posting date of its own — it is
	# recorded the moment the money leaves the drawer, so when it was written is
	# when it happened.
	filters = {"docstatus": 1, "movement_type": ("!=", "Short")}
	if from_date and to_date:
		filters["creation"] = ("between", [f"{getdate(from_date)} 00:00:00", f"{getdate(to_date)} 23:59:59"])
	elif from_date:
		filters["creation"] = (">=", f"{getdate(from_date)} 00:00:00")
	elif to_date:
		filters["creation"] = ("<=", f"{getdate(to_date)} 23:59:59")
	if expense_account:
		filters["expense_account"] = expense_account

	rows = frappe.get_all(
		"Cosmestics Shift Movement",
		filters=filters,
		fields=[
			"name",
			"movement_type",
			"mode_of_payment",
			"amount",
			"person",
			"party",
			"reason",
			"expense_account",
			"shift",
			"owner",
			"creation",
		],
		order_by="creation desc",
		limit_page_length=int(limit),
	)

	out = [
		{
			"name": r.name,
			"date": str(r.creation)[:10],
			"type": r.movement_type,
			"mode": r.mode_of_payment,
			"amount": flt(r.amount),
			"person": r.person or r.party,
			"reason": r.reason,
			"account": r.expense_account,
			"shift": r.shift,
			"by": r.owner,
		}
		for r in rows
	]

	return {
		"rows": out,
		"total": flt(sum(r["amount"] for r in out)),
		"count": len(out),
		# So the filter can offer only accounts money has actually gone to,
		# rather than every expense account in the chart.
		"accounts": sorted({r["account"] for r in out if r["account"]}),
	}


@frappe.whitelist(methods=["POST"])
def record_movement(
	movement_type: str,
	amount: float,
	mode_of_payment: str | None = None,
	reason: str | None = None,
	person: str | None = None,
	party: str | None = None,
	expense_account: str | None = None,
) -> dict:
	"""Record money leaving the drawer for something that is not a sale.

	Deliberately requires an open shift. A movement's whole purpose is to change
	what a shift should reconcile to, so one recorded outside a shift would be
	accounting nobody ever counts against.
	"""
	if movement_type not in ("Expense", "Neighbour Purchase"):
		# Shorts are attributed at closing, against a difference that has actually
		# been counted — see `_record_shorts`. A Neighbour Refund is only ever
		# raised alongside the return invoice that justifies it (see
		# `sourcing.return_to_neighbour`); allowing it from here would let anyone
		# with till access add cash to the drawer's expectation out of nothing.
		frappe.throw(_("{0} is not something you can record during a shift").format(movement_type))

	return post_movement(
		movement_type=movement_type,
		amount=amount,
		mode_of_payment=mode_of_payment,
		reason=reason,
		person=person,
		party=party,
		expense_account=expense_account,
	)


def post_movement(
	movement_type: str,
	amount: float,
	mode_of_payment: str | None = None,
	reason: str | None = None,
	person: str | None = None,
	party: str | None = None,
	expense_account: str | None = None,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
) -> dict:
	"""Write the movement. Not whitelisted — see `record_movement` for why.

	This is the path for movements the *server* raises on the back of a document
	it has just written, which is why it takes a reference and asks no questions
	about the type.
	"""
	shift = get_open_shift()
	if not shift:
		frappe.throw(_("Open a shift before recording money out of the till"))

	doc = frappe.new_doc("Cosmestics Shift Movement")
	doc.shift = shift["name"]
	doc.movement_type = movement_type
	doc.mode_of_payment = mode_of_payment or _cash_mode(shift)
	doc.amount = flt(amount)
	doc.reason = reason
	doc.person = person
	doc.party = party
	doc.expense_account = expense_account
	doc.reference_doctype = reference_doctype
	doc.reference_name = reference_name
	doc.insert()
	doc.submit()

	return {
		"name": doc.name,
		"movement_type": doc.movement_type,
		"amount": flt(doc.amount),
		"mode_of_payment": doc.mode_of_payment,
		"reference_doctype": doc.reference_doctype,
		"reference_name": doc.reference_name,
	}


@frappe.whitelist(methods=["POST"])
def void_movement(name: str) -> dict:
	"""Cancel a movement recorded by mistake, and whatever it posted.

	Cancelled rather than deleted: the drawer was wrong for the minutes in
	between, and a shop that finds a discrepancy later needs to be able to see
	that an entry was made and reversed.
	"""
	doc = frappe.get_doc("Cosmestics Shift Movement", name)

	if doc.movement_type == "Short":
		frappe.throw(_("A short is attributed at closing and cannot be voided from the till"))

	shift = get_open_shift()
	if not shift or doc.shift != shift["name"]:
		frappe.throw(_("{0} does not belong to your open shift").format(name))

	doc.cancel()
	return {"name": doc.name, "cancelled": True}


def _cash_mode(shift):
	"""The mode a till expense comes out of unless told otherwise.

	The configured cash mode when the shift is counting it, otherwise the first
	mode on the shift — paying for a boda out of the card machine is not a thing,
	so guessing cash is right far more often than asking.
	"""
	settings = frappe.get_cached_doc("Cosmestics POS Settings")
	modes = [b["mode_of_payment"] for b in shift.get("balances", [])]

	if settings.mode_cash and settings.mode_cash in modes:
		return settings.mode_cash
	if modes:
		return modes[0]
	if settings.mode_cash:
		return settings.mode_cash

	frappe.throw(_("This shift has no payment modes to take money out of"))
