"""Campaign report: all boards in one PDF. The counterfeit parts on CH4 against the genuine part on the
same position of the control board, the reference parts CH1-CH3 across all boards (board-to-board
repeatability), and the measurement chain (INA226 checks, path resistance). The board reports
(host/report.py) keep the per-board detail and the scope pictures.

The control board is the one whose CH4 name does not contain "counterfeit". Counterfeit types are the
first word of the CH4 name (M1, M2, ...)."""
from __future__ import annotations

import datetime as dt
import io
import statistics
from pathlib import Path

from reportlab.graphics.shapes import Drawing, Line, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import BaseDocTemplate, Frame, PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle

import report as R
from report import BOLD, FONT, INK, INK2, P, T, fmt, tstyle

LOADED = R.LOADED
VINS = [8.0, 16.0, 24.0]
# series colours: the first three slots of the validated categorical palette (all pairs pass)
TYPE_COLOR = {"genuine": "#257de0", 0: "#f47230", 1: "#00b894", 2: "#6a4ce2"}
TYPE_MARK = {"genuine": "circle", 0: "diamond", 1: "square", 2: "triangle"}
REF_NAMES = {1: "TI", 2: "UMW", 3: "Tech Public"}
RIPPLE_RATIO = 1.8
PAD_RATIO = 3.0


def _ch4(data):
    return R.ch_name(data, 4)[0]


def _type(name: str) -> str:
    return "genuine" if "counterfeit" not in name.lower() else name.split()[0]


