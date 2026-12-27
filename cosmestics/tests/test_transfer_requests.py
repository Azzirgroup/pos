"""Requests to move stock: what may be done to one, and what the card counts."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from cosmestics.api import documents, stock

ITEM = "_Test Transfer Request Item"


class TestTransferRequests(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.company = frappe.db.get_single_value("Global Defaults", "default_company") or frappe.get_all(
			"Company", pluck="name", limit=1
		)[0]
		self.shop, self.store = self._warehouse("Shop"), self._warehouse("Back")
		if not frappe.db.exists("Item", ITEM):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": ITEM,
					"item_name": ITEM,
					"item_group": frappe.get_all("Item Group", {"is_group": 0}, pluck="name", limit=1)[0],
					"stock_uom": "Nos",
				}
			).insert(ignore_mandatory=True)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _warehouse(self, label):
		name = f"_Test Transfer {label}"
		found = frappe.db.get_value("Warehouse", {"warehouse_name": name, "company": self.company})
		return (
			found
			or frappe.get_doc(
				{"doctype": "Warehouse", "warehouse_name": name, "company": self.company}
			)
			.insert()
			.name
		)

	def _request(self, qty=10, moved=0, days_ago=0, submit=True):
		mr = frappe.get_doc(
			{
				"doctype": "Material Request",
				"material_request_type": "Material Transfer",
				"company": self.company,
				"transaction_date": add_days(nowdate(), -days_ago),
				"schedule_date": nowdate(),
				"items": [
					{
						"item_code": ITEM,
						"qty": qty,
						"schedule_date": nowdate(),
						"from_warehouse": self.store,
						"warehouse": self.shop,
					}
				],
			}
		).insert()
		if submit:
			mr.submit()
		if moved:
			self._move(mr, moved)
		return mr.reload()

	def _move(self, mr, qty):
		from erpnext.stock.doctype.material_request.material_request import make_stock_entry
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry as receive

		receive(item_code=ITEM, qty=qty, to_warehouse=self.store, company=self.company, rate=10)
		entry = make_stock_entry(mr.name)
		entry.items[0].qty = qty
		entry.insert()
		entry.submit()
		return entry

	def _actions(self, mr):
		perms = {"create": True, "submit": True, "cancel": True}
		return documents._actions_for("Material Request", mr.docstatus, perms, row=mr)

	def _pending(self):
		return stock.pending_in([ITEM], self.shop).get(ITEM, 0)

	def test_actions_follow_what_has_happened(self):
		mr = self._request()
		actions = self._actions(mr)
		self.assertIn("reject", actions)
		self.assertIn("cancel", actions)
		self.assertIn("stock_entry", actions)
		self.assertNotIn("approve", actions)

		self._move(mr, 4)
		partly = self._actions(mr.reload())
		self.assertIn("stock_entry", partly)
		self.assertFalse({"approve", "reject", "cancel"} & set(partly))

		self._move(mr, 6)
		moved = self._actions(mr.reload())
		self.assertEqual(mr.status, "Transferred")
		self.assertFalse({"approve", "reject", "cancel", "stock_entry"} & set(moved))

		cancelled = self._request()
		cancelled.cancel()
		self.assertFalse({"approve", "reject", "cancel"} & set(self._actions(cancelled.reload())))

	def test_the_till_cannot_approve(self):
		mr = self._request()
		with self.assertRaises(frappe.ValidationError):
			documents.run_action("material-request", mr.name, "approve")

	def test_a_moved_request_cannot_be_approved_or_rejected(self):
		mr = self._request(moved=4)
		for act in (stock.approve_transfer, stock.reject_transfer):
			with self.assertRaises(frappe.ValidationError):
				act(mr.name)

	def test_the_card_counts_only_what_is_left(self):
		before = self._pending()
		mr = self._request(qty=15)
		self.assertEqual(self._pending(), before + 15)
		self._move(mr, 5)
		self.assertEqual(self._pending(), before + 10)
		mr.reload().update_status("Stopped")
		self.assertEqual(self._pending(), before)

	def test_the_list_offers_reject_only_while_open(self):
		waiting, moved = self._request(), self._request(moved=4)
		rows = {r.name: r for r in documents.list_documents("material-request", days=30, limit=500)["rows"]}
		self.assertIn("reject", rows[waiting.name]["_actions"])
		self.assertNotIn("reject", rows[moved.name]["_actions"])
		self.assertNotIn("cancel", rows[moved.name]["_actions"])

	def test_clearing_old_requests(self):
		old = self._request(days_ago=3)
		partly = self._request(moved=4, days_ago=2)
		done = self._request(moved=10, days_ago=2)
		draft = self._request(days_ago=2, submit=False)
		new = self._request(qty=7)
		upto = add_days(nowdate(), -1)

		seen = stock.old_requests(upto)
		self.assertGreaterEqual(seen["cancel"], 1)
		self.assertGreaterEqual(seen["stop"], 1)
		self.assertEqual(old.reload().docstatus, 1, "looking changes nothing")

		after = None
		held = frappe.db.get_value("Bin", {"item_code": ITEM, "warehouse": self.shop}, "actual_qty")
		while True:
			res = stock.close_old_requests(upto, after)
			after = res["after"]
			if res["done"]:
				break

		self.assertEqual(old.reload().docstatus, 2)
		self.assertEqual((partly.reload().docstatus, partly.status), (1, "Stopped"))
		self.assertEqual(done.reload().status, "Transferred")
		self.assertEqual(draft.reload().docstatus, 0)
		self.assertEqual((new.reload().docstatus, new.status), (1, "Pending"))
		self.assertEqual(self._pending(), 7)
		self.assertEqual(
			held, frappe.db.get_value("Bin", {"item_code": ITEM, "warehouse": self.shop}, "actual_qty")
		)
		self.assertEqual(stock.old_requests(upto)["total"], len(res["failed"]))

	def test_a_request_that_cannot_be_cancelled_is_stopped(self):
		from unittest.mock import patch

		from erpnext.stock.doctype.material_request.material_request import MaterialRequest

		mr = self._request(days_ago=3)
		upto, after, failed = add_days(nowdate(), -1), None, []
		with patch.object(MaterialRequest, "on_cancel", side_effect=frappe.LinkExistsError("linked")):
			while True:
				res = stock.close_old_requests(upto, after)
				after = res["after"]
				failed += [f["name"] for f in res["failed"]]
				if res["done"]:
					break
		self.assertNotIn(mr.name, failed)
		self.assertEqual((mr.reload().docstatus, mr.status), (1, "Stopped"))

	def test_clearing_is_for_store_keepers_and_not_the_future(self):
		with self.assertRaises(frappe.ValidationError):
			stock.close_old_requests(add_days(nowdate(), 1))
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			stock.old_requests(nowdate())
