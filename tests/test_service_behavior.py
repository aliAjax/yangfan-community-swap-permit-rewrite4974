import unittest

from service.domain import policy

from . import test_policy


class PermitEvidence(unittest.TestCase):
    setUp = test_policy.ServicePolicy.setUp
    bootstrap = test_policy.ServicePolicy.bootstrap

    def test_coequal_contradictory_clauses_require_operator(self):
        self.bootstrap()
        old = self.listing["candidates"][0]
        denial = old | {"id": "specific-denial", "facets": old["facets"] | {"allow": 0}}
        self.app.dispatch("stage-catalog", self.listing | {"candidates": self.listing["candidates"] + [denial]})
        self.app.dispatch("publish-catalog", {"key": "main", "revision": 2, "generation": 1, "reason": "new notice"})
        result, _ = self.app.dispatch(policy.ACTION, self.call)
        self.assertEqual(result["answer"], "check_conflict")

    def test_alias_change_explains_retrieval_impact(self):
        self.bootstrap()
        self.app.dispatch("stage-catalog", self.listing | {"aliases": {"swap table": "glass repair"}})
        compared, _ = self.app.dispatch("compare-term-rewrites", {"key": "main", "before": 1, "after": 2, "query": "swap table"})
        self.assertEqual((compared["from_category"], compared["to_category"]), (1, 2))

    def test_repetition_does_not_override_a_second_category(self):
        self.bootstrap()
        outcome, _ = self.app.dispatch(policy.ACTION, self.call | {"query": "glass glass neighborhood"})
        self.assertEqual(outcome["answer"], "clarify_category")