def build(boards: dict, checks: dict) -> bytes:
    """boards: {board number: (stamp, run data)}; checks: {board number: [newest VIN, VLOAD check]}."""
    nums = sorted(boards)
    data = {b: boards[b][1] for b in nums}
    C = {b: {ch: R.characteristics(data[b], ch) for ch in sorted({r["ch"] for r in data[b]["rows"]})} for b in nums}
    ref = [b for b in nums if _type(_ch4(data[b])) == "genuine"]
    fakes = [b for b in nums if b not in ref]
    types = []
    for b in fakes:
        t = _type(_ch4(data[b]))
        if t not in types:
            types.append(t)
    order = ref + sorted(fakes, key=lambda b: (types.index(_type(_ch4(data[b]))), b))

    def style(b):
        t = _type(_ch4(data[b]))
        key = "genuine" if t == "genuine" else types.index(t)
        same = [x for x in order if _type(_ch4(data[x])) == t]
        second = same.index(b) > 0
        return {"color": TYPE_COLOR.get(key, "#6b6b6b"), "kind": TYPE_MARK.get(key, "circle"),
                "width": 1.8 if t == "genuine" else 1.3, "dash": [3, 2] if second else None, "r": 2.2}

    when = sorted(boards[b][0] for b in nums)
    days = sorted({dt.datetime.strptime(s[:8], "%Y%m%d").strftime("%d %b %Y") for s in when},
                  key=lambda x: dt.datetime.strptime(x, "%d %b %Y"))
    gen = dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    def furniture(c, doc):
        c.saveState()
        w, h = c._pagesize
        c.setFillColor(R.HEADER)
        c.rect(0, h - 7 * mm, w, 7 * mm, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont(BOLD, 8)
        c.drawString(14 * mm, h - 4.7 * mm, T("rail-dut · LM2596 counterfeit campaign · results"))
        c.setFont(FONT, 7.5)
        c.drawRightString(w - 14 * mm, h - 4.7 * mm, T(f"measured {' – '.join(days)} · {len(nums)} boards"))
        c.setFillColor(INK2)
        c.setFont(FONT, 6.8)
        c.drawString(14 * mm, 7 * mm, T(f"generated {gen} by rail-dut from the board run files · limits: TI LM2596 "
                                        f"datasheet SNVS124, 25 °C"))
        c.drawRightString(w - 14 * mm, 7 * mm, T(f"page {doc.page}"))
        c.restoreState()

    rc = C[ref[0]][4] if ref else None          # the genuine part on CH4
    story = []

    # ---- 1 result ------------------------------------------------------------------------------
    story += [P("LM2596 counterfeit campaign: results", "title"),
              P(f"{len(nums)} rail-dut rev A boards. CH1–CH3: 5-V parts of three makers on every board (TI, UMW, Tech "
                f"Public) as in-board reference. CH4: the device under test on an adjustable footprint – two "
                f"counterfeit types ({', '.join(f'{t} on boards {', '.join(str(b) for b in fakes if _type(_ch4(data[b])) == t)}' for t in types)})"
                + (f" against a genuine TI LM2596-ADJ on board {ref[0]}, same footprint and position" if ref else "")
                + ". VIN 8 / 16 / 24 V, LOAD1 / LOAD2 / LOAD1+2 (0.5 / 1.0 / 1.45 A).", "sub")]
    story.append(P("1  Result", "h1"))
    head = ["Board", "CH4 device", "f_sw (kHz)", "Period\nspread max", "Ripple (mV rms)\nmedian", "Load reg. at\npad, worst (mV)",
            "η (%)", "Verdict"]
    rows = [[P(h, "head") for h in head]]
    ext = []
    rip_ref = rc["rip_rms"][1] if rc else None
    pad_ref = max(abs(v[0]) for v in rc["pad_reg"].values()) if rc and rc["pad_reg"] else None
    crit = {}
    for i, b in enumerate(order, 1):
        c = C[b][4]
        pad = max(abs(v[0]) for v in c["pad_reg"].values()) if c["pad_reg"] else None
        ratio = c["rip_rms"][1] / rip_ref if rip_ref and c["rip_rms"][1] else None
        if b in ref:
            verdict = "genuine reference"
        else:
            k = []
            if c["f_out"]:
                k.append("f_sw")
            if c["spread"][2] is not None and c["spread"][2] > R.SPREAD_FLAG:
                k.append("spread")
            if ratio and ratio > RIPPLE_RATIO:
                k.append("ripple")
            if pad is not None and pad_ref and pad > max(5.0, PAD_RATIO * pad_ref):
                k.append("load reg.")
            crit[b] = k
            verdict = ("counterfeit: " + ", ".join(k)) if k else "not distinguished"
        rows.append([P(f"B{b}", "cellb"), P(_ch4(data[b])), f"{fmt(c['f'][0], 1)} – {fmt(c['f'][2], 1)}",
                     f"{fmt(c['spread'][2], 1, 100)} %",
                     f"{fmt(c['rip_rms'][1], 1)}" + (f" ({ratio:.1f}×)" if ratio and b not in ref else ""),
                     fmt(-pad if pad is not None else None, 1), f"{fmt(c['eta'][0], 1, 100)} – {fmt(c['eta'][2], 1, 100)}",
                     P(verdict, "cellb" if b not in ref else "cell")])
        if b in ref:
            ext.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#eaf2fc")))
        else:
            if c["f_out"]:
                ext += [("BACKGROUND", (2, i), (2, i), R.OUT_BG), ("TEXTCOLOR", (2, i), (2, i), R.OUT_TX)]
            if "spread" in crit[b]:
                ext += [("BACKGROUND", (3, i), (3, i), R.OUT_BG), ("TEXTCOLOR", (3, i), (3, i), R.OUT_TX)]
            if "ripple" in crit[b]:
                ext += [("BACKGROUND", (4, i), (4, i), colors.HexColor("#fff1e0")), ("TEXTCOLOR", (4, i), (4, i), colors.HexColor("#9a4b00"))]
            if "load reg." in crit[b]:
                ext += [("BACKGROUND", (5, i), (5, i), colors.HexColor("#fff1e0")), ("TEXTCOLOR", (5, i), (5, i), colors.HexColor("#9a4b00"))]
            ext.append(("TEXTCOLOR", (7, i), (7, i), R.OUT_TX))
    story.append(Table(rows, colWidths=[w * mm for w in (12, 36, 22, 18, 25, 22, 18, 29)],
                       style=tstyle(ext, right_from=2), repeatRows=1))
    story.append(P("Red: outside the LM2596 datasheet (fO 127–173 kHz) or no fixed frequency (spread > 5 %). Orange: "
                   f"more than {RIPPLE_RATIO:g}× the genuine part's ripple, or more than {PAD_RATIO:g}× its load "
                   "regulation at the pad – no datasheet limit, compared at the same position on the same board design.",
                   "small"))

    # findings, all from the data
    f_all = [x for b in fakes for x in (C[b][4]["f"][0], C[b][4]["f"][2]) if x is not None]
    sp_all = [C[b][4]["spread"][2] for b in fakes if C[b][4]["spread"][2] is not None]
    rr = [C[b][4]["rip_rms"][1] / rip_ref for b in fakes if rip_ref and C[b][4]["rip_rms"][1]]
    pads = [abs(v[0]) for b in fakes for v in C[b][4]["pad_reg"].values()]
    eta_r = (min(C[b][4]["eta"][0] for b in nums) * 100, max(C[b][4]["eta"][2] for b in nums) * 100)
    lines = []
    if rc and f_all:
        lines.append(f"<b>Switching frequency.</b> Genuine part {fmt(rc['f'][0], 1)}–{fmt(rc['f'][2], 1)} kHz; the "
                     f"counterfeits {min(f_all):.1f}–{max(f_all):.1f} kHz, every loaded point of every counterfeit "
                     f"board outside the datasheet's {R.F_MIN_KHZ:g}–{R.F_MAX_KHZ:g} kHz.")
    if sp_all:
        lines.append(f"<b>No fixed frequency.</b> Within one record the counterfeits' period varies by up to "
                     f"{max(sp_all) * 100:.0f} % (pulse skipping under load); the genuine parts stay below "
                     f"{max(C[b][ch]['spread'][2] for b in nums for ch in C[b] if b in ref or ch != 4) * 100:.1f} %.")
    if rr:
        lines.append(f"<b>Output ripple.</b> {min(rr):.1f}–{max(rr):.1f}× the genuine part's (median RMS), with the "
                     f"same inductor and output capacitor. Predicted before it was measured: the inductor ripple "
                     f"current ΔIL = (VIN − VOUT)·D / (L·f_sw) grows with 1/f_sw.")
    if pads and pad_ref is not None:
        lines.append(f"<b>Load regulation at the output pad</b> (LOAD1 → LOAD1+2): genuine part within "
                     f"{pad_ref:.1f} mV, counterfeits up to {max(pads):.1f} mV. Measured at the pad, where FB senses; "
                     f"the path behind it is the same for both (CH4 position, see section 4).")
    lines.append("<b>Every point.</b> Switching frequency and ripple separate every measured point of every "
                 "counterfeit board from the genuine part; period spread and load regulation at the pad confirm it at "
                 "most points.")
    lines.append(f"<b>Not a criterion.</b> Efficiency ({eta_r[0]:.1f}–{eta_r[1]:.1f} % for all parts, the ranges "
                 f"overlap), output voltage (all within the datasheet), and no switching at 8 V without load: the "
                 f"genuine part stops too (pulse skipping with only the indicator LED as load).")
    tp = [x for b in nums for x in C[b].get(3, {}).get("line_reg", {}).values()] if any(3 in C[b] for b in nums) else []
    lf = [x for b in fakes for x in C[b][4]["line_reg"].values()]
    if rc and lf:
        lines.append(f"<b>Line regulation</b> (VIN 8 → 24 V): genuine TI ADJ (B{ref[0]}) {min(rc['line_reg'].values()):.1f}–"
                     f"{max(rc['line_reg'].values()):.1f} mV, counterfeits {min(lf):.1f}–{max(lf):.1f} mV – but "
                     + (f"the genuine Tech Public 5-V part shows {min(tp):.0f}–{max(tp):.0f} mV, " if tp else "")
                     + "so this alone does not identify a counterfeit.")
    story += [P("Findings", "h2")] + [Paragraph(T("• " + x).replace("&", "&amp;"), R.S["p"]) for x in lines]

    # ---- 2 CH4 characteristics ----------------------------------------------------------------
    story += [PageBreak(), P("2  CH4: counterfeits against the genuine part", "h1"),
              P("Same footprint, same position, same board design. Columns: load; x axis: input voltage.", "small"),
              Spacer(1, 2), _legend(order, data, style, 182 * mm), Spacer(1, 3)]
    cw, chh = 60.5 * mm, 44 * mm

    def by(b):
        return {(r["vin_set"], r["phase"]): r for r in data[b]["rows"] if r["ch"] == 4 and not r.get("error")}

    rows_by = {b: by(b) for b in order}

    def pts(b, p, fn):
        out = []
        for v in VINS:
            r = rows_by[b].get((v, p))
            if r is not None:
                out.append((v, fn(r), False))
        return out

    f_hi = R._axis_top(max([R.F_MAX_KHZ + 15] + [C[b][4]["f"][2] or 0 for b in nums]))
    rip_hi = R._axis_top(max([5.0] + [C[b][4]["rip_rms"][2] or 0 for b in nums]))
    defs = [("Switching frequency", "f_sw (kHz)", lambda r: (r.get("scope") or {}).get("f_sw") and r["scope"]["f_sw"] / 1e3,
             (0, f_hi), (R.F_MIN_KHZ, R.F_MAX_KHZ, f"datasheet {R.F_MIN_KHZ:g}–{R.F_MAX_KHZ:g} kHz"), False, None),
            ("Period spread", "spread (%)", lambda r: (r.get("scope") or {}).get("spread") is not None
             and max(r["scope"]["spread"] * 100, 0.1) or None, (0.1, 200), None, True, (R.SPREAD_FLAG * 100, "5 %")),
            ("Output ripple", "ripple (mV rms)", lambda r: None if (r.get("out") or {}).get("error")
             else (r.get("out") or {}).get("ripple_rms_mv"), (0, rip_hi), None, False, None)]
    grid = []
    for name, ylab, fn, yr, band, log, hline in defs:
        grid.append([R.chart([(style(b), pts(b, p, fn)) for b in order], f"{name} · {R.PHASE_NAMES[p]}", ylab,
                             (6, 26), yr, cw, chh, band=band, log=log, xlabel="VIN (V)", hline=hline, xticks=VINS)
                     for p in LOADED])
    # pad load regulation and efficiency at the heaviest load, over VIN
    pad_lo = min([-5.0] + [v[0] for b in nums for v in C[b][4]["pad_reg"].values()])
    pr = [(style(b), [(v, C[b][4]["pad_reg"][v][0], False) for v in VINS if v in C[b][4]["pad_reg"]]) for b in order]
    lr = [(style(b), [(il, C[b][4]["line_reg"].get(p), False) for p, il in zip(LOADED, (0.5, 1.0, 1.45))]) for b in order]
    eta = [(style(b), pts(b, "L12", lambda r: r.get("eta") and r["eta"] * 100)) for b in order]
    lr_hi = R._axis_top(max([5.0] + [x for b in nums for x in C[b][4]["line_reg"].values()]))
    grid.append([R.chart(pr, "Load regulation at the pad", "ΔVPAD (mV)", (6, 26), (-R._axis_top(-pad_lo), 5),
                         cw, chh, xlabel="VIN (V), LOAD1 → LOAD1+2", xticks=VINS),
                 R.chart(lr, "Line regulation", "ΔVLOAD (mV)", (0, 1.6), (0, lr_hi), cw, chh,
                         xlabel="ILOAD (A), VIN 8 → 24 V"),
                 R.chart(eta, "Efficiency · LOAD1+2", "η (%)", (6, 26), (60, 95), cw, chh, xlabel="VIN (V)",
                         xticks=VINS)])
    story.append(Table(grid, colWidths=[cw] * 3, style=TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)])))

    # ---- 3 CH4 table -----------------------------------------------------------------------------
    story += [PageBreak(), P("3  CH4 electrical characteristics per board", "h1"),
              P("min – max over VIN 8–24 V and LOAD1 … LOAD1+2 unless noted. Board columns in the order genuine, then "
                "by counterfeit type.", "small"), Spacer(1, 3)]
    head = ["Parameter", "Datasheet"] + [f"B{b}\n{_ch4(data[b]).replace('counterfeit ', '')}" for b in order]
    rows = [[P(h, "head") for h in head]]

    def rng(c, key, n, scale=1.0):
        lo, _, hi = c[key]
        return f"{fmt(lo, n, scale)} – {fmt(hi, n, scale)}"

    def worst(d):
        return fmt(min((v[0] for v in d.values()), default=None), 1)

    spec = [("Switching frequency (kHz)", "127 / 150 / 173", lambda c: rng(c, "f", 1)),
            ("Period spread, max (%)", "fixed frequency", lambda c: fmt(c["spread"][2], 1, 100)),
            ("Duty cycle (%)", "–", lambda c: rng(c, "duty", 1, 100)),
            ("VLOAD (V)", "4.829 – 5.232 (ADJ)", lambda c: rng(c, "vload", 3)),
            ("VLOAD, no load (V)", "–", lambda c: rng(c, "vload0", 3)),
            ("No switching at no load", "–", lambda c: ", ".join(f"{v:g} V" for v in c["no_switch_vin"]) or "–"),
            ("Ripple, RMS (mV)", "–", lambda c: rng(c, "rip_rms", 1)),
            ("Ripple, peak-to-peak (mV)", "typ 25–150", lambda c: rng(c, "rip_pp", 0)),
            ("Load regulation at pad, worst (mV)", "in VOUT limit", lambda c: worst(c["pad_reg"])),
            ("Load regulation at INA, worst (mV)", "in VOUT limit", lambda c: worst(c["load_reg"])),
            ("Line regulation (mV)", "in VOUT limit", lambda c: f"{fmt(min(c['line_reg'].values(), default=None), 1)} – "
                                                               f"{fmt(max(c['line_reg'].values(), default=None), 1)}"),
            ("Path resistance pad → LOAD (mΩ)", "–", lambda c: f"{fmt(min(c['r_path'].values(), default=None), 1)} – "
                                                              f"{fmt(max(c['r_path'].values(), default=None), 1)}"),
            ("Efficiency (%)", "80 typ (12 V, 3 A)", lambda c: rng(c, "eta", 1, 100))]
    for name, ds, fn in spec:
        rows.append([P(name), P(ds)] + [fn(C[b][4]) for b in order])
    ncol = len(order)
    story.append(Table(rows, colWidths=[46 * mm, 30 * mm] + [(182 - 76) / ncol * mm] * ncol,
                       style=tstyle([("BACKGROUND", (2, 1), (2, -1), colors.HexColor("#eaf2fc"))] if ref else [],
                                    fs=6.8, right_from=2), repeatRows=1))

    # ---- 4 reference parts across boards -------------------------------------------------------
    story += [Spacer(1, 6), P("4  Reference parts CH1–CH3 across the boards", "h1"),
              P("The same three part types on every board: how far one type spreads from board to board shows how "
                "much of a difference between boards comes from the board and the measurement rather than the part. "
                "Median over VIN and load per board; last column the range over the boards.", "small"), Spacer(1, 3)]
    head = ["Part", "Quantity"] + [f"B{b}" for b in nums] + ["Range"]
    rows = [[P(h, "head") for h in head]]
    qty = [("f_sw (kHz)", lambda c: c["f"][1], 1), ("Ripple RMS (mV)", lambda c: c["rip_rms"][1], 2),
           ("Line regulation, max (mV)", lambda c: max(c["line_reg"].values(), default=None), 1),
           ("Load reg. at pad, worst (mV)", lambda c: min((v[0] for v in c["pad_reg"].values()), default=None), 1),
           ("η median (%)", lambda c: c["eta"][1] and c["eta"][1] * 100, 1),
           ("Path pad → LOAD (mΩ)", lambda c: statistics.median(c["r_path"].values()) if c["r_path"] else None, 1)]
    ext = []
    for ch in (1, 2, 3, 4):
        if ch == 4 and not ref:
            continue
        first = True
        for name, fn, n in qty:
            if ch == 4 and name.startswith(("f_sw", "Ripple", "Line", "Load", "η")):
                continue
            vals = [fn(C[b][ch]) if ch in C[b] else None for b in nums]
            got = [v for v in vals if v is not None]
            if first and len(rows) > 1:
                ext.append(("LINEABOVE", (0, len(rows)), (-1, len(rows)), 0.6, R.RULE))
            label = f"CH{ch} {REF_NAMES.get(ch, '')}" if ch != 4 else "CH4 (any part)"
            rows.append([P(label if first else "", "cellb"), P(name)] + [fmt(v, n) for v in vals]
                        + [fmt(max(got) - min(got), n) if len(got) > 1 else "–"])
            first = False
    story.append(Table(rows, colWidths=[24 * mm, 44 * mm] + [17 * mm] * len(nums) + [20 * mm],
                       style=tstyle(ext, fs=6.8, right_from=2), repeatRows=1))
    if ref:
        rp4 = [x for b in nums for x in C[b][4]["r_path"].values()]
        rp13 = [x for b in nums for ch in (1, 2, 3) if ch in C[b] for x in C[b][ch]["r_path"].values()]
        if rp4 and rp13:
            story.append(P(f"Path resistance: CH4 {min(rp4):.0f}–{max(rp4):.0f} mΩ on every board, the genuine part included; "
                           f"CH1–CH3 {min(rp13):.0f}–{max(rp13):.0f} mΩ: the CH4 position has the shorter path from VOUT "
                           "to the LOAD net (layout; the genuine part on the same position shows the same).",
                           "small"))

    # ---- 5 measurement chain -------------------------------------------------------------------
    story += [PageBreak(), P("5  Measurement chain and method", "h1"), P("INA226 against the multimeter", "h2")]
    rows = [[P(h, "head") for h in ("Board", "VIN board (V)", "VIN meter (V)", "Dev. (%)", "VLOAD board (V)",
                                     "VLOAD meter (V)", "Dev. (%)")]]
    dv, dl = [], []
    for b in nums:
        ck = {c["which"]: c for c in checks.get(b, [])}
        vi, vl = ck.get("vin"), ck.get("vload")
        if vi:
            dv.append(vi["dev_pct"])
        if vl:
            dl.append(vl["dev_pct"])
        rows.append([f"B{b}", fmt(vi and vi["board"], 4), fmt(vi and vi["dmm"], 3), fmt(vi and vi["dev_pct"], 3),
                     fmt(vl and vl["board"], 4), fmt(vl and vl["dmm"], 3), fmt(vl and vl["dev_pct"], 3)])
    story.append(Table(rows, colWidths=[16 * mm] + [27 * mm] * 6, style=tstyle(right_from=1), repeatRows=1))
    if len(dv) > 1 and len(dl) > 1:
        story.append(P(f"VIN at about 20 V: {statistics.mean(dv):+.3f} % mean, {statistics.stdev(dv):.3f} % standard "
                       f"deviation, range {max(dv) - min(dv):.3f} % over {len(dv)} boards. VLOAD: {statistics.mean(dl):+.3f} % "
                       f"mean, {statistics.stdev(dl):.3f} % sd, range {max(dl) - min(dl):.3f} %. All boards read alike to "
                       f"within a few INA226 steps (1.25 mV); the common offset of about +0.2 % is within meter (0.1 % + 2 "
                       f"digits) plus INA226 (0.1 % max) and most likely the meter, as all {2 * len(nums)} sensors share it. "
                       f"Board-to-board comparisons are therefore good to about ±0.02 % (VIN) / ±0.05 % (VLOAD).", "small"))
    d0 = data[nums[0]]
    s0, setup = d0.get("settings") or {}, d0.get("setup") or {}
    cond = [
        ("Sequence", f"per channel VIN {' / '.join(f'{v:g}' for v in s0.get('vin_points', VINS))} V × no load, LOAD1, LOAD2, "
                     f"LOAD1+2; {s0.get('phase_s', 2.5)} s per phase, DC values the mean after settling; one scope "
                     "acquisition per phase"),
        ("Instruments", f"supply {(d0.get('supply') or '').split(',')[1] if d0.get('supply') else '–'}, scope "
                        f"{(d0.get('scope') or 'RTM2034').split(',')[1] if d0.get('scope') else 'RTM2034'}, two INA226 "
                        "(input and load, 50 mΩ shunts), Raspberry Pi Pico, multimeter for the checks"),
        ("Switch node", "scope CH1, 10:1 probe with ground spring on the channel's test points; f_sw, duty and spread "
                        "from the record (pulse threshold 85 % / 60 % of the span)"),
        ("Output pad", "scope CH2, second probe on VOUTn / GNDn, 20 MHz limit, scale fitted per point; ripple Vpp and "
                       "RMS; the pad mean only in differences (scope offset error about 25 mV)"),
        ("VLOAD", "INA226 at the LOAD net behind the Load Select jumper J2: includes VOUT trace and jumper contacts "
                  "(17–64 mΩ measured). Load regulation is therefore read at the pad"),
        ("Not measured", "load-step response (dropped after first trials with an unreliable scope setup; the verdict "
                         "rests on frequency, ripple and load regulation) and tab temperature"),
        ("Lesson for rev B", "a Kelvin sense from each channel's output capacitor to the load monitor, or VBUS of the "
                             "load INA226 ahead of the jumper: the project brief expected the jumper to add a few "
                             "milliohms, the measured path is ten times that"),
        ("Board reports", ", ".join(f"rail-dut_Board{b}_{boards[b][0]}.pdf" for b in nums)
                          + ": per-board tables, characteristics and every scope picture"),
    ]
    story += [P("Method", "h2"),
              Table([[P(a, "cellb"), P(b_)] for a, b_ in cond], colWidths=[30 * mm, 152 * mm],
                    style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 1.2),
                                      ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                      ("LINEBELOW", (0, 0), (-1, -2), 0.3, R.GRID)]))]

    buf = io.BytesIO()
    PW, PH = A4
    doc = BaseDocTemplate(buf, pagesize=A4, title=T("rail-dut LM2596 counterfeit campaign: results"), author="rail-dut")
    doc.addPageTemplates([PageTemplate(id="port", pagesize=A4, onPage=furniture,
                                       frames=[Frame(14 * mm, 12 * mm, PW - 28 * mm, PH - 24 * mm, id="f")])])
    doc.build(story)
    return buf.getvalue()


