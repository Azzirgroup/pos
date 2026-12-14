"""WhatsApp notifications for the POS.

**Which app carries a message is no longer this module's business.** It is
`cosmestics.api.whatsapp_providers`, which holds the setting, the order to try
and the failover between `whatsapp_integration` and `azzir_whatsapp`. Read that
module first: the two providers do not mean the same thing by "sent", and this
one records the difference rather than papering over it.

What stays here is the shop's half — what to say, who to say it to, and writing
down what happened.

The original provider, `whatsapp_integration`, talks to a waclient bridge
rather than Meta's Cloud API. That distinction matters: the Cloud API cannot
post to groups at all, whereas the bridge accepts a group JID and routes to it
verbatim — so a JID is passed in the same argument as a phone number. The
backup provider takes a JID in that same argument too, so group sends work
either way round.

Everything goes through that app's **high-level API**
(`whatsapp_integration.api.whatsapp.whatsapp`) rather than the low-level
`service.rest` transport. The high-level layer normalises phone numbers, picks
the right sender account for the logged-in user, and — most importantly — knows
how to read the bridge's inconsistent success responses. Calling the transport
directly meant reimplementing that interpretation here, and getting it subtly
wrong: a send the bridge had accepted was reported as a failure whenever it
answered with anything other than a plain `status: success`.

`service.rest` is kept only as a fallback for installs that predate the
high-level module.

The bridge idles aggressively, and the first request after a quiet spell tends
to time out while it wakes. Every send therefore pings the host first and
retries with backoff, treating an early failure as "still waking" rather than
"broken".

Everything here is best-effort. A failed notification must never roll back or
block the stock document that triggered it — the shop still needs the request.
"""

import time
from contextlib import contextmanager

import frappe
import requests
from frappe import _
from frappe.utils import flt, get_url_to_form

from cosmestics.api import whatsapp_providers as providers

# The bridge's own host. Pinging it is what wakes the process; the send that
# follows then lands on a warm one.
WACLIENT_HOST = "https://waclient.com"
PING_TIMEOUT = 8
SEND_ATTEMPTS = 3
# First retry is quick (the ping usually woke it); the next backs off.
BACKOFF_SECONDS = (1, 4)

# The bridge answers with any of these when it has accepted a message. Taken
# from `whatsapp_integration`'s own reading of its responses rather than guessed
# at again here — two different opinions about what "sent" means is how a
# delivered message gets logged as a failure.
ACCEPTED_STATUSES = ("success", "sent", "queued", "processing", "ok", "true")

#: …and the ones that are a refusal however the rest of the reply is shaped.
#: Mirrors `whatsapp_integration.service.rest.reports_success`, which has
#: always read these as a no.
REFUSED_STATUSES = ("error", "false", "failed")


def _settings():
	return frappe.get_cached_doc("Cosmestics POS Settings")


def warm_up() -> bool:
	"""Nudge the bridge so the real send does not pay the cold-start cost.

	Deliberately tolerant: any HTTP response at all means a process is running,
	including a 4xx, because this ping carries no credentials. Only a connection
	failure or timeout counts as still-asleep.
	"""
	try:
		requests.get(WACLIENT_HOST, timeout=PING_TIMEOUT)
		return True
	except requests.RequestException:
		return False


def _remember_failure(reason):
	"""Why the last send failed, for whoever has to explain it to a person.

	The senders below return a plain `False` — right for the callers that are
	best-effort and must not blow up a sale, wrong for the one screen where a
	cashier is standing there having pressed Send. The reason was going only to
	the Error Log, and "check the WhatsApp settings" was a guess printed in its
	place: it happened to be right for an unticked default sender and actively
	misleading for a number that is not on WhatsApp.

	Kept on `frappe.local`, so it lives exactly as long as the request that
	produced it and cannot leak into somebody else's.
	"""
	text = str(reason or "").strip()
	frappe.local.cosmestics_whatsapp_error = text or None


def _last_failure():
	return getattr(frappe.local, "cosmestics_whatsapp_error", None)


def _remember_warning(reason):
	"""Sent, but not the way it was meant to be."""
	text = str(reason or "").strip()
	frappe.local.cosmestics_whatsapp_warning = text or None


def _last_warning():
	return getattr(frappe.local, "cosmestics_whatsapp_warning", None)


def _reason_from(result) -> str | None:
	"""The bridge's own words for a refusal, if it gave any."""
	if not isinstance(result, dict):
		return None
	for key in ("message", "error", "reason", "status"):
		value = result.get(key)
		if value and str(value).lower() not in ("false", "error", "failed"):
			return str(value)[:200]
	return None


def _quiet(fn, *args, **kwargs):
	"""Run a whatsapp_integration call without its `msgprint` reaching the UI.

	Those calls announce their own success in a dialog, which is right for the
	desk and wrong here — this app reports the outcome in its own toast, and two
	notifications for one action reads as a bug.
	"""
	previous = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		return fn(*args, **kwargs)
	finally:
		frappe.flags.mute_messages = previous


#: What a message was about, so an outbox can tell a statement from a shift
#: summary. Set by `outbound()` around a send; `None` outside one.
_KIND = "cosmestics_outbound_kind"


@contextmanager
def outbound(kind: str, subject: str | None = None, reference: tuple | None = None):
	"""Name what is being sent, for the outbox.

	A context manager rather than an argument on every sender: `send_text` is
	called from two dozen places, and threading a label through all of them
	would be a change to each of those call sites for the benefit of one
	screen. What matters is only that a row can be read back later and
	understood.
	"""
	previous = getattr(frappe.local, _KIND, None)
	setattr(frappe.local, _KIND, {"kind": kind, "subject": subject, "reference": reference})
	try:
		yield
	finally:
		setattr(frappe.local, _KIND, previous)


def _record(to: str, body: str, media_url=None, filename=None, sender=None):
	"""Open an outbox row for one attempt, or `None` if it cannot be written.

	Never raises. A log that breaks the thing it is logging is worse than no
	log, and this one sits in the path of every sale notice.
	"""
	if getattr(frappe.local, "cosmestics_outbox_replaying", False):
		# A resend updates the row it came from rather than breeding new ones.
		return None
	try:
		if not frappe.db.exists("DocType", "Cosmestics Outbound Message"):
			return None
		about = getattr(frappe.local, _KIND, None) or {}
		reference = about.get("reference") or (None, None)
		doc = frappe.get_doc(
			{
				"doctype": "Cosmestics Outbound Message",
				"status": "Queued",
				"kind": about.get("kind") or "Message",
				"subject": (about.get("subject") or "")[:140] or None,
				"to_number": to,
				"is_group": 1 if is_group(to) else 0,
				"sender": sender,
				"body": body,
				"media_url": media_url,
				"filename": filename,
				"reference_doctype": reference[0],
				"reference_name": reference[1],
			}
		)
		doc.flags.ignore_permissions = True
		doc.insert()
		return doc.name
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Cosmetics POS outbox")
		return None


def _settle(name: str | None, sent: bool, error=None, provider: str | None = None):
	"""Mark an outbox row with what happened. Never raises, same reason.

	`sent_via` is not decoration. The two providers mean different things by
	success — the bridge answers once it has taken the message, the queue
	answers once it has written it down — so a row that does not say which one
	carried it cannot be read honestly afterwards. See `whatsapp_providers`.
	"""
	if not name:
		return sent
	try:
		values = {
			"status": "Sent" if sent else "Failed",
			"attempts": (frappe.db.get_value("Cosmestics Outbound Message", name, "attempts") or 0) + 1,
			"last_error": None if sent else str(error or "no reply from the bridge")[:500],
			"sent_at": frappe.utils.now() if sent else None,
			"sent_via": providers.label(provider) if provider else None,
		}
		frappe.db.set_value("Cosmestics Outbound Message", name, values, update_modified=False)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Cosmetics POS outbox")
	return sent


