"""交换机相机帧提前转发演练 —— 离散事件仿真核心（仅依赖标准库）。

模型约定（与网页说明一致）
--------------------------
* 时间单位为毫秒（ms），内部用 ``fractions.Fraction`` 做精确运算，避免同刻
  事件的浮点误差；对外序列化时四舍五入到 1e-6 ms（1 ns）。
* 以每帧**首字节到达**时刻为计时起点。
* 入线速率按 Mbps 计；一帧接收时长 = 字节数 * 8 / 入线速率。
* 帧头固定按 14 字节计：帧头收齐时刻 = 首字节到达 + 14*8/入线速率。
* 同一条入线上的帧接收时段互不重叠（输入校验保证）。
* 两种模式跑同一批帧：
  - ``saf`` 收齐再发（存储转发）：整帧收齐才进入可发状态，而 CRC 恰在此时
    才知道，因此坏帧在该模式下必然“未开传即丢”。
  - ``cut`` 边收边发（直通）：14 字节帧头收齐即可排队开传；此时 CRC 尚未
    可知，坏帧可能已经占用出口，必须按出口线速连续发完，再由接收端丢弃。
* 出口为单服务器、非抢占：按各帧“可发时刻”（直通=帧头收齐，存储转发=整帧
  收齐）的先后逐帧转发；每帧一旦开传就按出口线速连续发完整个帧，时长 =
  字节数*8/出线速率。
* 每个被接收的帧从首字节到达起占 1 个共享槽，丢弃或出口发完才释放；同一
  时刻释放的槽，同刻到达的新帧可以立即使用（同刻事件按“完成/释放 → CRC
  判定/丢弃 → 调度开传 → 新帧到达准入”的相位处理）。
* 槽满时两种策略：
  - ``drop_new``：直接丢弃新到帧（尾丢弃）；
  - ``evict_old``：抢占丢弃一帧“尚未开传”的最旧帧（按首字节到达最早），
    腾出槽位接收新帧；若没有可抢占的旧帧，则仍丢新帧。
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import heapq
import itertools
from typing import Any

HEADER_BYTES = 14

PORT_LABELS = {0: "A", 1: "B"}

MODE_SAF = "saf"
MODE_CUT = "cut"
MODE_LABELS = {
    MODE_SAF: "收齐再发（存储转发）",
    MODE_CUT: "边收边发（直通转发）",
}
MODE_SHORT = {MODE_SAF: "收齐再发", MODE_CUT: "边收边发"}

POLICY_DROP_NEW = "drop_new"
POLICY_EVICT_OLD = "evict_old"
POLICY_LABELS = {
    POLICY_DROP_NEW: "槽满丢新帧（尾丢弃）",
    POLICY_EVICT_OLD: "槽满抢占最旧的未开传帧",
}

# --------------------------------------------------------------------------- #
# 可选入口流控（高低水位 + 控制通知传播时延 + 双口恢复方式）
# --------------------------------------------------------------------------- #

FC_RECOVERY_SIMUL = "simul"      # 两个恢复通知同一时刻发出
FC_RECOVERY_STAGGER = "stagger"  # 两个恢复通知错开发出（错开量 Δ ≤ 传播时延 d）
FC_RECOVERY_LABELS = {
    FC_RECOVERY_SIMUL: "双口同时恢复（A/B 两个恢复通知同时发出）",
    FC_RECOVERY_STAGGER: "双口错开恢复（A 先 B 后，错开量 Δ 不超过传播时延 d）",
}
FC_RECOVERY_SHORT = {
    FC_RECOVERY_SIMUL: "同时恢复",
    FC_RECOVERY_STAGGER: "错开恢复",
}

NOTICE_PAUSE = "pause"
NOTICE_RESUME = "resume"
NOTICE_KIND_LABELS = {
    NOTICE_PAUSE: "暂停",
    NOTICE_RESUME: "恢复",
}
NOTICE_IN_FLIGHT = "in_flight"
NOTICE_PLANNED = "planned"
NOTICE_DELIVERED = "delivered"
NOTICE_REVOKED = "revoked"
NOTICE_STATUS_LABELS = {
    NOTICE_PLANNED: "待发出（错开排队）",
    NOTICE_IN_FLIGHT: "在途",
    NOTICE_DELIVERED: "已到达相机",
    NOTICE_REVOKED: "已撤销（未发出）",
}

# 流控闭环事件的同刻相位：数字越小越先处理。
# 同刻严格保证「控制通知到达（改相机暂停态）→ 相机尝试开新帧」。
FC_PHASE_TX_DONE = 0     # 出口发完：释放出口、释放槽
FC_PHASE_RX_DONE = 1     # 整帧收齐：CRC 判定/丢弃（收齐再发口径）
FC_PHASE_CTRL_RECV = 2   # 控制通知到达相机：改变暂停状态
FC_PHASE_CTRL_SEND = 3   # 错开恢复的第二通知到了计划发送时刻
FC_PHASE_CAM_TRY = 4     # 相机尝试开传下一帧（首字节同刻到达交换机）

# 帧最终状态
ST_DELIVERED = "delivered"                 # 好帧，完整发出
ST_BAD_RX_DROP = "bad_receiver_drop"       # 坏帧，已开传并发完，接收端丢弃
ST_BAD_PRE_DROP = "bad_pre_drop"           # 坏帧，收齐确认后未开传即丢
ST_FULL_NEW = "full_new"                   # 槽满，新帧被丢
ST_EVICTED = "evicted"                     # 旧帧被新帧抢占

STATUS_LABELS = {
    ST_DELIVERED: "好帧送达",
    ST_BAD_RX_DROP: "坏帧已发完·接收端丢弃",
    ST_BAD_PRE_DROP: "坏帧收齐即弃·未开传",
    ST_FULL_NEW: "槽满·丢弃新帧",
    ST_EVICTED: "槽满·被抢占丢弃",
}

# 同刻事件相位：数字越小越先处理
PHASE_TX_DONE = 0    # 出口发完：释放出口、释放槽
PHASE_RX_DONE = 1    # 整帧收齐：CRC 判定，坏帧未开传则丢
PHASE_READY = 2      # 直通模式帧头收齐（仅用于唤醒调度）
PHASE_ARRIVE = 3     # 新帧首字节到达：申请槽位


class SimError(ValueError):
    """输入不合法或不满足仿真前提。"""


@dataclass(frozen=True)
class FlowControlConfig:
    """可选入口流控参数。

    high/low 为共享缓冲槽的高/低水位（按槽数计）；``prop_delay`` 是控制
    通知从交换机到相机的传播时延（ms）；``recovery`` 选择双口恢复方式；
    ``stagger`` 为错开恢复时两个恢复通知的发送错开量 Δ（0 ≤ Δ ≤ d）。
    """

    high: int
    low: int
    prop_delay: Fraction
    recovery: str = FC_RECOVERY_SIMUL
    stagger: Fraction = Fraction(0)


@dataclass(frozen=True)
class Config:
    rate_a: Fraction   # 入口 A 线速，Mbps
    rate_b: Fraction   # 入口 B 线速，Mbps
    rate_e: Fraction   # 出口线速，Mbps
    slots: int         # 共享缓冲槽数
    policy: str        # POLICY_*
    fc: FlowControlConfig | None = None  # 可选入口流控；None=关闭（原两模式对比）


@dataclass
class FrameSpec:
    fid: str
    port: int          # 0=A, 1=B
    row: int           # 该入口表格中的行号（从 1 开始，按填报顺序）
    t0: Fraction       # 首字节到达时刻，ms
    length: int        # 帧字节数
    crc_ok: bool       # CRC 是否正确


@dataclass
class Frame:
    spec: FrameSpec
    rate_in: Fraction
    hdr_end: Fraction
    rx_end: Fraction
    ready_cut: Fraction
    ready_saf: Fraction

    # 运行期状态
    admitted: bool = False
    dropped: bool = False
    result: str | None = None
    drop_kind: str | None = None
    drop_reason: str | None = None
    drop_time: Fraction | None = None
    victim_of: str | None = None
    crc_known: bool = False
    tx_start: Fraction | None = None
    tx_end: Fraction | None = None
    tx_duration: Fraction | None = None
    release_time: Fraction | None = None

    # 入口流控（FC 闭环）专用：相机实际开传时刻（= 交换机首字节到达时刻）
    cam_start: Fraction | None = None
    cam_wait: Fraction | None = None   # cam_start - spec.t0（在相机处等待）

    @property
    def fid(self) -> str:
        return self.spec.fid

    @property
    def t0(self) -> Fraction:
        return self.spec.t0

    @property
    def length(self) -> int:
        return self.spec.length

    @property
    def crc_ok(self) -> bool:
        return self.spec.crc_ok

    def ready_time(self, mode: str) -> Fraction:
        return self.ready_cut if mode == MODE_CUT else self.ready_saf


# --------------------------------------------------------------------------- #
# 输入解析与校验
# --------------------------------------------------------------------------- #

def _parse_rate(value: Any, name: str) -> Fraction:
    if isinstance(value, bool):
        raise SimError(f"{name}速率不能是布尔值")
    try:
        r = Fraction(str(value).strip())
    except (ValueError, ArithmeticError):
        raise SimError(f"{name}速率「{value}」不是合法数字（单位：Mbps）") from None
    if r <= 0:
        raise SimError(f"{name}速率必须大于 0（当前 {value}）")
    if r > Fraction(10_000_000):
        raise SimError(f"{name}速率过大，请确认单位是 Mbps（当前 {value}）")
    return r


def _parse_slots(value: Any) -> int:
    if isinstance(value, bool):
        raise SimError("缓冲槽数必须是正整数")
    if isinstance(value, int):
        n = value
    else:
        try:
            q = Fraction(str(value).strip())
        except (ValueError, ArithmeticError):
            raise SimError(f"缓冲槽数「{value}」不是合法整数") from None
        if q.denominator != 1:
            raise SimError(f"缓冲槽数必须是正整数（当前 {value}）")
        n = q.numerator
    if n < 1:
        raise SimError("共享缓冲槽数至少为 1")
    if n > 10000:
        raise SimError("共享缓冲槽数过大（上限 10000）")
    return n


def _parse_t_ms(value: Any, fid: str) -> Fraction:
    if isinstance(value, bool):
        raise SimError(f"帧 {fid} 的到达时刻不能是布尔值")
    try:
        t = Fraction(str(value).strip())
    except (ValueError, ArithmeticError):
        raise SimError(f"帧 {fid} 的到达时刻「{value}」不是合法数字（单位 ms）") from None
    if t < 0:
        raise SimError(f"帧 {fid} 的到达时刻不能为负（当前 {value} ms）")
    if t > Fraction(10_000_000):
        raise SimError(f"帧 {fid} 的到达时刻过大，请确认单位是 ms")
    return t


def _parse_length(value: Any, fid: str) -> int:
    if isinstance(value, bool):
        raise SimError(f"帧 {fid} 的字节数不能是布尔值")
    if isinstance(value, int):
        n = value
    else:
        try:
            q = Fraction(str(value).strip())
        except (ValueError, ArithmeticError):
            raise SimError(f"帧 {fid} 的字节数「{value}」不是合法整数") from None
        if q.denominator != 1:
            raise SimError(f"帧 {fid} 的字节数必须是整数（当前 {value}）")
        n = q.numerator
    if n < HEADER_BYTES:
        raise SimError(
            f"帧 {fid} 的长度 {n} 字节小于帧头 {HEADER_BYTES} 字节；"
            "本演练按 14 字节帧头计时，请填写不小于 14 的帧长"
        )
    if n > 1_000_000:
        raise SimError(f"帧 {fid} 的长度过大（上限 1,000,000 字节）")
    return n


def _parse_crc(value: Any, fid: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "ok", "good", "correct", "valid", "正确", "对", "是"):
        return True
    if s in ("false", "0", "no", "bad", "error", "err", "fail", "invalid", "错误", "错", "否"):
        return False
    raise SimError(f"帧 {fid} 的 CRC 取值「{value}」无法识别（应为 正确/错误）")


def _parse_port(value: Any, fid: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if value in (0, 1):
            return value
    s = str(value).strip().upper()
    if s in ("A", "0", "IN-A", "INA", "入口A", "入线A", "甲"):
        return 0
    if s in ("B", "1", "IN-B", "INB", "入口B", "入线B", "乙"):
        return 1
    raise SimError(f"帧 {fid} 的入口「{value}」无法识别（应为 A 或 B）")


def _parse_watermark(value: Any, name: str) -> int:
    """水位按槽数计的非负整数（允许 0）。"""
    if isinstance(value, bool):
        raise SimError(f"{name}不能是布尔值")
    if isinstance(value, int):
        n = value
    else:
        try:
            q = Fraction(str(value).strip())
        except (ValueError, ArithmeticError):
            raise SimError(f"{name}「{value}」不是合法整数（单位：槽）") from None
        if q.denominator != 1:
            raise SimError(f"{name}必须是正整数槽数（当前 {value}）")
        n = q.numerator
    if n < 0:
        raise SimError(f"{name}不能为负（当前 {value}）")
    if n > 10000:
        raise SimError(f"{name}过大（上限 10000 槽）")
    return n


def _parse_control_delay(value: Any, name: str) -> Fraction:
    if isinstance(value, bool):
        raise SimError(f"{name}不能是布尔值")
    try:
        d = Fraction(str(value).strip())
    except (ValueError, ArithmeticError):
        raise SimError(f"{name}「{value}」不是合法数字（单位 ms）") from None
    if d < 0:
        raise SimError(f"{name}不能为负（当前 {value} ms）")
    if d > Fraction(100_000):
        raise SimError(f"{name}过大（上限 100000 ms）")
    return d


def parse_flow_control(raw: Any, slots: int) -> FlowControlConfig | None:
    """解析可选 ``flow_control`` 段；缺省或 enabled 为假时返回 None（功能关闭）。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SimError("flow_control 必须是 JSON 对象")

    enabled = raw.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("true", "1", "yes", "on", "y", "是", "启用", "开")
    if not enabled:
        return None

    high = _parse_watermark(
        raw.get("high_water", raw.get("high_watermark", raw.get("high", 3))),
        "缓冲高水位",
    )
    low = _parse_watermark(
        raw.get("low_water", raw.get("low_watermark", raw.get("low", 1))),
        "缓冲低水位",
    )
    if not (low < high <= slots):
        raise SimError(
            f"流控水位不合法：需满足 低水位 < 高水位 ≤ 共享槽数（当前低 {low}、高 {high}、"
            f"槽数 {slots}）；高水位表示占用达到该槽数即通知双口暂停。"
        )

    delay = _parse_control_delay(
        raw.get("prop_delay_ms", raw.get("prop_delay", raw.get("delay_ms", "0.05"))),
        "控制通知传播时延",
    )

    recovery = str(raw.get("recovery", FC_RECOVERY_SIMUL) or FC_RECOVERY_SIMUL).strip().lower()
    if recovery not in (FC_RECOVERY_SIMUL, FC_RECOVERY_STAGGER):
        raise SimError(
            f"恢复方式「{recovery}」无法识别，应为 {FC_RECOVERY_SIMUL}（同时发）或 "
            f"{FC_RECOVERY_STAGGER}（错开发）"
        )

    stagger = Fraction(0)
    if recovery == FC_RECOVERY_STAGGER:
        sv = raw.get("stagger_ms", raw.get("stagger", raw.get("stagger_offset_ms")))
        if sv is None or str(sv).strip() == "":
            stagger = delay  # 默认错开一个传播时延
        else:
            stagger = _parse_control_delay(sv, "恢复通知错开量")
        if stagger > delay:
            raise SimError(
                f"错开量 Δ（{fmt_ms(stagger)} ms）不能超过控制通知传播时延 d"
                f"（{fmt_ms(delay)} ms）"
            )

    return FlowControlConfig(
        high=high, low=low, prop_delay=delay, recovery=recovery, stagger=stagger,
    )


