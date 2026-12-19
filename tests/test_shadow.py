import unittest
from orchestrator.shadow import inspect

D="## RD-007 — example\n\nAllocation ID RD-007-R10: up to 10 CPU-minutes per specialist, at most two proof specialists.\n"
class ShadowTests(unittest.TestCase):
    def test_outstanding(self):
        x=inspect(D,"cross","")
        self.assertEqual(x["state"],"outstanding")
        self.assertEqual(x["allocation_id"],"RD-007-R10")
    def test_completed(self):
        pin=inspect(D,"cross","")["pin"]
        x=inspect(D,"cross",f"Director-receipt: {pin}\nAllocation-receipt: RD-007-R10 {pin}\n")
        self.assertEqual(x["state"],"completed")
    def test_changed_pin_or_partial_is_manual(self):
        pin=inspect(D,"cross","")["pin"]
        self.assertEqual(inspect(D,"cross",f"Director-receipt: {pin}")["state"],"manual_review")
        self.assertEqual(inspect(D,"new cross",f"Allocation-receipt: RD-007-R10 {pin}")["state"],"manual_review")
    def test_duplicate_or_latest_no_allocation(self):
        self.assertEqual(inspect(D+D.split("\n",1)[1],"","")["state"],"manual_review")
        self.assertEqual(inspect(D+"\n## RD-008 — commentary\n","","")["state"],"manual_review")
    def test_pause(self):
        self.assertEqual(inspect(D+"\nPAUSE\n","","")["state"],"manual_review")