def send_text(to: str, message: str, sender: str | None = None) -> bool:
	"""Send one message. `to` is a phone number or a group JID.

	Returns True on success and never raises — callers are stock and sales
	documents that must not fail because a notification did.

	Which app actually carries it, and what happens when that one is down, is
	`whatsapp_providers.deliver`'s business. This function's job is the shop's:
	record the attempt, settle the row, and get out of the way.
	"""
	if not to or not message:
		return False

	# A group is a different send, whoever is asking. Routed here rather than at
	# each call site because every path that shares something — the documents
	# hub, the row-action share sheet, the staff-group notice — ends up in this
	# function, and fixing only the one that was reported would leave the others
	# failing in exactly the same way.
	if is_group(to):
		return _send_to_group(to, message)

	logged = _record(to, message, sender=sender)

	ok, provider, detail = providers.deliver("text", to=to, message=message, sender=sender)
	if ok:
		return _settle(logged, True, provider=provider)

	if not providers.order():
		frappe.log_error(
			"No WhatsApp provider is installed and configured; POS notification skipped",
			"Cosmetics POS",
		)
		return _settle(logged, False, "no WhatsApp provider is installed and configured")

	frappe.log_error(f"WhatsApp send to {to} failed: {detail}", "Cosmetics POS")
	reason = (_reason_from(detail) if isinstance(detail, dict) else detail) or _(
		"no reply from the bridge"
	)
	_remember_failure(reason)
	return _settle(logged, False, reason)


def _send_document_elsewhere(doctype: str, name: str, to: str, message: str | None) -> bool:
	"""Carry a document through a provider the integration is not.

	The integration owns a document endpoint; the other providers do not, so
	the document has to become a file first. `publish_pdf` is the same road the
	group path already takes for exactly this reason.

	Deliberately skips the integration rather than going through
	`providers.deliver`: every caller of this has just watched the integration
	refuse, and asking it again would put its timeout between the shop and the
	fallback. Returns False quietly when there is no other provider — then the
	caller's text fallback is the last word, as it was before.
	"""
	others = [p for p in providers.order() if p != providers.INTEGRATION]
	if not others:
		return False

	try:
		url = publish_pdf(doctype, name)
	except Exception as e:
		frappe.log_error(f"Could not publish {doctype} {name} as a PDF: {e}", "Cosmetics POS")
		return False
	if not url:
		return False

	body = message or f"{doctype} {name}"
	for provider in others:
		try:
			ok, _detail = providers.send_media(provider, to, body, url, f"{name}.pdf")
		except Exception:
			ok = False
		if ok:
			_remember_warning(
				_("the usual WhatsApp route refused it, so it went through {0}").format(
					providers.label(provider)
				)
			)
			return True
	return False


def send_document(doctype: str, name: str, to: str, message: str | None = None, sender: str | None = None) -> bool:
	"""Send a document as a PDF attachment.

	Uses `send_document_via_whatsapp`, which renders the document through
	ERPNext's own print format. That matters: a customer who is sent an invoice
	should receive the invoice, not a paraphrase of it, and the PDF matches what
	the shop would have printed.

	Note the integration publishes the PDF as a **public** File so the bridge can
	fetch it — the URL is unguessable but not access-controlled.
	"""
	if not to:
		return False

	# The integration's document send takes a `phone_number`, so it cannot reach
	# a group at all. The summary still goes — a group getting the text and no
	# PDF is a smaller failure than a group getting nothing, which is what
	# happened before.
	if is_group(to):
		return _send_to_group(to, message or f"{doctype} {name}")

	try:
		from whatsapp_integration.api.whatsapp.whatsapp import send_document_via_whatsapp
	except ImportError:
		# No document endpoint on this install: a text summary is better than
		# nothing, and the caller has already composed one.
		return send_text(to, message or f"{doctype} {name}", sender)

	warm_up()
	try:
		result = _quiet(
			send_document_via_whatsapp,
			doctype=doctype,
			docname=name,
			phone_number=to,
			message=message,
			sender=sender,
		)
		if _succeeded(result):
			return True
		# The bridge answered and refused. Another provider may still carry it
		# with the PDF intact, which is worth trying before dropping to text.
		if _send_document_elsewhere(doctype, name, to, message):
			return True
		_remember_failure(_reason_from(result) or _("the WhatsApp bridge refused it"))
		return False
	except Exception as e:
		frappe.log_error(f"WhatsApp document send of {doctype} {name} to {to} failed: {e}", "Cosmetics POS")

		# Rendering the PDF and sending the message are two different jobs, and
		# whichever just failed, the text is still worth sending. A print format
		# customised into an unprintable page size stopped every receipt on the
		# site going out — a far worse outcome than a customer getting the
		# figures without the letterhead.
		#
		# Attempted for any failure rather than only ones that look like the
		# renderer: guessing which exceptions are "really" a PDF problem means a
		# new wording from Chrome silently turns the fallback off. If the bridge
		# itself is what is broken, this attempt fails too and costs nothing but
		# the original error being reported, which is what would have happened.
		# Same two-step as above: the whole document through another provider
		# first, and only then the bare text.
		if _send_document_elsewhere(doctype, name, to, message):
			return True

		if message and send_text(to, message, sender):
			_remember_warning(
				_("the PDF could not be produced ({0}), so the details went as text").format(
					str(e)[:120]
				)
			)
			return True

		_remember_failure(e)
		return False


def list_senders() -> list:
	"""Sender accounts this user may send from. Empty when unconfigured."""
	try:
		from whatsapp_integration.api.whatsapp.whatsapp import get_whatsapp_senders
	except ImportError:
		return []

	try:
		return get_whatsapp_senders() or []
	except Exception:
		return []


def _integration_available() -> bool:
	"""Is the integration actually usable, not merely importable?

	The Python package being on the path is not enough: on a site where the app
	is listed but its DocTypes were never migrated, `Whatsapp Settings` does not
	exist, so every send dies resolving credentials. Checking only the import
	reported that site as healthy — which is how "WhatsApp is set up" and
	"WhatsApp cannot possibly work" came to look identical.
	"""
	try:
		import whatsapp_integration  # noqa: F401
	except ImportError:
		return False

	return bool(frappe.db.exists("DocType", "Whatsapp Settings"))


def _credentials() -> dict | None:
	"""Instance id and access token, however this install stores them.

	Never raises. The integration's own resolver throws when the single is
	missing or its controller cannot be imported, and this is called from status
	and picker endpoints where "not configured" is an answer, not an error.
	"""
	try:
		from whatsapp_integration.service.rest import get_whatsapp_settings

		creds = get_whatsapp_settings()
		if creds.get("access_token") and creds.get("instance_id"):
			return creds
	except Exception:
		pass

	if not frappe.db.exists("DocType", "Whatsapp Settings"):
		return None

	settings = frappe.db.get_singles_dict("Whatsapp Settings") or {}
	if settings.get("access_token") and settings.get("instance_id"):
		return {"access_token": settings["access_token"], "instance_id": settings["instance_id"]}
	return None


@frappe.whitelist()
def list_groups() -> dict:
	"""WhatsApp groups this instance belongs to.

	`GET /api/get_groups` on the bridge, documented alongside `/api/send`. It
	exists so nobody has to paste a raw group JID — `120363012345678901@g.us` is
	not something a shop manager can find, let alone verify they typed correctly,
	and a wrong one fails silently by delivering nowhere.

	Read-only and best-effort: a bridge that is asleep or unconfigured returns an
	empty list with a reason rather than throwing.
	"""
	creds = _credentials()
	if not creds:
		return {
			"groups": [],
			"reason": _(
				"WhatsApp is not configured on this site. Install the whatsapp_integration "
				"DocTypes and set an instance id and access token in Whatsapp Settings."
			),
		}

	warm_up()
	try:
		resp = requests.get(
			f"{WACLIENT_HOST}/api/get_groups",
			params={"instance_id": creds["instance_id"], "access_token": creds["access_token"]},
			# waclient sits behind Cloudflare, which refuses a request with no
			# User-Agent — `403, error code 1010`, answered as an HTML block page.
			# That page then fails to parse as JSON and surfaced here as "the
			# bridge did not answer", which is a different problem entirely.
			headers={
				"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
				"Accept": "application/json",
			},
			timeout=20,
		)
		payload = resp.json()
	except (requests.RequestException, ValueError) as e:
		frappe.log_error(f"Could not list WhatsApp groups: {e}", "Cosmetics POS")
		return {"groups": [], "reason": _("The WhatsApp bridge did not answer.")}

	# The bridge answers 200 with `{"status": "error", ...}` for the cases a shop
	# most needs to read — "This instance ID is inactive. Please relogin" being
	# the common one. That sentence used to be dropped on the floor, leaving an
	# empty picker and no way to tell a logged-out phone from a shop with no
	# groups. It is passed through verbatim instead.
	if isinstance(payload, dict) and str(payload.get("status", "")).lower() == "error":
		return {"groups": [], "reason": payload.get("message") or _("The bridge refused the request.")}

	groups = _parse_groups(payload)
	return {
		"groups": groups,
		"reason": None if groups else _("This WhatsApp account is not in any groups."),
	}