def parse_payload(payload: dict[str, Any]) -> tuple[Config, list[FrameSpec]]:
    """把网页/API 的 JSON 输入解析为 Config + FrameSpec 列表，并做前置校验。"""
    if not isinstance(payload, dict):
        raise SimError("请求体必须是 JSON 对象")

    rates = payload.get("rates")
    if not isinstance(rates, dict):
        raise SimError("缺少 rates（需包含 a、b、e 三个速率，单位 Mbps）")
    rate_a = _parse_rate(rates.get("a"), "入口 A")
    rate_b = _parse_rate(rates.get("b"), "入口 B")
    rate_e = _parse_rate(rates.get("e"), "出线")

    slots = _parse_slots(payload.get("slots", 4))

    policy = str(payload.get("policy", POLICY_DROP_NEW)).strip()
    if policy not in (POLICY_DROP_NEW, POLICY_EVICT_OLD):
        raise SimError(
            f"满槽策略「{policy}」无法识别，应为 {POLICY_DROP_NEW} 或 {POLICY_EVICT_OLD}"
        )

    raw_frames = payload.get("frames")
    if not isinstance(raw_frames, list) or not raw_frames:
        raise SimError("至少需要填写一帧（两个入口的帧都可以）")
    if len(raw_frames) > 400:
        raise SimError("单次演练最多 400 帧")

    specs: list[FrameSpec] = []
    counters = {0: 0, 1: 0}
    for idx, rf in enumerate(raw_frames, start=1):
        if not isinstance(rf, dict):
            raise SimError(f"第 {idx} 帧不是对象")
        port = _parse_port(rf.get("port", rf.get("ingress", "A")), f"#{idx}")
        counters[port] += 1
        row = counters[port]
        fid = f"{PORT_LABELS[port]}{row}"
        t_val = rf.get("t_ms", rf.get("t", rf.get("arrival_ms", rf.get("arrival"))))
        if t_val is None:
            raise SimError(f"帧 {fid} 缺少到达时刻 t_ms")
        t0 = _parse_t_ms(t_val, fid)
        len_val = rf.get("length", rf.get("bytes", rf.get("len", rf.get("size"))))
        if len_val is None:
            raise SimError(f"帧 {fid} 缺少字节数 length")
        length = _parse_length(len_val, fid)
        crc_val = rf.get("crc")
        if crc_val is None:
            crc_val = rf.get("crc_ok", rf.get("crc_correct", rf.get("crc_ok_true")))
        if crc_val is None:
            raise SimError(f"帧 {fid} 缺少 CRC 正确性标记 crc")
        crc_ok = _parse_crc(crc_val, fid)
        specs.append(FrameSpec(fid, port, row, t0, length, crc_ok))

    cfg = Config(
        rate_a, rate_b, rate_e, slots, policy,
        fc=parse_flow_control(payload.get("flow_control"), slots),
    )
    check_overlap_with_rates(specs, cfg)
    return cfg, specs