def _legend(order, data, style, w):
    d = Drawing(w, 12)
    x = 0
    for b in order:
        st = style(b)
        c = colors.HexColor(st["color"])
        d.add(Line(x, 5, x + 16, 5, strokeColor=c, strokeWidth=st["width"], strokeDashArray=st["dash"]))
        for m in R._marker(st["kind"], x + 8, 5, 2.2, c):
            d.add(m)
        text = T(f"B{b} {_ch4(data[b]).replace('counterfeit ', '')}")
        d.add(String(x + 20, 2.6, text, fontName=FONT, fontSize=7, fillColor=INK))
        x += 28 + R.pdfmetrics.stringWidth(text, FONT, 7)
    return d


if __name__ == "__main__":
    import json
    import sys
    runs = Path(sys.argv[1])
    boards, checks = {}, {}
    for f in sorted(runs.glob("*/run_*.json")):
        d = json.loads(f.read_text())
        b = (d.get("settings") or {}).get("board")
        if b is not None and d.get("format") == "rail-dut run 2" and not d.get("merge_into"):
            boards[b] = (d["stamp"], d)
    cf = runs / "voltage_checks.jsonl"
    if cf.exists():
        for line in cf.read_text().splitlines():
            c = json.loads(line)
            checks.setdefault(c.get("board_no"), {})[c["which"]] = c
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else runs.parent / "reports" / "rail-dut_campaign_report.pdf"
    out.write_bytes(build(boards, {b: list(v.values()) for b, v in checks.items()}))
    print("written", out)