def _parse_groups(payload) -> list:
	"""Normalise the bridge's reply into [{id, name}].

	The envelope varies — the same bridge answers `data`, `groups` or a bare list
	depending on the call — so the shape is discovered rather than assumed, the
	way `_succeeded` treats send responses.
	"""
	rows = payload
	if isinstance(payload, dict):
		for key in ("data", "groups", "result", "message"):
			if isinstance(payload.get(key), list):
				rows = payload[key]
				break
		else:
			rows = []

	if not isinstance(rows, list):
		return []

	groups = []
	for row in rows:
		if not isinstance(row, dict):
			continue
		jid = row.get("id") or row.get("jid") or row.get("chat_id") or row.get("group_id")
		if isinstance(jid, dict):
			jid = jid.get("_serialized") or jid.get("user")
		if not jid:
			continue
		groups.append(
			{
				"id": str(jid),
				"name": row.get("name") or row.get("subject") or row.get("title") or str(jid),
			}
		)
	return groups


def _succeeded(result) -> bool:
	"""Did the bridge accept the message?

	The response shape is inconsistent, so this mirrors the integration's own
	reading of it: an explicit accepted status, or no error at all, both count.
	The "unexpected message response format" case is included deliberately — the
	bridge returns it on messages it has in fact delivered.
	"""
	if result is None:
		return False
	if isinstance(result, bool):
		return result
	if not isinstance(result, dict):
		return True

	status = str(result.get("status", "")).lower()
	# An explicit refusal, first. The bridge answers a lapsed subscription with
	# `{"status": "error", "message": "..."}` and no `error` key at all — which
	# fell through to the "no error field, so it must be fine" branch below and
	# was counted as delivered. Every message sent during an outage was recorded
	# as sent, which is the one way a message log can be worse than none.
	if status in REFUSED_STATUSES:
		return False
	if status in ACCEPTED_STATUSES:
		return True

	error = result.get("error")
	if not error or str(error).lower() == "false":
		return True

	blurb = str(result.get("message") or error or "").lower()
	if "unexpected message response" in blurb:
		return True

	# Some responses carry only a message id, nested under the bridge's own
	# envelope.
	data = result.get("data")
	if isinstance(data, dict) and data.get("key", {}).get("id"):
		return True

	return bool(result.get("id") or result.get("message_id"))


#: waclient's own send endpoint. Posted to directly for group messages — see
#: `_send_to_group` for why the integration cannot do it.
SEND_URL = f"{WACLIENT_HOST}/api/send"

#: A WhatsApp group id always ends this way. A phone number never does, which is
#: what makes the distinction safe to draw from the value itself.
GROUP_SUFFIX = "@g.us"


def is_group(to: str) -> bool:
	return bool(to) and str(to).strip().endswith(GROUP_SUFFIX)


def _send_to_group(jid: str, message: str) -> bool:
	"""Post to a WhatsApp group, through whichever provider will take it."""
	ok, provider, detail = providers.deliver("group", jid=jid, message=message)
	if not ok:
		frappe.log_error(f"WhatsApp group send to {jid} failed: {detail}", "Cosmetics POS")
	return ok


def _post_to_group(jid: str, message: str):
	"""One group post through waclient, going around the integration's transport.

	**Why this exists.** `whatsapp_integration.service.rest.send_whatsapp_message`
	builds its payload as `{"number": to_number, ...}`. waclient treats `number`
	as a phone number and expects a group to arrive as **`chat_id`** instead, so
	a group JID sent that way is not delivered — the reply comes back with no
	`data`, and the integration logs `Unexpected message format: None` and
	returns an error.

	That is precisely the failure a shop sees as "material requests are not
	reaching the group": the request is raised, the job runs, the bridge answers,
	and nothing arrives. Nothing in the chain is missing — one field is wrong,
	in an app this one does not own.

	Returns (ok, detail). Retries and failover belong to
	`whatsapp_providers.deliver`, which calls this; doing them here as well
	would multiply one send into nine.
	"""
	creds = _credentials()
	if not creds:
		return False, "WhatsApp credentials are not configured"

	payload = {
		# The field that makes this a group send rather than a phone number.
		"chat_id": jid,
		"type": "text",
		"message": message,
		"instance_id": creds.get("instance_id"),
		"access_token": creds.get("access_token"),
	}
	try:
		response = requests.post(SEND_URL, json=payload, timeout=30)
		response.raise_for_status()
		body = response.json()
		return _succeeded(body), body
	except Exception as e:
		return False, e


def _post_media_to_group(jid: str, message: str, media_url: str, filename: str):
	"""A file to a group, with `chat_id` — same reason as `_post_to_group`."""
	creds = _credentials()
	if not creds:
		return False, "WhatsApp credentials are not configured"

	payload = {
		"chat_id": jid,
		"type": "media",
		"message": message,
		"media_url": media_url,
		"filename": filename,
		"instance_id": creds.get("instance_id"),
		"access_token": creds.get("access_token"),
	}
	try:
		response = requests.post(SEND_URL, json=payload, timeout=45)
		response.raise_for_status()
		body = response.json()
		return _succeeded(body), body
	except Exception as e:
		return False, e


def _stem(filename: str | None) -> str | None:
	"""A file name with its `.pdf` taken off, if it had one."""
	if not filename:
		return filename
	return filename[:-4] if filename.lower().endswith(".pdf") else filename


def send_file(to: str, message: str, media_url: str, filename: str) -> bool:
	"""Send an attachment, to a group or a number, through whichever provider takes it.

	A provider that cannot carry files at all is not a dead end: the text still
	goes. A customer who gets the message without the PDF has been told
	something; one who gets nothing has not.
	"""
	if not to or not media_url:
		return False

	logged = _record(to, message, media_url=media_url, filename=filename)

	ok, provider, detail = providers.deliver(
		"media", to=to, message=message, media_url=media_url, filename=filename
	)
	if ok:
		return _settle(logged, True, provider=provider)

	if not providers.order():
		_settle(logged, False, "no media transport — sent as text instead")
		return send_text(to, message)

	frappe.log_error(f"WhatsApp file send to {to} failed: {detail}", "Cosmetics POS")
	# The bridge's own words, not "no reply from the bridge": "Subscription
	# expired" is the difference between a shop that knows what to do and one
	# that opens a support ticket.
	reason = _reason_from(detail) if isinstance(detail, dict) else detail
	return _settle(logged, False, reason)


def _send_media_via_integration(to: str, message: str, media_url: str, filename: str):
	"""One file send through the integration's transport. Returns (ok, detail)."""
	try:
		from whatsapp_integration.service.rest import send_whatsapp_media
	except ImportError:
		return False, "this whatsapp_integration has no media transport"

	try:
		result = _quiet(
			send_whatsapp_media,
			**{
				"to_number": to,
				"message": message,
				"media_url": media_url,
				# Without the extension: `send_whatsapp_media` adds `.pdf`
				# itself, so a name that already carried one reached the
				# customer as "statement-....pdf.pdf". The group path takes the
				# name verbatim and still wants it, so the two are normalised
				# here rather than at each call site.
				"file_name": _stem(filename),
				"country_name": None,
				"sender": None,
			},
		)
		return _succeeded(result), result
	except Exception as e:
		return False, e


def publish_pdf(doctype: str, name: str, print_format: str | None = None) -> str | None:
	"""Render a document to a PDF the bridge can fetch, and return its URL.

	**Why this exists alongside `send_document`.** The integration's own document
	send takes a `phone_number` and cannot address a group at all — see the note
	there — so a request posted to the staff group could only ever go as text.
	Rendering the PDF ourselves and publishing it turns the group send into an
	ordinary media send, which `send_file` already knows how to do.

	Public, for the same reason the CSV and the integration's own attachments
	are: waclient pulls the file over plain HTTP in a separate request, and a
	private File would come back as a login page. Unguessable, not
	access-controlled.

	Returns None rather than raising when the render fails. Every caller is a
	notification, and a print format somebody has customised into an unprintable
	page size must not be able to stop the message going out — the text still
	carries the figures.
	"""
	try:
		printed = frappe.attach_print(
			doctype,
			name,
			file_name=name.replace(" ", "-"),
			print_format=print_format or None,
		)
	except Exception as e:
		frappe.log_error(f"Could not render {doctype} {name} to PDF: {e}", "Cosmetics POS")
		return None

	try:
		doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": printed["fname"],
				"content": printed["fcontent"],
				"is_private": 0,
			}
		)
		doc.insert(ignore_permissions=True)
		# Committed so the bridge can fetch it: it reads the file over HTTP in
		# another request, which cannot see an uncommitted transaction.
		frappe.db.commit()
	except Exception as e:
		frappe.log_error(f"Could not publish the PDF of {doctype} {name}: {e}", "Cosmetics POS")
		return None

	return f"{frappe.utils.get_url()}{doc.file_url}"