def fmt_ms(t: Fraction) -> str:
    """把 Fraction 毫秒格式化为可读字符串（错误提示用）。"""
    s = f"{float(t):.6f}".rstrip("0").rstrip(".")
    return s if s else "0"


def check_overlap_with_rates(specs: list[FrameSpec], cfg: Config) -> None:
    by_port: dict[int, list[FrameSpec]] = {0: [], 1: []}
    for s in specs:
        by_port[s.port].append(s)
    for port, lst in by_port.items():
        rate_in = cfg.rate_a if port == 0 else cfg.rate_b
        prev: FrameSpec | None = None
        for s in sorted(lst, key=lambda x: (x.t0, x.row)):
            if prev is not None:
                prev_rx_end = prev.t0 + Fraction(prev.length * 8) / (rate_in * 1000)
                if s.t0 < prev_rx_end:
                    raise SimError(
                        f"入口 {PORT_LABELS[port]} 的帧 {prev.fid} 与 {s.fid} "
                        f"接收时段重叠：{prev.fid} 首字节到达于 {fmt_ms(prev.t0)} ms，"
                        f"按入口速率 {rate_in} Mbps、帧长 {prev.length} 字节，"
                        f"整帧收齐于 {fmt_ms(prev_rx_end)} ms；而 {s.fid} 的首字节 "
                        f"已于 {fmt_ms(s.t0)} ms 到达。同口来帧互不重叠，请错开到达"
                        "时刻或调高该入口速率。"
                    )
            prev = s


# --------------------------------------------------------------------------- #
# 仿真
# --------------------------------------------------------------------------- #

def build_frames(specs: list[FrameSpec], cfg: Config) -> list[Frame]:
    frames: list[Frame] = []
    for sp in specs:
        rate_in = cfg.rate_a if sp.port == 0 else cfg.rate_b
        rx_dur = Fraction(sp.length * 8) / (rate_in * 1000)          # ms
        hdr_dur = Fraction(HEADER_BYTES * 8) / (rate_in * 1000)   # ms
        frames.append(Frame(
            spec=sp,
            rate_in=rate_in,
            hdr_end=sp.t0 + hdr_dur,
            rx_end=sp.t0 + rx_dur,
            ready_cut=sp.t0 + hdr_dur,
            ready_saf=sp.t0 + rx_dur,
        ))
    return frames


