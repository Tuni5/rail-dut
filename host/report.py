"""Board report as PDF, in the style of a component datasheet: summary, test conditions, electrical
characteristics against the LM2596 datasheet, typical characteristics (charts), scope waveforms and the
measured values. Built from a board's run file (the recorded run, with the channels of every repeat run
merged in) and its scope pictures. Only reportlab and Pillow.

Datasheet limits: TI LM2596 SNVS124 (and the National original), electrical characteristics:
  fO oscillator frequency 150 kHz typ, 127 kHz min / 173 kHz max at 25 degC (110 / 173 over temperature)
  VOUT 5-V version 4.800 / 5.200 V at 25 degC, 7 V <= VIN <= 40 V, 0.2 A <= ILOAD <= 3 A
  ADJ version: VOUT +-4 % max over line and load conditions, VFB 1.230 V
  efficiency 5-V version 80 % typ at VIN 12 V, ILOAD 3 A (another operating point: reference only)"""
from __future__ import annotations

import datetime as dt
import io
import math
import re
import statistics
from pathlib import Path

from PIL import Image
from reportlab.graphics.shapes import Circle, Drawing, Line, PolyLine, Polygon, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, Image as RLImage, KeepTogether,
                                NextPageTemplate, PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle)

from runfile import PHASE_NAMES

# ---- datasheet limits ---------------------------------------------------------------------------
F_MIN_KHZ, F_TYP_KHZ, F_MAX_KHZ = 127.0, 150.0, 173.0
VOUT_FIXED = (4.800, 5.000, 5.200)
ADJ_TOL, VFB_V = 0.04, 1.230
DS_REF = "TI LM2596 datasheet (SNVS124), electrical characteristics at 25 °C"
SPREAD_FLAG = 0.05               # period spread above this: no fixed frequency
RIPPLE_TYP_PCT = (0.5, 3.0)      # TI: "A typical output ripple voltage can range from approximately 0.5% to 3%
                                 # of the output voltage" (set by inductor ripple current x ESR of COUT)
RIPPLE_FLAG = 1.8                # median ripple this many times the other channels': a finding

LOADED = ["L1", "L2", "L12"]

# ---- fonts: Arial on Windows, DejaVu on Linux, else Helvetica (ASCII only) -------------------------
_FONT_SETS = [
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
     "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
]
FONT, BOLD, UNICODE = "Helvetica", "Helvetica-Bold", False
for regular, bold in _FONT_SETS:
    if Path(regular).exists() and Path(bold).exists():
        try:
            pdfmetrics.registerFont(TTFont("RD", regular))
            pdfmetrics.registerFont(TTFont("RD-B", bold))
            FONT, BOLD, UNICODE = "RD", "RD-B", True
            break
        except Exception:
            continue

_ASCII = {"η": "eta", "µ": "u", "Ω": "Ohm", "–": "-", "−": "-", "°": " deg", "≤": "<=", "≥": ">=", "·": "|",
          "Δ": "d", "±": "+-", "…": "..."}


def T(text: str) -> str:
    """Text for the PDF: as is with a Unicode font, else with ASCII stand-ins."""
    if UNICODE or text is None:
        return text
    for a, b in _ASCII.items():
        text = text.replace(a, b)
    return text


# ---- look ---------------------------------------------------------------------------------------
INK, INK2, RULE, HEAD, BAND = (colors.HexColor(c) for c in ("#191919", "#5e5e5e", "#cfcfcf", "#eef0f3", "#c8102e"))
OUT_BG, OUT_TX = colors.HexColor("#fde7e7"), colors.HexColor("#b3261e")
LIMIT_FILL = colors.HexColor("#e9f1fb")
HEADER = colors.HexColor("#1f3a5f")    # page head band; red stays reserved for values outside the datasheet
GRID = colors.HexColor("#e6e6e6")
# Channels: the three reference parts in the first three slots of the validated categorical palette
# (blue, aqua, and a neutral with its own marker shape), the device under test in orange, drawn heavier.
CH_STYLE = {1: ("#257de0", "circle"), 2: ("#00b894", "square"), 3: ("#6b6b6b", "triangle"), 4: ("#f47230", "diamond")}


def _ps(name, font=None, size=8.5, lead=None, color=INK, **kw):
    return ParagraphStyle(name, fontName=font or FONT, fontSize=size, leading=lead or size * 1.3, textColor=color, **kw)


S = {"title": _ps("title", BOLD, 18, 22, spaceAfter=2),
     "sub": _ps("sub", size=9.5, lead=12.5, color=INK2, spaceAfter=8),
     "h1": _ps("h1", BOLD, 11.5, 14, spaceBefore=8, spaceAfter=4),
     "h2": _ps("h2", BOLD, 9, 11.5, spaceBefore=4, spaceAfter=2),
     "p": _ps("p", size=8.3, lead=11, spaceAfter=3),
     "small": _ps("small", size=7, lead=9, color=INK2),
     "cell": _ps("cell", size=7.2, lead=8.8),
     "cellb": _ps("cellb", BOLD, 7.2, 8.8),
     "head": _ps("head", BOLD, 6.8, 8.2, alignment=1),
     "colh": _ps("colh", BOLD, 8.2, 10, color=colors.HexColor("#3C3489"), alignment=1),
     "piccap": _ps("piccap", size=6.6, lead=7.8, alignment=1)}


