"""The RTM2034 for the server, rewritten 2026-11-29: fixed settings, nothing searched.

configure() sets everything the measurement relies on, once at the start of a run, and reads the
critical values back. After that a capture changes no setting: SINGle, *OPC?, read the records,
screenshot, RUN. No fitted time base, no range stepping, no channel or trigger switching during a
run (that made the scope jump between time bases and switch CH3/CH4 on and off, and a refused
command left it in a state nobody knew, bench 2026-11-29).

Channels (probes 10:1, factor set on the scope once):
  CH1  switch node SWn, moves with Load Select: 5 V/div, 0 V three divisions below centre (-5..35 V)
  CH2  output pad VOUTn, ground spring at GNDn: DC, 20 MHz, 50 mV/div, offset 5.000 V (+-200 mV on
       screen); only with the ripple option, else off
  CH3, CH4  off
Time base per channel (set_timebase, at the start of each channel): genuine 5 us/div (7-8 periods of
150-164 kHz), counterfeit 20 us/div (5-16 periods of 28-83 kHz).
Trigger CH1 rising edge at 3 V, Auto, noise reject on.

The switching frequency is NOT the scope's own FREQuency measurement: in discontinuous mode the
ringing after each pulse counts as extra edges (bench 2026-11-22: 270-282 kHz shown, real pulse rate
about 40-45 kHz). analyse() uses hysteresis and a minimum pulse width instead.
"""

import contextlib
import logging
import threading
from pathlib import Path

import numpy as np

import sim
from bench import config
from bench import scope as rtm
from bench.scope import ScopeError

LOG = logging.getLogger("scope")

# ---- fixed settings --------------------------------------------------------------------------
# Time base per channel from the known switching frequency, set once when the channel starts:
# genuine parts 150-164 kHz -> 5 us/div (7-8 periods); counterfeits 28-83 kHz -> 20 us/div (5-16 periods)
TDIV_GENUINE_S, TDIV_COUNTERFEIT_S = 5e-6, 20e-6
TDIV_S = TDIV_GENUINE_S


def timebase_for(name: str) -> float:
    """Time base for a channel by its name (board.toml / boards.json): counterfeit -> slow."""
    return TDIV_COUNTERFEIT_S if "counterfeit" in (name or "").lower() else TDIV_GENUINE_S

SW_CH, SW_VDIV, SW_POS_DIV = 1, 5.0, -3.0
OUT_CH, OUT_VDIV, OUT_OFFSET_V = 2, 0.05, 5.0       # CH2 start values; then fitted per capture (fit_output)
# CH2 scale per capture: the ripple 1-2.5 div high (TI CH1: 20-46 mVpp -> 10-20 mV/div; counterfeits with
# 2-4x the ripple coarser). Offset follows the pad's mean so the trace stays centred at any scale (the
# scope's offset error is about 25 mV, 2.5 div at 10 mV/div). CH2 sits in the upper half, between the
# caption box and the switch node: centre +1.4 div, the box ends at about +2.8 div.
OUT_VDIV_STEPS = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5]
OUT_POS_DIV = 1.4
OUT_TARGET_DIV = 2.5             # ripple at most this high after a fit
OUT_MIN_DIV = 1.0                # below this (and a finer step left): refit
OUT_CENTRE_TOL_DIV = 0.6         # mean this far off the centre line: refit
OUT_FIT_TRIES = 3                # acquisitions at most per point (1 when the previous scale fits)
OUT_PAD_RANGE_V = (4.0, 6.0)     # a mean outside is no 5-V pad (probe off): no fit, the sequence flags it
TRIG_LEVEL_V = 3.0
ACQ_TIMEOUT_S = 3.0              # one single acquisition (Auto trigger: completes without an edge too)
SCREEN_DIV, CLIP_DIV = 4.0, 3.9  # +-4 div around the offset; beyond 3.9 div the trace is off screen
CMD_CH_OFFSET = "CHANnel{ch}:OFFSet {volts}"
CMD_CH_OFFSET_Q = "CHANnel{ch}:OFFSet?"
# The scope's own measurements, shown on screen (so they are in every screenshot) and read after each
# acquisition. Four single measurements, not Quick Meas: Quick Meas has a fixed set and shows rise and
# fall time, which at 50 MSa/s are only "< 20 ns" (the sample limit, no measurement), bench 2026-11-29.
# FREQuency/PEAK/MEAN verified on this RTM2034 (2026-09-20), PDCYcle on 2026-11-29. Slots 1 and 2 sit
# at fixed places in the bar under the graticule (label.py puts the asterisk there). With ripple on,
# slots 3 and 4 measure CH2 instead (SCOPE_MEAS_OUT).
SCOPE_MEAS = [(1, SW_CH, "FREQuency", "f"), (2, SW_CH, "PDCYcle", "duty")]
SCOPE_MEAS_SW = [(3, SW_CH, "PEAK", "sw_vpp"), (4, SW_CH, "MEAN", "sw_mean")]
SCOPE_MEAS_OUT = [(3, OUT_CH, "PEAK", "vpp"), (4, OUT_CH, "MEAN", "mean")]
# Reference levels of the CH1 measurements. The default middle level is 50 % of the span: at low VIN
# the counterfeits' ringing crosses it and the counter counts the rings (bench 2026-11-29, 16 V L1:
# 156.5 kHz instead of 71.7). Set to our own pulse thresholds (HYST_HI/HYST_LO below). R&S family
# spelling (RTC1000/RTA4000 manuals know REFLevel<m>:RELative:MODE), USER mode with own levels not
# verified on the RTM2034: tried, read back, on a refusal the scope stays at 50 % (asterisk in the caption).
REF_UPPER_PCT, REF_MIDDLE_PCT, REF_LOWER_PCT = 90, 85, 60
CMD_REF_MODE = "REFLevel{m}:RELative:MODE USER"
CMD_REF_LEVEL = "REFLevel{m}:RELative:{which} {pct}"
CMD_REF_MIDDLE_Q = "REFLevel{m}:RELative:MIDDle?"
CMD_CURSOR_OFF = "CURSor1:STATe OFF"   # the cursor table (X1/V1 ... n/a) in the screenshots; R&S family
                                        # spelling, not verified on the RTM2034: tried, a refusal is only logged