def simulate(specs: list[FrameSpec], cfg: Config, mode: str) -> dict[str, Any]:
    """跑单个模式，返回含逐帧结果、槽位曲线与汇总的 dict（时间仍为 Fraction）。"""
    if mode not in (MODE_SAF, MODE_CUT):
        raise SimError(f"未知模式 {mode!r}")
    frames = build_frames(specs, cfg)
    by_id = {f.fid: f for f in frames}

    heap: list[tuple[Fraction, int, int, str, str]] = []
    tick = itertools.count()

    def schedule(t: Fraction, phase: int, kind: str, fid: str) -> None:
        heapq.heappush(heap, (t, phase, next(tick), kind, fid))

    # 预排事件：到达（相位最晚）、整帧收齐 CRC、直通帧头收齐
    for f in frames:
        schedule(f.t0, PHASE_ARRIVE, "arrive", f.fid)
    for f in frames:
        schedule(f.rx_end, PHASE_RX_DONE, "rx_done", f.fid)
    if mode == MODE_CUT:
        for f in frames:
            schedule(f.hdr_end, PHASE_READY, "ready", f.fid)

    used = 0
    occupied: set[str] = set()
    peak_slots = 0
    # (时刻 ms, 当时占用槽数)；每次占用数变化都记一条，同刻多条按处理顺序排列
    occupancy: list[tuple[Fraction, int]] = [(Fraction(0), 0)]

    def record_occupancy(t: Fraction) -> None:
        nonlocal peak_slots
        occupancy.append((t, used))
        if used > peak_slots:
            peak_slots = used

    def release_slot(f: Frame, t: Fraction) -> None:
        nonlocal used
        if f.fid in occupied:
            occupied.discard(f.fid)
            used -= 1
            f.release_time = t
            record_occupancy(t)

    def drop_frame(f: Frame, t: Fraction, result: str, reason: str) -> None:
        f.dropped = True
        f.result = result
        f.drop_kind = result
        f.drop_reason = reason
        f.drop_time = t
        release_slot(f, t)

    egress_current: str | None = None

    def pick_eviction_victim() -> Frame | None:
        candidates = [
            by_id[fid] for fid in occupied
            if by_id[fid].tx_start is None and not by_id[fid].dropped
        ]
        if not candidates:
            return None
        # “旧帧”= 首字节到达最早；同刻按入口 A 先于 B、再按行号
        return min(candidates, key=lambda f: (f.t0, f.spec.port, f.spec.row))

    def pump(t: Fraction) -> None:
        """出口空闲时，按可发时刻先后启动所有已就绪帧（每次最多启动一帧）。"""
        nonlocal egress_current
        while egress_current is None:
            candidates = [
                f for f in frames
                if f.admitted and not f.dropped and f.tx_start is None
                and f.ready_time(mode) <= t
            ]
            if not candidates:
                break
            f = min(
                candidates,
                key=lambda x: (x.ready_time(mode), x.t0, x.spec.port, x.spec.row),
            )
            dur = Fraction(f.length * 8) / (cfg.rate_e * 1000)  # 出口连续发完
            f.tx_start = t
            f.tx_duration = dur
            f.tx_end = t + dur
            egress_current = f.fid
            schedule(f.tx_end, PHASE_TX_DONE, "tx_done", f.fid)

    def handle_tx_done(f: Frame, t: Fraction) -> None:
        nonlocal egress_current
        if egress_current != f.fid or f.tx_end != t:
            return  # 防御性：过期事件忽略
        egress_current = None
        f.tx_end = t
        release_slot(f, t)
        if f.crc_ok:
            f.result = ST_DELIVERED
        elif f.crc_known:
            # CRC 已在收齐时确认为坏
            f.result = ST_BAD_RX_DROP
        else:
            # 出口比入口快：帧已发完但整帧尚未收齐、CRC 未知；
            # 等 rx_done 事件再盖最终结论。
            f.result = "bad_pending_crc"

    def handle_rx_done(f: Frame, t: Fraction) -> None:
        if not f.admitted or f.dropped:
            return  # 已被抢占丢弃，收齐事件作废
        f.crc_known = True
        if f.crc_ok:
            return
        # 坏帧
        if f.tx_start is None:
            drop_frame(
                f, t, ST_BAD_PRE_DROP,
                "CRC 校验失败：整帧收齐后确认是坏帧，且尚未开传，立即丢弃并释放槽位",
            )
        elif f.result == "bad_pending_crc":
            # 出口已经发完，当时 CRC 还不知道
            f.result = ST_BAD_RX_DROP
        # 若正在发送（result 仍是发送中态），tx_done 处理会盖成接收端丢弃

    def handle_arrive(f: Frame, t: Fraction) -> None:
        nonlocal used
        if used < cfg.slots:
            f.admitted = True
            occupied.add(f.fid)
            used += 1
            record_occupancy(t)
            return

        # 槽满
        if cfg.policy == POLICY_DROP_NEW:
            drop_frame(
                f, t, ST_FULL_NEW,
                f"共享缓冲槽已满（{used}/{cfg.slots}），按「丢新帧」策略丢弃 "
                f"{f.fid}（首字节到达 {fmt_ms(t)} ms）",
            )
            return

        victim = pick_eviction_victim()
        if victim is None:
            drop_frame(
                f, t, ST_FULL_NEW,
                f"共享缓冲槽已满（{used}/{cfg.slots}），但所有在槽帧都已开传，"
                "没有可抢占的未开传旧帧，只能丢弃新到帧 " + f.fid,
            )
            return

        drop_frame(
            victim, t, ST_EVICTED,
            f"槽满（{cfg.slots} 槽全占），按「抢占旧帧」策略丢弃最旧的未开传帧 "
            f"{victim.fid}（其首字节于 {fmt_ms(victim.t0)} ms 到达），"
            f"腾出 1 槽接收新帧 {f.fid}",
        )
        victim.victim_of = f.fid
        f.admitted = True
        occupied.add(f.fid)
        used += 1
        record_occupancy(t)

    # ---------------- 事件主循环：同一时刻成批处理，相位由堆元组保证 ------
    while heap:
        t = heap[0][0]
        batch: list[tuple[Fraction, int, int, str, str]] = []
        while heap and heap[0][0] == t:
            batch.append(heapq.heappop(heap))
        for _t, _phase, _seq, kind, fid in batch:
            f = by_id[fid]
            if kind == "tx_done":
                handle_tx_done(f, t)
            elif kind == "rx_done":
                handle_rx_done(f, t)
            elif kind == "arrive":
                handle_arrive(f, t)
            elif kind == "ready":
                pass  # 帧头收齐仅作为唤醒点，调度统一在批末 pump
        pump(t)

    return {
        "mode": mode,
        "frames": frames,
        "occupancy": occupancy,
        "peak_slots": peak_slots,
    }


# --------------------------------------------------------------------------- #
# 序列化与汇总
# --------------------------------------------------------------------------- #

def _num(t: Fraction | None) -> float | None:
    if t is None:
        return None
    return round(float(t), 6)


def _frame_row(f: Frame) -> dict[str, Any]:
    return {
        "fid": f.fid,
        "port": PORT_LABELS[f.spec.port],
        "port_index": f.spec.port,
        "row": f.spec.row,
        "t0_ms": _num(f.t0),
        "length": f.length,
        "crc_ok": f.crc_ok,
        "rate_in_mbps": float(f.rate_in),
        "hdr_end_ms": _num(f.hdr_end),
        "rx_end_ms": _num(f.rx_end),
        "tx_start_ms": _num(f.tx_start),
        "tx_end_ms": _num(f.tx_end),
        "tx_duration_ms": _num(f.tx_duration),
        "drop_time_ms": _num(f.drop_time),
        "release_time_ms": _num(f.release_time),
        "status": f.result,
        "status_label": STATUS_LABELS.get(f.result or "", f.result or ""),
        "drop_kind": f.drop_kind,
        "drop_reason": f.drop_reason,
        "victim_of": f.victim_of,
        "crc_known": f.crc_known,
        "started": f.tx_start is not None,
    }