def P(text, style="cell"):
    text = T(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return Paragraph(text.replace("\n", "<br/>"), S[style])


def why(err: str) -> str:
    """The analysis' error, as what it means at no load."""
    err = err or ""
    if err.startswith("no switching"):
        return "no switching"
    if "pulses on screen" in err:
        return "pulse skipping: too few pulses for f_sw"
    return err


def fmt(x, n, scale=1.0):
    if x is None:
        return "–"
    v = x * scale
    if abs(v) < 0.5 * 10 ** -n:       # no "-0.0000": a value that rounds to zero is shown as zero
        v = 0.0
    return f"{v:.{n}f}"


# ---- data ---------------------------------------------------------------------------------------
def _rows(data, ch, phases=None):
    return [r for r in data["rows"] if r["ch"] == ch and not r.get("error")
            and (phases is None or r["phase"] in phases)]


def _sc(r):
    return r.get("scope") or {}


def _span(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None, None, None
    return min(vals), statistics.median(vals), max(vals)


def ch_name(data, ch):
    c = (data.get("channels") or {}).get(str(ch)) or (data.get("channels") or {}).get(ch) or {}
    return c.get("name", f"CH{ch}"), c.get("part", "")


def vout_limits(part: str):
    """(min, nominal, max, note) for the channel's part: 5-V fixed or ADJ with its divider."""
    m = re.search(r"R18\s*([\d.]+)\s*k\s*/\s*R19\s*([\d.]+)\s*k", part or "", re.I)
    if "ADJ" in (part or "").upper() and m:
        nom = VFB_V * (1 + float(m.group(1)) / float(m.group(2)))
        return nom * (1 - ADJ_TOL), nom, nom * (1 + ADJ_TOL), \
            f"ADJ: 1.230 V × (1 + {m.group(1)}k / {m.group(2)}k) = {nom:.3f} V, ±4 % over line and load"
    return (*VOUT_FIXED, "5-V version, 7 V ≤ VIN ≤ 40 V, 0.2 A ≤ ILOAD ≤ 3 A")


def characteristics(data, ch):
    """Min / typ (median) / max over the loaded points, and what lies outside the datasheet."""
    name, part = ch_name(data, ch)
    rows = _rows(data, ch, LOADED)
    f = [_sc(r).get("f_sw") and _sc(r)["f_sw"] / 1e3 for r in rows]
    spread = [_sc(r).get("spread") for r in rows]
    duty = [_sc(r).get("duty") for r in rows]
    vl = [r.get("vload") for r in rows]
    eta = [r.get("eta") for r in rows]
    vl0 = [r.get("vload") for r in _rows(data, ch, ["L0"])]
    lo, nom, hi, vnote = vout_limits(part)
    lr = (data.get("line_reg") or {}).get(str(ch)) or (data.get("line_reg") or {}).get(ch) or {}
    load_reg = {}
    for v in sorted({r["vin_set"] for r in rows if r.get("vin_set") is not None}):
        p = [r for r in rows if r["vin_set"] == v]
        if len(p) > 1:
            light, heavy = min(p, key=lambda r: r["iload"]), max(p, key=lambda r: r["iload"])
            load_reg[v] = ((heavy["vload"] - light["vload"]) * 1000, heavy["iload"] - light["iload"])
    l0 = _rows(data, ch, ["L0"])
    no_switch = [r for r in l0 if (_sc(r).get("error") or "").startswith("no switching")]
    good = [(r, r["out"]) for r in rows if r.get("out") and not r["out"].get("error")]
    rip_pp = [o.get("ripple_vpp_mv") for _, o in good]
    rip_rms = [o.get("ripple_rms_mv") for _, o in good]
    pad_reg, r_path = {}, {}
    for v in sorted({r["vin_set"] for r, _ in good if r.get("vin_set") is not None}):
        p = [(r, o) for r, o in good if r["vin_set"] == v and o.get("vpad") is not None]
        if len(p) > 1:
            (rl, ol), (rh, oh) = min(p, key=lambda x: x[0]["iload"]), max(p, key=lambda x: x[0]["iload"])
            di = rh["iload"] - rl["iload"]
            pad_reg[v] = ((oh["vpad"] - ol["vpad"]) * 1000, di)
            if di > 0.05:   # drop pad -> LOAD net, as difference: the scope's offset error cancels
                r_path[v] = ((oh["vpad"] - rh["vload"]) - (ol["vpad"] - rl["vload"])) / di * 1000
    return {"name": name, "part": part, "n": len(rows), "f": _span(f), "spread": _span(spread),
            "rip_pp": _span(rip_pp), "rip_rms": _span(rip_rms), "pad_reg": pad_reg, "r_path": r_path,
            "duty": _span(duty), "vload": _span(vl), "eta": _span(eta), "vload0": _span(vl0),
            "vlim": (lo, nom, hi, vnote), "line_reg": {p: lr.get(p) for p in LOADED if lr.get(p) is not None},
            "load_reg": load_reg, "l0": l0, "no_switch_vin": [r["vin_set"] for r in no_switch],
            "f_out": [x for x in f if x is not None and not F_MIN_KHZ <= x <= F_MAX_KHZ],
            "v_out": [x for x in vl if x is not None and not lo <= x <= hi]}


# ---- chart --------------------------------------------------------------------------------------
def _marker(kind, x, y, r, color, filled=True):
    fill = color if filled else colors.white
    if kind == "circle":
        return [Circle(x, y, r, fillColor=fill, strokeColor=color, strokeWidth=1)]
    if kind == "square":
        return [Rect(x - r, y - r, 2 * r, 2 * r, fillColor=fill, strokeColor=color, strokeWidth=1)]
    if kind == "triangle":
        return [Polygon([x - r * 1.1, y - r * 0.9, x + r * 1.1, y - r * 0.9, x, y + r * 1.2],
                        fillColor=fill, strokeColor=color, strokeWidth=1)]
    return [Polygon([x, y - r * 1.3, x + r * 1.15, y, x, y + r * 1.3, x - r * 1.15, y],
                    fillColor=fill, strokeColor=color, strokeWidth=1)]


def _ticks(lo, hi, n=5):
    span = hi - lo
    raw = span / max(n, 1)
    mag = 10 ** math.floor(math.log10(raw))
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=mag * 10)
    start = math.ceil(lo / step - 1e-9) * step
    out, v = [], start
    while v <= hi + 1e-9:
        out.append(round(v, 10))
        v += step
    return out, step


def _axis_top(vmax: float) -> float:
    """A round axis end above vmax with some headroom."""
    ticks, step = _ticks(0, vmax * 1.15, 4)
    top = ticks[-1]
    return top if top >= vmax * 1.05 else top + step


def chart(series, title, ylabel, xr, yr, w, h, band=None, log=False, xlabel="ILOAD (A)", hline=None, xticks=None):
    """One TI-style characteristic: series = [(ch, [(x, y, open_marker)])]; band = (lo, hi, label)."""
    d = Drawing(w, h)
    L, R, B, Tm = 30, 6, 22, 14
    pw, ph = w - L - R, h - B - Tm
    x0, x1 = xr
    y0, y1 = yr

    def X(x):
        return L + (x - x0) / (x1 - x0) * pw

    def Y(y):
        if log:
            y = max(y, y0)
            return B + (math.log10(y) - math.log10(y0)) / (math.log10(y1) - math.log10(y0)) * ph
        return B + (min(max(y, y0), y1) - y0) / (y1 - y0) * ph

    d.add(String(L, h - 9, T(title), fontName=BOLD, fontSize=7.4, fillColor=INK))
    if band:
        d.add(Rect(L, Y(band[0]), pw, Y(band[1]) - Y(band[0]), fillColor=LIMIT_FILL, strokeColor=None))
        d.add(String(L + pw - 2, min(Y(band[1]) + 2, h - Tm + 1), T(band[2]), fontName=FONT, fontSize=5.6,
                     fillColor=colors.HexColor("#3b6db3"), textAnchor="end"))
    yt = [10 ** e for e in range(int(math.floor(math.log10(y0))), int(math.ceil(math.log10(y1))) + 1)
          if y0 <= 10 ** e <= y1] if log else _ticks(y0, y1, 4)[0]
    for v in yt:
        d.add(Line(L, Y(v), L + pw, Y(v), strokeColor=GRID, strokeWidth=0.5))
        lab = (f"{v:g}" if not log else (f"{v:g}" if v >= 0.1 else f"{v:.2g}"))
        d.add(String(L - 3, Y(v) - 2.2, lab, fontName=FONT, fontSize=6, fillColor=INK2, textAnchor="end"))
    for v in (xticks if xticks is not None else _ticks(x0, x1, 4)[0]):
        d.add(Line(X(v), B, X(v), B - 2, strokeColor=INK2, strokeWidth=0.5))
        d.add(String(X(v), B - 9, f"{v:g}", fontName=FONT, fontSize=6, fillColor=INK2, textAnchor="middle"))
    if hline:
        d.add(Line(L, Y(hline[0]), L + pw, Y(hline[0]), strokeColor=BAND, strokeWidth=0.7, strokeDashArray=[3, 2]))
        d.add(String(L + pw - 2, Y(hline[0]) + 2, T(hline[1]), fontName=FONT, fontSize=5.6, fillColor=BAND,
                     textAnchor="end"))
    d.add(Line(L, B, L + pw, B, strokeColor=colors.HexColor("#9a9a9a"), strokeWidth=0.6))
    d.add(Line(L, B, L, B + ph, strokeColor=colors.HexColor("#9a9a9a"), strokeWidth=0.6))
    d.add(String(L + pw / 2, 3, T(xlabel), fontName=FONT, fontSize=6.2, fillColor=INK2, textAnchor="middle"))
    lab = String(0, 0, T(ylabel), fontName=FONT, fontSize=6.2, fillColor=INK2, textAnchor="middle")
    from reportlab.graphics.shapes import Group
    g = Group(lab)
    g.translate(7, B + ph / 2)
    g.rotate(90)
    d.add(g)
    for ch, pts in series:
        pts = [(x, y, o) for x, y, o in pts if x is not None and y is not None]
        if not pts:
            continue
        if isinstance(ch, dict):               # a style of its own (campaign report: one series per board)
            col, kind, width, dash, r = ch["color"], ch["kind"], ch.get("width", 1.4), ch.get("dash"), ch.get("r", 2.1)
        else:
            (col, kind), width, dash, r = CH_STYLE[ch], (1.8 if ch == 4 else 1.1), None, (2.3 if ch == 4 else 1.9)
        c = colors.HexColor(col)
        if len(pts) > 1:
            d.add(PolyLine([v for x, y, _ in pts for v in (X(x), Y(y))], strokeColor=c, strokeWidth=width,
                           strokeDashArray=dash))
        for x, y, o in pts:
            for m in _marker(kind, X(x), Y(y), r, c, filled=not o):
                d.add(m)
    return d


def legend(data, chans, w):
    d = Drawing(w, 12)
    x = 0
    for ch in chans:
        col, kind = CH_STYLE[ch]
        c = colors.HexColor(col)
        d.add(Line(x, 5, x + 14, 5, strokeColor=c, strokeWidth=1.8 if ch == 4 else 1.1))
        for m in _marker(kind, x + 7, 5, 2.2, c):
            d.add(m)
        name = ch_name(data, ch)[0]
        text = T(f"CH{ch} {name}" + (" (device under test)" if ch == 4 else ""))
        d.add(String(x + 18, 2.6, text, fontName=BOLD if ch == 4 else FONT, fontSize=7, fillColor=INK))
        x += 26 + pdfmetrics.stringWidth(text, BOLD if ch == 4 else FONT, 7)
    col, kind = "#6b6b6b", "circle"
    for m in _marker(kind, x + 4, 5, 2.2, colors.HexColor(col), filled=False):
        d.add(m)
    d.add(String(x + 10, 2.6, T(f"open marker: period spread > {SPREAD_FLAG:.0%}"), fontName=FONT,
                 fontSize=7, fillColor=INK2))
    return d


# ---- page furniture ------------------------------------------------------------------------------
LOGO_GOLD, LOGO_SILK = colors.HexColor("#C99A3E"), colors.HexColor("#E6E4DC")


def draw_logo(c, x, y, h):
    """The tonyfrank.com mark (site header, 40 x 32 units): a chip with gold pins and "TF", bottom left
    at x, y, h high. Drawn with canvas primitives, so no SVG library is needed."""
    k = h / 32.0

    def X(u):
        return x + u * k

    def Y(v):                                  # SVG y runs down
        return y + (32 - v) * k

    c.saveState()
    c.setFillColor(LOGO_GOLD)
    for px in (11, 18.8, 26.6):
        for py in (1, 26):
            c.roundRect(X(px), Y(py + 5), 2.4 * k, 5 * k, 0.6 * k, stroke=0, fill=1)
    c.setStrokeColor(LOGO_SILK)
    c.setLineWidth(1.4 * k)
    c.roundRect(X(6), Y(25), 28 * k, 18 * k, 2 * k, stroke=1, fill=0)
    c.setFillColor(LOGO_SILK)
    c.circle(X(9.6), Y(10.6), 1.2 * k, stroke=0, fill=1)
    c.setFont(BOLD, 10 * k)
    c.drawCentredString(X(20.3), Y(19.8), "TF")
    c.restoreState()


def header_band(c, w, h, left, right):
    """Navy band at the top of every page: logo, title left, measurement and site right."""
    c.setFillColor(HEADER)
    c.rect(0, h - 7 * mm, w, 7 * mm, stroke=0, fill=1)
    draw_logo(c, 12.5 * mm, h - 6.4 * mm, 5.8 * mm)
    c.setFillColor(colors.white)
    c.setFont(BOLD, 8)
    c.drawString(21 * mm, h - 4.7 * mm, T(left))
    c.setFont(FONT, 7.5)
    c.drawRightString(w - 14 * mm, h - 4.7 * mm, T(right + " · tonyfrank.com"))
class VLabel(Flowable):
    def __init__(self, text, h, w=9 * mm):
        super().__init__()
        self.text, self.h, self.w = text, h, w

    def wrap(self, aw, ah):
        return self.w - 2.4, self.h

    def draw(self):
        c = self.canv
        c.saveState()
        c.setFillColor(colors.HexColor("#085041"))
        c.setFont(BOLD, 9)
        c.translate((self.w - 2.4) / 2 + 3, self.h / 2)
        c.rotate(90)
        c.drawCentredString(0, 0, T(self.text))
        c.restoreState()


def tstyle(extra=(), fs=7.0, right_from=2):
    return TableStyle([("FONT", (0, 0), (-1, -1), FONT, fs), ("TEXTCOLOR", (0, 0), (-1, -1), INK),
                       ("BACKGROUND", (0, 0), (-1, 0), HEAD), ("LINEBELOW", (0, 0), (-1, 0), 0.6, RULE),
                       ("LINEBELOW", (0, -1), (-1, -1), 0.6, RULE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                       ("ALIGN", (right_from, 1), (-1, -1), "RIGHT"), ("TOPPADDING", (0, 0), (-1, -1), 1.6),
                       ("BOTTOMPADDING", (0, 0), (-1, -1), 1.6), ("LEFTPADDING", (0, 0), (-1, -1), 2.4),
                       ("RIGHTPADDING", (0, 0), (-1, -1), 2.4), *extra])


# ---- the report ---------------------------------------------------------------------------------
def build(data: dict, run_dir: Path, board_info: dict | None = None, checks: list | None = None) -> bytes:
    s = data.get("settings") or {}
    board = s.get("board")
    chans = sorted({r["ch"] for r in data["rows"]})
    missing = [c for c in (1, 2, 3, 4) if c not in chans]
    vins = sorted({r["vin_set"] for r in data["rows"] if r.get("vin_set") is not None})
    dut = ch_name(data, 4)[0] if 4 in chans else (board_info or {}).get("ch4", "")
    when = _date(data)
    gen = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    title = f"Board {board}" if board is not None else (s.get("name") or "rail-dut run")
    C = {ch: characteristics(data, ch) for ch in chans}

    def furniture(c, doc):
        c.saveState()
        w, h = c._pagesize            # the page's own size: landscape pages too
        header_band(c, w, h, f"rail-dut · {title} · LM2596 characterization",
                    f"measured {when} · run {data.get('stamp', '')}")
        c.setFillColor(INK2)
        c.setFont(FONT, 6.8)
        c.drawString(14 * mm, 7 * mm, T(f"generated {gen} by rail-dut from the run file and its scope pictures · "
                                        f"limits: TI LM2596 datasheet SNVS124, 25 °C"))
        c.drawRightString(w - 14 * mm, 7 * mm, T(f"page {doc.page}"))
        c.restoreState()

    story = []
    # ---- page 1: title, summary, test conditions
    story += [P(f"{title}: CH4 {dut}", "title"),
              P(f"LM2596 step-down regulators on a rail-dut rev A board · CH1–CH3 5-V parts of three makers as "
                f"reference, CH4 device under test · VIN {' / '.join(f'{v:g}' for v in vins)} V · "
                f"LOAD1 / LOAD2 / LOAD1+2", "sub")]
    if missing:
        story.append(P(f"Not measured in this run: {', '.join(f'CH{c}' for c in missing)}.", "p"))
    story.append(P("1  Summary", "h1"))
    has_rip = any(C[ch]["rip_rms"][0] is not None for ch in chans)
    head = ["Channel", "Part", "f_sw (kHz)\nmin – max", "Period spread\nmax", "VLOAD (V)\nmin – max",
            "η (%)\nmin – max"] + (["Ripple (mV rms)\nmin – max"] if has_rip else []) + ["Within datasheet"]
    rip_med = {ch: C[ch]["rip_rms"][1] for ch in chans if C[ch]["rip_rms"][1] is not None}
    rip_high = {}
    for ch, m in rip_med.items():
        others = [x for k, x in rip_med.items() if k != ch]
        if others and m > RIPPLE_FLAG * statistics.median(others):
            rip_high[ch] = m / statistics.median(others)
    rows = [[P(x, "head") for x in head]]
    ext = []
    for i, ch in enumerate(chans, 1):
        c = C[ch]
        ok_f, ok_v = not c["f_out"], not c["v_out"]
        fixed = c["spread"][2] is not None and c["spread"][2] <= SPREAD_FLAG
        verdict = []
        verdict.append("f_sw yes" if ok_f else "f_sw NO")
        verdict.append("VOUT yes" if ok_v else "VOUT NO")
        rows.append([P(f"CH{ch} {c['name']}", "cellb" if ch == 4 else "cell"), P(c["part"]),
                     f"{fmt(c['f'][0], 1)} – {fmt(c['f'][2], 1)}", f"{fmt(c['spread'][2], 1, 100)} %",
                     f"{fmt(c['vload'][0], 3)} – {fmt(c['vload'][2], 3)}",
                     f"{fmt(c['eta'][0], 1, 100)} – {fmt(c['eta'][2], 1, 100)}"]
                    + ([f"{fmt(c['rip_rms'][0], 1)} – {fmt(c['rip_rms'][2], 1)}"] if has_rip else [])
                    + [" · ".join(verdict)])
        vcol = 7 if has_rip else 6
        if ch in rip_high:
            ext += [("BACKGROUND", (6, i), (6, i), colors.HexColor("#fff1e0")),
                    ("TEXTCOLOR", (6, i), (6, i), colors.HexColor("#9a4b00"))]
        if not ok_f:
            ext += [("BACKGROUND", (2, i), (2, i), OUT_BG), ("TEXTCOLOR", (2, i), (2, i), OUT_TX)]
        if not fixed:
            ext += [("BACKGROUND", (3, i), (3, i), OUT_BG), ("TEXTCOLOR", (3, i), (3, i), OUT_TX)]
        if not ok_v:
            ext += [("BACKGROUND", (4, i), (4, i), OUT_BG), ("TEXTCOLOR", (4, i), (4, i), OUT_TX)]
        if not (ok_f and ok_v):
            ext += [("TEXTCOLOR", (vcol, i), (vcol, i), OUT_TX), ("FONT", (vcol, i), (vcol, i), BOLD, 7)]
    widths = ([27, 30, 19, 16, 21, 17, 21, 31] if has_rip else [32, 40, 21, 19, 22, 18, 30])
    story.append(Table(rows, colWidths=[w * mm for w in widths], style=tstyle(ext, right_from=2), repeatRows=1))
    findings = []
    for ch in chans:
        c = C[ch]
        if c["f_out"]:
            findings.append(f"CH{ch} {c['name']}: switching frequency {fmt(c['f'][0], 1)}–{fmt(c['f'][2], 1)} kHz, "
                            f"{len(c['f_out'])} of {c['n']} loaded points outside {F_MIN_KHZ:g}–{F_MAX_KHZ:g} kHz.")
        if c["spread"][2] is not None and c["spread"][2] > SPREAD_FLAG:
            findings.append(f"CH{ch} {c['name']}: no fixed frequency, the period varies by up to "
                            f"{c['spread'][2] * 100:.0f} % within one record (pulse skipping at load).")
        if c["v_out"]:
            findings.append(f"CH{ch} {c['name']}: VLOAD outside {c['vlim'][0]:.3f}–{c['vlim'][2]:.3f} V at "
                            f"{len(c['v_out'])} points.")
        # no switching without load is not listed: the genuine control part on the same position does it too
        # (pulse skipping with only the indicator LED as load, bench 2026-11-30). It stays in the no-load
        # pictures and the measured values.
        if ch in rip_high:
            findings.append(f"CH{ch} {c['name']}: output ripple {fmt(c['rip_rms'][0], 1)}–{fmt(c['rip_rms'][2], 1)} mV rms "
                            f"({fmt(c['rip_pp'][0], 0)}–{fmt(c['rip_pp'][2], 0)} mVpp), {rip_high[ch]:.1f}× the other "
                            f"channels' median with the same inductor and output capacitor (marked orange). Expected from "
                            f"the lower switching frequency: the inductor ripple current goes with 1/f_sw.")
    pad_worst = {ch: max(abs(x[0]) for x in C[ch]["pad_reg"].values()) for ch in chans if C[ch]["pad_reg"]}
    for ch, w in pad_worst.items():
        others = [x for k, x in pad_worst.items() if k != ch]
        if others and w > 5 and w > 3 * statistics.median(others):
            pr = C[ch]["pad_reg"]
            findings.append(f"CH{ch} {C[ch]['name']}: load regulation at the output pad "
                            + ", ".join(f"{d:+.1f} mV at {v:g} V" for v, (d, _) in pr.items())
                            + f" (LOAD1 → LOAD1+2); the other channels stay within "
                              f"{max(others):.1f} mV.")
    story.append(Spacer(1, 4))
    if findings:
        story += [P("Findings", "h2")] + [P("• " + x, "p") for x in findings]
    else:
        story.append(P("All measured channels within the datasheet limits checked here.", "p"))

    story.append(P("2  Test conditions", "h1"))
    setup = data.get("setup") or {}
    sco = setup.get("scope") or {}
    loads = setup.get("loads_ohm") or {}
    tb = data.get("timebase_us_div") or {}
    ref = data.get("scope_ref_middle_pct")
    cond = [
        ("Supply", f"{(data.get('supply') or '–').replace(',', ' ')} · VIN {' / '.join(f'{v:g}' for v in vins)} V"),
        ("Loads", " · ".join(f"{k} {v:g} Ω" for k, v in loads.items()) + " · LOAD1+2 in parallel"),
        # own wording, not the run file's: older runs say "VLOAD/Iload at the load shunt", but VLOAD is the LOAD net
        ("DC measurement", "INA226 × 2, 50 mΩ shunts: VIN and IIN at the input, ILOAD and VLOAD at the load · "
                           f"phase {s.get('phase_s', '–')} s, mean after settling · gap {s.get('gap_s', '–')} s"),
        ("Efficiency", "η = POUT / (PIN − P_LED); P_LED = VIN·(VIN − Vf)/R of the board's indicator LED "
                       f"(R {fmt((setup.get('overhead') or {}).get('r_led_ohm'), 0)} Ω, "
                       f"Vf {fmt((setup.get('overhead') or {}).get('vf_led_v'), 2)} V); η raw without it in the appendix"),
        ("VLOAD", "taken behind the Load Select jumper, it includes about 20–60 mΩ of wiring; load regulation "
                  "is therefore read at the output pad"),
        ("Output pad (CH2)", "spring tip at VOUTn / GNDn, DC, 20 MHz limit, same acquisition as the switch node; "
                             "scale fitted per point (10–500 mV/div), offset on the pad's mean. Ripple: Vpp and RMS "
                             "of the record; the pad mean only in differences (scope offset error about 25 mV)"),
        ("Ripple reference", f"TI: typical output ripple {RIPPLE_TYP_PCT[0]:g}–{RIPPLE_TYP_PCT[1]:g} % of VOUT, set "
                             "by the inductor ripple current ΔIL = (VIN − VOUT)·D / (L·f_sw) times the ESR of the "
                             "output capacitor; no limit for the IC itself"),
        ("Scope", f"{(data.get('scope') or 'R&S RTM2034').split(',')[1] if data.get('scope') else 'RTM2034'} · "
                  f"{sco.get('probes', '10:1')} · switch node on CH1, {fmt((sco.get('CH1') or {}).get('v_div'), 0)} V/div, "
                  f"{sco.get('trigger', '')} · single acquisition per point"),
        ("Time base", " · ".join(f"CH{k} {v:g} µs/div" for k, v in sorted(tb.items())) or "–"),
        ("f_sw, duty, spread", "from the switch-node record: 1 / mean period between pulse starts (hysteresis "
                               "85 % / 60 % of the span, pulses shorter than 0.5 µs are ringing); spread = "
                               "(longest − shortest period) / mean period"),
        ("Scope's own values", "frequency, duty, Vpp and mean on screen as a cross-check"),
        ("Instruments", f"{(data.get('pico') or '').split(',mcu')[0]} · {data.get('scope') or ''}"),
        ("INA226 vs multimeter", " · ".join(
            f"{c['which'].upper()} {c['board']:.4f} V board / {c['dmm']:.4f} V meter = {c['dev_pct']:+.3f} % "
            f"({'OK' if c.get('ok') else 'outside ±0.3 %'}, {c['time'][:16]})" for c in checks)
         if checks else "not checked for this board"),
    ]
    story.append(Table([[P(a, "cellb"), P(b)] for a, b in cond], colWidths=[30 * mm, 152 * mm],
                       style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 1.2),
                                         ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                         ("LINEBELOW", (0, 0), (-1, -2), 0.3, GRID)])))

    # ---- electrical characteristics
    story += [PageBreak(), P("3  Electrical characteristics", "h1"),
              P(f"Measured over VIN {vins[0]:g}–{vins[-1]:g} V and ILOAD of LOAD1, LOAD2, LOAD1+2 (no-load rows "
                f"separate), room temperature, one board. TYP is the median of the measured points. Limits from the "
                f"{DS_REF}. Values outside are marked.", "small"), Spacer(1, 3)]
    head = ["Parameter", "Test conditions", "CH", "MIN", "TYP", "MAX", "Datasheet", "Unit"]
    rows = [[P(x, "head") for x in head]]
    ext = []

    last = {"param": None, "cond": None}

    def add(param, cond_, ch, lo_, typ, hi_, n, limit, unit, bad=(False, False, False)):
        # datasheet style: parameter and conditions only where they change within a group
        show_p, show_c = param != last["param"], param != last["param"] or cond_ != last["cond"]
        last.update(param=param, cond=cond_)
        rows.append([P(param if show_p else ""), P(cond_ if show_c else ""), P(f"CH{ch}", "cellb" if ch == 4 else "cell"),
                     fmt(lo_, n), fmt(typ, n), fmt(hi_, n), P(limit), P(unit)])
        i = len(rows) - 1
        for k, b in enumerate(bad):
            if b:
                ext.extend([("BACKGROUND", (3 + k, i), (3 + k, i), OUT_BG), ("TEXTCOLOR", (3 + k, i), (3 + k, i), OUT_TX)])

    def group_rule():
        last.update(param=None, cond=None)
        ext.append(("LINEABOVE", (0, len(rows)), (-1, len(rows)), 0.6, RULE))

    loaded_cond = "VIN 8–24 V, LOAD1 … LOAD1+2"
    for ch in chans:
        c = C[ch]
        f = c["f"]
        add("Switching frequency f_sw", loaded_cond, ch, *f, 1, f"{F_MIN_KHZ:g} / {F_TYP_KHZ:g} / {F_MAX_KHZ:g}", "kHz",
            tuple(x is not None and not F_MIN_KHZ <= x <= F_MAX_KHZ for x in f))
    group_rule()
    for ch in chans:
        sp = C[ch]["spread"]
        add("Period spread in one record", loaded_cond, ch, *sp, 1, "fixed frequency", "%",
            tuple(x is not None and x > SPREAD_FLAG for x in sp))
        rows[-1][3:6] = [fmt(x, 1, 100) for x in sp]
    group_rule()
    for ch in chans:
        du = C[ch]["duty"]
        add("Duty cycle (positive)", loaded_cond, ch, *du, 1, "–", "%")
        rows[-1][3:6] = [fmt(x, 1, 100) for x in du]
    group_rule()
    for ch in chans:
        c = C[ch]
        lo, nom, hi, note = c["vlim"]
        kind = "ADJ ±4 %" if "ADJ" in note else "5-V version"
        add("Output voltage VLOAD", loaded_cond, ch, *c["vload"], 3,
            f"{lo:.3f} / {nom:.3f} / {hi:.3f} ({kind})", "V",
            tuple(x is not None and not lo <= x <= hi for x in c["vload"]))
    group_rule()
    for ch in chans:
        c = C[ch]
        lo, nom, hi, _ = c["vlim"]
        add("Output voltage, no load", "VIN 8–24 V, ILOAD 0 A (indicator LED only)", ch, *c["vload0"], 3,
            "–", "V")
    group_rule()
    for ch in chans:
        lr = list(C[ch]["line_reg"].values())
        add("Line regulation ΔVLOAD", f"VIN {vins[0]:g} → {vins[-1]:g} V, per load", ch, *_span(lr), 1,
            "in VOUT limit", "mV")
    group_rule()
    if any(C[ch]["pad_reg"] for ch in chans):     # at the pad; without the pad probe the INA value is all there is
        for ch in chans:
            pr = [v[0] for v in C[ch]["pad_reg"].values()]
            add("Load regulation at the pad", "LOAD1 → LOAD1+2, per VIN", ch, *_span(pr), 1, "in VOUT limit", "mV")
    else:
        for ch in chans:
            lr = [v[0] for v in C[ch]["load_reg"].values()]
            add("Load regulation ΔVLOAD", "LOAD1 → LOAD1+2, per VIN, incl. wiring", ch, *_span(lr), 1,
                "in VOUT limit", "mV")
    group_rule()
    if has_rip:
        lo_r, hi_r = (5.0 * x * 10 for x in RIPPLE_TYP_PCT)     # % of 5 V in mV
        for ch in chans:
            add("Output ripple, peak-to-peak", loaded_cond + ", 20 MHz, incl. switching spikes", ch,
                *C[ch]["rip_pp"], 1, f"typ {lo_r:g}–{hi_r:g} (0.5–3 % VOUT)", "mV")
        group_rule()
        for ch in chans:
            add("Output ripple, RMS", loaded_cond + ", 20 MHz", ch, *C[ch]["rip_rms"], 2, "–", "mV")
            if ch in rip_high:
                i = len(rows) - 1
                ext.extend([("BACKGROUND", (3, i), (5, i), colors.HexColor("#fff1e0")),
                            ("TEXTCOLOR", (3, i), (5, i), colors.HexColor("#9a4b00"))])
        group_rule()
    for ch in chans:
        e = C[ch]["eta"]
        add("Efficiency η", loaded_cond, ch, *e, 1, "80 typ at 12 V, 3 A", "%")
        rows[-1][3:6] = [fmt(x, 1, 100) for x in e]
    story.append(Table(rows, colWidths=[35 * mm, 48 * mm, 9 * mm, 13 * mm, 13 * mm, 13 * mm, 41 * mm, 10 * mm],
                       style=tstyle(ext, right_from=3), repeatRows=1))
    adj = [C[ch]["vlim"][3] for ch in chans if "ADJ" in C[ch]["vlim"][3]]
    story.append(P("Output voltage limits: 5-V version 7 V ≤ VIN ≤ 40 V, 0.2 A ≤ ILOAD ≤ 3 A"
                   + (f"; {adj[0]}" if adj else "") + ".", "small"))

    # ---- typical characteristics
    story += [PageBreak(), P("4  Typical characteristics", "h1"),
              P("Each column one input voltage, ILOAD of LOAD1, LOAD2, LOAD1+2 on the x axis (0 A: no load, only in "
                "the output-voltage plots). Shaded: datasheet limit.", "small"), Spacer(1, 2),
              legend(data, chans, 182 * mm), Spacer(1, 3)]
    cw, chh = 60.5 * mm, (41 if has_rip else 46) * mm
    by = {(r["ch"], r["vin_set"], r["phase"]): r for r in data["rows"] if not r.get("error")}

    def pts(ch, v, fn, phases=LOADED):
        out = []
        for p in phases:
            r = by.get((ch, v, p))
            if r is None:
                continue
            sc = _sc(r)
            y = fn(r, sc)
            out.append((r.get("iload"), y, (sc.get("spread") or 0) > SPREAD_FLAG))
        return out

    f_hi = max([F_MAX_KHZ + 15] + [x for ch in chans for x in [C[ch]["f"][2]] if x is not None]) * 1.05
    vls = [r.get("vload") for r in data["rows"] if r.get("vload") is not None]
    vlo_axis = min(vls + [4.75]) - 0.05
    vhi_axis = max(vls + [5.25]) + 0.05
    defs = [
        ("Switching frequency", "f_sw (kHz)", lambda r, sc: sc.get("f_sw") and sc["f_sw"] / 1e3, (0, f_hi),
         (F_MIN_KHZ, F_MAX_KHZ, f"datasheet {F_MIN_KHZ:g}–{F_MAX_KHZ:g} kHz"), False, LOADED, None),
        ("Period spread", "spread (%)", lambda r, sc: sc.get("spread") is not None and max(sc["spread"] * 100, 0.1) or None,
         (0.1, 100), None, True, LOADED, (SPREAD_FLAG * 100, f"{SPREAD_FLAG:.0%}")),
    ]
    if has_rip:
        rmax = max([C[ch]["rip_rms"][2] for ch in chans if C[ch]["rip_rms"][2] is not None] + [5.0])
        defs.append(("Output ripple", "ripple (mV rms)",
                     lambda r, sc: (r.get("out") or {}).get("ripple_rms_mv") if not (r.get("out") or {}).get("error") else None,
                     (0, _axis_top(rmax)),
                     None, False, LOADED, None))
    defs += [
        ("Efficiency", "η (%)", lambda r, sc: r.get("eta") and r["eta"] * 100, (60, 95), None, False, LOADED, None),
        ("Output voltage", "VLOAD (V)", lambda r, sc: r.get("vload"), (vlo_axis, vhi_axis),
         (VOUT_FIXED[0], VOUT_FIXED[2], "5-V version 4.800–5.200 V"), False, ["L0"] + LOADED, None),
    ]
    grid = []
    for name, ylab, fn, yr, band, log, phases, hline in defs:
        line = []
        for v in vins[:3]:
            series = [(ch, sorted(pts(ch, v, fn, phases), key=lambda q: q[0] or 0)) for ch in chans]
            line.append(chart(series, f"{name} · VIN {v:g} V", ylab, (0, 1.6), yr, cw, chh, band=band, log=log,
                              hline=hline))
        grid.append(line)
    story.append(Table(grid, colWidths=[cw] * len(grid[0]), style=TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)])))
    if 4 in chans and "ADJ" in C[4]["part"].upper():
        story.append(P(f"CH4 is an ADJ part: its VOUT limit is {C[4]['vlim'][0]:.3f}–{C[4]['vlim'][2]:.3f} V "
                       f"({C[4]['vlim'][3]}), the shaded band shows the 5-V version.", "small"))

    # ---- waveforms: per channel, rows VIN, columns load
    LW, LH = landscape(A4)
    PM, LBL = 10 * mm, 9 * mm
    pic_h = 51 * mm
    cap_h = 9.5
    for ch in chans:
        name = ch_name(data, ch)[0]
        story += [NextPageTemplate("pics"), PageBreak(),
                  P(f"5  Waveforms · CH{ch} {name} · switch node, single acquisition", "h1")]
        head = [""]
        for p in LOADED:
            il = [r["iload"] for r in _rows(data, ch, [p]) if r.get("iload") is not None]
            head.append(P(f"{PHASE_NAMES[p]} · ILOAD {sum(il) / len(il):.2f} A" if il else PHASE_NAMES[p], "colh"))
        g = [head]
        for v in vins[:3]:
            line = [VLabel(f"VIN {v:g} V", pic_h + cap_h)]
            for p in LOADED:
                r = by.get((ch, v, p))
                line.append(_picture(run_dir, r, pic_h) if r else P("not measured", "small"))
            g.append(line)
        cwp = (LW - 2 * PM - LBL) / 3
        story.append(Table(g, colWidths=[LBL] + [cwp] * 3, style=_pic_style()))
    # no load: one page, columns = channels
    if any(by.get((ch, v, "L0")) for ch in chans for v in vins):
        story += [NextPageTemplate("pics"), PageBreak(),
                  P("5  Waveforms · no load (only the indicator LED) · switch node", "h1")]
        n = len(chans)
        cwp = (LW - 2 * PM - LBL) / n
        ph0 = min(pic_h, (cwp - 3) * 3 / 4)
        g = [[""] + [P(f"CH{ch} {ch_name(data, ch)[0]}", "colh") for ch in chans]]
        for v in vins[:3]:
            line = [VLabel(f"VIN {v:g} V", ph0 + cap_h)]
            for ch in chans:
                r = by.get((ch, v, "L0"))
                line.append(_picture(run_dir, r, ph0) if r else P("not measured", "small"))
            g.append(line)
        story.append(Table(g, colWidths=[LBL] + [cwp] * n, style=_pic_style()))

    # ---- appendix: all values
    story += [NextPageTemplate("land"), PageBreak(), P("6  Measured values", "h1")]
    hdr = ["CH", "VIN set", "Load", "VIN (V)", "IIN (A)", "VLOAD (V)", "ILOAD (A)", "PIN (W)", "POUT (W)", "η (%)",
           "η raw (%)", "f_sw (kHz)", "duty (%)", "T min (µs)", "T max (µs)", "spread (%)", "Vpp (V)",
           "scope f (kHz)", "ripple (mVpp)", "ripple (mV rms)", "VPAD (V)", "note"]
    rows = [[P(h, "head") for h in hdr]]
    ext = []
    for ch in chans:
        first = True
        for v in vins:
            for p in ["L0"] + LOADED:
                r = by.get((ch, v, p))
                if r is None:
                    continue
                sc = _sc(r)
                sm = sc.get("scope_meas") or {}
                o = r.get("out") or {}
                if first and len(rows) > 1:
                    ext.append(("LINEABOVE", (0, len(rows)), (-1, len(rows)), 0.6, RULE))
                first = False
                rows.append([f"CH{ch}", f"{v:g} V", PHASE_NAMES[p], fmt(r.get("vin"), 3), fmt(r.get("iin"), 4),
                             fmt(r.get("vload"), 4), fmt(r.get("iload"), 4), fmt(r.get("pin"), 3),
                             fmt(r.get("pout"), 3), fmt(r.get("eta"), 2, 100), fmt(r.get("eta_raw"), 2, 100),
                             fmt(sc.get("f_sw"), 2, 1e-3), fmt(sc.get("duty"), 1, 100), fmt(sc.get("period_min_us"), 2),
                             fmt(sc.get("period_max_us"), 2), fmt(sc.get("spread"), 2, 100), fmt(sc.get("vpp"), 1),
                             fmt(sm.get("f"), 2, 1e-3), fmt(o.get("ripple_vpp_mv"), 1), fmt(o.get("ripple_rms_mv"), 2),
                             fmt(o.get("vpad"), 4), P(why(sc.get("error")) or o.get("error") or "", "small")])
    story.append(Table(rows, colWidths=[w * mm for w in (8, 10, 14, 12, 11, 13, 12, 11, 11, 10, 10, 12, 10, 11, 11,
                                                         11, 9, 12, 12, 12, 13, 24)],
                       style=tstyle(ext, fs=6.6, right_from=3), repeatRows=1))

    buf = io.BytesIO()
    PW, PH = A4
    doc = BaseDocTemplate(buf, pagesize=A4, title=T(f"rail-dut {title} LM2596 characterization"),
                          author="rail-dut", leftMargin=14 * mm, rightMargin=14 * mm, topMargin=14 * mm,
                          bottomMargin=13 * mm)
    doc.addPageTemplates([
        PageTemplate(id="port", pagesize=A4, onPage=furniture,
                     frames=[Frame(14 * mm, 12 * mm, PW - 28 * mm, PH - 12 * mm - 12 * mm, id="fp")]),
        PageTemplate(id="pics", pagesize=landscape(A4), onPage=furniture,
                     frames=[Frame(PM, 11 * mm, LW - 2 * PM, LH - 11 * mm - 10 * mm, id="fpic", leftPadding=0,
                                   rightPadding=0, topPadding=0, bottomPadding=0)]),
        PageTemplate(id="land", pagesize=landscape(A4), onPage=furniture,
                     frames=[Frame(14 * mm, 12 * mm, LW - 28 * mm, LH - 12 * mm - 12 * mm, id="fl")])])
    doc.build(story)
    return buf.getvalue()


