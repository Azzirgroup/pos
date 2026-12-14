"""Which WhatsApp app carries a message, and what happens when one is down.

The shop ran on `whatsapp_integration` alone: one waclient bridge, and when the
bridge was down every notice the till raised went down with it — material
requests, quotes, shift notices, the lot. There was nothing to switch to.

`azzir_whatsapp` is a second road to the same place, with its own accounts,
engines and queue. This module is the switch between them, and the failover.

## The two are not the same shape, and that matters

`whatsapp_integration` sends **synchronously**: the call returns once the bridge
has answered, so "did it go?" has a true answer at the counter. Its bridge also
idles, so a first attempt often has to wake it — hence the retries and the ping.

`azzir_whatsapp` **queues**: `api.send` writes a WhatsApp Message, returns its
name, and a background worker delivers it with its own retries and its own
per-account fallback. So the honest answer it can give here is *accepted*, not
*delivered* — and retrying it from this side would only queue the same message
twice. One attempt is therefore right for it, and three for the bridge.

`sent_via` on the outbox row is what keeps that distinction legible after the
fact: a row that says `azzir_whatsapp` means handed to a queue that had not yet
failed, not seen on a phone.

## What "nothing fails" means here

Every entry point returns a verdict and never raises. A provider that is not
installed, not configured, or throwing is skipped and the next one is tried.
When every provider fails the caller gets False and carries on — the sale, the
stock entry and the shift close were never conditional on a notification, and
this module does not make them so.
"""

import frappe

#: The provider ids used internally. The labels the user picks from live on
#: `Cosmestics POS Settings.whatsapp_provider`; `_ORDERS` maps one to the other.
INTEGRATION = "whatsapp_integration"
AZZIR = "azzir_whatsapp"

#: What each setting means, as the order to try. "Automatic" is the point of the
#: whole module: the shop's usual road first, the other one when it is shut.
_ORDERS = {
	"Automatic": (INTEGRATION, AZZIR),
	"Automatic (Azzir first)": (AZZIR, INTEGRATION),
	"WhatsApp Integration only": (INTEGRATION,),
	"Azzir WhatsApp only": (AZZIR,),
}
DEFAULT_SETTING = "Automatic"

#: How many times to try each. The bridge idles and often accepts a second
#: attempt; the queue accepts once and retries on its own time — see above.
ATTEMPTS = {INTEGRATION: 3, AZZIR: 1}

LABELS = {INTEGRATION: "WhatsApp Integration", AZZIR: "Azzir WhatsApp"}


def setting() -> str:
	"""The configured preference, falling back to Automatic.

	Read defensively: this is called on every send, and a site that has not
	migrated yet has no such field. A missing setting must mean "behave as
	before, then try the backup", not an exception on the way to a notification.
	"""
	try:
		value = frappe.db.get_single_value("Cosmestics POS Settings", "whatsapp_provider")
	except Exception:
		return DEFAULT_SETTING
	return value if value in _ORDERS else DEFAULT_SETTING


def order() -> tuple:
	"""The providers to try, in order, skipping any that cannot send today.

	Availability is checked here rather than at the call site so a shop that has
	installed only one of the two never pays for a doomed attempt, and so the
	"only" settings degrade to nothing rather than to the other provider — if
	someone has deliberately pinned the shop to one app, failing over to the
	other behind their back is not a kindness.
	"""
	return tuple(p for p in _ORDERS[setting()] if available(p))


def available(provider: str) -> bool:
	"""Whether this provider could carry a message right now.

	Not just "is it importable": an app installed but never configured throws on
	every send, and trying it first would put a timeout between the cashier and
	every notification for no possible gain.
	"""
	if provider == INTEGRATION:
		return _integration_ready()
	if provider == AZZIR:
		return _azzir_ready()
	return False


def _integration_ready() -> bool:
	try:
		import whatsapp_integration  # noqa: F401
	except ImportError:
		return False
	# Its DocTypes are what the transport reads its credentials out of; an app
	# on `apps.txt` but not installed on *this site* has none of them.
	#
	# Spelt the way `whatsapp_integration` spells it. `azzir_whatsapp` shipped
	# a `WhatsApp Settings` of its own, and DocType names are case-insensitive
	# in the database, so the two were the same row and the apps could not share
	# a site; azzir's is now `Azzir WhatsApp Settings`. Matching the exact case
	# here keeps this answering for the integration alone even so.
	try:
		return bool(frappe.db.exists("DocType", "Whatsapp Settings"))
	except Exception:
		return False