def serialize_result(sim: dict[str, Any], cfg: Config) -> dict[str, Any]:
    mode = sim["mode"]
    frames: list[Frame] = sim["frames"]

    rows: list[dict[str, Any]] = []
    for f in frames:
        row = _frame_row(f)
        if f.tx_start is not None:
            row["start_delay_ms"] = _num(f.tx_start - f.t0)
            row["queue_wait_ms"] = _num(f.tx_start - f.ready_time(mode))
            row["ready_ms"] = _num(f.ready_time(mode))
        else:
            row["start_delay_ms"] = None
            row["queue_wait_ms"] = None
            row["ready_ms"] = _num(f.ready_time(mode))
        rows.append(row)

    def ids_with(status: str) -> list[str]:
        return [f.fid for f in frames if f.result == status]

    delivered = [f for f in frames if f.result == ST_DELIVERED]
    bad_rx = [f for f in frames if f.result == ST_BAD_RX_DROP]
    bad_pre = [f for f in frames if f.result == ST_BAD_PRE_DROP]
    full_new = [f for f in frames if f.result == ST_FULL_NEW]
    evicted = [f for f in frames if f.result == ST_EVICTED]
    good_squeezed = [
        f for f in frames
        if f.crc_ok and f.result in (ST_FULL_NEW, ST_EVICTED)
    ]

    bad_occupy = sum((f.tx_duration or Fraction(0) for f in bad_rx), Fraction(0))
    egress_busy = sum((f.tx_duration or Fraction(0) for f in frames if f.tx_start is not None), Fraction(0))
    tx_frames = [f for f in frames if f.tx_end is not None]
    first_start = min((f.tx_start for f in tx_frames), default=None)
    last_end = max((f.tx_end for f in tx_frames), default=None)
    start_delays = [f.tx_start - f.t0 for f in delivered if f.tx_start is not None]

    occupancy_points = [[_num(t), c] for t, c in sim["occupancy"]]

    summary = {
        "mode": mode,
        "mode_label": MODE_LABELS[mode],
        "mode_short": MODE_SHORT[mode],
        "total": len(frames),
        "admitted": sum(1 for f in frames if f.admitted),
        "delivered_good": len(delivered),
        "bad_after_tx_receiver_drop": len(bad_rx),
        "bad_pre_tx_dropped": len(bad_pre),
        "dropped_full_new": len(full_new),
        "evicted_old": len(evicted),
        "good_squeezed": len(good_squeezed),
        "good_squeezed_ids": [f.fid for f in good_squeezed],
        "bad_after_tx_ids": [f.fid for f in bad_rx],
        "bad_pre_ids": [f.fid for f in bad_pre],
        "full_new_ids": ids_with(ST_FULL_NEW),
        "evicted_ids": ids_with(ST_EVICTED),
        "peak_slots": sim["peak_slots"],
        "slots": cfg.slots,
        "bad_egress_occupy_ms": _num(bad_occupy) or 0.0,
        "bad_egress_max_ms": _num(max((f.tx_duration for f in bad_rx), default=Fraction(0))) or 0.0,
        "egress_busy_ms": _num(egress_busy) or 0.0,
        "first_tx_start_ms": _num(first_start),
        "last_tx_end_ms": _num(last_end),
        "makespan_ms": _num(last_end - first_start) if (first_start is not None and last_end is not None) else None,
        "avg_start_delay_ms": _num(sum(start_delays, Fraction(0)) / len(start_delays)) if start_delays else None,
        "bad_occupancy": [
            {
                "fid": f.fid,
                "start_ms": _num(f.tx_start),
                "end_ms": _num(f.tx_end),
                "duration_ms": _num(f.tx_duration),
                "length": f.length,
                "port": PORT_LABELS[f.spec.port],
            }
            for f in sorted(bad_rx, key=lambda x: x.tx_start or Fraction(0))
        ],
    }

    return {"mode": mode, "mode_label": MODE_LABELS[mode], "frames": rows,
            "occupancy": occupancy_points, "summary": summary}


def run_payload(payload: dict[str, Any]) -> dict[str, Any]:
    cfg, specs = parse_payload(payload)
    check_overlap_with_rates(specs, cfg)

    results = {}
    for mode in (MODE_SAF, MODE_CUT):
        sim = simulate(specs, cfg, mode)
        results[mode] = serialize_result(sim, cfg)

    fc_result = None
    if cfg.fc is not None:
        fc_sim = simulate_flow_control(specs, cfg, cfg.fc)
        fc_result = serialize_fc(fc_sim)
        # 同时挂 fc / flow_control 两个键，便于不同调用方按名取用
        results["fc"] = fc_result
        results["flow_control"] = fc_result

    echo = {
        "rates": {
            "a": float(cfg.rate_a),
            "b": float(cfg.rate_b),
            "e": float(cfg.rate_e),
        },
        "slots": cfg.slots,
        "policy": cfg.policy,
        "policy_label": POLICY_LABELS[cfg.policy],
        "flow_control": serialize_fc_echo(cfg.fc) if cfg.fc is not None else {"enabled": False},
        "frames": [
            {"fid": s.fid, "port": PORT_LABELS[s.port], "row": s.row,
             "t_ms": float(s.t0), "length": s.length, "crc_ok": s.crc_ok}
            for s in sorted(specs, key=lambda s: (s.port, s.row))
        ],
    }
    out: dict[str, Any] = {"input": echo, "results": results}
    if fc_result is not None:
        out["flow_control"] = fc_result  # 顶层别名
    return out


def serialize_fc_echo(fc: FlowControlConfig) -> dict[str, Any]:
    return {
        "enabled": True,
        "high_water": fc.high,
        "low_water": fc.low,
        "prop_delay_ms": _num(fc.prop_delay) or 0.0,
        "recovery": fc.recovery,
        "recovery_label": FC_RECOVERY_LABELS[fc.recovery],
        "recovery_short": FC_RECOVERY_SHORT[fc.recovery],
        "stagger_ms": _num(fc.stagger) or 0.0,
    }


# 供脚本/测试直接调用的便捷入口
def run_modes(specs: list[FrameSpec], cfg: Config) -> dict[str, dict[str, Any]]:
    return {m: serialize_result(simulate(specs, cfg, m), cfg) for m in (MODE_SAF, MODE_CUT)}


# --------------------------------------------------------------------------- #
# 可选入口流控：相机侧暂停/恢复闭环 + 交换机收齐再发
# --------------------------------------------------------------------------- #