def _picture(run_dir: Path, r: dict, h: float):
    sc = _sc(r)
    path = run_dir / (sc.get("png") or "")
    if sc.get("png") and path.exists():
        w0, h0 = Image.open(path).size
        im = RLImage(str(path), width=h * w0 / h0, height=h)
    else:
        im = P("picture not available", "small")
    f = sc.get("f_sw")
    # line 1: the switch node; line 2: operating point and, with the pad probe, the ripple
    line1 = (f"f_sw {fmt(f, 1, 1e-3)} kHz · duty {fmt(sc.get('duty'), 1, 100)} % · spread {fmt(sc.get('spread'), 1, 100)} %"
             if f else why(sc.get("error")))
    line2 = f"VIN {fmt(r.get('vin'), 2)} V · ILOAD {fmt(r.get('iload'), 3)} A"
    o = r.get("out") or {}
    if o and not o.get("error") and o.get("ripple_rms_mv") is not None:
        line2 += f" · ripple {fmt(o.get('ripple_vpp_mv'), 1)} mVpp / {fmt(o.get('ripple_rms_mv'), 1)} mV rms"
    cap = line1 + "\n" + line2
    return [im, P(cap, "piccap")]


def _pic_style():
    return TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                       ("LEFTPADDING", (0, 0), (-1, -1), 1.2), ("RIGHTPADDING", (0, 0), (-1, -1), 1.2),
                       ("TOPPADDING", (0, 0), (-1, -1), 1.2), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.2),
                       ("BACKGROUND", (1, 0), (-1, 0), colors.HexColor("#EEEDFE")),
                       ("BACKGROUND", (0, 1), (0, -1), colors.HexColor("#E1F5EE")),
                       ("LINEBELOW", (1, 1), (-1, -2), 0.5, RULE)])


def _date(data) -> str:
    st = data.get("stamp") or ""
    try:
        return dt.datetime.strptime(st[:8], "%Y%m%d").strftime("%d %b %Y")
    except ValueError:
        return "–"


if __name__ == "__main__":
    import json
    import sys
    run = Path(sys.argv[1])
    data = json.loads(next(run.glob("run_*.json")).read_text())
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else run / f"rail-dut_{run.name}.pdf"
    out.write_bytes(build(data, run))
    print("written", out)