# ---- analysis -------------------------------------------------------------------------------
MIN_HIGH_S = 0.5e-6              # high for less than this is ringing, not a switching pulse
# Thresholds as fractions of the span from the low level (diode drop) to VIN. Both sit high: in
# discontinuous mode the node rings around VOUT, at 8 V in that is most of the span, and the first
# ring peaks can even exceed VIN. A pulse starts above HI and ends below LO; ringing crosses HI only
# for a few 100 ns and is dropped by MIN_HIGH_S.
HYST_HI, HYST_LO = 0.85, 0.6
# A record that alternates between two values sample by sample is not a trace (bench 2026-11-25).
# Such a read is repeated once with a new single acquisition.
GARBLED_SIGN_CHANGES = 0.8


class Scope:
    def __init__(self):
        self._lock = threading.Lock()
        self._stack: contextlib.ExitStack | None = None
        self._inst = None
        self.resource: str | None = None
        self.identity: str | None = None
        self.ripple = False                    # CH2 set up by configure()
        self.out_vdiv, self.out_offset = OUT_VDIV, OUT_OFFSET_V    # CH2 as set now
        self.meas: list = []                   # (slot, ch, kind, key) of the scope measurements switched on
        self.quick = False                     # Quick Meas: no longer used (fixed set incl. tr/tf), stays False
        self.last_meas: dict = {}              # the scope's own values of the last capture
        self.ref_middle_pct = 50.0             # middle reference level of the frequency (slot 1), as read back
        self.ref_levels: dict = {}             # slot -> kind, middle_pct read back, error if refused

    @property
    def connected(self) -> bool:
        return self._inst is not None

    def open(self, resource: str | None) -> str:
        """VISA resource, "SIM", or None for config.SCOPE_RESOURCE."""
        self.close()
        resource = (resource or "").strip() or config.SCOPE_RESOURCE
        with self._lock:
            stack = contextlib.ExitStack()
            try:
                if resource.upper() == sim.PORT:
                    inst, resource = sim.SimScope(), sim.PORT
                else:
                    inst = stack.enter_context(rtm.open_scope(resource))
                identity = rtm.idn(inst)
                if "RTM" not in identity.upper() and resource != sim.PORT:
                    raise ScopeError(f"{resource} answered {identity!r}, not an R&S RTM")
                rtm.errors(inst)                      # start with an empty error queue
            except Exception:
                stack.close()
                raise
            self._stack, self._inst = stack, inst
            self.resource, self.identity = resource, identity
        return identity

    def close(self) -> None:
        with self._lock:
            if self._inst is not None:
                with contextlib.suppress(Exception):
                    rtm.command(self._inst, rtm.CMD_RUN)    # leave it running, as found
            if self._stack is not None:
                self._stack.close()
            self._stack = self._inst = None
            self.resource = self.identity = None

    def configure(self, ripple: bool) -> None:
        """All settings, once per run. Reads back CH2's offset: a 1:1 probe factor on CH2 clamps it."""
        with self._lock:
            if self._inst is None:
                raise ScopeError("scope is not connected")
            inst, step = self._inst, "STOP"
            try:
                rtm.command(inst, rtm.CMD_STOP)
                step = "time base"
                rtm.setup_timebase(inst, TDIV_S, 0.0)
                step = "CH1"
                rtm.setup_channel(inst, SW_CH, SW_VDIV, SW_POS_DIV, coupling="DCLimit", bandwidth="FULL")
                step = "trigger"
                rtm.setup_trigger(inst, SW_CH, TRIG_LEVEL_V, slope="POSitive", mode="AUTO", noise_reject=True)
                step = "CH3/CH4 off"
                for ch in (3, 4):
                    rtm.command(inst, rtm.CMD_CH_STATE.format(ch=ch, on="OFF"))
                if ripple:
                    step = "CH2"
                    rtm.setup_channel(inst, OUT_CH, OUT_VDIV, OUT_POS_DIV, coupling="DCLimit", bandwidth="B20")
                    self.out_vdiv, self.out_offset = OUT_VDIV, OUT_OFFSET_V
                    rtm.command(inst, CMD_CH_OFFSET.format(ch=OUT_CH, volts=f"{OUT_OFFSET_V:.3f}"))
                    got = float(rtm.query(inst, CMD_CH_OFFSET_Q.format(ch=OUT_CH)))
                    if abs(got - OUT_OFFSET_V) > 0.005:
                        raise ScopeError(f"offset {OUT_OFFSET_V:.3f} V set, {got:.3f} V read back: the scope "
                                         f"limits it. Probe factor 10:1 set on CH2?")
                else:
                    step = "CH2 off"
                    rtm.command(inst, rtm.CMD_CH_STATE.format(ch=OUT_CH, on="OFF"))
            except ScopeError as error:
                self._clean(inst)
                raise ScopeError(f"scope setup, {step}: {error}") from error
            except Exception as error:
                self._clean(inst)
                raise ScopeError(f"scope setup, {step}: {error}") from error
            self.meas, self.quick = [], False
            for slot in (1, 2, 3, 4):              # all off first: nothing left over from the front panel
                with contextlib.suppress(Exception):
                    rtm.command(inst, rtm.CMD_MEAS_ENABLE.format(m=slot, on="OFF"))
            for slot, ch, kind, key in SCOPE_MEAS + (SCOPE_MEAS_OUT if ripple else SCOPE_MEAS_SW):
                try:
                    rtm.command(inst, rtm.CMD_MEAS_ENABLE.format(m=slot, on="ON"))
                    rtm.command(inst, rtm.CMD_MEAS_SOURCE.format(m=slot, ch=ch))
                    rtm.command(inst, rtm.CMD_MEAS_TYPE.format(m=slot, kind=kind))
                    self.meas.append((slot, ch, kind, key))
                except Exception as error:         # shown on screen is a bonus, never a reason to stop
                    LOG.warning("scope measurement %s on CH%d refused: %s", kind, ch, error)
                    self._clean(inst)
                    with contextlib.suppress(Exception):
                        rtm.command(inst, rtm.CMD_MEAS_ENABLE.format(m=slot, on="OFF"))
            # per measurement place: a refusal on one place leaves the others as set
            self.ref_levels = {}
            for slot, _, kind, _ in [m for m in self.meas if m[2] in ("FREQuency", "PDCYcle")]:
                entry = {"kind": kind, "middle_pct": 50.0}
                try:
                    rtm.command(inst, CMD_REF_MODE.format(m=slot))
                    for which, pct in (("UPPer", REF_UPPER_PCT), ("MIDDle", REF_MIDDLE_PCT), ("LOWer", REF_LOWER_PCT)):
                        rtm.command(inst, CMD_REF_LEVEL.format(m=slot, which=which, pct=pct))
                    entry["middle_pct"] = float(rtm.query(inst, CMD_REF_MIDDLE_Q.format(m=slot)))
                except Exception as error:         # this place stays at 50 %: the caption marks a wrong count
                    LOG.warning("reference level %d %% on measurement %d refused (%s): stays at 50 %%",
                                REF_MIDDLE_PCT, slot, error)
                    entry["error"] = str(error)
                    self._clean(inst)
                self.ref_levels[slot] = entry
            self.ref_middle_pct = self.ref_levels.get(1, {}).get("middle_pct", 50.0)    # the frequency
            try:
                rtm.command(inst, CMD_CURSOR_OFF)
            except Exception as error:             # cosmetic only
                LOG.warning("cursor off refused: %s", error)
                self._clean(inst)
            self.ripple = ripple
            with contextlib.suppress(Exception):
                rtm.command(inst, rtm.CMD_RUN)

    def set_timebase(self, seconds_per_div: float) -> None:
        """Time base for the next channel: one command, then it stays for the whole channel."""
        with self._lock:
            if self._inst is None:
                raise ScopeError("scope is not connected")
            try:
                rtm.setup_timebase(self._inst, seconds_per_div, 0.0)
            except Exception as error:
                self._clean(self._inst)
                raise ScopeError(f"time base {seconds_per_div * 1e6:g} us/div: {error}") from error

    def capture(self, png_path: Path, vin: float | None = None, output: bool = False):
        """One single acquisition: screenshot, CH1 record and with output=True the CH2 record as
        (v2, offset, V/div). Returns (path, t, v, out or None). Changes no setting. A failed capture is
        repeated once on a fresh connection."""
        with self._lock:
            if self._inst is None:
                raise ScopeError("scope is not connected")
            try:
                result = self._capture_once(png_path, output)
                return self._fit_output(png_path, result) if output else result
            except ScopeError as first:
                if self.resource == sim.PORT:
                    raise
                LOG.warning("capture failed (%s), reconnecting to %s", first, self.resource)
                self._reopen()
                try:
                    return self._capture_once(png_path, output)
                except ScopeError as second:
                    raise ScopeError(f"{second} (also after reconnect; first try: {first})")

    def _capture_once(self, png_path: Path, output: bool):
        inst, step = self._inst, "single acquisition"
        try:
            # One single acquisition: after SINGle the screen shows exactly the record (STOP on the
            # running scope froze many acquisitions drawn over each other, bench 2026-11-25).
            for _ in range(2):
                rtm.command(inst, rtm.CMD_SINGLE)
                rtm.wait_done(inst, timeout_ms=int(ACQ_TIMEOUT_S * 1000))
                step = "CH1 record"
                t, v = rtm.waveform(inst, SW_CH)
                if not garbled(v):
                    break
                step = "single acquisition (record was garbled)"
            if garbled(v):
                raise ScopeError(f"the scope returned an alternating record ({len(v)} points), not a trace")
            step = "scope measurements"
            self.last_meas = {}
            for slot, ch, kind, key in self.meas:
                with contextlib.suppress(Exception):
                    if key == "vpp" or key == "mean":
                        if not output:
                            continue
                    value = float(rtm.query(inst, rtm.CMD_MEAS_RESULT.format(m=slot)))
                    if abs(value) < 1e30:          # 9.91e37 = no result
                        self.last_meas[key] = value
            out = None
            if output:
                step = "CH2 record"
                v2 = np.asarray(rtm.waveform(inst, OUT_CH)[1], dtype=float)
                out = (v2, self.out_offset, self.out_vdiv)
            step = "screenshot"
            path = rtm.screenshot(inst, str(png_path))
        except Exception as error:                 # socket errors arrive as OSError, VISA as VisaIOError
            self._clean(inst)
            raise ScopeError(f"{step}: {error}") from error
        finally:
            with contextlib.suppress(Exception):
                rtm.command(inst, rtm.CMD_RUN)
        return Path(path), np.asarray(t, dtype=float), np.asarray(v, dtype=float), out

    def _fit_output(self, png_path: Path, result):
        """CH2 scale and offset for this point: as long as the ripple is clipped, smaller than OUT_MIN_DIV
        (with a finer step left) or off the centre line, set the step that makes it at most OUT_TARGET_DIV
        high, centre on the pad's mean and take the point again (same screenshot path: the last one stays).
        A scale the scope refuses or an offset it clamps: one step coarser."""
        for _ in range(OUT_FIT_TRIES - 1):
            v2, offset, vdiv = result[3]
            v2 = np.asarray(v2, dtype=float)
            if len(v2) < 10:
                return result
            vpp, mean = float(v2.max() - v2.min()), float(v2.mean())
            clip = clipped(v2, offset, vdiv, OUT_POS_DIV)
            i = OUT_VDIV_STEPS.index(vdiv) if vdiv in OUT_VDIV_STEPS else len(OUT_VDIV_STEPS) - 1
            want = next((k for k, s in enumerate(OUT_VDIV_STEPS) if vpp <= OUT_TARGET_DIV * s), len(OUT_VDIV_STEPS) - 1)
            on_pad = OUT_PAD_RANGE_V[0] <= mean <= OUT_PAD_RANGE_V[1]
            if not on_pad and not clip:
                return result                      # probe away from the pad: keep the setting
            if clip:                               # the clipped record understates the ripple and its mean
                want = max(want, min(i + 2, len(OUT_VDIV_STEPS) - 1), OUT_VDIV_STEPS.index(0.05))
                if not on_pad:
                    mean = OUT_OFFSET_V
            small = vpp < OUT_MIN_DIV * vdiv and i > 0
            off_centre = abs(mean - offset) > OUT_CENTRE_TOL_DIV * vdiv
            if not (clip or small or off_centre or vpp > OUT_TARGET_DIV * 1.2 * vdiv):
                return result
            if not self._set_output(want, round(mean, 4)):
                return result
            result = self._capture_once(png_path, True)
        return result

    def _set_output(self, k: int, offset: float) -> bool:
        """CH2 to step k and the offset; True when anything changed. Caller holds the lock."""
        inst = self._inst
        for step in OUT_VDIV_STEPS[k:]:
            try:
                rtm.command(inst, rtm.CMD_CH_SCALE.format(ch=OUT_CH, volts_per_div=step))
                rtm.command(inst, CMD_CH_OFFSET.format(ch=OUT_CH, volts=f"{offset:.4f}"))
                got = float(rtm.query(inst, CMD_CH_OFFSET_Q.format(ch=OUT_CH)))
            except Exception as error:
                LOG.warning("CH2 %g mV/div refused (%s)", step * 1e3, error)
                self._clean(inst)
                continue
            if abs(got - offset) > 0.2 * step:     # offset clamped at this scale: coarser
                LOG.warning("CH2 offset %.4f V clamped to %.4f V at %g mV/div", offset, got, step * 1e3)
                continue
            changed = (step, offset) != (self.out_vdiv, self.out_offset)
            self.out_vdiv, self.out_offset = step, got
            return changed
        return False

    @staticmethod
    def _clean(inst) -> None:
        """After a failure: drop whatever is still pending (a *OPC? that timed out made the next
        command fail with -410 Query INTERRUPTED, bench 2026-11-29) and empty the error queue."""
        with contextlib.suppress(Exception):
            inst.clear()
        with contextlib.suppress(Exception):
            rtm.command(inst, "*CLS")
        with contextlib.suppress(Exception):
            rtm.errors(inst)

    def _reopen(self) -> None:
        """New connection to the same resource. Caller holds the lock."""
        if self._stack is not None:
            with contextlib.suppress(Exception):
                self._stack.close()
        self._stack = self._inst = None
        stack = contextlib.ExitStack()
        try:
            inst = stack.enter_context(rtm.open_scope(self.resource))
            rtm.idn(inst)
            rtm.errors(inst)
        except Exception as error:
            stack.close()
            self.identity = None
            raise ScopeError(f"connection lost and reconnect to {self.resource} failed: {error}")
        self._stack, self._inst = stack, inst
        LOG.info("reconnected to %s", self.resource)