def send_with_pdf(
	to: str,
	message: str,
	doctype: str,
	name: str,
	print_format: str | None = None,
) -> bool:
	"""The message, with the document's own PDF attached, to a number or a group.

	Degrades in one direction only: no PDF is still a message, but no message is
	nothing at all. So a failed render falls back to sending the text, which
	already carries what the reader needs to act.
	"""
	url = publish_pdf(doctype, name, print_format)
	if url and send_file(to, message, url, f"{name.replace(' ', '-')}.pdf"):
		return True
	return send_text(to, message)


def render_template(template: str | None, context: dict, fallback: str) -> str:
	"""A shop's own wording where they have set one, ours where they have not.

	Rendered rather than formatted so the template can loop over the items — the
	whole point of letting a shop write it is that they know which of their
	fields matter. A broken template falls back to the built-in text rather than
	killing the notification: a message in the wrong words beats no message, and
	the error goes to the log where somebody can fix the template.
	"""
	if not template or not str(template).strip():
		return fallback

	try:
		return frappe.render_template(str(template), context).strip() or fallback
	except Exception as e:
		frappe.log_error(f"WhatsApp message template failed: {e}", "Cosmetics POS")
		return fallback


def publish_csv(filename: str, columns: list, rows: list) -> str | None:
	"""Write rows to a CSV the bridge can fetch, and return its URL.

	**Public, like the integration's own PDF attachments.** waclient pulls the
	file over plain HTTP, so a private File would come back as a login page.
	The URL is unguessable but not access-controlled — the same trade the
	document send already makes, restated here because it is easy to miss when
	the payload is a list of customer balances rather than one invoice.

	A CSV rather than a prettier format because the thing anybody does with a
	shared list is open it in a spreadsheet, and every phone can.
	"""
	if not rows:
		return None

	import csv
	import io

	buffer = io.StringIO()
	writer = csv.writer(buffer)
	writer.writerow([c.get("label", c.get("key")) for c in columns])
	for row in rows:
		writer.writerow([row.get(c["key"], "") for c in columns])

	doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": filename if filename.endswith(".csv") else f"{filename}.csv",
			"content": buffer.getvalue(),
			"is_private": 0,
		}
	)
	doc.insert(ignore_permissions=True)
	# Committed so the bridge can fetch it: it reads the file over HTTP in
	# another request, which cannot see an uncommitted transaction.
	frappe.db.commit()

	return f"{frappe.utils.get_url()}{doc.file_url}"


@frappe.whitelist()
def status() -> dict:
	"""Can this site actually deliver a WhatsApp message right now?

	Used by the till so it can say whether anybody will be told, rather than
	claiming a message was sent because one was queued. Every field is a
	separate reason it might not work, because they need different fixes.
	"""
	settings = _settings()
	group = settings.whatsapp_group_jid
	installed = _integration_available()
	creds = _credentials() if installed else None

	if not settings.notify_material_request:
		reason = "WhatsApp notices are switched off in settings."
	elif not group:
		reason = "No staff group is chosen in settings."
	elif not installed:
		reason = (
			"whatsapp_integration is not installed on this site — its DocTypes are "
			"missing, so there is nowhere for the credentials to live."
		)
	elif not creds:
		reason = "WhatsApp is installed but has no instance id or access token."
	else:
		reason = None

	return {
		"usable": reason is None,
		"reason": reason,
		"group": group,
		"is_group": is_group(group),
		"installed": installed,
	}


@frappe.whitelist(methods=["POST"])
def send_material_request(name: str) -> dict:
	"""Post one material request to the staff group, now.

	The submit hook already queues this, but a queued job that failed leaves
	nothing a shop can retry — the request is submitted and cannot be submitted
	again. This is the retry, and the way to test the group is reachable without
	raising a fake request to do it.
	"""
	doc = frappe.get_doc("Material Request", name)
	if not frappe.has_permission("Material Request", "read", doc=doc.name):
		frappe.throw(_("You do not have permission to send {0}").format(name))

	state = status()
	if not state["usable"]:
		return {"sent": False, "message": state["reason"], **state}

	sent = send_to_staff_group(format_material_request(doc))
	return {
		"sent": bool(sent),
		"message": _("{0} posted to the staff group").format(name)
		if sent
		else _("WhatsApp accepted nothing — check the Error Log for the reply"),
		**state,
	}


def send_to_staff_group(message: str) -> bool:
	"""Post to the configured staff group."""
	try:
		settings = _settings()
	except Exception:
		return False

	if not settings.notify_material_request or not settings.whatsapp_group_jid:
		return False

	target = settings.whatsapp_group_jid

	# A group and a phone number are two different sends. The integration only
	# knows how to do the second — it puts whatever it is given in the `number`
	# field, which waclient will not route to a group.
	if is_group(target):
		return _send_to_group(target, message)

	return send_text(target, message, settings.whatsapp_sender or None)


@frappe.whitelist(methods=["POST"])
def test_whatsapp(to: str, message: str | None = None):
	"""Send a test message, reporting each stage separately.

	Split out because "it never arrived" has three very different causes — the
	bridge asleep, the credentials wrong, or the number malformed — and the shop
	needs to know which one it is looking at.
	"""
	warmed = warm_up()
	installed = _integration_available()
	groups = list_groups()
	sent = send_text(
		to,
		message or "Cosmetics POS test message — if you can read this, sending works.",
	)
	return {
		"integration_installed": installed,
		"bridge_reachable": warmed,
		"senders": [s.get("value") for s in list_senders()],
		"groups": groups["groups"],
		"sent": sent,
		"hint": None
		if sent
		else (
			groups.get("reason")
			or "whatsapp_integration is not usable on this site — its DocTypes are missing"
			if not installed
			else "Bridge did not respond at all — check waclient is running"
			if not warmed
			else "Bridge is awake but rejected the send; check access token, instance id and the number/JID"
		),
	}


@frappe.whitelist()
def contact_numbers(
	doctype: str | None = None, name: str | None = None, party: str | None = None
) -> dict:
	"""Phone numbers already on file for whoever this document is about.

	Typing a customer's number by hand to send them their own invoice is both the
	slowest part of sharing and the only part that can silently fail — a digit
	wrong and the message goes to a stranger, with a delivery receipt saying it
	worked.

	Looks in the two places a shop actually keeps a number: the party record
	itself (`mobile_no`, then `phone`), and any linked Contact. Returned labelled
	rather than picked for them — "which of these two numbers" is a question the
	cashier can answer and the server cannot.
	"""
	if not party and doctype and name:
		party = _party_of(doctype, name)

	if not party:
		return {"party": None, "numbers": []}

	numbers = []
	seen = set()

	def add(number, label):
		digits = str(number or "").strip()
		if not digits or digits in seen:
			return
		seen.add(digits)
		numbers.append({"number": digits, "label": label})

	for party_type in ("Customer", "Supplier"):
		if not frappe.db.exists(party_type, party):
			continue
		# Read through the meta rather than assuming: Customer carries `mobile_no`
		# but not `phone`, Supplier the other way round on some versions, and a
		# missing column is a hard SQL error rather than a null.
		meta = frappe.get_meta(party_type)
		name_field = f"{frappe.scrub(party_type)}_name"
		wanted = [f for f in ("mobile_no", "phone", name_field) if meta.has_field(f)]
		row = frappe.db.get_value(party_type, party, wanted, as_dict=True) if wanted else None
		if row:
			label = row.get(name_field) or party
			add(row.get("mobile_no"), label)
			add(row.get("phone"), f"{label} (landline)")
		break

	# Contacts hang off Dynamic Link, which is how ERPNext models "this person
	# belongs to that customer" — reading Contact directly would miss anyone
	# attached to more than one party.
	for contact in frappe.get_all(
		"Dynamic Link", filters={"link_name": party, "parenttype": "Contact"}, pluck="parent"
	):
		doc = frappe.db.get_value(
			"Contact", contact, ["first_name", "last_name", "mobile_no", "phone"], as_dict=True
		)
		if not doc:
			continue
		who = " ".join(filter(None, [doc.first_name, doc.last_name])) or contact
		add(doc.mobile_no, who)
		add(doc.phone, f"{who} (landline)")
		# `Contact.mobile_no` and `Contact.phone` are derived: ERPNext fills them
		# from whichever row of the contact's phone table is flagged primary. A
		# number entered without that flag — which is what happens when somebody
		# adds a second number, or imports a list — left the contact reading as
		# having none at all, and the shop with a WhatsApp button that would not
		# press. The rows themselves are where the numbers actually are.
		for row in frappe.get_all(
			"Contact Phone",
			filters={"parent": contact},
			fields=["phone", "is_primary_mobile_no"],
			order_by="is_primary_mobile_no desc, idx asc",
		):
			add(row.phone, who if row.is_primary_mobile_no else f"{who} (other)")

	return {"party": party, "numbers": numbers}


