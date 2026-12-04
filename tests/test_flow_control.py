"""入口流控（高低水位 + 通知传播时延 + 双口恢复方式）语义测试。

运行：python -m unittest discover -s tests -v
场景数值与 scripts/verify_flow_control.py 同源（Fraction 精确时序）。
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import simcore as s


def fc(payload: dict) -> dict:
    return s.run_payload(payload)["results"]["fc"]


def row(res: dict, fid: str) -> dict:
    return next(f for f in res["frames"] if f["fid"] == fid)


def evs(res: dict, etype: str) -> list[dict]:
    return [e for e in res["control_events"] if e["type"] == etype]


def notices(res: dict, kind: str, port: str | None = None, ep: int | None = None) -> list[dict]:
    out = [n for n in res["notifications"] if n["kind"] == kind]
    if port is not None:
        out = [n for n in out if n["port"] == port]
    if ep is not None:
        out = [n for n in out if n["episode"] == ep]
    return out


BACKLOG = {
    "rates": {"a": "100", "b": "100", "e": "100"},
    "slots": 12,
    "policy": "drop_new",
    "flow_control": {"enabled": True, "high_water": 4, "low_water": 1,
                     "prop_delay_ms": "0.05", "recovery": "simul"},
    "frames": [
        {"port": "A", "t_ms": "0.000", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.130", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.260", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.390", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.520", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.650", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.050", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.180", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.310", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.440", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.570", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.700", "length": 1500, "crc": True},
    ],
}

RACE_REVOKE = {
    "rates": {"a": "100", "b": "100", "e": "1000"},
    "slots": 10,
    "policy": "drop_new",
    "flow_control": {"enabled": True, "high_water": 3, "low_water": 1,
                     "prop_delay_ms": "1.0", "recovery": "stagger", "stagger_ms": "0.8"},
    "frames": [
        {"port": "A", "t_ms": "0.000", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.050", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.130", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.180", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.260", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.310", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.390", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.600", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.620", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.730", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.750", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "1.500", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "1.600", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "2.000", "length": 64, "crc": True},
    ],
}


class TestFcParsing(unittest.TestCase):
    def test_absent_or_disabled_means_feature_off(self):
        cfg, _ = s.parse_payload({"rates": {"a": 100, "b": 100, "e": 100},
                                   "slots": 4, "frames": [
                                       {"port": "A", "t_ms": 0, "length": 64, "crc": True}]})
        self.assertIsNone(cfg.fc)
        out = s.run_payload({"rates": {"a": 100, "b": 100, "e": 100}, "slots": 4,
                             "frames": [{"port": "A", "t_ms": 0, "length": 64, "crc": True}]})
        self.assertNotIn("fc", out["results"])

        payload = json.loads(json.dumps(BACKLOG))
        payload["flow_control"]["enabled"] = False
        cfg2, _ = s.parse_payload(payload)
        self.assertIsNone(cfg2.fc)
        self.assertNotIn("fc", s.run_payload(payload)["results"])

    def test_enabled_defaults_and_aliases(self):
        payload = {"rates": {"a": "100", "b": "100", "e": "100"}, "slots": 6,
                   "flow_control": {"enabled": True, "high_watermark": 4, "low_watermark": 1,
                                    "prop_delay": "0.1", "recovery": "stagger"},
                   "frames": [{"port": "A", "t_ms": 0, "length": 64, "crc": True}]}
        cfg, _ = s.parse_payload(payload)
        self.assertEqual(cfg.fc.high, 4)
        self.assertEqual(cfg.fc.low, 1)
        self.assertEqual(cfg.fc.prop_delay, s.Fraction("0.1"))
        self.assertEqual(cfg.fc.recovery, s.FC_RECOVERY_STAGGER)
        self.assertEqual(cfg.fc.stagger, cfg.fc.prop_delay)  # 错开量缺省 = d

    def test_bad_watermarks_rejected(self):
        base = {"rates": {"a": 100, "b": 100, "e": 100}, "slots": 4,
                "frames": [{"port": "A", "t_ms": 0, "length": 64, "crc": True}]}
        for fc_block in (
            {"enabled": True, "high_water": 5, "low_water": 1, "prop_delay_ms": 0.1},   # H > slots
            {"enabled": True, "high_water": 2, "low_water": 2, "prop_delay_ms": 0.1},   # L == H
            {"enabled": True, "high_water": 1, "low_water": -1, "prop_delay_ms": 0.1},  # L < 0
        ):
            p = json.loads(json.dumps(base))
            p["flow_control"] = fc_block
            with self.assertRaises(s.SimError):
                s.parse_payload(p)

    def test_stagger_must_not_exceed_delay(self):
        p = {"rates": {"a": 100, "b": 100, "e": 100}, "slots": 8,
             "flow_control": {"enabled": True, "high_water": 4, "low_water": 1,
                              "prop_delay_ms": "0.1", "recovery": "stagger", "stagger_ms": "0.2"},
             "frames": [{"port": "A", "t_ms": 0, "length": 64, "crc": True}]}
        with self.assertRaises(s.SimError) as cm:
            s.parse_payload(p)
        self.assertIn("错开量", str(cm.exception))

    def test_fc_does_not_change_baseline_modes(self):
        plain = {k: v for k, v in BACKLOG.items() if k != "flow_control"}
        with_fc = json.loads(json.dumps(BACKLOG))
        a = s.run_payload(plain)["results"]
        b = s.run_payload(with_fc)["results"]
        self.assertEqual(a["saf"], b["saf"])
        self.assertEqual(a["cut"], b["cut"])


class TestBacklogSimulRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fc = fc(BACKLOG)
        cls.sm = cls.fc["summary"]

    def test_overview_all_delivered_no_loss(self):
        self.assertEqual(self.sm["total"], 12)
        self.assertTrue(self.sm["all_camera_started"])
        self.assertEqual(self.sm["delivered_good"], 12)
        self.assertEqual(self.sm["dropped_full_new"], 0)
        self.assertEqual(self.sm["evicted_old"], 0)
        self.assertEqual(self.sm["peak_slots"], 4)
        self.assertEqual(self.sm["pause_cycles"], 3)
        self.assertEqual(self.sm["resume_notices_revoked"], 0)

    def test_first_cycle_thresholds_and_notices(self):
        highs, lows = evs(self.fc, "watermark_high"), evs(self.fc, "watermark_low")
        self.assertEqual((highs[0]["t_ms"], highs[0]["used"]), (0.18, 4))
        self.assertEqual((lows[0]["t_ms"], lows[0]["used"]), (0.48, 1))
        for p in ("A", "B"):
            pn = notices(self.fc, s.NOTICE_PAUSE, p, 1)[0]
            rn = notices(self.fc, s.NOTICE_RESUME, p, 1)[0]
            self.assertEqual((pn["send_ms"], pn["recv_ms"]), (0.18, 0.23))
            self.assertEqual((rn["send_ms"], rn["recv_ms"]), (0.48, 0.53))
        self.assertIn("同时", self.sm["recovery_label"])

    def test_queued_frames_start_at_resume_and_keep_order(self):
        self.assertEqual((row(self.fc, "A3")["ingress_start_ms"],
                          row(self.fc, "A3")["camera_wait_ms"]), (0.53, 0.27))
        self.assertEqual((row(self.fc, "B3")["ingress_start_ms"],
                          row(self.fc, "B3")["camera_wait_ms"]), (0.53, 0.22))
        a_seq = [row(self.fc, f"A{i}")["ingress_start_ms"] for i in range(1, 7)]
        b_seq = [row(self.fc, f"B{i}")["ingress_start_ms"] for i in range(1, 7)]
        self.assertEqual(a_seq, [0.0, 0.13, 0.53, 0.65, 1.06, 1.18])
        self.assertEqual(b_seq, [0.05, 0.18, 0.53, 0.65, 1.06, 1.18])
        self.assertEqual(self.sm["max_camera_wait_ms"], 0.54)

    def test_pause_bands_pair_receipts(self):
        bands = {(b["port"], b["start_ms"]): b["end_ms"] for b in self.fc["pause_bands"]}
        self.assertEqual(bands[("A", 0.23)], 0.53)
        self.assertEqual(bands[("B", 0.23)], 0.53)


class TestInTransitPauseAndRevoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fc = fc(RACE_REVOKE)
        cls.sm = cls.fc["summary"]

    def test_race_sequence_and_revocation(self):
        highs, lows, revokes = (evs(self.fc, "watermark_high"),
                                 evs(self.fc, "watermark_low"),
                                 evs(self.fc, "notice_revoke"))
        self.assertEqual(len(highs), 2)
        self.assertEqual(len(lows), 2)
        self.assertEqual(self.sm["resume_notices_revoked"], 1)
        self.assertEqual(self.sm["delivered_good"], 14)
        # 首轮暂停在途：高 0.13 → 暂停到达 1.13；低水位 0.442 早于到达
        p1a = notices(self.fc, s.NOTICE_PAUSE, "A", 1)[0]
        self.assertEqual((highs[0]["t_ms"], highs[0]["used"]), (0.13, 3))
        self.assertEqual((p1a["send_ms"], p1a["recv_ms"]), (0.13, 1.13))
        self.assertLess(lows[0]["t_ms"], p1a["recv_ms"])
        self.assertEqual(lows[0]["t_ms"], 0.442)
        # 错开恢复：A 立即；B 计划 1.242
        r1a = notices(self.fc, s.NOTICE_RESUME, "A", 1)[0]
        self.assertEqual((r1a["send_ms"], r1a["recv_ms"]), (0.442, 1.442))
        revoked_b = [n for n in notices(self.fc, s.NOTICE_RESUME, "B", 1)
                     if n["status"] == s.NOTICE_REVOKED][0]
        self.assertEqual(revoked_b["planned_send_ms"], 1.242)
        self.assertIsNone(revoked_b["send_ms"])
        self.assertIsNone(revoked_b["recv_ms"])
        # 再高 0.73 撤销（早于计划发出 1.242）
        self.assertEqual((highs[1]["t_ms"], highs[1]["used"]), (0.73, 3))
        self.assertEqual((revokes[0]["t_ms"], revokes[0]["planned_send_ms"]), (0.73, 1.242))
        # 第 2 轮暂停重新通知双口
        p2 = notices(self.fc, s.NOTICE_PAUSE, ep=2)
        self.assertEqual({(n["port"], n["send_ms"], n["recv_ms"]) for n in p2},
                         {("A", 0.73, 1.73), ("B", 0.73, 1.73)})
        # 长尾 B6 等到第 2 轮 B 恢复 2.662
        b6 = row(self.fc, "B6")
        self.assertEqual((b6["ingress_start_ms"], b6["camera_wait_ms"]), (2.662, 1.062))
        self.assertEqual(b6["status"], s.ST_DELIVERED)
        # B 口暂停带 [1.13, 2.662]
        self.assertIn({"port": "B", "port_index": 1, "start_ms": 1.13, "end_ms": 2.662},
                      self.fc["pause_bands"])

    def test_all_rows_carry_required_fc_columns(self):
        for f in self.fc["frames"]:
            self.assertIsNotNone(f["ingress_start_ms"])
            self.assertIsNotNone(f["camera_wait_ms"])
            self.assertGreaterEqual(f["camera_wait_ms"], 0.0)
            self.assertEqual(f["t0_ms"], f["scheduled_t0_ms"])


class TestSameInstantNotificationFirst(unittest.TestCase):
    def test_pause_receipt_at_frame_earliest_blocks_start(self):
        payload = {
            "rates": {"a": "100", "b": "100", "e": "1000"},
            "slots": 4, "policy": "drop_new",
            "flow_control": {"enabled": True, "high_water": 2, "low_water": 0,
                             "prop_delay_ms": "0.099", "recovery": "simul"},
            "frames": [
                {"port": "A", "t_ms": "0.000", "length": 64, "crc": True},
                {"port": "B", "t_ms": "0.001", "length": 64, "crc": True},
                {"port": "A", "t_ms": "0.010", "length": 64, "crc": True},
                {"port": "B", "t_ms": "0.011", "length": 64, "crc": True},
                {"port": "A", "t_ms": "0.100", "length": 64, "crc": True},
                {"port": "B", "t_ms": "0.100", "length": 64, "crc": True},
            ],
        }
        res = fc(payload)
        recv_01 = [e for e in evs(res, "notice_recv")
                   if e["t_ms"] == 0.1 and e["kind"] == s.NOTICE_PAUSE]
        self.assertEqual({e["port"] for e in recv_01}, {"A", "B"})
        a3, b3 = row(res, "A3"), row(res, "B3")
        # 0.100 同刻先处理暂停通知（相位 2），相机开传（相位 4）被推迟
        self.assertEqual(a3["ingress_start_ms"], 0.105632)
        self.assertEqual(a3["camera_wait_ms"], 0.005632)
        self.assertEqual(b3["ingress_start_ms"], 0.105632)
        self.assertEqual(res["summary"]["delivered_good"], 6)


class TestFcEvictionPolicy(unittest.TestCase):
    def test_evict_chain_under_fc_uses_actual_arrival_order(self):
        payload = {
            "rates": {"a": "100", "b": "100", "e": "10"},
            "slots": 2, "policy": "evict_old",
            "flow_control": {"enabled": True, "high_water": 2, "low_water": 0,
                             "prop_delay_ms": "0.5", "recovery": "simul"},
            "frames": [
                {"port": "A", "t_ms": "0.000", "length": 1500, "crc": True},
                {"port": "B", "t_ms": "0.050", "length": 1500, "crc": True},
                {"port": "A", "t_ms": "0.130", "length": 1500, "crc": True},
                {"port": "B", "t_ms": "0.200", "length": 1500, "crc": True},
            ],
        }
        res = fc(payload)
        self.assertEqual(row(res, "B1")["status"], s.ST_EVICTED)
        self.assertEqual(row(res, "B1")["victim_of"], "A2")
        self.assertEqual(row(res, "A2")["status"], s.ST_EVICTED)
        self.assertEqual(row(res, "A2")["victim_of"], "B2")
        self.assertEqual(row(res, "B2")["status"], s.ST_DELIVERED)
        self.assertEqual(res["summary"]["evicted_ids"], ["B1", "A2"])


class TestSampleFcBlock(unittest.TestCase):
    def test_sample_json_carries_fc_config(self):
        sample_path = Path(__file__).resolve().parent.parent / "sample_data.json"
        sample = json.loads(sample_path.read_text(encoding="utf-8"))
        self.assertTrue(sample["flow_control"]["enabled"])
        out = s.run_payload(sample)
        f = out["results"]["fc"]["summary"]
        self.assertEqual(f["total"], 13)
        self.assertEqual(f["recovery"], s.FC_RECOVERY_STAGGER)
        self.assertEqual(f["pause_cycles"], 2)
        self.assertEqual(f["resume_notices_revoked"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