def _azzir_ready() -> bool:
	try:
		import azzir_whatsapp  # noqa: F401
	except ImportError:
		return False
	try:
		if not frappe.db.exists("DocType", "WhatsApp Account"):
			return False
		# `api.send` throws without one, so this is the real readiness test
		# rather than a proxy for it.
		return bool(frappe.db.exists("WhatsApp Account", {"is_default_outgoing": 1}))
	except Exception:
		return False


def label(provider: str) -> str:
	return LABELS.get(provider, provider)


def options() -> str:
	"""The Select field's options, newline separated, in a sensible order."""
	return "\n".join(_ORDERS)


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------
#
# Each returns (ok, detail). `detail` is whatever the provider said, kept raw so
# the caller can log the provider's own words rather than a sentence invented
# here — "Subscription expired" is worth a great deal more to a shopkeeper than
# "no reply from the bridge".


def send_text(provider: str, to: str, message: str, sender: str | None = None):
	if provider == AZZIR:
		return _azzir_send(to, message)

	from cosmestics.api.notifications import _quiet, _succeeded

	try:
		from whatsapp_integration.api.whatsapp.whatsapp import send_quick_message_via_whatsapp

		result = _quiet(send_quick_message_via_whatsapp, phone_number=to, message=message, sender=sender)
	except ImportError:
		# Older whatsapp_integration: only the low-level transport exists.
		from whatsapp_integration.service.rest import send_whatsapp_message

		result = _quiet(send_whatsapp_message, to_number=to, message=message, sender=sender)
	return _succeeded(result), result


def send_group(provider: str, jid: str, message: str):
	"""A group post.

	`azzir_whatsapp` takes a group JID in the same argument as a number, across
	every one of its engines and gateways, so there is nothing special to do for
	it. The integration needs the hand-built `chat_id` payload that
	`notifications._post_to_group` exists for — see the long note there.
	"""
	if provider == AZZIR:
		return _azzir_send(jid, message)

	from cosmestics.api.notifications import _post_to_group

	return _post_to_group(jid, message)


def send_media(provider: str, to: str, message: str, media_url: str, filename: str):
	if provider == AZZIR:
		return _azzir_send(to, message, file_url=media_url, filename=filename)

	from cosmestics.api.notifications import _post_media_to_group, _send_media_via_integration, is_group

	if is_group(to):
		return _post_media_to_group(to, message, media_url, filename)
	return _send_media_via_integration(to, message, media_url, filename)


def _azzir_send(to: str, message: str, file_url: str | None = None, filename: str | None = None):
	"""Hand the message to the queue.

	Success here is *accepted*, not *delivered* — the row is written inside the
	caller's transaction and a worker carries it from there, with the app's own
	retries and per-account fallback behind it. That is weaker than the bridge's
	answer and is deliberately not dressed up as the same thing; see the module
	docstring and `sent_via` on the outbox row.
	"""
	try:
		from azzir_whatsapp.api import send

		name = send(to=to, text=message, file_url=file_url, filename=filename)
		return bool(name), {"queued": name}
	except Exception as e:
		return False, e


def warm(provider: str) -> None:
	"""Wake a provider that idles. Only the waclient bridge does."""
	if provider != INTEGRATION:
		return
	from cosmestics.api.notifications import warm_up

	warm_up()


def deliver(kind: str, **kwargs):
	"""Try every available provider in turn; stop at the first that takes it.

	Returns (ok, provider_or_None, last_detail). The loop is here, once, rather
	than in each of the half-dozen send functions that need it — the bug that
	keeps happening in this file is a fix applied to one send path and not the
	other five.
	"""
	senders = {"text": send_text, "group": send_group, "media": send_media}
	fn = senders[kind]

	chain = order()
	if not chain:
		return False, None, "no WhatsApp provider is installed and configured"

	detail = None
	for provider in chain:
		for attempt in range(ATTEMPTS.get(provider, 1)):
			if attempt == 0:
				warm(provider)
			try:
				ok, detail = fn(provider, **kwargs)
			except Exception as e:
				ok, detail = False, e
			if ok:
				return True, provider, detail
			# Between attempts on the same provider only: a bridge that is
			# waking deserves a pause, a provider that has refused outright
			# does not deserve the next one's time.
			if attempt + 1 < ATTEMPTS.get(provider, 1):
				_pause(attempt, provider)
	return False, None, detail


def _pause(attempt: int, provider: str) -> None:
	import time

	from cosmestics.api.notifications import BACKOFF_SECONDS

	if attempt < len(BACKOFF_SECONDS):
		time.sleep(BACKOFF_SECONDS[attempt])
		warm(provider)
