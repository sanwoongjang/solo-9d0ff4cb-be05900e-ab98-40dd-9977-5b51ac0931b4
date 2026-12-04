#!/usr/bin/env python3
"""入口流控（可选）完工核验脚本。

覆盖需求中的关键竞态与口径：
  FC-1 双口积压后「同时恢复」：高/低水位、通知传播时延、相机排队逐帧发送；
  FC-2 暂停通知在途时提前降到低水位 + 错开恢复的第二通知被再次高水位撤销；
  FC-3 流控下到达交换机的帧仍按所选满槽策略（抢占旧帧连锁）处理；
  FC-4 同刻先收通知再开新帧（暂停到达时刻恰为待发帧原定开传时刻）；
  FC-5 内置样例附带流控参数可跑通，错开恢复两轮、无撤销。

用法（系统 Python 3 即可，仅用标准库）：
    python3 scripts/verify_flow_control.py
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import simcore as s  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))


def ms(v):
    return "—" if v is None else f"{v:g} ms"


def row(fc: dict, fid: str) -> dict:
    return next(f for f in fc["frames"] if f["fid"] == fid)


def events_of(fc: dict, etype: str) -> list[dict]:
    return [e for e in fc["control_events"] if e["type"] == etype]


def notices(fc: dict, kind: str | None = None, port: str | None = None,
            episode: int | None = None) -> list[dict]:
    out = []
    for n in fc["notifications"]:
        if kind is not None and n["kind"] != kind:
            continue
        if port is not None and n["port"] != port:
            continue
        if episode is not None and n["episode"] != episode:
            continue
        out.append(n)
    return out


def print_report(title: str, fc: dict) -> None:
    sm = fc["summary"]
    print(f"\n{'=' * 96}\n{title}\n{'=' * 96}")
    print(f"  H={sm['high_water']} L={sm['low_water']} d={ms(sm['prop_delay_ms'])} "
          f"恢复={sm['recovery_short']} Δ={ms(sm['stagger_ms'])} 槽={sm['slots']} 策略={sm['policy']}")
    print(f"  暂停轮次 {sm['pause_cycles']}；暂停通知 {sm['pause_notices']}；"
          f"恢复到达 {sm['resume_notices_delivered']}；撤销 {sm['resume_notices_revoked']}")
    print(f"  好帧送达 {sm['delivered_good']}；坏帧未发即弃 {sm['bad_pre_tx_dropped']}{sm['bad_pre_ids']}；"
          f"槽满丢新 {sm['dropped_full_new']}{sm['full_new_ids']}；抢占 {sm['evicted_old']}{sm['evicted_ids']}；"
          f"峰值槽 {sm['peak_slots']}/{sm['slots']}")
    print(f"  相机等待 max={ms(sm['max_camera_wait_ms'])} avg={ms(sm['avg_camera_wait_ms'])}；"
          f"最早入线 {ms(sm['first_ingress_ms'])}；末帧发完 {ms(sm['last_tx_end_ms'])}")
    print("  控制事件：")
    for e in fc["control_events"]:
        if e["type"] == "watermark_high":
            print(f"    t={e['t_ms']:>9} 高水位触发 ep{e['episode']} used={e['used']}")
        elif e["type"] == "watermark_low":
            print(f"    t={e['t_ms']:>9} 低水位触发 ep{e['episode']} used={e['used']}")
        elif e["type"] == "notice_send":
            print(f"    t={e['t_ms']:>9} 发出 {e['kind_label']}->{e['port']} ep{e['episode']} "
                  f"到达 {ms(e.get('recv_ms'))}（d={ms(e.get('delay_ms'))}） [{e['nid']}]")
        elif e["type"] == "notice_recv":
            print(f"    t={e['t_ms']:>9} 到达 {e['kind_label']} 相机 {e['port']} ep{e['episode']} [{e['nid']}]")
        elif e["type"] == "notice_plan":
            print(f"    t={e['t_ms']:>9} 计划 {e['kind_label']}->{e['port']} ep{e['episode']} "
                  f"将于 {ms(e['planned_send_ms'])} 发出 [{e['nid']}]")
        elif e["type"] == "notice_revoke":
            print(f"    t={e['t_ms']:>9} 撤销 {e['kind_label']}->{e['port']} ep{e['episode']} "
                  f"（原定 {ms(e['planned_send_ms'])} 发出）[{e['nid']}]")
    print("  逐帧：")
    for f in fc["frames"]:
        crc = "坏" if not f["crc_ok"] else "好"
        print(f"    {f['fid']:>3} [{f['port']}·{crc}] 原定开传 {ms(f['t0_ms']):>9} "
              f"实际入线 {ms(f['ingress_start_ms']):>9} 相机等待 {ms(f['camera_wait_ms']):>8} "
              f"出口 {ms(f['tx_start_ms'])}->{ms(f['tx_end_ms'])}  {f['status_label']}")
        if f["drop_reason"]:
            print(f"          原因：{f['drop_reason']}")


# FC-1：双口 6+6 突发，H=4/L=1/d=0.05，同时恢复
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


def scenario_backlog() -> None:
    fc = s.run_payload(BACKLOG)["results"]["fc"]
    print_report("FC-1 双口积压后同时恢复（A/B 各 6 帧，入 100/出 100，12 槽，H4/L1，d=0.05，simul）", fc)
    sm = fc["summary"]
    highs = events_of(fc, "watermark_high")
    lows = events_of(fc, "watermark_low")
    check("12 帧全部参与流控推演且全部好帧送达、无槽满损失",
          sm["total"] == 12 and sm["all_camera_started"] and sm["delivered_good"] == 12
          and sm["dropped_full_new"] == 0 and sm["evicted_old"] == 0,
          f"delivered={sm['delivered_good']} full={sm['dropped_full_new']} evict={sm['evicted_old']}")
    check("首轮高水位 @0.18ms 且当时占用=4（达到 H）",
          abs(highs[0]["t_ms"] - 0.18) < 1e-9 and highs[0]["used"] == 4,
          str([(e["t_ms"], e["used"]) for e in highs]))
    check("首轮低水位 @0.48ms 且占用=1（降到 L）",
          abs(lows[0]["t_ms"] - 0.48) < 1e-9 and lows[0]["used"] == 1,
          str([(e["t_ms"], e["used"]) for e in lows]))
    pa = notices(fc, s.NOTICE_PAUSE, "A", 1)[0]
    pb = notices(fc, s.NOTICE_PAUSE, "B", 1)[0]
    ra = notices(fc, s.NOTICE_RESUME, "A", 1)[0]
    rb = notices(fc, s.NOTICE_RESUME, "B", 1)[0]
    check("首轮双口暂停通知同刻发出(0.18)、同刻到达(0.23=d)",
          pa["send_ms"] == pb["send_ms"] == 0.18 and pa["recv_ms"] == pb["recv_ms"] == 0.23
          and abs(pa["prop_delay_ms"] - 0.05) < 1e-9,
          f"A {pa['send_ms']}->{pa['recv_ms']}；B {pb['send_ms']}->{pb['recv_ms']}")
    check("恢复方式注明为「双口同时恢复」且两条恢复通知同刻发出(0.48)、同刻到达(0.53)",
          sm["recovery"] == s.FC_RECOVERY_SIMUL and "同时" in sm["recovery_label"]
          and ra["send_ms"] == rb["send_ms"] == 0.48 and ra["recv_ms"] == rb["recv_ms"] == 0.53,
          sm["recovery_label"])
    check("恢复同刻(0.53)双口各开传排队首帧 A3/B3：相机等待 0.27/0.22ms",
          row(fc, "A3")["ingress_start_ms"] == 0.53 and row(fc, "A3")["camera_wait_ms"] == 0.27
          and row(fc, "B3")["ingress_start_ms"] == 0.53 and row(fc, "B3")["camera_wait_ms"] == 0.22,
          f"A3 in={row(fc,'A3')['ingress_start_ms']} wait={row(fc,'A3')['camera_wait_ms']}；"
          f"B3 in={row(fc,'B3')['ingress_start_ms']} wait={row(fc,'B3')['camera_wait_ms']}")
    check("恢复后每口严格按原定时刻先后、以入线速率逐帧发送（实际入线序列递增）",
          [row(fc, f"A{i}")["ingress_start_ms"] for i in range(1, 7)] == [0.0, 0.13, 0.53, 0.65, 1.06, 1.18]
          and [row(fc, f"B{i}")["ingress_start_ms"] for i in range(1, 7)] == [0.05, 0.18, 0.53, 0.65, 1.06, 1.18],
          str([(f["fid"], f["ingress_start_ms"]) for f in fc["frames"]]))
    check("首轮相机暂停区间 A/B 均为 [0.23, 0.53]（收到暂停到收到恢复）",
          any(b["port"] == "A" and b["start_ms"] == 0.23 and b["end_ms"] == 0.53 for b in fc["pause_bands"])
          and any(b["port"] == "B" and b["start_ms"] == 0.23 and b["end_ms"] == 0.53 for b in fc["pause_bands"]),
          str(fc["pause_bands"][:2]))
    check("相机最大等待 0.54ms（A5），页面所需逐帧等待列均有值且非负",
          sm["max_camera_wait_ms"] == 0.54
          and all(f["camera_wait_ms"] is not None and f["camera_wait_ms"] >= 0 for f in fc["frames"]),
          f"max={sm['max_camera_wait_ms']}")


# FC-2：暂停在途 + 低水位提前 + 错开恢复撤销
RACE = {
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


def scenario_race_revoke() -> None:
    fc = s.run_payload(RACE)["results"]["fc"]
    print_report("FC-2 暂停通知在途 + 错开恢复被再次高水位撤销（d=1.0, Δ=0.8, H3/L1, stagger）", fc)
    sm = fc["summary"]
    highs = events_of(fc, "watermark_high")
    lows = events_of(fc, "watermark_low")
    revokes = events_of(fc, "notice_revoke")
    check("共 2 轮高水位、2 轮低水位，撤销恢复通知 1 条，14 帧全部送达无丢帧",
          sm["pause_cycles"] == 2 and len(highs) == 2 and len(lows) == 2
          and sm["resume_notices_revoked"] == 1 and sm["delivered_good"] == 14
          and sm["dropped_full_new"] == 0 and sm["evicted_old"] == 0,
          f"cycles={sm['pause_cycles']} revoked={sm['resume_notices_revoked']} delivered={sm['delivered_good']}")
    h1, h2 = highs[0], highs[1]
    l1 = lows[0]
    p1a = notices(fc, s.NOTICE_PAUSE, "A", 1)[0]
    check("首轮高@0.13 发暂停，d=1.0 → 暂停通知 1.13 才到相机（核验「暂停通知在途」窗口）",
          abs(h1["t_ms"] - 0.13) < 1e-9 and h1["used"] == 3
          and p1a["send_ms"] == 0.13 and p1a["recv_ms"] == 1.13,
          f"high={h1['t_ms']} pause recv={p1a['recv_ms']}")
    check("首轮低水位@0.442 早于暂停到达 1.13 —— 低水位发生时暂停通知确在途",
          abs(l1["t_ms"] - 0.442) < 1e-9 and l1["used"] == 1 and l1["t_ms"] < p1a["recv_ms"],
          f"low={l1['t_ms']} < pause_recv={p1a['recv_ms']}")
    r1a = notices(fc, s.NOTICE_RESUME, "A", 1)[0]
    planned_b = [n for n in notices(fc, s.NOTICE_RESUME, "B", 1) if n["status"] == s.NOTICE_REVOKED]
    check("错开恢复：A 恢复@0.442 立即发（1.442 到达）；B 恢复计划 @1.242（低水位+Δ0.8）",
          r1a["send_ms"] == 0.442 and r1a["recv_ms"] == 1.442 and len(planned_b) == 1
          and planned_b[0]["planned_send_ms"] == 1.242 and planned_b[0]["send_ms"] is None
          and planned_b[0]["recv_ms"] is None,
          f"A resume {r1a['send_ms']}->{r1a['recv_ms']}；B planned={planned_b[0]['planned_send_ms'] if planned_b else None}")
    check("再次高水位@0.73（used=3）早于 B 恢复计划发出时刻 1.242，撤销该未发出通知",
          abs(h2["t_ms"] - 0.73) < 1e-9 and h2["used"] == 3
          and len(revokes) == 1 and abs(revokes[0]["t_ms"] - 0.73) < 1e-9
          and revokes[0]["planned_send_ms"] == 1.242 and revokes[0]["t_ms"] < revokes[0]["planned_send_ms"],
          str([(e["t_ms"], e["planned_send_ms"]) for e in revokes]))
    check("撤销后交换机重新向双口发第 2 轮暂停（@0.73，1.73 到达）",
          any(n["episode"] == 2 and n["kind"] == s.NOTICE_PAUSE and n["send_ms"] == 0.73
              and n["recv_ms"] == 1.73 for n in fc["notifications"]),
          str([(n["nid"], n["kind"], n["port"], n["send_ms"], n["recv_ms"], n["status"]) for n in fc["notifications"]]))
    b6 = row(fc, "B6")
    check("双口积压长尾：B6（原定 1.60）直到第 2 轮 B 恢复@2.662 才实际入线，相机等待 1.062ms 并送达",
          b6["t0_ms"] == 1.6 and b6["ingress_start_ms"] == 2.662 and b6["camera_wait_ms"] == 1.062
          and b6["status"] == s.ST_DELIVERED,
          f"B6 in={b6['ingress_start_ms']} wait={b6['camera_wait_ms']} status={b6['status']}")
    check("B 口暂停区间闭合为 [1.13, 2.662]（首轮暂停到达 → 第2轮恢复到达，期间撤销无 B 恢复）",
          any(b["port"] == "B" and b["start_ms"] == 1.13 and b["end_ms"] == 2.662 for b in fc["pause_bands"]),
          str(fc["pause_bands"]))


# FC-3：流控下抢占旧帧连锁
EVICT = {
    "rates": {"a": "100", "b": "100", "e": "10"},
    "slots": 2,
    "policy": "evict_old",
    "flow_control": {"enabled": True, "high_water": 2, "low_water": 0,
                     "prop_delay_ms": "0.5", "recovery": "simul"},
    "frames": [
        {"port": "A", "t_ms": "0.000", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.050", "length": 1500, "crc": True},
        {"port": "A", "t_ms": "0.130", "length": 1500, "crc": True},
        {"port": "B", "t_ms": "0.200", "length": 1500, "crc": True},
    ],
}


def scenario_evict_under_fc() -> None:
    fc = s.run_payload(EVICT)["results"]["fc"]
    print_report("FC-3 流控下满槽抢占策略（2 槽 / 出口 10M / evict_old）", fc)
    sm = fc["summary"]
    check("流控不改变满槽策略语义：B1 被 A2 抢、A2 被 B2 抢，B2 最终送达，A1 先发完",
          row(fc, "B1")["status"] == s.ST_EVICTED and row(fc, "B1")["victim_of"] == "A2"
          and row(fc, "A2")["status"] == s.ST_EVICTED and row(fc, "A2")["victim_of"] == "B2"
          and row(fc, "B2")["status"] == s.ST_DELIVERED and row(fc, "A1")["status"] == s.ST_DELIVERED
          and sm["evicted_old"] == 2 and sm["evicted_ids"] == ["B1", "A2"],
          f"evict={sm['evicted_ids']}")
    check("抢占按 FC 实际到达（相机实际开传）先后选最旧未开传帧",
          "相机于 0.05 ms 开传" in (row(fc, "B1")["drop_reason"] or ""),
          row(fc, "B1")["drop_reason"] or "")


# FC-4：同刻先收通知再开新帧
SAME_INSTANT = {
    "rates": {"a": "100", "b": "100", "e": "1000"},
    "slots": 4,
    "policy": "drop_new",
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


def scenario_same_instant_phase() -> None:
    fc = s.run_payload(SAME_INSTANT)["results"]["fc"]
    print_report("FC-4 同刻相位：暂停通知到达时刻 0.100 恰为 A3/B3 原定开传时刻（d=0.099）", fc)
    recv_at_01 = [e for e in fc["control_events"]
                  if e["type"] == "notice_recv" and e["t_ms"] == 0.1 and e["kind"] == "pause"]
    a3, b3 = row(fc, "A3"), row(fc, "B3")
    check("0.100ms 同刻有 A/B 两条暂停通知到达事件",
          len(recv_at_01) == 2 and {e["port"] for e in recv_at_01} == {"A", "B"},
          str([(e["t_ms"], e["port"]) for e in recv_at_01]))
    check("同刻先收通知再开新帧：A3/B3 未在 0.100 开传，而在首轮恢复到达 0.105632 才实际入线（等待 0.005632）",
          a3["t0_ms"] == 0.1 and a3["ingress_start_ms"] == 0.105632 and a3["camera_wait_ms"] == 0.005632
          and b3["ingress_start_ms"] == 0.105632 and b3["camera_wait_ms"] == 0.005632,
          f"A3 in={a3['ingress_start_ms']} wait={a3['camera_wait_ms']}；B3 in={b3['ingress_start_ms']}")
    check("6 帧最终全部送达（暂停/恢复连锁不丢帧）",
          fc["summary"]["delivered_good"] == 6 and fc["summary"]["dropped_full_new"] == 0,
          f"delivered={fc['summary']['delivered_good']}")


# FC-5：内置样例自带流控参数
def scenario_sample_fc() -> None:
    sample = json.loads((ROOT / "sample_data.json").read_text(encoding="utf-8"))
    out = s.run_payload(sample)
    fc = out["results"].get("fc")
    print_report("FC-5 内置样例 + 样例流控参数（H4/L1/d0.06/stagger Δ0.06）", fc)
    sm = fc["summary"]
    check("样例 flow_control.enabled=true 时返回 fc 结果且 13 帧齐全",
          sample.get("flow_control", {}).get("enabled") is True and fc is not None
          and sm["total"] == 13,
          f"fc frames={sm['total'] if fc else None}")
    check("样例流控采用错开恢复、两轮暂停、无撤销；逐帧含实际入线与相机等待",
          sm["recovery"] == s.FC_RECOVERY_STAGGER and sm["pause_cycles"] == 2
          and sm["resume_notices_revoked"] == 0
          and all(f["ingress_start_ms"] is not None and f["camera_wait_ms"] is not None
                  for f in fc["frames"]),
          f"cycles={sm['pause_cycles']} revoked={sm['resume_notices_revoked']}")
    # 关闭流控时不应出现 fc 结果，且原两模式结果不受影响
    plain = json.loads(json.dumps(sample))
    plain["flow_control"]["enabled"] = False
    out2 = s.run_payload(plain)
    check("flow_control.enabled=false 时不产出 fc，原 cut/saf 仍在",
          "fc" not in out2["results"] and "cut" in out2["results"] and "saf" in out2["results"],
          str(list(out2["results"].keys())))


def main() -> int:
    scenario_backlog()
    scenario_race_revoke()
    scenario_evict_under_fc()
    scenario_same_instant_phase()
    scenario_sample_fc()
    print(f"\n{'#' * 96}\n流控核验断言汇总：{sum(1 for _, ok, _ in CHECKS if ok)}/{len(CHECKS)} 通过\n{'#' * 96}")
    failed = [name for name, ok, _ in CHECKS if not ok]
    if failed:
        print("失败项：")
        for name in failed:
            print("  -", name)
        return 1
    print("全部流控核验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