def _party_of(doctype: str, name: str) -> str | None:
	"""Whose document this is, whatever the doctype calls the field."""
	meta = frappe.get_meta(doctype)
	for field in ("customer", "supplier", "party", "party_name"):
		if meta.has_field(field):
			value = frappe.db.get_value(doctype, name, field)
			if value:
				return value
	return None


@frappe.whitelist(methods=["POST"])
def share(
	to: str,
	message: str,
	sender: str | None = None,
	doctype: str | None = None,
	name: str | None = None,
	csv_columns: list | str | None = None,
	csv_rows: list | str | None = None,
	filename: str | None = None,
) -> dict:
	"""Share something from a list view on WhatsApp.

	Two shapes, deliberately one endpoint. Given a `doctype` and `name` the real
	PDF goes out with the text as its caption, so sharing an invoice from any
	screen sends the invoice rather than a description of it. Given neither — a
	reorder line, a stock figure, a row from a report — the text is the message,
	because there is no document to render.

	Composing the text is the caller's job. The rows on screen are already
	formatted, labelled and filtered by the user, and rebuilding that server-side
	would produce a message that does not match what they were looking at.

	`to` is a phone number or a group JID; both go through the same send.
	"""
	if not to:
		frappe.throw(_("Say where to send it"))
	if not message or not message.strip():
		frappe.throw(_("There is nothing to send"))

	# Anything left over from an earlier send in this request would be reported
	# as the reason for this one.
	_remember_failure(None)
	_remember_warning(None)

	sender = sender or _settings().whatsapp_sender or None

	if isinstance(csv_columns, str):
		csv_columns = frappe.parse_json(csv_columns)
	if isinstance(csv_rows, str):
		csv_rows = frappe.parse_json(csv_rows)

	attached = None
	if doctype and name:
		# Read permission is checked on the real document: this endpoint must not
		# become a way to render a PDF of anything on the site by naming it.
		if not frappe.has_permission(doctype, "read", doc=name):
			frappe.throw(_("You do not have permission to share {0} {1}").format(doctype, name))
		sent = send_document(doctype, name, to, message, sender)
	elif csv_rows and csv_columns:
		# A list goes as a file as well as text. The message is readable on the
		# phone; the CSV is what somebody actually works from.
		attached = publish_csv(filename or "list", csv_columns, csv_rows)
		sent = (
			send_file(to, message, attached, (filename or "list") + ".csv")
			if attached
			else send_text(to, message, sender)
		)
	else:
		sent = send_text(to, message, sender)

	reason = None if sent else _last_failure()
	warning = _last_warning() if sent else None

	if sent and warning:
		return {
			"sent": True,
			"to": to,
			"attached": attached,
			"warning": warning,
			"message": _("Sent to {0}, but {1}").format(to, warning),
		}

	return {
		"sent": bool(sent),
		"to": to,
		"attached": attached,
		"reason": reason,
		# The reason when there is one. "Check the WhatsApp settings" only when
		# there genuinely is nothing more to say — as a standing answer it sent
		# shops looking through a settings page that was already correct.
		"message": _("Sent to {0}").format(to)
		if sent
		else _("Could not send to {0}: {1}").format(to, reason)
		if reason
		else _("Could not send to {0} — check the WhatsApp settings").format(to),
	}


def app_url(path: str) -> str:
	"""A link into this app, not into the desk.

	`get_url_to_form` points at `/app/material-request/…`, which opens ERPNext's
	desk — a screen most shop staff cannot use and some cannot even reach. The
	people this message goes to live in the POS, so the link should land there.
	"""
	return f"{frappe.utils.get_url()}/pos{path}"


#: Units of measure that tell a customer nothing. ERPNext stamps every item with
#: "Nos" on creation and nobody in a cosmetics shop has ever changed it, so the
#: field carries no information — but a bare number carries none either. These
#: are spoken as "pc"/"pcs"; a unit somebody actually chose (Box, Carton,
#: Dozen) is their own word and is printed as they wrote it.
PLACEHOLDER_UOMS = {
	"nos", "no", "nr", "number", "numbers",
	"unit", "units", "each", "ea",
	"pc", "pcs", "piece", "pieces",
}


def quantity(qty, uom: str | None = None) -> str:
	"""How many, in a word — "1pc", "72pcs", "3 Box".

	A count next to a price is two bare numbers, and a reader has to work out
	which is which: "72 x 160" could be read either way round. Naming the unit
	settles it at a glance and costs three characters.

	Pluralising is only safe for the unit this function supplies itself, so an
	explicit UOM is printed verbatim: "Boxs" would be worse than "3 Box".
	"""
	count = flt(qty)
	number = f"{count:g}"
	word = (uom or "").strip()
	if not word or word.lower() in PLACEHOLDER_UOMS:
		return f"{number}pc" if count == 1 else f"{number}pcs"
	return f"{number} {word}"


def _table(headers: list, rows: list) -> str:
	"""A fixed-width table, wrapped in a WhatsApp code block.

	WhatsApp renders text between triple backticks in a monospace font, which is
	the only way to get columns that line up on a phone — proportional text
	turns any amount of padding into a ragged mess. Widths are measured from the
	content so a long item name does not push the numbers out of alignment.

	Long names are truncated rather than wrapped: a wrapped cell breaks the
	column for every row beneath it, and the request already carries a link to
	the full document.
	"""
	widths = [len(h) for h in headers]
	for row in rows:
		for i, cell in enumerate(row):
			widths[i] = max(widths[i], len(str(cell)))

	def line(cells):
		# Last column is not padded — trailing spaces just widen the block.
		out = []
		for i, cell in enumerate(cells):
			text = str(cell)
			out.append(text if i == len(cells) - 1 else text.ljust(widths[i]))
		return "  ".join(out).rstrip()

	body = [line(headers), line(["-" * w for w in widths])]
	body += [line(r) for r in rows]
	return "```\n" + "\n".join(body) + "\n```"


def request_customer(doc) -> str | None:
	"""Whose account a request is being brought in for, if anyone's.

	This app's own field first — ERPNext blanks the standard `customer` on every
	request type except "Customer Provided", so a name typed there on a transfer
	is silently discarded, which is exactly why the custom field exists (see
	`install.ensure_material_request_customer_field`). The standard field is
	still read as a fallback, for requests raised in the desk on a type that
	keeps it.
	"""
	for field in ("cosmestics_for_customer", "customer"):
		value = doc.get(field) if hasattr(doc, "get") else None
		if value:
			return value
	return None


def format_material_request(doc) -> str:
	"""What is needed, who is asking, and who it is for.

	Leads with the goods rather than with document metadata: the person reading
	this on a phone is being asked to fetch something, and the reference number
	only matters once they have decided to.

	The operator and the customer account come after the table for the same
	reason. They are what the reader needs *once they have decided to act* — who
	to hand it to, and whose name to put on it — and putting them first would
	push the list of items off a phone screen.

	A shop that wants different wording sets a template in POS Settings; this is
	what they get until they do. See `render_template`.
	"""
	rows = []
	for item in doc.items:
		name = item.item_name or item.item_code
		rows.append(
			[
				f"{flt(item.qty):g}",
				name if len(name) <= 24 else name[:23] + "…",
				item.warehouse or "—",
			]
		)

	table = _table(["Qty", "Item", "To"], rows)
	operator = frappe.utils.get_fullname(doc.owner)
	customer = request_customer(doc)
	link = app_url("/documents/material-request")

	lines = [
		"*Stock request*",
		f"{doc.name} · {doc.material_request_type}",
		"",
		table,
	]

	if getattr(doc, "set_from_warehouse", None):
		lines.append(f"From: {doc.set_from_warehouse}")

	lines.append(f"Needed by: {doc.schedule_date or 'as soon as possible'}")
	lines.append(f"Requested by: {operator}")
	# Only when there is one. "For: —" on the nine requests out of ten that are
	# for the shelf is a line that teaches the reader to skip the block.
	if customer:
		lines.append(f"For customer: {customer}")
	lines.append("")
	lines.append(link)

	fallback = "\n".join(lines)

	try:
		template = _settings().get("material_request_template")
	except Exception:
		return fallback

	return render_template(
		template,
		{
			"doc": doc,
			"operator": operator,
			"customer": customer,
			"items": table,
			"link": link,
		},
		fallback,
	)