def simulate_flow_control(
    specs: list[FrameSpec], cfg: Config, fc: FlowControlConfig,
) -> dict[str, Any]:
    """带高低水位入口流控的闭环离散事件仿真（转发口径为收齐再发 SAF）。

    与 ``simulate`` 的区别：帧的实际入线起点由两台相机按“原定最早开传时刻 +
    同口串行 + 暂停/恢复通知”动态决定，而不是直接把填报时刻当作到达时刻。
    控制通知有传播时延；阈值采用高/低水位滞回（高触发暂停、低触发恢复），
    错开恢复中尚未发出的第二恢复通知可在再次达到高水位时被撤销。
    """
    frames = build_frames(specs, cfg)
    by_id = {f.fid: f for f in frames}
    rate_in = {0: cfg.rate_a, 1: cfg.rate_b}

    queues: dict[int, list[Frame]] = {0: [], 1: []}
    for f in frames:
        queues[f.spec.port].append(f)
    for p in (0, 1):
        queues[p].sort(key=lambda f: (f.spec.t0, f.spec.row))

    ptr = {0: 0, 1: 0}
    cam_free: dict[int, Fraction | None] = {0: None, 1: None}
    cam_paused = {0: False, 1: False}
    cam_try_queued = {0: False, 1: False}

    heap: list[tuple[Fraction, int, int, str, str]] = []
    tick = itertools.count()

    def schedule(t: Fraction, phase: int, kind: str, key: str) -> None:
        heapq.heappush(heap, (t, phase, next(tick), kind, key))

    def arm_cam_try(p: int, t: Fraction) -> None:
        if cam_try_queued[p]:
            return
        cam_try_queued[p] = True
        schedule(t, FC_PHASE_CAM_TRY, "cam_try", str(p))

    for p in (0, 1):
        if queues[p]:
            arm_cam_try(p, queues[p][0].spec.t0)

    used = 0
    occupied: set[str] = set()
    peak_slots = 0
    occupancy: list[tuple[Fraction, int]] = [(Fraction(0), 0)]

    def record_occupancy(t: Fraction) -> None:
        nonlocal peak_slots
        occupancy.append((t, used))
        if used > peak_slots:
            peak_slots = used

    def release_slot(f: Frame, t: Fraction) -> None:
        nonlocal used
        if f.fid in occupied:
            occupied.discard(f.fid)
            used -= 1
            f.release_time = t
            record_occupancy(t)

    def drop_frame(f: Frame, t: Fraction, result: str, reason: str) -> None:
        f.dropped = True
        f.result = result
        f.drop_kind = result
        f.drop_reason = reason
        f.drop_time = t
        release_slot(f, t)

    def pick_eviction_victim() -> Frame | None:
        # FC 下“首字节到达交换机”= 相机实际开传 cam_start
        candidates = [
            by_id[fid] for fid in occupied
            if by_id[fid].tx_start is None and not by_id[fid].dropped
            and by_id[fid].cam_start is not None
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda f: (f.cam_start, f.spec.port, f.spec.row))

    egress_current: str | None = None

    def pump(t: Fraction) -> None:
        """出口空闲时，按实际整帧收齐时刻先后启动一帧（SAF 口径）。"""
        nonlocal egress_current
        while egress_current is None:
            candidates = [
                f for f in frames
                if f.admitted and not f.dropped and f.tx_start is None
                and f.ready_saf <= t
            ]
            if not candidates:
                break
            f = min(
                candidates,
                key=lambda x: (x.ready_saf, x.cam_start or x.t0, x.spec.port, x.spec.row),
            )
            dur = Fraction(f.length * 8) / (cfg.rate_e * 1000)
            f.tx_start = t
            f.tx_duration = dur
            f.tx_end = t + dur
            egress_current = f.fid
            schedule(f.tx_end, FC_PHASE_TX_DONE, "tx_done", f.fid)

    def handle_tx_done(f: Frame, t: Fraction) -> None:
        nonlocal egress_current
        if egress_current != f.fid or f.tx_end != t:
            return
        egress_current = None
        f.tx_end = t
        release_slot(f, t)
        if f.crc_ok:
            f.result = ST_DELIVERED
        elif f.crc_known:
            f.result = ST_BAD_RX_DROP
        else:
            f.result = "bad_pending_crc"

    def handle_rx_done(f: Frame, t: Fraction) -> None:
        if not f.admitted or f.dropped:
            return
        f.crc_known = True
        if f.crc_ok:
            return
        if f.tx_start is None:
            drop_frame(
                f, t, ST_BAD_PRE_DROP,
                "CRC 校验失败：整帧收齐后确认是坏帧，且尚未开传，立即丢弃并释放槽位（入口流控下仍按收齐再发口径）",
            )
        elif f.result == "bad_pending_crc":
            f.result = ST_BAD_RX_DROP

    def handle_arrive(f: Frame, t: Fraction) -> None:
        nonlocal used
        if used < cfg.slots:
            f.admitted = True
            occupied.add(f.fid)
            used += 1
            record_occupancy(t)
            return

        if cfg.policy == POLICY_DROP_NEW:
            drop_frame(
                f, t, ST_FULL_NEW,
                f"共享缓冲槽已满（{used}/{cfg.slots}），流控暂停通知尚在传播途中或相机尚未收到，"
                f"按「丢新帧」策略丢弃 {f.fid}（相机实际开传/首字节到达 {fmt_ms(t)} ms）",
            )
            return

        victim = pick_eviction_victim()
        if victim is None:
            drop_frame(
                f, t, ST_FULL_NEW,
                f"共享缓冲槽已满（{used}/{cfg.slots}），但所有在槽帧都已开传，没有可抢占的"
                f"未开传旧帧，只能丢弃新到帧 {f.fid}",
            )
            return

        drop_frame(
            victim, t, ST_EVICTED,
            f"槽满（{cfg.slots} 槽全占），按「抢占旧帧」策略丢弃实际最早到达且未开传的 "
            f"{victim.fid}（相机于 {fmt_ms(victim.cam_start or victim.t0)} ms 开传），"
            f"腾出 1 槽接收新帧 {f.fid}",
        )
        victim.victim_of = f.fid
        f.admitted = True
        occupied.add(f.fid)
        used += 1
        record_occupancy(t)

    # ---------------- 控制面：通知、水位滞回、撤销 ---------------- #
    notices: dict[str, dict[str, Any]] = {}
    notice_order: list[str] = []
    pending_sends: dict[str, dict[str, Any]] = {}
    control_log: list[dict[str, Any]] = []
    cam_changes: list[dict[str, Any]] = []
    notice_seq = itertools.count(1)
    episode = 0
    high_armed = True   # 高水位触发沿是否待命（低水位动作后重新待命）
    low_armed = False

    def log(t: Fraction, etype: str, **kw: Any) -> None:
        entry: dict[str, Any] = {"t": t, "type": etype}
        entry.update(kw)
        control_log.append(entry)

    def alloc_nid() -> str:
        return f"N{next(notice_seq)}"

    def store_notice(n: dict[str, Any]) -> None:
        notices[n["nid"]] = n
        notice_order.append(n["nid"])

    def send_notice(kind: str, port: int, t: Fraction, ep: int) -> str:
        """立即发出一条通知：建档为在途，并安排到达事件。"""
        nid = alloc_nid()
        n = {
            "nid": nid, "kind": kind, "port": port, "episode": ep,
            "send_t": t, "delay": fc.prop_delay,
            "recv_t": t + fc.prop_delay, "revoke_t": None,
            "status": NOTICE_IN_FLIGHT,
        }
        store_notice(n)
        log(t, "notice_send", nid=nid, kind=kind, port=port, episode=ep,
            delay=fc.prop_delay, recv_t=n["recv_t"])
        schedule(n["recv_t"], FC_PHASE_CTRL_RECV, "ctrl_recv", nid)
        return nid

    def plan_staggered_resume(port: int, t_send: Fraction, ep: int) -> str:
        """为错开恢复的第二口预建一条「待发出」恢复通知，并安排发送事件。"""
        nid = alloc_nid()
        n = {
            "nid": nid, "kind": NOTICE_RESUME, "port": port, "episode": ep,
            "send_t": t_send, "delay": fc.prop_delay,
            "recv_t": None, "revoke_t": None, "status": NOTICE_PLANNED,
        }
        store_notice(n)
        pending_sends[nid] = {"nid": nid, "cancelled": False}
        log(t_send, "notice_plan", nid=nid, kind=NOTICE_RESUME, port=port,
            episode=ep, planned_send_t=t_send, delay=fc.prop_delay)
        schedule(t_send, FC_PHASE_CTRL_SEND, "ctrl_send", nid)
        return nid

    def revoke_pending_resumes(t: Fraction) -> None:
        """再次达到高水位：撤销所有已计划但尚未发出的恢复通知（错开恢复的第二口）。"""
        for nid, ps in list(pending_sends.items()):
            if ps.get("cancelled"):
                continue
            ps["cancelled"] = True
            n = notices[nid]
            n["status"] = NOTICE_REVOKED
            n["revoke_t"] = t
            log(t, "notice_revoke", nid=nid, kind=NOTICE_RESUME, port=n["port"],
                episode=n["episode"], planned_send_t=n["send_t"],
                reason="再次达到高水位，撤销尚未发出的恢复通知")

    def controller_eval(t: Fraction) -> None:
        nonlocal episode, high_armed, low_armed
        if high_armed and used >= fc.high:
            high_armed = False
            low_armed = True
            episode += 1
            ep = episode
            log(t, "watermark_high", used=used, high=fc.high, episode=ep)
            revoke_pending_resumes(t)
            # 达到高水位：通知双口暂停（两条通知同时发出，各自传播 d）
            for p in (0, 1):
                send_notice(NOTICE_PAUSE, p, t, ep)
        elif low_armed and used <= fc.low:
            low_armed = False
            high_armed = True
            log(t, "watermark_low", used=used, low=fc.low, episode=episode)
            if fc.recovery == FC_RECOVERY_SIMUL:
                # 两个恢复通知同时发
                for p in (0, 1):
                    send_notice(NOTICE_RESUME, p, t, episode)
            else:
                # 错开恢复：A 口立即发；B 口延迟 Δ 再发（Δ ≤ d）
                send_notice(NOTICE_RESUME, 0, t, episode)
                plan_staggered_resume(1, t + fc.stagger, episode)

    def handle_ctrl_recv(nid: str, t: Fraction) -> None:
        n = notices.get(nid)
        if n is None or n["status"] != NOTICE_IN_FLIGHT:
            return
        n["status"] = NOTICE_DELIVERED
        n["recv_t"] = t
        log(t, "notice_recv", nid=nid, kind=n["kind"], port=n["port"],
            episode=n["episode"])
        p = n["port"]
        if n["kind"] == NOTICE_PAUSE:
            if not cam_paused[p]:
                cam_paused[p] = True
                cam_changes.append({"port": p, "t": t, "state": "paused", "nid": nid})
        else:
            if cam_paused[p]:
                cam_paused[p] = False
                cam_changes.append({"port": p, "t": t, "state": "running", "nid": nid})
            # 同刻先收通知再开新帧：恢复到达后立即尝试该口开帧
            try_camera(p, t)

    def handle_ctrl_send(nid: str, t: Fraction) -> None:
        ps = pending_sends.pop(nid, None)
        n = notices.get(nid)
        if n is None:
            return
        if n["status"] == NOTICE_REVOKED or (ps is not None and ps.get("cancelled")):
            return  # 已被撤销的计划发送，事件过期
        # 错开恢复的第二通知到了计划发送时刻：正式发出并安排到达
        n["status"] = NOTICE_IN_FLIGHT
        n["send_t"] = t
        n["recv_t"] = t + fc.prop_delay
        log(t, "notice_send", nid=nid, kind=n["kind"], port=n["port"],
            episode=n["episode"], delay=fc.prop_delay, recv_t=n["recv_t"])
        schedule(n["recv_t"], FC_PHASE_CTRL_RECV, "ctrl_recv", nid)

    def try_camera(p: int, t: Fraction) -> None:
        """相机在时刻 t 尝试为该口开传下一帧（暂停态直接等待恢复通知）。"""
        q = queues[p]
        if ptr[p] >= len(q) or cam_paused[p]:
            return
        f = q[ptr[p]]
        earliest = f.spec.t0
        if cam_free[p] is not None and cam_free[p] > earliest:
            earliest = cam_free[p]  # 同口上一帧尚未在入线发完
        if t < earliest:
            arm_cam_try(p, earliest)
            return

        # 实际入线起点 = t；首字节同刻到达交换机（数据链路传播按原口径忽略）
        ptr[p] += 1
        rin = rate_in[p]
        hdr_dur = Fraction(HEADER_BYTES * 8) / (rin * 1000)
        rx_dur = Fraction(f.length * 8) / (rin * 1000)
        f.cam_start = t
        f.cam_wait = t - f.spec.t0
        f.hdr_end = t + hdr_dur
        f.rx_end = t + rx_dur
        f.ready_cut = f.hdr_end
        f.ready_saf = f.rx_end
        cam_free[p] = t + rx_dur

        handle_arrive(f, t)
        schedule(f.rx_end, FC_PHASE_RX_DONE, "rx_done", f.fid)

        nxt = q[ptr[p]] if ptr[p] < len(q) else None
        if nxt is not None:
            e = nxt.spec.t0
            if cam_free[p] is not None and cam_free[p] > e:
                e = cam_free[p]
            arm_cam_try(p, e)

    # ---------------- 主事件循环：按 (时刻, 相位, 序号) 全局排序 ----------
    while heap:
        t = heap[0][0]
        _t, _phase, _seq, kind, key = heapq.heappop(heap)
        if kind == "cam_try":
            p = int(key)
            cam_try_queued[p] = False
            try_camera(p, t)
        elif kind == "rx_done":
            handle_rx_done(by_id[key], t)
        elif kind == "tx_done":
            handle_tx_done(by_id[key], t)
        elif kind == "ctrl_recv":
            handle_ctrl_recv(key, t)
        elif kind == "ctrl_send":
            handle_ctrl_send(key, t)

        # 同一时刻的事件（含处理中新排入的同刻事件）全部处理完，再统一调度出口/控面
        if not heap or heap[0][0] > t:
            pump(t)
            controller_eval(t)

    # 相机暂停区间（按状态翻转配对；正常闭环结束时应全部闭合）
    bands: dict[int, list[list[Fraction]]] = {0: [], 1: []}
    horizon = max(
        [f.tx_end for f in frames if f.tx_end is not None]
        + [f.drop_time for f in frames if f.drop_time is not None]
        + [e["t"] for e in control_log]
        + [Fraction(0)],
    )
    for p in (0, 1):
        open_t: Fraction | None = None
        for ch in cam_changes:
            if ch["port"] != p:
                continue
            if ch["state"] == "paused":
                open_t = ch["t"]
            elif open_t is not None:
                bands[p].append([open_t, ch["t"]])
                open_t = None
        if open_t is not None:
            bands[p].append([open_t, horizon])

    return {
        "mode": "fc",
        "frames": frames,
        "occupancy": occupancy,
        "peak_slots": peak_slots,
        "notices": [notices[nid] for nid in notice_order],
        "control_log": control_log,
        "cam_changes": cam_changes,
        "bands": bands,
        "fc": fc,
        "cfg": cfg,
        "horizon": horizon,
    }


