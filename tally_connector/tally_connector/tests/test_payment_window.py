# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Where an inbound pull starts reading."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from frappe.utils import getdate

from tally_connector.tally_connector.sync import payment_inbound
from tally_connector.tally_connector.sync.payment_inbound import _scan_floor

TODAY = getdate("2026-10-21")


class TestScanFloor(unittest.TestCase):
	def setUp(self):
		s = patch("frappe.db.set_single_value")
		self.set_single = s.start()
		self.addCleanup(s.stop)

	def settings(self, floor=None):
		return SimpleNamespace(inbound_payments_from=floor)

	def test_the_cut_over_date_when_it_is_recent(self):
		self.assertEqual(_scan_floor(self.settings("2026-09-01"), TODAY), getdate("2026-09-01"))

	def test_never_before_the_start_of_the_previous_financial_year(self):
		# The range must not grow with the years the connector runs: Tally reads every voucher of it.
		self.assertEqual(_scan_floor(self.settings("2023-01-01"), TODAY), getdate("2025-04-01"))
		self.assertEqual(
			_scan_floor(self.settings("2023-01-01"), getdate("2027-03-31")), getdate("2025-04-01")
		)
		self.assertEqual(
			_scan_floor(self.settings("2023-01-01"), getdate("2027-04-01")), getdate("2026-04-01")
		)

	def test_first_pull_fixes_the_cut_over_seven_days_back_and_saves_it(self):
		settings = self.settings(None)
		self.assertEqual(_scan_floor(settings, TODAY), getdate("2026-10-14"))
		self.assertEqual(self.set_single.call_args.args[:2], ("Tally Settings", "inbound_payments_from"))

	def test_a_saved_cut_over_is_not_rewritten(self):
		_scan_floor(self.settings("2026-10-01"), TODAY)
		self.set_single.assert_not_called()


if __name__ == "__main__":
	unittest.main()