def on_material_request_submit(doc, method=None):
	"""Hooked on Material Request `on_submit`.

	Enqueued rather than inline: waking the bridge and sending can take several
	seconds, and nobody at a till should wait on that.
	"""
	try:
		settings = _settings()
		if not settings.notify_material_request:
			return
	except Exception:
		return

	queue_material_request_notice(doc.name)


def queue_material_request_notice(docname: str):
	"""Hand the send to a worker, and never let that failure reach the caller.

	**This is where an "internal server error after submit" came from.** The
	enqueue used to be written as

	    frappe.enqueue(..., enqueue_after_commit=True)

	inside a `try`, on the assumption that the `try` covered it. It does not:
	`enqueue_after_commit` does not enqueue anything — it registers the call on
	`frappe.db.after_commit`, which Frappe runs *after* the `COMMIT` statement,
	long outside this function and outside any `except` it has. A Redis that is
	down, full or unreachable therefore threw from inside `db.commit()` during
	request teardown, which is a 500 the browser sees as "Internal Server
	Error" — with the Material Request already committed and sitting there,
	perfectly saved. Save it, submit it, and the app reports a crash for a
	request that worked.

	So the callback registered here does its own enqueuing, wrapped. The
	transaction has already committed by the time it runs, which is what
	`enqueue_after_commit` was for; the difference is that its failure is logged
	rather than raised.
	"""

	def _enqueue():
		try:
			frappe.enqueue(
				"cosmestics.api.notifications._enqueued_material_request_notice",
				queue="short",
				docname=docname,
			)
		except Exception as e:
			frappe.log_error(
				f"Could not queue the WhatsApp notice for {docname}: {e}", "Cosmetics POS"
			)

	try:
		frappe.db.after_commit.add(_enqueue)
	except Exception as e:
		# Older Frappe, or a context with no callback manager. Registering the
		# callback is the only part that can still fail here, and the request
		# itself must survive it.
		frappe.log_error(
			f"Could not schedule the WhatsApp notice for {docname}: {e}", "Cosmetics POS"
		)


def _enqueued_material_request_notice(docname: str):
	with outbound("Material request", docname, ("Material Request", docname)):
		return _material_request_notice(docname)


def _material_request_notice(docname: str):
	"""Post one request to the staff group, with the document attached.

	**A PDF rather than a CSV.** The list used to go as a spreadsheet, on the
	reasoning that whoever buys the stock works from one. In practice the group
	is read on a phone, where a CSV opens in nothing, and the shop asked for the
	document itself — the same thing they would have printed and handed over.
	The message still carries the table, so the request is readable without
	opening anything at all.
	"""
	doc = frappe.get_doc("Material Request", docname)
	message = format_material_request(doc)

	settings = _settings()
	target = settings.whatsapp_group_jid
	if not target:
		return

	send_with_pdf(
		target,
		message,
		"Material Request",
		docname,
		settings.get("material_request_print_format"),
	)


# --------------------------------------------------------------------------
# Deliveries
# --------------------------------------------------------------------------


def format_delivery_dispatch(doc) -> str:
	"""A parcel has left the shop, and this is who is bringing it.

	Written for the *customer*, because they are the one who cannot see any of
	it otherwise: the rider's name and number so they know who is knocking, and
	the address the shop is working from so a wrong one can be corrected while
	the rider is still moving. The manager gets the same message rather than a
	second, terser one — two wordings of the same event is how a shop ends up
	reconciling two different stories.
	"""
	where = ", ".join(filter(None, [(doc.address or "").strip(), (doc.landmark or "").strip()]))

	lines = [
		"*Delivery on the way*",
		f"{doc.name}" + (f" · {doc.sales_invoice}" if doc.sales_invoice else ""),
		"",
		f"To: {doc.customer_name or doc.customer or '—'}",
		f"Rider: {doc.rider_name or doc.rider or '—'}"
		+ (f" · {doc.rider_phone}" if doc.rider_phone else ""),
	]

	if doc.courier:
		lines.append(f"Courier: {doc.courier}")
	if where:
		lines.append(f"Address: {where}")
	if doc.map_location:
		lines.append(f"Pin: {doc.map_location}")
	if doc.delivery_instructions:
		lines.append(f"Note: {doc.delivery_instructions}")
	if doc.dispatched_at:
		lines.append(f"Dispatched: {frappe.utils.format_datetime(doc.dispatched_at)}")

	fallback = "\n".join(lines)

	try:
		template = _settings().get("delivery_template")
	except Exception:
		return fallback

	return render_template(
		template,
		{
			"doc": doc,
			"customer": doc.customer_name or doc.customer,
			"rider": doc.rider_name or doc.rider,
			"rider_phone": doc.rider_phone,
			"address": where,
		},
		fallback,
	)


def queue_delivery_dispatch_notice(name: str):
	"""Same after-commit discipline as the material request — see
	`queue_material_request_notice` for why the enqueue is wrapped rather than
	handed `enqueue_after_commit`."""
	try:
		if not _settings().get("notify_delivery_dispatch"):
			return
	except Exception:
		return

	def _enqueue():
		try:
			frappe.enqueue(
				"cosmestics.api.notifications._enqueued_delivery_dispatch_notice",
				queue="short",
				name=name,
			)
		except Exception as e:
			frappe.log_error(f"Could not queue the dispatch notice for {name}: {e}", "Cosmetics POS")

	try:
		frappe.db.after_commit.add(_enqueue)
	except Exception as e:
		frappe.log_error(f"Could not schedule the dispatch notice for {name}: {e}", "Cosmetics POS")


def _enqueued_delivery_dispatch_notice(name: str):
	with outbound("Delivery", name, ("Cosmestics Delivery", name)):
		return _delivery_dispatch_notice(name)


def _delivery_dispatch_notice(name: str):
	"""The customer, then the manager. Both best-effort and independent."""
	doc = frappe.get_doc("Cosmestics Delivery", name)
	settings = _settings()
	message = format_delivery_dispatch(doc)

	sent_to = []

	# The customer gets the label as well as the text: it is the same slip that
	# is taped to their carton, so "is this mine?" has an answer on the phone.
	customer_number = (doc.contact_phone or "").strip()
	if customer_number and send_with_pdf(
		customer_number,
		message,
		"Cosmestics Delivery",
		name,
		settings.get("delivery_print_format"),
	):
		sent_to.append(customer_number)

	manager = (settings.get("manager_whatsapp") or "").strip()
	# Skipped when it is the same number — a manager delivering to themselves
	# does not need it twice.
	if manager and manager != customer_number and send_text(manager, message):
		sent_to.append(manager)

	return sent_to


# --------------------------------------------------------------------------
# Reversals
# --------------------------------------------------------------------------