def garbled(v) -> bool:
    """True for a record that flips direction at nearly every sample: two values alternating, not a trace."""
    v = np.asarray(v, dtype=float)
    if len(v) < 100:
        return False
    d = np.diff(v)
    return float(np.mean(d[1:] * d[:-1] < 0)) > GARBLED_SIGN_CHANGES


def analyse(t: np.ndarray, v: np.ndarray, vin: float | None = None) -> dict:
    """Switching node: pulse rate, duty cycle, levels. Ringing is not counted as pulses.
    vin: input voltage during the capture (INA226); without it the record's 90th percentile."""
    t, v = np.asarray(t, dtype=float), np.asarray(v, dtype=float)
    if len(v) < 10:
        return {"error": "no waveform"}
    vmin, vmax = float(v.min()), float(v.max())
    # v_mean: a buck's switch node averages VOUT (no DC across the inductor); far off means the
    # record is not a whole number of periods, or the probe is not on the switch node
    out = {"vpp": round(vmax - vmin, 3), "v_high": round(vmax, 3), "v_low": round(vmin, 3),
           "v_mean": round(float(v.mean()), 3)}
    if vmax - vmin < 1.0:
        return {**out, "error": "no switching on screen"}
    bottom = float(np.percentile(v, 2))
    # top: the on level. Not above VIN, but also not above the trace's own high plateau (98th
    # percentile): at 8 V in the switch drops ~1 V, the plateau sat at 6.8 V of 7.9 V, and a threshold
    # at 85 % of VIN missed pulses (bench 2026-11-25: 129-170 kHz reported where the scope showed
    # 153 kHz). Ringing peaks above VIN are too short to move the 98th percentile.
    top = min(vin, float(np.percentile(v, 98))) if vin and vin > bottom + 1.0 else float(np.percentile(v, 90))
    hi = bottom + HYST_HI * (top - bottom)
    lo = bottom + HYST_LO * (top - bottom)
    pulses, high, t_rise = [], bool(v[0] > hi), None
    for k in range(1, len(v)):
        if not high and v[k] > hi:
            high, t_rise = True, t[k]
        elif high and v[k] < lo:
            high = False
            if t_rise is not None and t[k] - t_rise >= MIN_HIGH_S:
                pulses.append((t_rise, t[k]))
            t_rise = None
    out["tdiv_us"] = round((t[-1] - t[0]) / 10 * 1e6, 3)
    out["pulses"] = len(pulses)
    if len(pulses) < 3:
        return {**out, "error": f"{len(pulses)} pulses on screen, need 3"}
    rises = np.array([p[0] for p in pulses])
    periods = np.diff(rises)
    period = float(periods.mean())
    width = float(np.mean([p[1] - p[0] for p in pulses]))
    # Period spread: a genuine LM2596 runs on a fixed oscillator (spread well under 1 %); the fakes
    # skip pulses and change their period from pulse to pulse (bench 2026-11-25: 12-30 us on M1).
    return {**out, "f_sw": round(1 / period, 1), "duty": round(width / period, 4),
            "period_min_us": round(float(periods.min()) * 1e6, 3), "period_max_us": round(float(periods.max()) * 1e6, 3),
            "spread": round(float(periods.max() - periods.min()) / period, 4)}


