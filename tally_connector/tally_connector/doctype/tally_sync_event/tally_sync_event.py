# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class TallySyncEvent(Document):
	"""One thing that happened to a Tally Sync Log: queued, synced, failed. Rows are only ever added."""

	pass