def serialize_fc(sim: dict[str, Any]) -> dict[str, Any]:
    """把流控闭环结果序列化为 JSON 安全结构（时间四舍五入到 1e-6 ms）。"""
    cfg: Config = sim["cfg"]
    fc: FlowControlConfig = sim["fc"]
    frames: list[Frame] = sim["frames"]

    rows: list[dict[str, Any]] = []
    for f in frames:
        row = _frame_row(f)
        row["scheduled_t0_ms"] = _num(f.spec.t0)
        row["ingress_start_ms"] = _num(f.cam_start)
        row["camera_wait_ms"] = _num(f.cam_wait)
        row["egress_queue_ms"] = (
            _num(f.tx_start - f.cam_start)
            if f.tx_start is not None and f.cam_start is not None
            else None
        )
        rows.append(row)

    def ids_with(status: str) -> list[str]:
        return [f.fid for f in frames if f.result == status]

    delivered = [f for f in frames if f.result == ST_DELIVERED]
    bad_pre = [f for f in frames if f.result == ST_BAD_PRE_DROP]
    full_new = [f for f in frames if f.result == ST_FULL_NEW]
    evicted = [f for f in frames if f.result == ST_EVICTED]
    good_squeezed = [f for f in frames if f.crc_ok and f.result in (ST_FULL_NEW, ST_EVICTED)]

    waits = [f.cam_wait for f in frames if f.cam_wait is not None]
    wait_max = max(waits, default=Fraction(0))
    wait_sum = sum(waits, Fraction(0))
    egress_busy = sum((f.tx_duration or Fraction(0) for f in frames if f.tx_start is not None), Fraction(0))
    tx_frames = [f for f in frames if f.tx_end is not None]
    first_ingress = min((f.cam_start for f in frames if f.cam_start is not None), default=None)
    first_tx = min((f.tx_start for f in tx_frames), default=None)
    last_end = max((f.tx_end for f in tx_frames), default=None)

    notices_out = []
    for n in sim["notices"]:
        notices_out.append({
            "nid": n["nid"],
            "kind": n["kind"],
            "kind_label": NOTICE_KIND_LABELS[n["kind"]],
            "port": PORT_LABELS[n["port"]],
            "port_index": n["port"],
            "episode": n["episode"],
            "send_ms": (
                _num(n["send_t"])
                if n["status"] in (NOTICE_IN_FLIGHT, NOTICE_DELIVERED)
                else None
            ),
            "planned_send_ms": (
                _num(n["send_t"])
                if n["status"] in (NOTICE_PLANNED, NOTICE_REVOKED)
                else None
            ),
            "recv_ms": _num(n["recv_t"]),
            "prop_delay_ms": _num(n["delay"]) or 0.0,
            "revoke_ms": _num(n["revoke_t"]),
            "status": n["status"],
            "status_label": NOTICE_STATUS_LABELS[n["status"]],
        })

    events_out = []
    for e in sim["control_log"]:
        item: dict[str, Any] = {"t_ms": _num(e["t"]), "type": e["type"]}
        if e["type"] == "watermark_high":
            item.update({"used": e["used"], "watermark": e["high"], "episode": e["episode"]})
        elif e["type"] == "watermark_low":
            item.update({"used": e["used"], "watermark": e["low"], "episode": e["episode"]})
        elif e["type"] in ("notice_send", "notice_recv", "notice_plan"):
            item.update({
                "nid": e["nid"], "kind": e["kind"],
                "kind_label": NOTICE_KIND_LABELS[e["kind"]],
                "port": PORT_LABELS[e["port"]], "episode": e["episode"],
            })
            if e["type"] == "notice_send":
                item["recv_ms"] = _num(e["recv_t"])
                item["delay_ms"] = _num(e["delay"]) or 0.0
            elif e["type"] == "notice_plan":
                item["planned_send_ms"] = _num(e["planned_send_t"])
                item["delay_ms"] = _num(e["delay"]) or 0.0
        elif e["type"] == "notice_revoke":
            item.update({
                "nid": e["nid"], "kind": e["kind"],
                "kind_label": NOTICE_KIND_LABELS[e["kind"]],
                "port": PORT_LABELS[e["port"]],
                "episode": e["episode"], "planned_send_ms": _num(e["planned_send_t"]),
                "reason": e["reason"],
            })
        events_out.append(item)

    bands_out = [
        {"port": PORT_LABELS[p], "port_index": p, "start_ms": _num(a), "end_ms": _num(b)}
        for p in (0, 1) for a, b in sim["bands"][p]
    ]

    pause_cycles = sum(1 for e in sim["control_log"] if e["type"] == "watermark_high")
    n_pause = sum(1 for n in sim["notices"] if n["kind"] == NOTICE_PAUSE)
    n_resume_delivered = sum(
        1 for n in sim["notices"]
        if n["kind"] == NOTICE_RESUME and n["status"] == NOTICE_DELIVERED
    )
    n_revoked = sum(1 for n in sim["notices"] if n["status"] == NOTICE_REVOKED)
    n_delivered = sum(1 for n in sim["notices"] if n["status"] == NOTICE_DELIVERED)

    summary = {
        "mode": "fc",
        "mode_label": "入口流控（高低水位 · 收齐再发）",
        "mode_short": "入口流控",
        "forward_mode": MODE_SAF,
        "total": len(frames),
        "admitted": sum(1 for f in frames if f.admitted),
        "all_camera_started": all(f.cam_start is not None for f in frames),
        "delivered_good": len(delivered),
        "bad_pre_tx_dropped": len(bad_pre),
        "bad_pre_ids": [f.fid for f in bad_pre],
        "dropped_full_new": len(full_new),
        "full_new_ids": ids_with(ST_FULL_NEW),
        "evicted_old": len(evicted),
        "evicted_ids": ids_with(ST_EVICTED),
        "good_squeezed": len(good_squeezed),
        "good_squeezed_ids": [f.fid for f in good_squeezed],
        "peak_slots": sim["peak_slots"],
        "slots": cfg.slots,
        "high_water": fc.high,
        "low_water": fc.low,
        "prop_delay_ms": _num(fc.prop_delay) or 0.0,
        "recovery": fc.recovery,
        "recovery_label": FC_RECOVERY_LABELS[fc.recovery],
        "recovery_short": FC_RECOVERY_SHORT[fc.recovery],
        "stagger_ms": _num(fc.stagger) or 0.0,
        "policy": cfg.policy,
        "policy_label": POLICY_LABELS[cfg.policy],
        "pause_cycles": pause_cycles,
        "pause_notices": n_pause,
        "resume_notices_delivered": n_resume_delivered,
        "notices_delivered": n_delivered,
        "resume_notices_revoked": n_revoked,
        "max_camera_wait_ms": _num(wait_max) or 0.0,
        "avg_camera_wait_ms": _num(wait_sum / len(waits)) if waits else None,
        "total_camera_wait_ms": _num(wait_sum) or 0.0,
        "max_egress_queue_ms": _num(
            max((f.tx_start - f.cam_start for f in frames
                 if f.tx_start is not None and f.cam_start is not None),
                default=Fraction(0))
        ) or 0.0,
        "egress_busy_ms": _num(egress_busy) or 0.0,
        "first_ingress_ms": _num(first_ingress),
        "first_tx_start_ms": _num(first_tx),
        "last_tx_end_ms": _num(last_end),
        "makespan_ms": _num(last_end - first_ingress) if (last_end is not None and first_ingress is not None) else None,
    }

    return {
        "mode": "fc",
        "mode_label": summary["mode_label"],
        "frames": rows,
        "occupancy": [[_num(t), c] for t, c in sim["occupancy"]],
        "notifications": notices_out,
        "control_events": events_out,
        "pause_bands": bands_out,
        "summary": summary,
    }
