"""Sampler and channel/load sequence. All numbers are computed here; the GUI only draws.

Sampler: reads both INA226 every LOG_S while the Pico is connected. That also
feeds the firmware watchdog. Each sample carries the label the sequence set.

Sequence: per channel (Load Select jumper moved by hand), per VIN point, per load phase.
Phase mean = samples of that phase after SETTLE_S, so the label lag is gone.
"""

import shutil
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field, asdict
from pathlib import Path

from pico import PicoError, PicoLink
import runfile
from scope import Scope, ScopeError, analyse, analyse_output
from supply import Supply
from bench.psu import PsuError

LOG_S = 0.25
SETTLE_S = 0.4            # samples this soon after a phase change are not averaged
ZERO_S = 1.0              # Iload offset: averaged this long with EN and LOAD off
SUPPLY_STEP_S = 1.5       # typical time for the supply to settle on a new setpoint (plan only)
SCOPE_CAPTURE_S = 2.0     # screenshot + ASCII waveform over LAN: plan until the first capture is timed
VIN_SETTLE_TIMEOUT_S = 10.0   # supply readout must reach a new setpoint within this
# Stepping VIN down: the OWON cannot sink current, so with no load the input capacitors
# stay charged for minutes (24 V -> 8 V failed after 2 s on the bench, 2026-11-22).
# So the next, lower setpoint is sent while the last load of a point is still on, and the
# load stays on until VIN is down (Load Select still sits on this channel at that moment).
# If VIN is still too high when the next point starts, _set_vin discharges with LOAD1.
DISCHARGE_MARGIN_V = 0.3      # discharge until VIN is this close above the new setpoint
DISCHARGE_TIMEOUT_S = 20.0
ZERO_MAX_A = 0.010        # an offset larger than this is a fault, not an offset
EN_SETTLE_S = 0.6         # after EN on, before the output check
MIN_VLOAD_V = 3.0         # below this after EN: no output on the load (Load Select? regulator?)
HOLD_TRIES = 3            # timed probe hold: a capture that went wrong (probe slipped) is taken again
PAD_VS_VLOAD_MAX_V = 0.4  # pad voltage (scope CH2) this far from VLOAD (INA226): probe factor or offset wrong

# Constant board overhead per channel, from the schematic (CH4: R4 15k, D8 green, Q4; the same on CH1..CH3):
# with EN on, VIN -> 15 kOhm -> green LED -> 2N7002 -> GND. It flows through the input shunt, so it is in
# Pin, but it is not the regulator's. eta subtracts it; eta_raw keeps Pout/Pin as measured.
# vf_led_v: forward voltage of the green LED, measure it once (voltage across R4 with EN on gives the current).
# The server sets both from board.toml [overhead].
OVERHEAD = {"r_led_ohm": 15000.0, "vf_led_v": 2.0}

# Runs that are not recorded in runs/: anything with a simulated instrument, and repeat runs (their
# channel goes into the original run). Their scope pictures live here while the server runs.
SCRATCH_DIR = Path(tempfile.gettempdir()) / "rail-dut-scratch"

# what each phase switches and the LED color it shows
# red is reserved for faults (watchdog, limit, run error), so no phase uses it
# L0: regulator on, no load: input power minus the LED overhead is the regulator's own consumption
PHASES = {"L0": ((), "green"), "L1": ((1,), "magenta"), "L2": ((2,), "orange"), "L12": ((1, 2), "white")}
PHASE_NAMES = runfile.PHASE_NAMES


