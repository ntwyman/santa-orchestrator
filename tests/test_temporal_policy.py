import unittest
from dataclasses import replace
from temporal_spike.policy import Allocation, Approval, Review, ResearchResult, validate_allocation, validate_approval, validate_result, validate_review

class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.a=Allocation("test","Codex","Bauhaus","demo:fixture","experiment",10,30)
    def test_valid(self):
        self.assertEqual(validate_allocation(self.a),"")
    def test_budget_caps(self):
        for a in [replace(self.a,cpu_seconds=601),replace(self.a,wall_seconds=901),
                  replace(self.a,approval_wait_seconds=0),replace(self.a,cpu_seconds=True)]:
            self.assertTrue(validate_allocation(a))
    def test_roles_and_id(self):
        for a in [replace(self.a,reviewer="Codex"),replace(self.a,worker="stranger"),
                  replace(self.a,allocation_id="../injected")]:
            self.assertTrue(validate_allocation(a))
    def test_approval(self):
        self.assertEqual(validate_approval(self.a,Approval("test","operator")),"")
        self.assertTrue(validate_approval(self.a,Approval("other","operator")))
        self.assertTrue(validate_approval(self.a,Approval("test","Codex")))
    def test_report(self):
        r=ResearchResult("test","Codex","no_gain",10,"demo:evidence")
        self.assertEqual(validate_result(self.a,r),"")
        for bad in [replace(r,cpu_seconds=11),replace(r,worker="Bauhaus"),replace(r,evidence="")]:
            self.assertTrue(validate_result(self.a,bad))
    def test_review(self):
        r=Review("test","Bauhaus","accept","demo:review")
        self.assertEqual(validate_review(self.a,r),"")
        for bad in [replace(r,reviewer="Codex"),replace(r,reviewer="Braveheart"),replace(r,evidence="")]:
            self.assertTrue(validate_review(self.a,bad))