def clipped(v, offset: float | None, vdiv: float, pos_div: float = 0.0) -> bool:
    """Part of the record outside the screen (the ADC saturates there). The offset sits at pos_div
    divisions above the centre: pos_div less room above, more below."""
    if offset is None or v is None or len(v) == 0:
        return False
    v = np.asarray(v, dtype=float) - offset
    margin = SCREEN_DIV - CLIP_DIV
    return bool(v.max() > (SCREEN_DIV - pos_div - margin) * vdiv or -v.min() > (SCREEN_DIV + pos_div - margin) * vdiv)


def analyse_output(v, offset: float | None, vdiv: float) -> dict:
    """Output pad record (CH2, 20 MHz limit): ripple peak-to-peak and RMS (AC part), mean = pad voltage.
    The mean carries the scope's offset error; compare pad voltages with each other, not with a meter.
    Off screen is only flagged: the setting stays fixed."""
    v = np.asarray(v, dtype=float)
    if len(v) < 10:
        return {"error": "no CH2 record"}
    out = {"vpad": round(float(v.mean()), 4), "ripple_vpp_mv": round(float(v.max() - v.min()) * 1e3, 2),
           "ripple_rms_mv": round(float(v.std()) * 1e3, 3), "vdiv_mv": round(vdiv * 1e3, 3)}
    if clipped(v, offset, vdiv, OUT_POS_DIV):
        out["error"] = (f"CH2 off screen at {vdiv * 1e3:g} mV/div (coarsest step tried: "
                        f"{OUT_VDIV_STEPS[-1] * 1e3:g} mV/div)")
    return out


def save_csv(path: Path, t: np.ndarray, v: np.ndarray) -> None:
    np.savetxt(path, np.column_stack([t, v]), delimiter=",", header="t_s,v", comments="", fmt="%.9g")
