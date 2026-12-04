"""入口流控的 Flask 接口测试：/api/simulate 携带 flow_control 时返回 fc 结果。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as flask_app  # noqa: E402


FC_PAYLOAD = {
    "rates": {"a": "100", "b": "100", "e": "100"},
    "slots": 12,
    "policy": "drop_new",
    "flow_control": {
        "enabled": True,
        "high_water": 4,
        "low_water": 1,
        "prop_delay_ms": "0.05",
        "recovery": "simul",
    },
    "frames": [
        {"port": "A", "t_ms": "0.000", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.050", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.130", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.180", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.260", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.310", "length": 1500, "crc": True},
    ],
}


class TestFlowControlApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        flask_app.app.config.update(TESTING=True)
        cls.client = flask_app.app.test_client()

    def test_simulate_returns_fc_block_with_required_columns(self):
        r = self.client.post('/api/simulate', json=FC_PAYLOAD)
        self.assertEqual(r.status_code, 200, r.data)
        data = r.get_json()
        self.assertIn('fc', data['results'])
        fc = data['results']['fc']
        self.assertEqual(len(fc['frames']), 6)
        for f in fc['frames']:
            self.assertIn('ingress_start_ms', f)
            self.assertIn('camera_wait_ms', f)
            self.assertIn('status', f)
        sm = fc['summary']
        self.assertEqual(sm['high_water'], 4)
        self.assertEqual(sm['low_water'], 1)
        self.assertIn('同时', sm['recovery_label'])
        self.assertGreaterEqual(sm['pause_cycles'], 1)
        self.assertTrue(fc['notifications'])
        self.assertTrue(fc['control_events'])

    def test_fc_validation_error_returns_400(self):
        bad = {
            **FC_PAYLOAD,
            "flow_control": {"enabled": True, "high_water": 99, "low_water": 1,
                             "prop_delay_ms": "0.05", "recovery": "simul"},
        }
        r = self.client.post('/api/simulate', json=bad)
        self.assertEqual(r.status_code, 400)
        self.assertIn('水位', r.get_json()['error'])

    def test_fc_disabled_omits_fc(self):
        payload = {**FC_PAYLOAD, "flow_control": {**FC_PAYLOAD["flow_control"], "enabled": False}}
        r = self.client.post('/api/simulate', json=payload)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertNotIn('fc', r.get_json()['results'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
