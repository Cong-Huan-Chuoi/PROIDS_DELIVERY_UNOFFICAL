"""Focused tests for predictor modes, route forcing, and precedence."""
import os
import unittest
from unittest.mock import Mock

from M4.action import Action
from M4.controller import M4Controller
from M4.policyv2 import CostAwareBaselinePolicyV2


class PolicyModeTests(unittest.TestCase):
    def test_weight_semantics(self):
        policy = CostAwareBaselinePolicyV2({
            "lambda_r": 2.0, "lambda_t": 0.0, "lambda_b": 0.0,
            "cloud_response_bytes": 128.0,
        })
        self.assertEqual(policy.lambda_r, 2.0)

    def test_partial_predictions_default_to_zero(self):
        policy = CostAwareBaselinePolicyV2({"cloud_response_bytes": 128.0})
        self.assertEqual(policy._read_prediction({"latency_p95_ms": 3.0})["risk_score"], 0.0)
        self.assertEqual(policy._read_prediction({"risk_score": 2.0})["latency_p95_ms"], 0.0)

    def test_resolution_precedence_and_validation(self):
        cfg = {"policy": {"decision_mode": "auto"}, "force_route": "auto"}
        self.assertEqual(M4Controller._resolve_decision_mode(cfg, "risk_only"), "risk_only")
        old = os.environ.get("PROIDS_DECISION_MODE")
        try:
            os.environ["PROIDS_DECISION_MODE"] = "latency_only"
            self.assertEqual(M4Controller._resolve_decision_mode(cfg), "latency_only")
        finally:
            if old is None: os.environ.pop("PROIDS_DECISION_MODE", None)
            else: os.environ["PROIDS_DECISION_MODE"] = old
        self.assertEqual(M4Controller._resolve_decision_mode(cfg), "auto")
        with self.assertRaises(ValueError): M4Controller._resolve_force_route(cfg, "invalid")

    def test_runtime_context_records_actual_skip(self):
        ctrl = object.__new__(M4Controller)
        ctrl.decision_mode = "risk_only"
        ctrl.force_route = "auto"
        ctrl.effective_lambdas = {"lambda_r": 1.0, "lambda_t": 0.0, "lambda_b": 0.0}
        runtime = ctrl._runtime_context(["risk"])
        self.assertEqual(runtime["predictors_invoked"], ["risk"])
        self.assertTrue(runtime["predictor_skip_implemented"])


if __name__ == "__main__":
    unittest.main()