class Sampler(threading.Thread):
    def __init__(self, pico: PicoLink, limits: dict):
        super().__init__(daemon=True)
        self.pico = pico
        self.limits = limits
        self.samples = deque(maxlen=20000)
        self.count = 0                    # index of the next sample, never resets
        self.label: dict = {}
        self.error: str | None = None
        self.trip: str | None = None      # set when a limit switched everything off
        self.on_sample = None             # run writes its raw log through this
        self.iload_offset = 0.0           # A, subtracted from every Iload reading (zero())
        self._lock = threading.Lock()
        self._t0 = time.time()

    def run(self):
        while True:
            t = time.time()
            if self.pico.connected:
                try:
                    vin, iin, vload, iload = self.pico.read()
                    iload = round(iload - self.iload_offset, 5)
                    s = {"i": self.count, "t": round(t - self._t0, 3), "vin": vin, "iin": iin,
                         "vload": vload, "iload": iload, **self.label}
                    with self._lock:
                        self.samples.append(s)
                        self.count += 1
                    self.error = None
                    self._check(iin, iload)
                    if self.on_sample:
                        try:
                            self.on_sample(s)
                        except ValueError:
                            pass              # raw log closed in between
                except PicoError as error:
                    self.error = str(error)
            time.sleep(max(0.0, LOG_S - (time.time() - t)))

    def _check(self, iin, iload):
        if iin > self.limits["iin_max_a"] or iload > self.limits["iload_max_a"]:
            try:
                self.pico.off()
                self.pico.led("red")
            except PicoError:
                pass
            self.trip = f"limit: Iin {iin:.3f} A / Iload {iload:.3f} A, everything switched off"

    def since(self, index: int, limit: int = 2000) -> list[dict]:
        with self._lock:
            if not self.samples:
                return []
            first = self.samples[0]["i"]
            start = max(index, first, self.count - limit)
            return list(self.samples)[start - first:]

    def window(self, t_from: float, t_to: float) -> list[dict]:
        with self._lock:
            return [s for s in self.samples if t_from <= s["t"] < t_to]

    def now(self) -> float:
        return round(time.time() - self._t0, 3)

    def zero(self) -> float:
        """Iload offset with everything off. Caller makes sure EN and LOAD are off."""
        old = self.iload_offset
        t0 = self.now() + 0.3
        time.sleep(0.3 + ZERO_S)
        got = self.window(t0, self.now())
        if len(got) < 2:
            raise PicoError("Iload zero: no samples")
        raw = old + sum(s["iload"] for s in got) / len(got)
        if abs(raw) > ZERO_MAX_A:
            raise PicoError(f"Iload zero: {raw*1000:.1f} mA with the load off, more than "
                            f"{ZERO_MAX_A*1000:.0f} mA; something is still drawing current")
        self.iload_offset = raw
        return raw

    def mean_last(self, seconds: float) -> dict:
        got = self.window(self.now() - seconds, self.now() + 1)
        if not got:
            raise PicoError("no samples")
        return {k: sum(s[k] for s in got) / len(got) for k in ("vin", "iin", "vload", "iload")}


@dataclass
class Settings:
    channels: list[int]
    use_supply: bool
    vin_points: list[float]
    phases: list[str]
    phase_s: float = 2.5
    gap_s: float = 1.0
    jumper_prompt: bool = True
    supply_off_at_end: bool = True
    scope_capture: bool = False   # one RTM2034 snapshot per load phase, probe on the channel's switch node
    name: str = ""                # free text, e.g. "Board_5-TI_LM2596_adj"; the folder stays the start time
    board: int | None = None      # board number of the campaign (board.toml [boards]); sets CH4's name
    ripple: bool = False          # scope CH2 on the channel's output pad, same acquisition as the switch node
    load_step: bool = False       # not measured (2026-11-29: scope control rewritten without it); kept for old runs
    hold_s: int = 0               # timed probe hold: countdown before every capture (probes held by hand), 0 = off


@dataclass
class Run:
    settings: Settings
    stamp: str
    state: str = "running"            # running, waiting, done, aborted, error
    message: str = ""
    step: int = 0
    steps: int = 0
    current: dict = field(default_factory=dict)
    channel_state: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    iload_offset: float | None = None
    t0: float = 0.0                   # sampler time at the start: x = 0 of the run graphs
    plan_s: float = 0.0               # planned duration without jumper waits
    waited_s: float = 0.0             # time spent waiting for the jumper so far
    capture_s: list = field(default_factory=list)   # measured duration of each scope capture
    t_end: float | None = None        # sampler time when the run ended
    samples: list = field(default_factory=list)     # every INA226 sample of the run
    waves: dict = field(default_factory=dict)       # scope waveform per snapshot, key = picture name
    transients: list = field(default_factory=list)  # load step results, one per channel, VIN point and edge
    hold: dict = field(default_factory=dict)        # timed probe hold for the GUI: countdown, then release
    meta: dict = field(default_factory=dict)        # channel names, instruments, as at the start
    merge_into: str | None = None     # repeat run: stamp of the run whose channel it replaces when done
    sim: bool = False                 # a simulated instrument took part: never recorded


