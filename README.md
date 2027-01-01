# rail-dut

Test board and bench for LM2596 buck regulators: four channels, two switched loads, two INA226. Made to find out what two counterfeit parts are worth.
The Pico switches and measures, the host runs the sequence and computes, the browser shows it.
Same structure as shmoo-dut; the OWON driver (`host/bench/psu.py`, `common.py`) is taken over unchanged.

![Board 1 on the bench: probes on channel 1, scope with switch node and ripple, lab supply and two load resistors](docs/bench.jpg)

**Built and measured by [Tony Frank](https://tonyfrank.com).** I design, bring up and measure FPGA and memory boards. Got one that doesn't behave? [Write to me](https://tonyfrank.com/#contact).

## Result

![Channel 4 of board 1 with a counterfeit regulator marked JM64RJ](docs/ch4_counterfeit.jpg)

| At 16 V and 1 A | |
|---|---|
| ![Genuine TI LM2596-ADJ: steady square wave at 150 kHz with a small ripple](docs/genuine_16v_1a.png) | ![Counterfeit: square wave at 43 kHz with a larger ripple](docs/counterfeit_16v_1a.png) |
| Genuine TI LM2596-ADJ | Counterfeit |

| Channel 4, all loaded points | Genuine (1 part) | Counterfeits (4 parts) |
|---|---|---|
| Switching frequency | 149 to 152 kHz | 28 to 83 kHz |
| Output ripple, peak to peak | 15 to 34 mV | 52 to 112 mV |
| Output voltage | 4.967 to 4.990 V | 4.938 to 5.043 V |
| Efficiency | 78.7 to 82.8 % | 78.4 to 82.5 % |

Output voltage and efficiency look fine. Frequency and ripple give the counterfeits away at every loaded point.

![Frequency, ripple, regulation and efficiency of channel 4 on all five boards](docs/campaign_plots.png)

- [`data/rail-dut_measurements.csv`](data/rail-dut_measurements.csv): all 240 points of the five boards, 29 and 30 November 2026.
- [`reports/`](reports): one report per board with every scope picture, and the campaign report.
- [`hardware/`](hardware): KiCad project and fabrication files of the board.
- [Project page](https://tonyfrank.com/projects/rail-dut/) with the whole story.

## Start

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

mpremote connect COM9 cp firmware/pico/main.py : + reset
python host/server.py                          # then open http://localhost:8001
```

Port 8001, so it can run next to shmoo-dut (8000). Port `SIM` (Pico and supply)
runs everything against a simulated board; CH4 is modelled as a bad part. For the GUI, not for numbers.

## Sequence

Per channel: GUI asks to move the Load Select jumper → per VIN point (supply) → EN on, output check
(VLOAD > 3 V) → load phases NOLOAD (L0), LOAD1, LOAD2, LOAD1+2 → EN off, gap. No output after EN (mostly Load Select
not moved): the run waits with "No output · CHx" and Retry / Skip channel; a skipped channel gets an error
row in the results. It never moves on to the next channel by itself.
Repeat a channel: open a finished run, pick the channel next to "Repeat channel" (same as a run for that
board with only that channel). In the graphs the new block sits where the old one was.
Phase mean leaves out the first 0.4 s after each switch.
Stepping VIN down (24 → 8 V): the OWON cannot sink current, so the channel under test with LOAD1
discharges the input until VIN is within 0.3 V of the new setpoint (at most 20 s; also before switching
the output on, since after a run that ended at 24 V the input capacitors still hold ~20 V), then the supply
readout must reach it within 10 s.
LED: blue ready, cyan waiting (Load Select or no output), green NOLOAD, magenta LOAD1, orange LOAD2, white LOAD1+2,
green done, red only for faults (watchdog, current limit, run error). Results per channel and VIN:
VLOAD, Iload, η per phase, load regulation (lightest → heaviest loaded phase, NOLOAD left out), line regulation
(spread over VIN); with the output pad: ripple per phase, load regulation at the pad, path resistance; load steps.

η = Pout / (Pin − P_LED). P_LED is the channel's enable LED path, which runs from VIN while EN is on (schematic CH4:
R4 15 kΩ, D8 green, Q4 to GND; same on CH1..CH3) and so sits in Pin without being the regulator's:
P_LED = VIN · (VIN − V_LED) / 15 kΩ, 3 mW at 8 V, 35 mW at 24 V. `host/board.toml` [overhead] holds R and V_LED
(2.0 V typical; measure the voltage across R4 once with EN on). Every row keeps eta_raw = Pout/Pin as measured.
Saved runs from before are shown with the corrected η when opened (file unchanged).
NOLOAD: regulator on, no load. P reg = Pin − P_LED − Pout there: the regulator's own consumption, per chip.

Run format 2 (2026-11-25): NOLOAD, corrected η, output pad and load steps. Format 1 runs still open; a board's
recorded run (the one later runs merge into) is always a format 2 run, so the campaign is measured again from scratch.
Without "use supply" one point is measured at whatever VIN is set by hand.

Boards: CH1..CH3 are the same on every board, CH4 is the DUT. `host/boards.json` lists the boards of
the campaign (number, CH4 part, default run name); the GUI's Sequence card needs one chosen before Start
(it names CH4 and the run) and adds new ones with "Add board".

One run per board: with a board chosen, the first real run becomes the board's run; every later run
for that board goes into it channel by channel (a completed channel replaces or adds that channel there; the
old data stays in the file under "replaced", old pictures in `replaced_<stamp>/`). VIN points, phases and the
scope option must match the board's run. Partial runs are not saved on their own, and runs with any SIM
instrument are never saved (their pictures sit in the temp folder while the server runs).
"Delete run" (saved run opened) moves its folder to `runs/_deleted/`; empty that folder by hand.

One folder per run: `runs/<stamp>/` holds `run_<stamp>.json` and the scope pictures. The JSON has
settings, channel names, instruments, the phase rows (incl. scope analysis), every sample with its label
and the switch-node waveform of each snapshot. It is rewritten after every phase, so an aborted run is
kept up to its last phase. The GUI opens any saved run with the Run selector in the Live card; the CSV
button exports the shown run's phase rows. The PDF button (host/report.py, needs reportlab) exports the board
report in datasheet style from the shown run, i.e. the board's recorded run with every merged channel: summary
with findings, test conditions, electrical characteristics as min/typ/max against the TI LM2596 datasheet
(fO 127-173 kHz, VOUT 4.800-5.200 V for the 5-V parts, +-4 % around the divider's value for ADJ), typical
characteristics (f_sw, period spread, ripple, efficiency, VLOAD over ILOAD, one column per VIN); with the output
pad option also ripple (Vpp, RMS), load regulation at the pad and the pad -> load path resistance, the scope pictures
(VIN x load per channel, plus no load) and all values. From the command line: `python host/report.py runs/<stamp>`.
The Reports card lists the newest run per board (channels, voltage check, PDF); every exported PDF is also
written to reports/. "Campaign report" (host/campaign.py) puts all boards in one PDF: the counterfeits on CH4
against the genuine part on the same position (table, verdict per board, characteristics over VIN), the
reference parts CH1-CH3 across the boards, the INA226 checks and the method. Command line:
`python host/campaign.py runs [out.pdf]`.
Runs from before 2026-11-25 (`<stamp>_rail.jsonl/.csv`,
`<stamp>_scope/`) are converted with `python host/convert_runs.py`; the old files stay.

## Scope (R&S RTM2034, LAN)

Header field: VISA resource, default `config.SCOPE_RESOURCE` (`TCPIP0::192.168.77.1::5025::SOCKET`), or `SIM`.
Scan (button next to it, host/discover.py): every address of the PC's own /24 subnets and of the default address's
subnet is tried on port 5025; whoever accepts is asked *IDN? and an RTM goes into the field. No NI-MAX entry needed.
At the same time a call goes out on the cable (mDNS for _lxi/_scpi-raw/_vxi-11, VXI-11 portmapper broadcast):
instruments answer it even with an IP outside the PC's subnet. Such a scope cannot be connected (nothing routes
between the subnets); the error line names its IP and the PC's, so one side can be changed. Whether the RTM2034
answers mDNS or VXI-11 is not verified. A scope in another subnet that the PC does reach (through a router): type
that subnet (or any address in it, e.g. 192.168.77.0/24) into the field, then Scan.
From the command line: `python host/discover.py [subnet ...]`.
Instrument I/O is `host/bench/scope.py` from power-rail-bench, unchanged (verified there on this RTM2034).
With "scope snapshot per load phase" the run freezes the scope at the end of every load phase (load still on),
saves the screenshot as `runs/<stamp>/CH2_16V_LOAD1.png` and the channel 1 waveform into the run file, and runs it again.
The probe on scope CH1 moves by hand with Load Select; the prompt says so. The time base is fitted per capture:
with fewer than 5 or more than 20 pulses on screen it moves along 2/5/10/20/50/100 µs/div (aim ~8 pulses), the
scope runs again and the capture repeats (at most 3 times); the scope keeps the last time base. Needed for the
fakes, which run at 34–89 kHz with skipped pulses (5 µs/div showed 1–2 pulses).
f_sw and duty are computed from the waveform (hysteresis at 85 %/60 % between the diode drop and the on level:
VIN as the INA226 measured it, but not above the trace's own 98th percentile, since at 8 V in the switch drops
~1 V; pulses shorter than 0.5 µs ignored), not taken from the scope's FREQuency measurement: that one counts the ringing of the
fakes in discontinuous mode (bench: 270–282 kHz shown, ~45 kHz real).
Period spread: shortest and longest period on screen and (max − min) / mean. A genuine LM2596 runs on a fixed
oscillator (bench: 0.07–0.8 %); the M1 fake changes its period from pulse to pulse (11.5–19.1 µs, 49 %).
Above 5 % the GUI shows it in red. Runs saved before this are recomputed from their waveforms when opened.

Scope `SIM` follows the running sequence (channel, VIN, phase), so it also works next to a real Pico and
supply. Its switch-node shapes are taken from the bench photos of 2026-11-22: CH1 154.0 kHz, CH2 154.9 kHz,
CH3 162.1 kHz continuous; CH4 fake 1 (board 1) ~89 kHz, or fake 2 (board 2) ~41 kHz with `SIM_FAKE = 2` in
`host/sim.py`.
With a board chosen and a measured run of that board saved, scope `SIM` replays that run's real picture and
waveform for the same channel and load phase (nearest VIN). Every SIM picture is stamped SIMULATED DATA (needs
Pillow), the run is marked as SIM scope and the GUI shows a red SIMULATED DATA tag on its pictures.
Scope control (rewritten 2026-11-29): fixed settings, set once at the start of a run, nothing searched.
Time base per channel from the known frequency (set when the channel starts): genuine 5 us/div (7-8 periods),
counterfeit (channel name) 20 us/div (5-16 periods). CH1 switch node 5 V/div,
0 V three divisions below centre, DC, full bandwidth; trigger CH1 rising 3 V, Auto, noise reject. CH2 (output
pad option) DC, 20 MHz, in the upper half (centre line +1.4 div, between caption box and switch node), start
50 mV/div and offset 5.000 V read back (a 1:1 probe factor clamps it: error at the start).
CH3, CH4 off; cursor table off. Probe factor 10:1 on CH1 and CH2 is set on the scope once. During the run a
capture only does SINGle, *OPC?, read CH1 (and CH2), screenshot, RUN. After a failure the connection is cleared
(device clear, *CLS) and the capture repeated once on a new connection.
CH2 is fitted per point: when the ripple is clipped, under 1 div high or off the centre line, the software
sets the step of 10/20/50/100/200/500 mV/div that makes it at most 2.5 div high, puts the offset on the pad's
mean and takes the point again (at most 3 acquisitions; usually 1, since the scale of the previous point fits).
An offset the scope clamps at a fine scale: one step coarser. A mean outside 4-6 V is no pad (probe off): no fit.
The scale of each point is in the row (out.vdiv_mv).
Ripple: Vpp and RMS of CH2; its mean is the pad voltage, used only in differences (load regulation at the pad,
path resistance), since it carries the scope's offset error (about 25 mV at 5 V).
Load steps are not measured (removed with the rewrite).
Every screenshot gets our own numbers written into it (host/label.py): a box at the top of the graticule with
board, channel, VIN, phase, load, f_sw, duty, period range, VIN/VLOAD, ripple.
The scope's own values are on screen too, as four single measurements: f and positive duty of CH1 in slots 1
and 2, in slots 3 and 4 Vpp and mean of CH1 (with ripple on: Vpp and mean of CH2). Not Quick Meas: its set is
fixed and includes rise and fall time, which at 50 MSa/s only show the sample limit ("< 20 ns"). The middle
reference level of f and duty is raised from 50 % to 85 % (upper 90, lower 60, like our pulse thresholds): at
50 % the fakes' ringing crosses it at low VIN and the counter counts the rings (16 V L1: 156.5 kHz instead of
71.7; with 85 %: 73.2 against our 72.5, bench 2026-11-29). REFLevel USER is accepted by this RTM2034; on a
refusal the run goes on at 50 %. The levels read back are in the run per measurement place (scope_ref_levels, with the scope's
error if refused).
Where the scope's frequency is more than 5 % off ours, the caption marks it with an asterisk (and with a red
asterisk at the value on screen).

Probes held by hand (option "probe hold", 10 s; the hold window has a Stop run button): the probes only move with the Load Select jumper, so there is one
countdown per channel (a beep each second, big digits saying which probes where), then HOLD through all VIN points
and loads of that channel; a double beep says release, then the prompt for the next channel. A capture
without switching on CH1 under load (no load: may not switch at all) or with CH2 off the pad is taken again right away (low beep, red note: put the probe back,
keep holding), up to 3 times; a scope error is kept with the phase, not retried. The DC values come from the INA226
and need no probe. Fix the board (tape, weight) and put the ground springs on both probes. A botched channel:
"Repeat channel".
CH2 also goes one step finer when the ripple stays under a quarter of the screen (down to 20 mV/div).
The run record has a "setup" block: measuring points, scope settings per channel, loads, LED overhead, hold.

Click a picture in the scope strip to open the gallery: ‹ › or ← →, film strip by channel and VIN.
`python host/reanalyse_runs.py <stamp>` recomputes f_sw and duty of a saved run from its stored waveforms
after a change to the analysis (done for 20261125-151740 after the 8 V fix).

## Safety

- Firmware watchdog: no command for 3 s → all EN and LOAD off, LED red. The host reads every 250 ms.
- Host limit: Iin or Iload above 1.6 A (`host/board.toml`) → everything off, run stops, red banner.
- Supply: OVP 24.5 V, OCP 2.0 A, CC 1.5 A before every run; VIN setpoints only 6..24 V (`host/bench/config.py`).
- "All off" in the header always works, also during a run.

## Firmware commands (`firmware/pico/main.py`)

`IDN` (firmware version, MCU, board, unique ID, clock, MicroPython version, INA226 IDs), `EN <1-4> <0|1>`, `LOAD <1|2> <0|1>` (pulses TRIG GP16 for the scope), `OFF`,
`READ` → `OK vin iin vload iload`, `STATE`, `LED <name>`.

## Board

Channel names, load values and limits: `host/board.toml`. Change CH4 there when the chip changes.
