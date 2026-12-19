import unittest
from dataclasses import replace
from temporal_spike.policy import Allocation
from temporal_spike.portfolio_policy import Portfolio, PlannedTask, validate_portfolio

def alloc(k,worker="Codex",reviewer="Bauhaus",scenario="success"):
    return Allocation(k,worker,reviewer,"demo:input","synthetic",10,10,review_wait_seconds=30,scenario=scenario)

class PortfolioPolicyTests(unittest.TestCase):
    def setUp(self):
        self.p=Portfolio("demo",[PlannedTask(alloc("a")),PlannedTask(alloc("b"),["a"])],20,2,2,90)
    def test_valid(self):
        self.assertEqual(validate_portfolio(self.p),"")
    def test_dependencies_must_appear_first(self):
        self.assertTrue(validate_portfolio(replace(self.p,tasks=list(reversed(self.p.tasks)))))
        self.assertTrue(validate_portfolio(replace(self.p,tasks=[PlannedTask(alloc("a"),["a"])])))
    def test_duplicate(self):
        self.assertTrue(validate_portfolio(replace(self.p,tasks=[PlannedTask(alloc("a")),PlannedTask(alloc("a"))])))
    def test_caps(self):
        for p in [replace(self.p,max_parallel=4),replace(self.p,max_attempts=0),
                  replace(self.p,max_cpu_seconds=True),replace(self.p,wall_seconds=14401)]:
            self.assertTrue(validate_portfolio(p))
