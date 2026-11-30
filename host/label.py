"""Caption under every scope screenshot: what the picture shows and what was measured.

Written into the picture, in a box at the top of the graticule (free area, see stamp). Our own numbers,
not the scope's Quick Meas: its frequency counts the ringing of the counterfeits (270-282 kHz shown
where the pulse rate is about 40 kHz, bench 2026-11-22). Lines: where (board, channel, part, VIN, load) and the numbers (f_sw, duty, period range, VIN/VLOAD from the INA226, ripple when recorded).
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BG, FG, DIM, BAD = (20, 22, 26), (235, 235, 235), (165, 170, 178), (255, 110, 110)


def _font(size: int):
    for name in ("arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def scope_off(row: dict) -> bool:
    """The scope's own counter disagrees with the pulse analysis by more than 5 %."""
    sc = row.get("scope") or {}
    f = (sc.get("scope_meas") or {}).get("f")
    return bool(f and sc.get("f_sw") and abs(f - sc["f_sw"]) > 0.05 * sc["f_sw"]) or bool(f and not sc.get("f_sw"))


def caption(row: dict, board: int | None, ch_name: str, phase_name: str) -> tuple[str, str, bool]:
    """(where line, numbers line, bad) for one phase row."""
    sc, o = row.get("scope") or {}, row.get("out") or {}
    vin_set = row.get("vin_set")
    where = " · ".join(x for x in (
        f"Board {board}" if board else "", f"CH{row.get('ch')} {ch_name}".strip(),
        f"VIN {vin_set:g} V" if vin_set is not None else "", phase_name,
        f"Iload {row['iload']:.2f} A" if row.get("iload") is not None else "") if x)
    parts = []
    if sc.get("f_sw"):
        parts.append(f"f_sw {sc['f_sw'] / 1e3:.1f} kHz · duty {sc['duty'] * 100:.1f} % · "
                     f"period {sc['period_min_us']:.2f}-{sc['period_max_us']:.2f} us ({sc['spread'] * 100:.1f} %)")
    elif sc.get("error") and row.get("phase") == "L0" and ("pulses" in sc["error"] or "no switching" in sc["error"]):
        parts.append("no load: pulse skipping, no switching frequency")     # the part's behaviour, not an error
    elif sc.get("error"):
        parts.append(sc["error"])
    if row.get("vin") is not None:
        parts.append(f"VIN {row['vin']:.3f} V · VLOAD {row['vload']:.3f} V")
    if o and not o.get("error"):
        parts.append(f"ripple {o['ripple_vpp_mv']:.1f} mVpp · {o['ripple_rms_mv']:.1f} mV rms")
    elif o.get("error"):
        parts.append(o["error"])
    sm = sc.get("scope_meas") or {}
    if sm.get("f"):
        # the scope's own counter; * when it disagrees with the pulse analysis by more than 5 %:
        # it counts the ringing after each pulse (counterfeits, discontinuous mode)
        off = scope_off(row)
        txt = f"scope counter {sm['f'] / 1e3:.1f} kHz" + ("*" if off else "")
        if sm.get("duty") is not None:
            txt += f" · {sm['duty']:.1f} %"
        if sm.get("vpp") is not None and sm.get("period") is not None:      # Quick Meas
            txt += f" · Vpp {sm['vpp']:.2f} V"
        parts.append(txt + (" (* counts the ringing, not the pulses)" if off else ""))
    bad = bool((sc.get("error") and row.get("phase") != "L0") or o.get("error"))
    return where, " · ".join(parts), bad


# Where the RTM2034 shows its measurement slots in a 1024 x 768 screenshot (bench 2026-11-29): one row
# below the graticule, slot 1 (f) x 163-335, slot 2 (Dty+) x 335-505.
MEAS_ROW_Y, MEAS_SLOT_RIGHT_X = 652, (330, 500)


def stamp(png: Path, where: str, numbers: str, bad: bool = False, scope_wrong: bool = False,
          quick: bool = False) -> None:
    """Write the caption into the screenshot: a dark box in the top of the graticule. That area is free:
    CH1 has 0 V three divisions below centre, so even 24 V plus ringing stays below the top two
    divisions; CH2 (ripple) sits at the centre line. In place."""
    im = Image.open(png).convert("RGB")
    w, h = im.size
    d = ImageDraw.Draw(im, "RGBA")
    f1, f2 = _font(max(14, h // 40)), _font(max(13, h // 44))
    lines = ([(x, f1, FG) for x in _wrap(where, d, f1, w - 60)]
             + [(x, f2, BAD if bad else (215, 235, 255)) for x in _wrap(numbers, d, f2, w - 60)])
    pad, gap = 8, 4
    heights = [d.textbbox((0, 0), t, font=f)[3] for t, f, _ in lines]
    widths = [d.textlength(t, font=f) for t, f, _ in lines]
    x0, y0 = int(w * 0.015), int(h * 0.075)            # just below the channel labels
    box = (x0, y0, x0 + int(max(widths)) + 2 * pad, y0 + sum(heights) + gap * (len(lines) - 1) + 2 * pad)
    d.rectangle(box, fill=(0, 0, 0, 200), outline=(120, 125, 135, 255))
    y = y0 + pad
    for (t, f, c), hh in zip(lines, heights):
        d.text((x0 + pad, y), t, font=f, fill=c)
        y += hh + gap
    if scope_wrong and (w, h) == (1024, 768) and not quick:
        # red asterisk right at the scope's own f and Dty+ values: they disagree with the pulse analysis
        # (single measurements only: Quick Meas places its values around the trace, positions unknown)
        fa = _font(26)
        for x in MEAS_SLOT_RIGHT_X:
            d.text((x - d.textlength("*", font=fa), MEAS_ROW_Y), "*", font=fa, fill=(255, 60, 60))
    im.save(png)


def _wrap(text: str, d, font, width: int) -> list[str]:
    """Split the numbers line at " · " so it fits the screen width."""
    out, cur = [], ""
    for part in text.split(" · "):
        cand = f"{cur} · {part}" if cur else part
        if cur and d.textlength(cand, font=font) > width:
            out.append(cur)
            cur = part
        else:
            cur = cand
    return out + ([cur] if cur else [])