def format_shift_close(closing) -> str:
	"""What the shop took on one shift, as a message a manager can read on a phone.

	Built from the **closing entry itself** rather than recomputed from the
	sales. That document is what the shift was reconciled against — its
	payment rows are the opening float, what was taken, what was paid out and
	what was actually counted — so a summary derived from anything else could
	disagree with the paperwork the shop keeps.

	The difference line is the point of the whole message: it is the one number
	that says whether the drawer matched, and it is stated even when it is zero
	so silence never has to be interpreted.
	"""
	opening = frappe.db.get_value(
		"POS Opening Entry",
		closing.pos_opening_entry,
		["user", "period_start_date"],
		as_dict=True,
	) or frappe._dict()

	from cosmestics.overrides.shift_roster import roster_users

	try:
		cashiers = sorted(roster_users(frappe.get_doc("POS Opening Entry", closing.pos_opening_entry)))
	except Exception:
		cashiers = [opening.user] if opening.get("user") else []

	def money(value):
		return frappe.utils.fmt_money(flt(value), currency=closing.get("currency"))

	rows = []
	difference = 0.0
	for row in closing.payment_reconciliation:
		difference += flt(row.difference)
		# Modes that never moved are left out. A till accepts six tenders and
		# most shifts use two, so listing the rest puts four rows of 0.00 between
		# the manager and the figures — on a phone that is most of the message. A
		# mode with a discrepancy is always shown, even at zero expected, because
		# that is the row worth reading.
		if not flt(row.expected_amount) and not flt(row.closing_amount) and not flt(row.difference):
			continue
		rows.append(
			[
				row.mode_of_payment,
				money(row.expected_amount),
				money(row.closing_amount),
			]
		)

	# A shift that took nothing has no table worth drawing — an empty code block
	# reads as a broken message.
	table = _table(["Mode", "Expected", "Counted"], rows) if rows else _("Nothing was taken this shift.")

	lines = [
		"*Shift closed*",
		f"{closing.pos_profile} · {closing.name}",
		"",
		table,
		f"Takings: {money(closing.grand_total)}",
		f"Net difference: {money(difference)}",
	]
	if abs(difference) < 0.005:
		lines.append("The drawer balanced.")
	elif difference < 0:
		lines.append("The drawer is SHORT.")
	else:
		lines.append("The drawer is OVER.")

	lines.append("")
	lines.append(f"Opened: {str(opening.get('period_start_date') or '')[:16]}")
	lines.append(f"Closed: {str(closing.period_end_date or '')[:16]}")
	if cashiers:
		lines.append("Cashiers: " + ", ".join(frappe.utils.get_fullname(u) or u for u in cashiers))

	return "\n".join(lines)


def on_shift_close(doc, method=None):
	"""Send the manager the shift summary when a till is closed.

	Hooked on `POS Closing Entry.on_submit`, so it fires however the shift was
	closed — from the till, or from the desk by somebody tidying up.

	Best-effort, like every other notice here: a message that cannot be sent must
	never roll back the closing entry. A shift that will not close is the worst
	failure this app has, and it has happened before.
	"""
	try:
		settings = _settings()
		if not settings.get("notify_shift_close"):
			return
		manager = (settings.get("manager_whatsapp") or "").strip()
		if not manager:
			return
		with outbound("Shift summary", doc.name, ("POS Closing Entry", doc.name)):
			send_text(manager, format_shift_close(doc))
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Cosmetics POS")


def format_sales_return(doc) -> str:
	"""A sale has been reversed, in the customer's own terms.

	Amounts are printed positive. The credit note is correctly negative and the
	customer does not care: they are being told how much is coming back, not
	reading a ledger.
	"""
	total = abs(flt(doc.rounded_total or doc.grand_total))
	rows = [
		[
			f"{abs(flt(item.qty)):g}",
			(item.item_name or item.item_code)[:24],
		]
		for item in doc.items
	]

	lines = [
		"*Sale reversed*",
		f"{doc.name}" + (f" · against {doc.return_against}" if doc.return_against else ""),
		"",
		_table(["Qty", "Item"], rows),
		f"Refund: {frappe.utils.fmt_money(total, currency=doc.currency)}",
		# Which of the two routes it took. A customer told "refunded" who then
		# finds nothing in their hand is the complaint this line prevents: a
		# credit refund sits on their account until they spend it.
		f"Method: {'cash' if doc.get('is_pos') else 'credit to your account'}",
		f"Handled by: {frappe.utils.get_fullname(doc.owner)}",
	]
	return "\n".join(lines)


def on_sales_invoice_submit(doc, method=None):
	"""Hooked on Sales Invoice `on_submit`; acts only on credit notes.

	A reversal is the one thing that happens to a sale after the customer has
	walked away, so it is the one they cannot see for themselves. Every other
	branch of this hook is deliberately a no-op — an ordinary sale already gets
	its receipt at the counter.
	"""
	if not doc.get("is_return"):
		return

	try:
		if not _settings().get("notify_sales_return"):
			return
	except Exception:
		return

	def _enqueue():
		try:
			frappe.enqueue(
				"cosmestics.api.notifications._enqueued_sales_return_notice",
				queue="short",
				docname=doc.name,
			)
		except Exception as e:
			frappe.log_error(f"Could not queue the reversal notice for {doc.name}: {e}", "Cosmetics POS")

	try:
		frappe.db.after_commit.add(_enqueue)
	except Exception as e:
		frappe.log_error(f"Could not schedule the reversal notice for {doc.name}: {e}", "Cosmetics POS")


def _enqueued_sales_return_notice(docname: str):
	doc = frappe.get_doc("Sales Invoice", docname)

	with outbound("Sale reversed", docname, ("Sales Invoice", docname)):
		return _send_sales_return(doc, docname)


def _send_sales_return(doc, docname: str):
	message = format_sales_return(doc)
	numbers = contact_numbers(doctype="Sales Invoice", name=docname).get("numbers") or []
	# A walk-in has no number on file, and most returns are walk-ins — so the
	# customer's copy is skipped, not the manager's. Money going back across the
	# counter is exactly what a manager wants told, whoever it went to.
	to = numbers[0]["number"] if numbers else None
	if to and not send_text(to, message):
		to = None

	try:
		manager = (_settings().get("manager_whatsapp") or "").strip()
	except Exception:
		manager = None
	if manager and manager != to:
		send_text(manager, message)

	return to


def payment_summary(doc) -> str:
	"""How a sale was paid, in one line — every tender, not just the first.

	Exposed to Jinja (see `jinja` in hooks) for the shop's own "New Sale"
	notification. Its template read `doc.payments[0].mode_of_payment`, which
	names only the first row: a sale split across cash and M-Pesa was announced
	to the group as *Cash*, and the M-Pesa half vanished from the one place the
	day is reconciled against.

	* one tender, fully paid — just its name, as the template always printed
	* a split — each tender with what it actually took, cash net of change
	* nothing paid — says so, because on account *is* the payment information
	* part-paid — the tenders, then what is still owed
	"""
	from cosmestics.api.sale_changes import _net_payments

	outstanding = flt(doc.get("outstanding_amount"))
	rows = _net_payments(doc)
	if not rows:
		return _("On account (credit)")

	merged = {}
	for r in rows:
		merged[r["mode_of_payment"]] = merged.get(r["mode_of_payment"], 0) + flt(r["amount"])

	def money(value):
		return frappe.utils.fmt_money(value, precision=2)

	if len(merged) == 1 and outstanding <= 0:
		line = next(iter(merged))
	else:
		line = " + ".join(f"{mode} {money(amount)}" for mode, amount in merged.items())

	if outstanding > 0:
		line += " · " + _("{0} on account").format(money(outstanding))
	return line


def _sale_group_targets() -> list:
	"""Where the shop's sale announcements go: [(group, sender)].

	Read from its own Sales Invoice notifications on the WhatsApp Group channel
	rather than a second setting, so a correction lands in the same group the
	sale was announced in. The staff group from POS Settings is the fallback.
	"""
	targets = []
	if frappe.get_meta("Notification").has_field("whatsapp_group_jid"):
		for row in frappe.get_all(
			"Notification",
			filters={
				"enabled": 1,
				"document_type": "Sales Invoice",
				"channel": "WhatsApp Group",
			},
			fields=["whatsapp_group_jid", "whatsapp_sender"],
		):
			jid = (row.whatsapp_group_jid or "").strip()
			if jid and jid not in {t[0] for t in targets}:
				targets.append((jid, row.whatsapp_sender or None))

	if not targets:
		try:
			settings = _settings()
			if settings.get("whatsapp_group_jid"):
				targets.append((settings.whatsapp_group_jid, settings.get("whatsapp_sender") or None))
		except Exception:
			pass
	return targets


def format_payment_change(old: str, new: str, was: str, became: str, changed_by: str) -> str:
	doc = frappe.get_doc("Sales Invoice", new)
	return "\n".join(
		[
			"*Payment method changed*",
			"",
			f"Customer: {doc.customer_name or doc.customer}",
			f"Invoice: {old} → {new}",
			f"Amount: {doc.currency} {frappe.utils.fmt_money(doc.rounded_total or doc.grand_total, precision=2)}",
			f"Was: {was}",
			f"Now: {became}",
			f"Changed by: {changed_by}",
		]
	)


