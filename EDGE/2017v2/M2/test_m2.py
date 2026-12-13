"""
M2 UNIT TESTS

Run from project root:

    python -m M2.test_m2
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest

from M2.metrics import GoodputRate
from M2.monitor import SystemMonitor


BASE_CONFIG = {

    "enabled": True,

    "sampling_interval_ms": 50,

    "ema": {
        "enabled": False,
        "alpha": 0.3,
    },

    "edge": {
        "enabled": True,
        "workers": 2,
        "queue_capacity": 3,
    },

    "cloud": {
        "enabled": True,
        "workers": 3,
        "queue_capacity": 4,
        "max_outstanding": 7,
        "queue_mode": "events",
    },

    "utilization": {
        "source": "system_cpu",
    },

    "network": {
        "initial_rtt_ms": 5.0,
    },

    "state": {
        "max_history": 10,
        "max_cloud_telemetry_age_ms": 1500.0,
        "unknown_cloud_age_ms": 2000.0,
    },

    "logging": {
        "enabled": False,
    },
}


class TestM2(unittest.TestCase):

    def setUp(self):

        self.monitor = SystemMonitor(
            BASE_CONFIG
        )

    def tearDown(self):

        self.monitor.stop()

    def sample(self):

        return self.monitor.sample_once()

    # ======================================================
    # QUEUE
    # ======================================================

    def test_queue_is_waiting_not_active(self):

        self.monitor.on_enqueue(
            "edge",
            "e1"
        )

        state = self.sample()

        self.assertEqual(state["q_e"], 1)

        self.assertEqual(state["active_e"], 0)

        self.monitor.on_start(
            "edge",
            "e1"
        )

        state = self.sample()

        self.assertEqual(state["q_e"], 0)

        self.assertEqual(state["active_e"], 1)

        self.assertEqual(state["in_flight_e"], 1)

        self.monitor.on_complete(
            "edge",
            2.0,
            "e1"
        )

        state = self.sample()

        self.assertEqual(state["active_e"], 0)

    # ======================================================
    # CLOUD OUTSTANDING
    # ======================================================

    def test_cloud_outstanding_starts_at_dispatch_before_queue(self):

        self.monitor.on_cloud_dispatch(
            "c1"
        )

        self.assertEqual(
            self.sample()["n_c"],
            1
        )

        self.monitor.on_enqueue(
            "cloud",
            "c1"
        )

        self.assertEqual(
            self.sample()["n_c"],
            1
        )

        self.assertEqual(
            self.monitor.get_state()["q_c"],
            1
        )

        self.monitor.on_cloud_terminal(
            "c1"
        )

        self.assertEqual(
            self.sample()["n_c"],
            0
        )

    def test_client_timeout_does_not_decrement_n_c(self):

        self.monitor.on_cloud_dispatch(
            "c2"
        )

        self.monitor.on_drop(
            node="cloud",
            request_id="c2",
            cloud_terminal=False,
        )

        self.assertEqual(
            self.sample()["n_c"],
            1
        )

        self.monitor.on_cloud_terminal(
            "c2"
        )

        self.assertEqual(
            self.sample()["n_c"],
            0
        )

    def test_cloud_enqueue_and_complete(self):

        self.monitor.on_enqueue(
            "cloud",
            "c3"
        )

        self.monitor.on_start(
            "cloud",
            "c3"
        )

        self.assertEqual(
            self.sample()["n_c"],
            1
        )

        self.monitor.on_complete(
            "cloud",
            3.0,
            "c3"
        )

        self.assertEqual(
            self.sample()["n_c"],
            0
        )

    def test_inference_completion_does_not_end_cloud_request(self):

        self.monitor.on_cloud_dispatch(
            "c4"
        )

        self.monitor.on_enqueue(
            "cloud",
            "c4"
        )

        self.monitor.on_start(
            "cloud",
            "c4"
        )

        self.monitor.on_inference_complete(
            "cloud",
            4.0,
            "c4"
        )

        state = self.sample()

        self.assertEqual(
            state["active_c"],
            0
        )

        self.assertEqual(
            state["n_c"],
            1
        )

        self.monitor.on_cloud_terminal(
            "c4"
        )

        self.assertEqual(
            self.sample()["n_c"],
            0
        )

    # ======================================================
    # RTT DEFINITION
    # ======================================================

    def test_rtt_excludes_cloud_residence(self):

        accepted = self.monitor.on_network_transfer(

            bytes_sent=1000,

            bytes_received=100,

            edge_round_trip_ms=13.0,

            cloud_residence_ms=8.0,

            request_id="n1"
        )

        self.assertTrue(accepted)

        state = self.sample()

        self.assertAlmostEqual(
            state["rtt_ms"],
            5.0
        )

        self.assertNotIn(
            "rtt_edge_ms",
            state
        )

        self.assertNotIn(
            "rtt_cloud_ms",
            state
        )

    def test_both_latency_routes_receive_same_network_rtt(self):

        self.monitor.on_network_transfer(
            1000,
            100,
            edge_round_trip_ms=13.0,
            cloud_residence_ms=8.0,
        )

        edge_features = (
            self.monitor.get_latency_features("edge")
        )

        cloud_features = (
            self.monitor.get_latency_features("cloud")
        )

        self.assertEqual(
            edge_features["rtt_ms"],
            5.0
        )

        self.assertEqual(
            cloud_features["rtt_ms"],
            5.0
        )

        self.assertNotIn(
            "n_c",
            edge_features
        )

        self.assertIn(
            "n_c",
            cloud_features
        )

    def test_invalid_network_duration_is_excluded(self):

        accepted = self.monitor.on_network_transfer(

            bytes_sent=1000,

            bytes_received=100,

            edge_round_trip_ms=7.0,

            cloud_residence_ms=8.0
        )

        self.assertFalse(accepted)

        state = self.sample()

        self.assertEqual(
            state["rtt_ms"],
            5.0
        )

        self.assertEqual(
            state["network_samples"],
            0
        )

        self.assertEqual(
            state["invalid_network_samples"],
            1
        )

        self.assertEqual(
            state["tau_hat_bps"],
            0.0
        )

    def test_missing_network_duration_does_not_create_rtt_sample(self):

        accepted = self.monitor.on_network_transfer(

            bytes_sent=900,

            bytes_received=80,

            edge_round_trip_ms=None,

            cloud_residence_ms=None
        )

        self.assertFalse(accepted)

        state = self.sample()

        self.assertEqual(
            state["network_samples"],
            0
        )

        self.assertEqual(
            state["successful_network_bytes"],
            980
        )

    # ======================================================
    # EFFECTIVE GOODPUT
    # ======================================================

    def test_goodput_is_bytes_divided_by_network_transfer_time(self):

        self.monitor.on_network_transfer(
            bytes_sent=1000,
            bytes_received=100,
            edge_round_trip_ms=13.0,
            cloud_residence_ms=8.0,
        )

        state = self.sample()

        # 1100 bytes * 8 / (5 ms / 1000)
        # = 1,760,000 bit/s.

        self.assertAlmostEqual(
            state["tau_hat_bps"],
            1_760_000.0
        )

    def test_goodput_estimator_uses_transfer_duration_not_sample_window(self):

        estimator = GoodputRate(
            alpha=1.0,
            ema_enabled=True
        )

        value = estimator.update_transfer(
            transferred_bytes=1100,
            network_rtt_ms=5.0
        )

        self.assertAlmostEqual(
            value,
            1_760_000.0
        )

    def test_failed_transfer_is_excluded(self):

        accepted = self.monitor.on_network_transfer(

            1000,

            100,

            edge_round_trip_ms=13.0,

            cloud_residence_ms=8.0,

            success=False
        )

        self.assertFalse(accepted)

        state = self.sample()

        self.assertEqual(
            state["successful_network_bytes"],
            0
        )

        self.assertEqual(
            state["failed_network_transfers"],
            1
        )

        self.assertEqual(
            state["network_samples"],
            0
        )

    # ======================================================
    # CPU AND RATES
    # ======================================================

    def test_cpu_telemetry_is_node_specific(self):

        self.monitor.update_cpu_utilization(
            "edge",
            23.0
        )

        self.monitor.update_cpu_utilization(
            "cloud",
            71.0
        )

        state = self.sample()

        self.assertEqual(
            state["u_e"],
            23.0
        )

        self.assertEqual(
            state["u_c"],
            71.0
        )

    def test_rates_are_nonnegative(self):

        self.monitor.on_arrival("r1")

        self.monitor.on_enqueue(
            "edge",
            "r1"
        )

        self.monitor.on_start(
            "edge",
            "r1"
        )

        self.monitor.on_complete(
            "edge",
            2.0,
            "r1"
        )

        state = self.sample()

        self.assertGreaterEqual(
            state["lambda_hat"],
            0.0
        )

        self.assertGreaterEqual(
            state["mu_e_hat"],
            0.0
        )

        self.assertGreaterEqual(
            state["mu_c_hat"],
            0.0
        )

    # ======================================================
    # CLOUD HEALTH AND TELEMETRY
    # ======================================================

    def test_cloud_service_and_telemetry_are_separate(self):

        self.sample()

        self.monitor.set_cloud_service_status(
            False
        )

        state = self.sample()

        self.assertFalse(
            state["cloud_service_ok"]
        )

        self.assertTrue(
            state["cloud_telemetry_ok"]
        )

        self.assertFalse(
            self.monitor.route_status()["cloud_available"]
        )

    def test_cloud_telemetry_age_grows_after_failure(self):

        self.sample()

        self.monitor.set_cloud_telemetry_status(
            False
        )

        time.sleep(0.02)

        state = self.sample()

        self.assertFalse(
            state["cloud_telemetry_ok"]
        )

        self.assertGreaterEqual(
            state["h_c_ms"],
            15.0
        )

    def test_get_state_refreshes_cloud_age(self):

        self.sample()

        time.sleep(0.02)

        state = self.monitor.get_state()

        self.assertGreaterEqual(
            state["h_c_ms"],
            15.0
        )

    def test_outstanding_proxy_is_marked_as_proxy(self):

        config = dict(BASE_CONFIG)

        config["cloud"] = dict(
            BASE_CONFIG["cloud"]
        )

        config["cloud"]["queue_mode"] = (
            "outstanding_proxy"
        )

        monitor = SystemMonitor(config)

        try:

            monitor.on_cloud_dispatch(
                "proxy-1"
            )

            state = monitor.sample_once()

            self.assertEqual(
                state["q_c"],
                1
            )

            self.assertTrue(
                state["q_c_is_proxy"]
            )

        finally:

            monitor.stop()

    # ======================================================
    # JSONL
    # ======================================================

    def test_jsonl_logging(self):

        with tempfile.TemporaryDirectory() as tmp:

            config = dict(BASE_CONFIG)

            config["logging"] = {
                "enabled": True,
                "output_dir": tmp,
                "filename": "m2.jsonl",
            }

            monitor = SystemMonitor(config)

            try:

                monitor.on_network_transfer(
                    1000,
                    100,
                    edge_round_trip_ms=13.0,
                    cloud_residence_ms=8.0,
                )

                monitor.sample_once()

                self.assertTrue(
                    monitor.log_path.is_file()
                )

                data = json.loads(
                    monitor.log_path.read_text(
                        "utf-8"
                    ).splitlines()[0]
                )

                self.assertEqual(
                    data["rtt_ms"],
                    5.0
                )

                self.assertIn(
                    "tau_hat_bps",
                    data
                )

            finally:

                monitor.stop()


if __name__ == "__main__":

    unittest.main(
        verbosity=2
    )