class Sequencer:
    def __init__(self, pico: PicoLink, supply: Supply, sampler: Sampler, runs_dir: Path, channels: dict,
                 scope: Scope):
        self.pico, self.supply, self.sampler, self.scope = pico, supply, sampler, scope
        self.runs_dir = runs_dir
        self.channels = channels
        self.run: Run | None = None
        self._thread = None
        self._stop = threading.Event()
        self._go = threading.Event()
        self._skip = False

    @property
    def active(self) -> bool:
        return self.run is not None and self.run.state in ("running", "waiting")

    # --- control from the API -------------------------------------------------
    def start(self, settings: Settings, channels: dict | None = None, merge_into: str | None = None) -> Run:
        """channels: names for this run (CH4 from the chosen board); default the board file's.
        merge_into: stamp of a finished run whose channel this (one-channel) run replaces when done."""
        if self.active:
            raise RuntimeError("a run is already active")
        if not self.pico.connected:
            raise RuntimeError("Pico is not connected")
        if settings.use_supply and not self.supply.connected:
            raise RuntimeError("supply is not connected (or untick 'Use supply')")
        if settings.scope_capture and not self.scope.connected:
            raise RuntimeError("scope is not connected (or untick 'scope snapshot per phase')")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        n_vin = len(settings.vin_points) if settings.use_supply else 1
        run = Run(settings=settings, stamp=stamp,
                  steps=len(settings.channels) * n_vin * len(settings.phases),
                  channel_state={ch: "waiting" for ch in settings.channels})
        run.meta = {"channels": channels or self.channels, "pico": self.pico.identity, "pico_info": self.pico.info,
                    "supply": self.supply.identity if settings.use_supply else None,
                    "scope": self.scope.identity if settings.scope_capture else None,
                    # simulated scope: pictures are replayed or modelled, never measurements
                    "scope_sim": bool(settings.scope_capture and self.scope.resource == "SIM"),
                    "setup": setup(settings)}
        run.merge_into = merge_into
        run.sim = self.uses_sim(settings)
        if run.sim and merge_into:
            raise RuntimeError("a repeat needs the real Pico, supply and scope: SIM data never goes into a recorded run")
        if not self.recorded(run):
            shutil.rmtree(SCRATCH_DIR, ignore_errors=True)   # pictures of earlier unrecorded runs
        run.t0 = self.sampler.now()
        run.plan_s = plan_seconds(settings)
        self.run = run
        self.sampler.trip = None
        self._stop.clear()
        self._thread = threading.Thread(target=self._main, daemon=True)
        self._thread.start()
        return run

    def stop(self):
        self._stop.set()
        self._go.set()

    def proceed(self, skip: bool = False):
        self._skip = skip
        self._go.set()

    # --- the run --------------------------------------------------------------
    def _main(self):
        run, s = self.run, self.run.settings
        final = ("error", "unexpected stop")
        self.sampler.on_sample = None
        try:
            self.pico.off()
            run.current = {"phase": "zero"}
            run.iload_offset = self.sampler.zero()
            self.sampler.on_sample = run.samples.append
            self._save()
            if s.scope_capture:
                # every scope setting once, fixed for the whole run (scope.py)
                try:
                    self.scope.configure(ripple=s.ripple)
                    run.meta["scope_ref_middle_pct"] = self.scope.ref_middle_pct
                    run.meta["scope_ref_levels"] = {str(k): v for k, v in self.scope.ref_levels.items()}
                    run.meta["scope_quick_meas"] = self.scope.quick
                except ScopeError as error:
                    raise Abort(str(error))
            if s.use_supply:
                self.supply.prepare()
            for ch in s.channels:
                self._channel(ch)
                if self._stop.is_set():
                    break
            final = ("aborted", "stopped") if self._stop.is_set() else ("done", "")
            self.pico.led("green" if final[0] == "done" else "blue")
        except (PicoError, PsuError, Abort) as error:
            final = ("error", str(error))
            try:
                self.pico.led("red")
            except PicoError:
                pass
        except Exception as error:
            final = ("error", f"{type(error).__name__}: {error}")
        finally:
            self._safe_off()
            if s.use_supply and s.supply_off_at_end and self.supply.connected:
                try:
                    self.supply.output(False)
                    self.supply.read_state()
                except PsuError:
                    pass
            self.sampler.label = {}
            self.sampler.on_sample = None
            run.current = {}
            run.t_end = self.sampler.now()
            run.message = final[1]
            self._merge()                 # before the final state: the GUI sees "done" with the merge finished
            run.state = final[0]
            self._save()

    def _channel(self, ch: int):
        run, s = self.run, self.run.settings
        run.channel_state[ch] = "running"
        if s.jumper_prompt:
            probe = ((f" and the scope probes on the CH{ch} switch node and output pad" if s.ripple
                      else f" and the scope probe on the CH{ch} switch node") if s.scope_capture else "")
            answer = self._ask(ch, "jumper", f"Set the Load Select jumper to CH{ch}{probe}, then continue")
            if answer == "stop":
                return
            if answer == "skip":
                run.channel_state[ch] = "skipped"
                run.step += (len(s.vin_points) if s.use_supply else 1) * len(s.phases)
                return
        points = s.vin_points if s.use_supply else [None]
        later = s.channels[s.channels.index(ch) + 1:]
        if s.scope_capture:
            import scope as sc
            entry = (run.meta.get("channels") or {}).get(ch) or (run.meta.get("channels") or {}).get(str(ch)) or {}
            tdiv = sc.timebase_for(entry.get("name", "") if isinstance(entry, dict) else str(entry))
            try:
                self.scope.set_timebase(tdiv)
            except ScopeError as error:
                raise Abort(str(error))
            run.meta.setdefault("timebase_us_div", {})[str(ch)] = tdiv * 1e6
        held = bool(s.scope_capture and s.hold_s)
        if held and not self._stop.is_set():
            # probes held by hand: they only move with the Load Select jumper, so one countdown per
            # channel, then held through all VIN points, loads and load steps of the channel
            self._hold(f"CH1 on SW{ch}" + (f" · CH2 on VOUT{ch}" if s.ripple else ""))
        try:
            self._channel_points(ch, points, later)
        finally:
            if held:
                self._release(True)

    def _channel_points(self, ch: int, points: list, later: list):
        run, s = self.run, self.run.settings
        for k, vin_set in enumerate(points):
            if self._stop.is_set():
                return
            if vin_set is not None:
                self._set_vin(ch, vin_set)
                if self._stop.is_set():
                    return
            # the setpoint after this one: next VIN of this channel, or the first of the next channel
            nxt = points[k + 1] if k + 1 < len(points) else (points[0] if later else None)
            result = self._point(ch, vin_set, nxt)
            if result == "stop":
                return
            if result == "skip":
                run.channel_state[ch] = "skipped"
                run.step += len(s.phases) * (len(points) - points.index(vin_set))
                return
        run.channel_state[ch] = "done"

    def _set_vin(self, ch: int, vin_set: float):
        """New VIN setpoint. Going down, discharge the input through this channel and LOAD1
        (Load Select is on this channel here, the prompt came before)."""
        run = self.run
        self.supply.set_voltage(vin_set)
        was_on = self.supply.is_on()
        # Also with the output off: right after a run that ended at 24 V the input capacitors still
        # hold ~20 V, and switching on at 8 V then fails in psu.py's ramp check (2026-11-25, a repeat
        # started right after its run). So discharge first in both cases.
        vin_now = self.pico.read()[0]
        if vin_now > vin_set + DISCHARGE_MARGIN_V:
            self.sampler.label = {"ch": ch, "vin_set": vin_set, "phase": "discharge"}
            run.current = {"ch": ch, "vin_set": vin_set, "phase": "discharge"}
            self.pico.led("blue")
            self.pico.en(ch, True)
            self.pico.load(1, True)
            t0 = time.time()
            try:
                while vin_now > vin_set + DISCHARGE_MARGIN_V:
                    if time.time() - t0 > DISCHARGE_TIMEOUT_S:
                        raise Abort(f"VIN still {vin_now:.2f} V after {DISCHARGE_TIMEOUT_S:.0f} s of discharging "
                                    f"towards {vin_set} V (Load Select on CH{ch}?)")
                    self._sleep(0.1)
                    if self._stop.is_set():
                        return
                    vin_now = self.pico.read()[0]
            finally:
                self.pico.load(1, False)
                self.pico.en(ch, False)
        if not was_on:
            self.supply.output(True)                  # ramps up and waits (psu.py)
            self.supply.read_state()
            return
        self.supply.wait_for(vin_set, VIN_SETTLE_TIMEOUT_S)
        self.supply.read_state()

    def _point(self, ch: int, vin_set, next_vin=None):
        run, s = self.run, self.run.settings
        label = {"ch": ch, "vin_set": vin_set}
        # No output on the load after EN: mostly Load Select not moved to this channel. The run
        # does not go on to the next channel by itself; it waits for retry (after fixing) or skip.
        while True:
            self.sampler.label = {**label, "phase": "EN"}
            run.current = {**label, "phase": "EN"}
            self.pico.en(ch, True)
            self._sleep(EN_SETTLE_S)
            if self._stop.is_set():
                return "stop"
            vload = self.pico.read()[2]
            if vload >= MIN_VLOAD_V:
                break
            self.pico.en(ch, False)
            answer = self._ask(ch, "no_output", f"No output on the load from CH{ch}: VLOAD {vload:.3f} V. "
                               f"Is Load Select on CH{ch}? Fix it, then retry", vin_set=vin_set, vload=round(vload, 3))
            if answer == "stop":
                return "stop"
            if answer == "skip":
                run.rows.append({**label, "phase": "EN", "error": f"skipped: no output on the load "
                                 f"(VLOAD {vload:.3f} V; Load Select on CH{ch}? regulator on?)"})
                return "skip"
        for phase in s.phases:
            if self._stop.is_set():
                break
            loads, color = PHASES[phase]
            self.sampler.label = {**label, "phase": phase}
            run.current = {**label, "phase": phase}
            self.pico.led(color)
            for n in (1, 2):
                self.pico.load(n, n in loads)
            t0 = self.sampler.now()
            self._sleep(s.phase_s)
            t1 = self.sampler.now()
            row = overhead({**label, "phase": phase, **mean(self.sampler.window(t0 + SETTLE_S, t1))})
            if s.scope_capture:
                tc = time.time()
                self._snapshot(row, ch, vin_set, phase)   # load still on: same operating point
                # the time axis follows the real capture time instead of the 2 s guess
                run.capture_s.append(time.time() - tc)
                run.plan_s = plan_seconds(s, sum(run.capture_s) / len(run.capture_s))
            run.rows.append(row)
            run.step += 1
            self._save()
        if next_vin is not None and vin_set is not None and next_vin < vin_set and not self._stop.is_set():
            self._step_down_under_load(ch, vin_set, next_vin)
        self.pico.load(1, False)
        self.pico.load(2, False)
        self.pico.en(ch, False)
        self.pico.led("blue")
        self.sampler.label = {**label, "phase": "gap"}
        run.current = {**label, "phase": "gap"}
        self._sleep(s.gap_s)
        return True

    def _hold(self, what: str) -> None:
        """Timed probe hold: the GUI counts down hold_s seconds (sound and big digits), then the capture runs.
        The DC values do not need the probes; only the scope acquisition does, so the probes are held for
        the countdown plus the capture, a few seconds."""
        s = self.run.settings
        seq = self.run.hold.get("seq", 0) + 1
        self.run.hold = {"seq": seq, "what": what, "s": s.hold_s, "state": "hold", "retry": 0}
        self._sleep(s.hold_s)
        self.run.hold = {**self.run.hold, "state": "capture"}

    def _retry(self, note: str) -> None:
        """A capture went wrong while the probes are held: tell the GUI (low beep, note), keep holding."""
        if self.run.hold:
            self.run.hold = {**self.run.hold, "state": "capture", "retry": self.run.hold.get("retry", 0) + 1,
                             "note": note}

    def _release(self, ok: bool, note: str = "") -> None:
        if self.run.hold:
            self.run.hold = {**self.run.hold, "state": "release", "ok": ok, "note": note}

    def _snapshot(self, row: dict, ch: int, vin_set, phase: str) -> None:
        """With the probes held by hand (one countdown per channel, see _channel): a capture that went wrong
        (no switching on CH1 under load, CH2 off the pad) is taken again right away, up to HOLD_TRIES times."""
        s = self.run.settings
        if not s.hold_s:
            return self._snapshot_once(row, ch, vin_set, phase)
        for attempt in range(HOLD_TRIES):
            if self._stop.is_set():
                return
            self._snapshot_once(row, ch, vin_set, phase)
            # retaken: only what a slipped probe does (CH1 flat, CH2 away from the output). A failed capture is
            # the scope, not the probe: kept with its error, no retry. Too few pulses (no load, pulse
            # skipping) is the signal itself.
            err = row["scope"].get("error") or ""
            # without load a regulator may not switch at all (counterfeit at 8 V, bench 2026-11-29): the
            # signal, not a slipped probe, so no-load captures are never retaken
            bad = ((err if err == "no switching on screen" and phase != "L0" else "")
                   or (s.ripple and not err and (row.get("out") or {}).get("error")))
            if not bad:
                return
            if attempt < HOLD_TRIES - 1:
                self._retry(f"{PHASE_NAMES[phase]}: {bad} · put the probe back, keep holding")
                self._sleep(1.5)
                row.pop("out", None)

    def _snapshot_once(self, row: dict, ch: int, vin_set, phase: str) -> None:
        """Screenshot and waveforms for this phase: switch node (CH1) into row["scope"], with ripple on also
        the output pad (CH2, same acquisition) into row["out"]. A failed capture is recorded with the phase
        and does not stop the run."""
        name = f"CH{ch}_{'manual' if vin_set is None else f'{vin_set:g}V'}_{PHASE_NAMES[phase]}"
        folder = self.folder(self.run)
        folder.mkdir(parents=True, exist_ok=True)
        ripple = self.run.settings.ripple
        try:
            path, t, v, out = self.scope.capture(folder / f"{name}.png", row.get("vin"), output=ripple)
        except (ScopeError, OSError) as error:
            row["scope"] = {"error": f"capture failed: {error}"}
            return
        extra = {}
        row["scope"] = {"png": path.name, **analyse(t, v, row.get("vin"))}
        if self.scope.last_meas:
            row["scope"]["scope_meas"] = dict(self.scope.last_meas)     # the scope's own values, for comparison
        if out is not None:
            v2, offset, vdiv = out
            o = analyse_output(v2, offset, vdiv)
            if row.get("vload") and abs(o["vpad"] - row["vload"]) > PAD_VS_VLOAD_MAX_V:
                o["error"] = (f"pad {o['vpad']:.3f} V against VLOAD {row['vload']:.3f} V: probe factor on CH2 "
                              f"(10:1 set on the scope?) or probe not on the output pad")
            row["out"] = o
            extra["v2"] = v2
        self.run.waves[path.name] = runfile.wave_entry(t, v, **extra)
        try:
            import label
            names = self.run.meta.get("channels") or {}
            entry = names.get(ch) or names.get(str(ch)) or {}
            ch_name = entry.get("name", "") if isinstance(entry, dict) else str(entry)
            where, numbers, bad = label.caption(row, self.run.settings.board, ch_name,
                                                PHASE_NAMES.get(phase, phase))
            label.stamp(path, where, numbers, bad, scope_wrong=label.scope_off(row), quick=self.scope.quick)
        except Exception as error:             # a caption must never cost the measurement
            LOG.warning("caption on %s failed: %s", path.name, error)

    def _step_down_under_load(self, ch: int, vin_set: float, target: float):
        """Send the lower setpoint while the load is still on and keep it on until VIN follows.
        Not reaching it in time is no error here: _set_vin finishes the job at the next point."""
        self.sampler.label = {"ch": ch, "vin_set": vin_set, "phase": "discharge"}
        self.run.current = {"ch": ch, "vin_set": vin_set, "phase": "discharge"}
        self.pico.load(1, True)               # LOAD1+2: the fastest discharge (a load step block ends on LOAD1)
        self.pico.load(2, True)
        self.supply.set_voltage(target)
        t0 = time.time()
        while time.time() - t0 < DISCHARGE_TIMEOUT_S and not self._stop.is_set():
            if self.pico.read()[0] <= target + DISCHARGE_MARGIN_V:
                return
            self._sleep(0.1)

    def _sleep(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if self._stop.is_set():
                return
            if self.sampler.trip:
                raise Abort(self.sampler.trip)
            time.sleep(0.05)

    def _safe_off(self):
        try:
            self.pico.off()
        except PicoError:
            pass

    def _ask(self, ch: int, wait: str, message: str, **extra) -> str:
        """Hold the run until the user answers in the GUI: "go" (continue / retry), "skip" or "stop".
        The waiting time is no measurement time: labelled "jumper", cut out of the graphs."""
        run = self.run
        run.state, run.message = "waiting", message
        run.current = {"ch": ch, "wait": wait, **extra}
        self.pico.led("cyan")
        self.sampler.label = {"phase": "jumper"}
        self._skip = False
        self._go.clear()
        t_wait = time.time()
        self._go.wait()
        run.waited_s += time.time() - t_wait
        run.state, run.message = "running", ""
        if self._stop.is_set():
            return "stop"
        return "skip" if self._skip else "go"

    def rename(self, name: str):
        """Name of the current run; written to its file at once."""
        self.run.settings.name = name
        self._save()

    def uses_sim(self, settings: Settings) -> bool:
        return (self.pico.port_name == "SIM" or (settings.use_supply and self.supply.port_name == "SIM")
                or (settings.scope_capture and self.scope.resource == "SIM"))

    @staticmethod
    def recorded(run: Run) -> bool:
        """Only real, complete runs go to runs/: not SIM runs, not repeat runs (merged instead)."""
        return not (run.sim or run.merge_into)

    def folder(self, run: Run) -> Path:
        return runfile.folder(self.runs_dir if self.recorded(run) else SCRATCH_DIR, run.stamp)

    def _merge(self):
        """Run for a board that already has its recorded run: every channel measured completely here
        replaces (or adds) that channel there. Channels not completed leave the recorded run as it was.
        The run itself is not kept."""
        run = self.run
        if not run.merge_into:
            return
        why = f" ({run.message})" if run.message else ""
        done = [ch for ch in run.settings.channels if run.channel_state.get(ch) == "done"]
        missed = [ch for ch in run.settings.channels if ch not in done]
        notes = []
        data = to_file(run)
        for ch in done:
            try:
                runfile.merge_channel(self.runs_dir, run.merge_into, data, ch, table, line_regulation, self.folder(run))
                notes.append(f"CH{ch}")
            except (OSError, ValueError, KeyError) as error:
                missed.append(ch)
                notes.append(f"CH{ch} failed: {error}")
        msg = f"{', '.join(notes)} into run {run.merge_into}" if notes else f"nothing merged into run {run.merge_into}"
        if missed:
            msg += f"; not complete, left as they were there: {', '.join(f'CH{c}' for c in missed)}{why}"
        run.message = msg

    def _save(self):
        """Write the run file. A failed write is reported in the run message, the run goes on.
        SIM and repeat runs are not written (see recorded())."""
        if not self.recorded(self.run):
            return
        try:
            runfile.save(runfile.file(self.runs_dir, self.run.stamp), to_file(self.run))
        except OSError as error:
            self.run.message = f"run file not written: {error}"


def to_file(run: Run) -> dict:
    """Everything of a run for runs/<stamp>/run_<stamp>.json."""
    return {"format": runfile.FORMAT, "stamp": run.stamp, "state": run.state, "message": run.message,
            "settings": asdict(run.settings), **run.meta, "merge_into": run.merge_into,
            "steps": run.steps, "step": run.step, "channel_state": run.channel_state,
            "iload_offset": run.iload_offset, "t0": run.t0, "t_end": run.t_end, "plan_s": run.plan_s,
            "waited_s": round(run.waited_s, 1), "capture_s": [round(x, 2) for x in run.capture_s],
            "rows": run.rows, "table": table(run.rows, run.settings.phases),
            "line_reg": line_regulation(run.rows),
            "transients": list(run.transients), "samples": list(run.samples), "waves": dict(run.waves)}


class Abort(Exception):
    pass


def plan_seconds(s: Settings, capture_s: float = SCOPE_CAPTURE_S) -> float:
    """Expected run time without the jumper waits: what the graphs use as their time axis.
    capture_s: time per scope snapshot, the guess at the start, the measured mean once known."""
    points = len(s.vin_points) if s.use_supply else 1
    per_phase = s.phase_s + (capture_s if s.scope_capture else 0)
    per_point = EN_SETTLE_S + len(s.phases) * per_phase + s.gap_s + (SUPPLY_STEP_S if s.use_supply else 0)
    per_channel_hold = s.hold_s if s.scope_capture else 0
    return round(0.3 + ZERO_S + len(s.channels) * (points * per_point + per_channel_hold), 1)


def mean(samples: list[dict]) -> dict:
    n = len(samples)
    if not n:
        return {"n": 0, "error": "no samples in this phase"}
    avg = {k: sum(s[k] for s in samples) / n for k in ("vin", "iin", "vload", "iload")}
    pin, pout = avg["vin"] * avg["iin"], avg["vload"] * avg["iload"]
    return {"n": n, **{k: round(v, 5) for k, v in avg.items()}, "pin": round(pin, 4), "pout": round(pout, 4),
            "eta": round(pout / pin, 4) if pin > 0.01 else None}


LOADS_OHM: dict = {}      # LOAD1/LOAD2 resistors, from board.toml [loads] (the server sets them)


def setup(s: Settings) -> dict:
    """What was measured where and how, for the run record: measuring points, scope settings, loads."""
    import scope as sc
    out = {"loads_ohm": dict(LOADS_OHM), "overhead": dict(OVERHEAD), "probe_hold_s": s.hold_s,
           "dc": "INA226 x2, 50 mOhm shunts: U5 VIN/Iin at the input shunt R20; U6 Iload at the load-return shunt R21, VLOAD at the LOAD net behind J2"}
    if s.scope_capture:
        out["scope"] = {
            "probes": "10:1, factor set on the scope",
            "timebase_us_div": {"genuine": sc.TDIV_GENUINE_S * 1e6, "counterfeit": sc.TDIV_COUNTERFEIT_S * 1e6,
                                "rule": "by channel name, set when the channel starts; per channel in timebase_us_div"},
            "trigger": f"CH1 rising {sc.TRIG_LEVEL_V} V, Auto, noise reject", "acquisition": "single",
            "CH1": {"point": "switch node SWn (moves with Load Select)", "v_div": sc.SW_VDIV,
                    "position_div": sc.SW_POS_DIV, "coupling": "DC", "bandwidth": "full"},
            "CH3": "off", "CH4": "off"}
        out["scope"]["CH2"] = ({"point": "output pad VOUTn, ground spring at GNDn",
                                "v_div": f"fitted per point: {'/'.join(f'{x * 1e3:g}' for x in sc.OUT_VDIV_STEPS)} mV/div, "
                                         f"ripple at most {sc.OUT_TARGET_DIV:g} div high (per row in out.vdiv_mv)",
                                "offset_v": "the pad's mean of the previous capture (start 5.000 V)",
                                "position_div": sc.OUT_POS_DIV, "coupling": "DC", "bandwidth": "20 MHz",
                                "same_acquisition_as": "CH1"} if s.ripple else "off")
    return out


def p_led(vin: float | None) -> float:
    """Power of the channel's enable LED path (see OVERHEAD), W."""
    r, vf = OVERHEAD["r_led_ohm"], OVERHEAD["vf_led_v"]
    return max(0.0, vin * (vin - vf) / r) if vin else 0.0


def overhead(row: dict) -> dict:
    """eta without the LED overhead; eta_raw = Pout/Pin as measured. At L0 (no load) instead p_reg: the
    regulator's own input power (Pin minus the LED path minus the little Pout there is). In place;
    rows that have it already (eta_raw present) stay as they are, so old runs can be passed through."""
    if row.get("error") or row.get("pin") is None or "eta_raw" in row:
        return row
    pl = p_led(row.get("vin"))
    pin_net = row["pin"] - pl
    row["p_led"] = round(pl, 5)
    row["eta_raw"] = row.get("eta")
    if row.get("phase") == "L0":
        row["eta"] = None
        row["p_reg"] = round(pin_net - (row.get("pout") or 0.0), 5)
    else:
        row["eta"] = round(row["pout"] / pin_net, 4) if pin_net > 0.01 else None
    return row


def table(rows: list[dict], phases: list[str]) -> list[dict]:
    """One line per channel and VIN point: VLOAD and eta per phase, load regulation (at the load from the
    INA226; at the output pad from scope CH2 when recorded), the regulator's no-load power (L0)."""
    out, index = [], {}
    for r in rows:
        key = (r["ch"], r["vin_set"])
        if key not in index:
            index[key] = {"ch": r["ch"], "vin_set": r["vin_set"], "vin": None, "phases": {}, "error": None}
            out.append(index[key])
        line = index[key]
        if r.get("error"):
            line["error"] = r["error"]
            continue
        line["vin"] = r["vin"]
        out_ = r.get("out") or {}
        line["phases"][r["phase"]] = {"vload": r["vload"], "iload": r["iload"], "eta": r["eta"],
                                      "eta_raw": r.get("eta_raw"), "scope": r.get("scope"),
                                      "out": out_ or None, "vpad": None if out_.get("error") else out_.get("vpad")}
        if r["phase"] == "L0" and r.get("p_reg") is not None:
            line["p_reg_mw"] = round(r["p_reg"] * 1000, 1)
    for line in out:
        # load regulation: VLOAD from the lightest to the heaviest loaded phase, whichever phases those are
        # (L0 is left out: the figure stays comparable with runs without it)
        p = [x for k, x in line["phases"].items() if k != "L0"]
        light = min(p, key=lambda x: x["iload"]) if p else None
        heavy = max(p, key=lambda x: x["iload"]) if p else None
        if light and heavy and light is not heavy:
            line["load_reg_mv"] = round((heavy["vload"] - light["vload"]) * 1000, 1)
            line["load_reg_di"] = round(heavy["iload"] - light["iload"], 3)
            if light["vpad"] is not None and heavy["vpad"] is not None:
                # at the pad: no path resistance in it. The path between pad and INA226 sense point follows
                # from the two differences; the scope's offset error cancels in both.
                line["load_reg_pad_mv"] = round((heavy["vpad"] - light["vpad"]) * 1000, 1)
                di = heavy["iload"] - light["iload"]
                if di > 0.05:
                    drop = (heavy["vpad"] - heavy["vload"]) - (light["vpad"] - light["vload"])
                    line["r_path_mohm"] = round(drop / di * 1000, 1)
    return out


def line_regulation(rows: list[dict]) -> dict:
    """Per channel and phase: VLOAD spread over the VIN points, in mV."""
    acc: dict = {}
    for r in rows:
        if r.get("error") or r.get("vin_set") is None:
            continue
        acc.setdefault(r["ch"], {}).setdefault(r["phase"], []).append(r["vload"])
    return {ch: {ph: round((max(v) - min(v)) * 1000, 1) for ph, v in d.items() if len(v) > 1}
            for ch, d in acc.items()}
