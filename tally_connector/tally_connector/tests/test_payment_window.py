# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Which dates an inbound payment pull reads (payment_inbound._window)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from frappe.utils import getdate

from tally_connector.tally_connector.sync import payment_inbound
from tally_connector.tally_connector.sync.payment_inbound import LOOKBACK_DAYS, _window

TODAY = "2026-10-21"


class TestPaymentWindow(unittest.TestCase):
	def setUp(self):
		p = patch.object(payment_inbound, "nowdate", return_value=TODAY)
		p.start()
		self.addCleanup(p.stop)
		s = patch("frappe.db.set_single_value")
		self.set_single = s.start()
		self.addCleanup(s.stop)

	def settings(self, floor=None):
		return SimpleNamespace(inbound_payments_from=floor)

	def test_back_dated_voucher_is_inside_the_window(self):
		# The test 3c case: a voucher dated 16-Oct, entered after the last pull.
		start, end = _window(self.settings("2026-09-01"), None)
		self.assertLessEqual(start, getdate("2026-10-16"))
		self.assertEqual(end, getdate(TODAY))

	def test_window_is_the_lookback_when_floor_is_older(self):
		start, _ = _window(self.settings("2026-01-01"), None)
		self.assertEqual(start, getdate("2026-09-06"))  # 45 days before 21-Oct
		self.assertEqual((getdate(TODAY) - start).days, LOOKBACK_DAYS)

	def test_window_never_starts_before_the_floor(self):
		start, _ = _window(self.settings("2026-10-10"), None)
		self.assertEqual(start, getdate("2026-10-10"))

	def test_first_pull_fixes_the_floor_seven_days_back_and_saves_it(self):
		settings = self.settings(None)
		start, _ = _window(settings, None)
		self.assertEqual(start, getdate("2026-10-14"))
		self.set_single.assert_called_once()
		self.assertEqual(self.set_single.call_args.args[:2], ("Tally Settings", "inbound_payments_from"))
		self.assertEqual(getdate(settings.inbound_payments_from), getdate("2026-10-14"))

	def test_a_saved_floor_is_not_rewritten(self):
		_window(self.settings("2026-10-01"), None)
		self.set_single.assert_not_called()

	def test_manual_from_date_overrides_floor_and_lookback(self):
		start, _ = _window(self.settings("2026-10-10"), "2026-08-01")
		self.assertEqual(start, getdate("2026-08-01"))
		self.set_single.assert_not_called()


if __name__ == "__main__":
	unittest.main()