def queue_payment_change_notice(old: str, new: str, was: str, became: str, changed_by: str):
	"""After commit and off the request, like every other notice here.

	`became`, not `now`: `frappe.enqueue` takes a `now` of its own (run inline),
	so a keyword of that name never reaches the job — the notice was logged as
	"missing 1 required positional argument" and never sent.
	"""

	def _enqueue():
		try:
			frappe.enqueue(
				"cosmestics.api.notifications._enqueued_payment_change_notice",
				queue="short",
				old=old,
				new=new,
				was=was,
				became=became,
				changed_by=changed_by,
			)
		except Exception as e:
			frappe.log_error(f"Could not queue the payment change notice for {new}: {e}", "Cosmetics POS")

	try:
		frappe.db.after_commit.add(_enqueue)
	except Exception as e:
		frappe.log_error(f"Could not schedule the payment change notice for {new}: {e}", "Cosmetics POS")


def _group_text_with_sender(jid: str, message: str, sender: str | None) -> bool:
	"""A group post that keeps the integration's choice of sending account.

	`whatsapp_integration.service.groups.send_group_text` picks which waclient
	account posts, which `_post_to_group` cannot do — so it stays the first
	attempt here rather than being folded into the switch and losing that.

	When it fails, the remaining providers are tried without a sender, because
	none of them has the concept. A notice posted from the wrong account is
	still a notice; a notice not posted is the failure this whole module exists
	to stop.
	"""
	chain = providers.order()

	if providers.INTEGRATION in chain:
		try:
			from whatsapp_integration.service.groups import send_group_text

			if send_group_text(jid, message, sender):
				return True
		except Exception:
			# Including ImportError: an install without the groups module is
			# just a provider that cannot do this, same as one that refused.
			pass

	for provider in chain:
		if provider == providers.INTEGRATION:
			continue
		try:
			ok, _detail = providers.send_group(provider, jid, message)
		except Exception:
			ok = False
		if ok:
			return True
	return False


def _enqueued_payment_change_notice(old: str, new: str, was: str, became: str, changed_by: str) -> int:
	message = format_payment_change(old, new, was, became, changed_by)
	sent = 0
	with outbound("Payment changed", new, ("Sales Invoice", new)):
		for jid, sender in _sale_group_targets():
			ok = (
				_group_text_with_sender(jid, message, sender)
				if is_group(jid)
				else send_text(jid, message, sender)
			)
			sent += 1 if ok else 0
	return sent


def _owner_targets() -> list:
	"""Where an undo is reported: [(number_or_jid, sender)].

	The owner's own number, not the sales group. A void and a closed quote are
	about somebody's work being undone — the owner asked to be told, and posting
	that to the whole staff group is a different act from announcing a sale.

	The group is the fallback only when no owner number is set, so a shop that
	has not filled that in still gets told rather than silently getting nothing.
	"""
	try:
		manager = (_settings().get("manager_whatsapp") or "").strip()
	except Exception:
		manager = ""
	if manager:
		try:
			sender = _settings().get("whatsapp_sender") or None
		except Exception:
			sender = None
		return [(manager, sender)]
	return _sale_group_targets()


def _announce_to_owner(message: str) -> int:
	sent = 0
	for to, sender in _owner_targets():
		if is_group(to):
			ok = _group_text_with_sender(to, message, sender)
		else:
			ok = send_text(to, message, sender)
		sent += 1 if ok else 0
	return sent


def _owner_notices_on() -> bool:
	"""Whether voids and closed quotes are reported.

	A missing value counts as on. The setting arrives with a migration, and on a
	Single doctype an unsaved field reads as `None` until somebody opens the
	form and saves it — so reading `None` as off would mean the shop that
	upgraded gets silence instead of the feature, with nothing on screen to say
	why.
	"""
	try:
		value = _settings().get("notify_sale_changes")
	except Exception:
		return False
	return True if value is None else bool(value)


def format_sale_void(doc, reason: str | None, voided_by: str) -> str:
	"""A sale that has been taken back off the books, in the owner's terms."""
	total = abs(flt(doc.rounded_total or doc.grand_total))
	rows = [
		[f"{abs(flt(item.qty)):g}", (item.item_name or item.item_code)[:24]] for item in doc.items
	]
	lines = [
		"*Sale voided*",
		f"{doc.name} · {doc.customer_name or doc.customer}",
		f"Sold on {frappe.utils.formatdate(doc.posting_date)} by {frappe.utils.get_fullname(doc.owner)}",
		"",
		_table(["Qty", "Item"], rows),
		f"Taken back: {frappe.utils.fmt_money(total, currency=doc.currency)}",
		# Said plainly, because this is the difference between a void and a
		# return: nothing was refunded, the sale simply never happened.
		"Stock and accounts reversed — the goods are back on the shelf.",
		f"Voided by: {voided_by}",
	]
	if (reason or "").strip():
		lines.append(f"Reason: {reason.strip()}")
	return "\n".join(lines)


def queue_sale_void_notice(invoice: str, reason: str | None, voided_by: str):
	"""After commit and off the request, like every other notice here."""

	def _enqueue():
		try:
			frappe.enqueue(
				"cosmestics.api.notifications._enqueued_sale_void_notice",
				queue="short",
				invoice=invoice,
				reason=reason,
				voided_by=voided_by,
			)
		except Exception as e:
			frappe.log_error(f"Could not queue the void notice for {invoice}: {e}", "Cosmetics POS")

	try:
		frappe.db.after_commit.add(_enqueue)
	except Exception as e:
		frappe.log_error(f"Could not schedule the void notice for {invoice}: {e}", "Cosmetics POS")


def _enqueued_sale_void_notice(invoice: str, reason: str | None, voided_by: str) -> int:
	if not _owner_notices_on():
		return 0
	doc = frappe.get_doc("Sales Invoice", invoice)
	with outbound("Sale voided", invoice, ("Sales Invoice", invoice)):
		return _announce_to_owner(format_sale_void(doc, reason, voided_by))


def format_quote_ended(doc, action: str, reason: str | None, ended_by: str) -> str:
	"""A quotation that will not become a sale.

	`action` is the shop's word for what happened — "closed" or "deleted" — not
	ERPNext's `Lost`, which reads like the shop mislaid the document.
	"""
	total = flt(doc.grand_total)
	lines = [
		f"*Quotation {action}*",
		f"{doc.name} · {doc.customer_name or doc.party_name}",
		f"Quoted on {frappe.utils.formatdate(doc.transaction_date)} by {frappe.utils.get_fullname(doc.owner)}",
		f"Value: {frappe.utils.fmt_money(total, currency=doc.currency)}",
		f"{action.title()} by: {ended_by}",
	]
	if (reason or "").strip():
		lines.append(f"Reason: {reason.strip()}")
	return "\n".join(lines)


def queue_quote_ended_notice(name: str, action: str, reason: str | None, ended_by: str):
	"""Rendered now, sent after commit.

	The message is built here rather than in the job because a deleted
	quotation is gone by the time the job runs — there is nothing left to read
	it off.
	"""
	if not _owner_notices_on():
		return
	try:
		doc = frappe.get_doc("Quotation", name)
		message = format_quote_ended(doc, action, reason, ended_by)
	except Exception as e:
		frappe.log_error(f"Could not word the quotation notice for {name}: {e}", "Cosmetics POS")
		return

	def _enqueue():
		try:
			frappe.enqueue(
				"cosmestics.api.notifications._enqueued_owner_notice",
				queue="short",
				message=message,
			)
		except Exception as e:
			frappe.log_error(f"Could not queue the quotation notice for {name}: {e}", "Cosmetics POS")

	try:
		frappe.db.after_commit.add(_enqueue)
	except Exception as e:
		frappe.log_error(f"Could not schedule the quotation notice for {name}: {e}", "Cosmetics POS")


def _enqueued_owner_notice(message: str) -> int:
	with outbound("Quotation ended", message.splitlines()[1] if len(message.splitlines()) > 1 else None):
		return _announce_to_owner(message)


def on_quotation_trash(doc, method=None):
	"""Hooked on Quotation `on_trash` — a quote deleted outright.

	Deleting is the other way a quote ends, and the one that leaves no record
	at all: `close` at least leaves a Lost document somebody can find. Both are
	reported, and neither is reported twice — the till's own close discards a
	*draft* by deleting it, and that path arrives here.
	"""
	try:
		queue_quote_ended_notice(
			doc.name, "deleted", None, frappe.utils.get_fullname(frappe.session.user)
		)
	except Exception as e:
		frappe.log_error(f"Could not report the deletion of {doc.name}: {e}", "Cosmetics POS")
