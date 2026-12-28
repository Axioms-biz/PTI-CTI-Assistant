#!/usr/bin/env python3
"""
PTI/CTI Tracking Test Assistant
Guided, semi-automated workflow based on SGS SOP M 2855 (Version 03)
"PTI-CTI Tracking test" (IEC 60112 / DIN EN 60112).

The app does NOT control the hardware. It guides the test engineer step by step,
checks every measured value against the limits from the SOP, blocks the next
step when a value is out of range, keeps a timer where the SOP has a time limit,
and writes a report (JSON + CSV + TXT) at the end.

Run:  python pti_cti_assistant.py
Needs: Python 3.9+ with tkinter (included in the standard installers).

Keyboard shortcuts
    Ctrl+Enter  next step / save result      Alt+Left  back
    F5          flame monitoring on/off      Ctrl+T    dark / light theme
    Ctrl+L      language DE / EN             Ctrl+E    export report
    F1          help                     F2  IEC 60112 overview
"""
import zipfile
import base64
import csv
import io
import json
import math
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
import tkinter as tk

try:                                   # optional: Pillow gives smooth, high-resolution graphics
    from PIL import Image, ImageDraw
    HAVE_PIL = True
    RES = getattr(Image, "Resampling", Image).LANCZOS
    try:
        from PIL import ImageTk
    except Exception:
        ImageTk = None
except Exception:                      # without Pillow the app falls back to plain canvas drawing
    HAVE_PIL, ImageTk, RES = False, None, None

import flame_camera
import notify
from phone_server import PhoneServer

# ----------------------------------------------------------------------------
# Limits from the SOP  (change here if the SOP / product standard changes)
# ----------------------------------------------------------------------------
LIMITS = dict(
    thickness_min_mm=3.0,          # 5.2.3  specimen thickness >= 3 mm
    force_g=102.0,                 # 5.3.1  102 g +/- 5 g  (= 1 N)
    force_tol_g=5.0,
    cond_display=253,              # 5.3.3  pen display must show 253
    cond_tol=0,                    # allowed deviation in digits (SOP: exactly 253)
    height_mm=35.0,                # 5.3.4  35 mm +/- 5 mm
    height_tol_mm=5.0,
    mass50_min_g=0.997,            # 5.3.5  50 drops: 0.997 g ... 1.147 g
    mass50_max_g=1.147,
    drip_start_s=0.28,             # 5.3.5  good start value for "drip"
    current_a=1.0,                 # 6.3    short-circuit current 1 A
    current_tol_a=0.05,            # not in SOP -> only a warning
    volt_tol_pct=2.0,              # not in SOP -> only a warning
    current_time_limit_s=60,       # 6.3    setting current must take < 1 min
    default_drops=50,
    default_pause_s=30.0,          # depends on product standard!
    default_specimens=5,           # 5.2.3  five specimens per material & voltage
)

ASSETS = Path(__file__).resolve().parent
APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else ASSETS
REPORT_DIR = APP_DIR / "reports"
CONFIG_PATH = APP_DIR / "pti_config.json"

DEFAULT_CONFIG = dict(
    camera_index=0,              # 0 = first camera (often the laptop camera), 1 = next (often USB) ...
    sensitivity="medium",        # low / medium / high
    auto_camera=True,            # start flame monitoring automatically in the "run test" step
    alarm_cooldown_s=60,         # min. seconds between two push notifications
    attach_image=False,          # send a snapshot with the push (goes through the ntfy server!)
    ntfy_server="https://ntfy.sh",
    ntfy_topic=None,             # generated on first start
    phone_enabled=True,
    phone_port=8765,
    phone_token=None,            # generated on first start
    theme="dark",                # dark / light
    language="de",               # de / en
    splash=True,                 # animated start screen (click or press any key to skip)
)
TEXT_KEYS = {"operator", "sample_id", "material", "solution", "notes", "result"}   # not numeric on the phone

RADIUS = 16
INK = "#091522"
SIGNAL = "#65E5BA"
PAPER = "#102336"

PALETTES = {
    "dark": dict(
        bg="#111214", surface="#202226", surface2="#181A1E", border="#373A40", text="#F6F7FA", muted="#B6BBC4",
        accent=SIGNAL, accent_h="#92F4D4", accent_fg=INK, link="#6AE7C1", edge="#737C8A", rail="#191B1F",
        ok="#73E0B2", warn="#FFD078", fail="#FFADB0", guide="#223834",
        ok_bg="#10382F", warn_bg="#402F18", fail_bg="#47232E", sel="#193E36"),
    "light": dict(
        bg="#EFF3F6", surface="#FFFFFF", surface2="#F6F9FC", border="#D5E0EA", text="#10243B", muted="#496075",
        accent=SIGNAL, accent_h="#92F4D4", accent_fg=INK, link="#006467", edge="#7A8D9F", rail="#F9FBFD",
        ok="#006145", warn="#884805", fail="#AC202F", guide="#D9F1F2",
        ok_bg="#DEF6EA", warn_bg="#FFF2D9", fail_bg="#FFE8E9", sel="#D1F0F0"),
}


# Tolerance gauges: key -> (good_low, good_high, scale_min, scale_max)
GAUGES = {
    "thickness_mm": (LIMITS["thickness_min_mm"], 10.0, 0.0, 10.0),
    "force_left": (LIMITS["force_g"] - LIMITS["force_tol_g"], LIMITS["force_g"] + LIMITS["force_tol_g"], 80.0, 125.0),
    "force_right": (LIMITS["force_g"] - LIMITS["force_tol_g"], LIMITS["force_g"] + LIMITS["force_tol_g"], 80.0, 125.0),
    "cond_display": (252.5, 253.5, 200.0, 300.0),
    "height_mm": (LIMITS["height_mm"] - LIMITS["height_tol_mm"], LIMITS["height_mm"] + LIMITS["height_tol_mm"], 20.0, 50.0),
    "mass_50": (LIMITS["mass50_min_g"], LIMITS["mass50_max_g"], 0.9, 1.25),
    "current_read": (LIMITS["current_a"] - LIMITS["current_tol_a"], LIMITS["current_a"] + LIMITS["current_tol_a"], 0.0, 1.5),
    "volt_read": None,      # computed from the planned test voltage
}


def hex_rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def blend(c1, c2, a):
    """Mix two #rrggbb colours: a=0 -> c1, a=1 -> c2."""
    a = max(0.0, min(1.0, a))
    r1, r2 = hex_rgb(c1), hex_rgb(c2)
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * a) for x, y in zip(r1, r2))


def smooth(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    if not cfg["ntfy_topic"]:
        cfg["ntfy_topic"] = "pti-cti-" + secrets.token_hex(6)
    if not cfg["phone_token"]:
        cfg["phone_token"] = secrets.token_urlsafe(9)
    save_config(cfg)
    return cfg


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError:
        pass


def T(de, en):
    return {"de": de, "en": en}


def num(s):
    try:
        return float(str(s).strip().replace(",", "."))
    except ValueError:
        return None


# ----------------------------------------------------------------------------
# Validators: return a list of (status, message) ; status in ok / warn / fail.
# Return None for "inputs not complete yet".
# ----------------------------------------------------------------------------
def v_meta(v, app):
    out = []
    volt, drops, pause, n = (num(v.get(k)) for k in ("voltage_v", "drops", "pause_s", "specimens_n"))
    if None in (volt, drops, pause, n):
        return None
    if volt <= 0 or drops < 1 or pause <= 0 or n < 1:
        return [("fail", T("Alle Werte müssen größer als 0 sein.", "All values must be greater than 0."))]
    if drops != int(drops) or n != int(n):
        return [("fail", T("Anzahl Tropfen und Proben müssen ganze Zahlen sein.",
                           "Number of drops and specimens must be whole numbers."))]
    mins = drops * pause / 60
    out.append(("ok", T(f"Erwartete Prüfdauer pro Probe: ca. {mins:.1f} min",
                        f"Expected duration per specimen: approx. {mins:.1f} min")))
    if drops != LIMITS["default_drops"]:
        out.append(("warn", T(f"Tropfenzahl {drops:g} weicht vom SOP-Standard ({LIMITS['default_drops']}) ab – Produktnorm prüfen.",
                              f"Number of drops {drops:g} differs from the SOP default ({LIMITS['default_drops']}) - check the product standard.")))
    if abs(pause - LIMITS["default_pause_s"]) > 1e-9:
        out.append(("warn", T(f"Intervall {pause:g} s weicht vom Standardwert ({LIMITS['default_pause_s']:g} s) ab – Produktnorm prüfen.",
                              f"Interval {pause:g} s differs from the default ({LIMITS['default_pause_s']:g} s) - check the product standard.")))
    return out


def v_specimen(v, app):
    t = num(v.get("thickness_mm"))
    if t is None:
        return None
    if t < LIMITS["thickness_min_mm"]:
        return [("fail", T(f"Dicke {t} mm < {LIMITS['thickness_min_mm']} mm: Proben stapeln.",
                           f"Thickness {t} mm < {LIMITS['thickness_min_mm']} mm: stack specimens."))]
    return [("ok", T(f"Dicke {t} mm OK (min. {LIMITS['thickness_min_mm']} mm).",
                     f"Thickness {t} mm OK (min. {LIMITS['thickness_min_mm']} mm)."))]


def v_force(v, app):
    lo = LIMITS["force_g"] - LIMITS["force_tol_g"]
    hi = LIMITS["force_g"] + LIMITS["force_tol_g"]
    out = []
    for key, name in (("force_left", T("Links", "Left")), ("force_right", T("Rechts", "Right"))):
        x = num(v.get(key))
        if x is None:
            return None
        if lo <= x <= hi:
            out.append(("ok", T(f"{name['de']}: {x} g OK", f"{name['en']}: {x} g OK")))
        else:
            out.append(("fail", T(f"{name['de']}: {x} g außerhalb {lo:.0f}–{hi:.0f} g. Gewicht [4] verschieben.",
                                  f"{name['en']}: {x} g outside {lo:.0f}-{hi:.0f} g. Move weight [4].")))
    return out


def v_cond(v, app):
    x = num(v.get("cond_display"))
    if x is None:
        return None
    if abs(x - LIMITS["cond_display"]) <= LIMITS["cond_tol"]:
        return [("ok", T("Leitwert OK.", "Conductivity OK."))]
    if x > LIMITS["cond_display"]:
        hint = T("Zu hoch: mit destilliertem Wasser verdünnen.", "Too high: dilute with distilled water.")
    else:
        hint = T("Zu niedrig: konzentrierte Prüflösung hinzufügen.", "Too low: add concentrated test solution.")
    return [("fail", T(f"Anzeige {x:g}, erwartet {LIMITS['cond_display']}. ",
                       f"Display {x:g}, expected {LIMITS['cond_display']}. ")),
            ("fail", hint)]


def v_height(v, app):
    x = num(v.get("height_mm"))
    if x is None:
        return None
    lo = LIMITS["height_mm"] - LIMITS["height_tol_mm"]
    hi = LIMITS["height_mm"] + LIMITS["height_tol_mm"]
    if lo <= x <= hi:
        return [("ok", T(f"Tropfhöhe {x} mm OK.", f"Drop height {x} mm OK."))]
    return [("fail", T(f"Tropfhöhe {x} mm außerhalb {lo:.0f}–{hi:.0f} mm.",
                       f"Drop height {x} mm outside {lo:.0f}-{hi:.0f} mm."))]


def v_weight(v, app):
    m, drip = num(v.get("mass_50")), num(v.get("drip_s"))
    if m is None or drip is None:
        return None
    lo, hi = LIMITS["mass50_min_g"], LIMITS["mass50_max_g"]
    if lo <= m <= hi:
        return [("ok", T(f"50 Tropfen = {m} g OK ({lo}–{hi} g). 'drip' = {drip} s wird übernommen.",
                         f"50 drops = {m} g OK ({lo}-{hi} g). 'drip' = {drip} s will be used."))]
    target = (lo + hi) / 2
    suggestion = drip * target / m if m > 0 else None
    s = (T(f" Vorschlag (nur Richtwert) für neuen 'drip'-Wert: {suggestion:.2f} s – dann erneut wiegen.",
           f" Suggestion (rough guide only) for new 'drip' value: {suggestion:.2f} s - then weigh again.")
         if suggestion else T("", ""))
    return [("fail", T(f"{m} g außerhalb {lo}–{hi} g: 'drip' am Microcontroller ändern." + s["de"],
                       f"{m} g outside {lo}-{hi} g: change 'drip' on the microcontroller." + s["en"]))]


def v_micro(v, app):
    drip, pause, drops = num(v.get("drip_s")), num(v.get("pause_s")), num(v.get("drops"))
    if None in (drip, pause, drops):
        return None
    meta = app.step_fields("meta")
    out = []
    if abs(drops - (num(meta.get("drops")) or drops)) > 0:
        out.append(("warn", T("DROPS weicht von der Vorgabe (Start) ab.", "DROPS differs from the planned value (start).")))
    if abs(pause - (num(meta.get("pause_s")) or pause)) > 0:
        out.append(("warn", T("Pause weicht von der Vorgabe (Start) ab.", "Pause differs from the planned value (start).")))
    wd = num(app.step_fields("weight").get("drip_s"))
    if wd is not None and abs(wd - drip) > 1e-9:
        out.append(("warn", T("'drip' weicht vom geprüften Wert (Tropfengewicht) ab!", "'drip' differs from the verified value (drop weight)!")))
    return out or [("ok", T("Einstellungen konsistent.", "Settings consistent."))]


def v_voltage(v, app):
    x = num(v.get("volt_read"))
    target = num(app.step_fields("meta").get("voltage_v"))
    if x is None or not target:
        return None
    dev = abs(x - target) / target * 100
    if dev <= LIMITS["volt_tol_pct"]:
        return [("ok", T(f"Spannung {x:g} V entspricht {target:g} V.", f"Voltage {x:g} V matches {target:g} V."))]
    return [("warn", T(f"Anzeige {x:g} V weicht {dev:.1f} % von {target:g} V ab – bitte nachstellen.",
                       f"Display {x:g} V deviates {dev:.1f} % from {target:g} V - please readjust."))]


def v_current(v, app):
    x = num(v.get("current_read"))
    if x is None:
        return None
    if abs(x - LIMITS["current_a"]) <= LIMITS["current_tol_a"]:
        return [("ok", T(f"Strom {x:g} A OK.", f"Current {x:g} A OK."))]
    return [("warn", T(f"Strom {x:g} A, Soll {LIMITS['current_a']} A – mit Regler (19) nachstellen.",
                       f"Current {x:g} A, target {LIMITS['current_a']} A - adjust with knob (19)."))]


def v_run(v, app):
    res, done = v.get("result"), num(v.get("drops_done"))
    if not res or done is None:
        return None
    drops = num(app.step_fields("meta").get("drops")) or 50
    if done < 0 or done != int(done):
        return [("fail", T("Abgegebene Tropfen müssen eine ganze Zahl ≥ 0 sein.",
                           "Applied drops must be a whole number >= 0."))]
    if res == "PASS" and done < drops:
        return [("fail", T(f"'Bestanden' nur möglich, wenn alle {drops:g} Tropfen abgegeben wurden.",
                           f"'Passed' only possible if all {drops:g} drops were applied."))]
    out = []
    if done > drops:
        out.append(("warn", T(f"Angezeigte Tropfen ({done:g}) > Vorgabe ({drops:g}) – bitte prüfen.",
                              f"Displayed drops ({done:g}) > planned ({drops:g}) - please check.")))
    if res == "FAIL" and not (v.get("notes") or "").strip():
        out.append(("warn", T("Bitte Bemerkung ergänzen (Brand, Durchschlag, >500 mA ...).",
                              "Please add a remark (fire, breakdown, >500 mA ...).")))
    return out or [("ok", T("Ergebnis plausibel.", "Result plausible."))]


# ----------------------------------------------------------------------------
# Step definitions
# ----------------------------------------------------------------------------
def meta_default_drops(app): return str(LIMITS["default_drops"])
def meta_default_pause(app): return str(LIMITS["default_pause_s"])


STEPS = [
    dict(id="meta", sop="6.1",
         title=T("Prüfung anlegen", "Set up test"),
         text=T("Stammdaten und Prüfparameter eingeben. Anzahl der Tropfen und Intervall können je nach "
                "Produktnorm abweichen – bitte Produktnorm prüfen. Die Prüfspannung entspricht dem CTI/PTI-Wert.",
                "Enter sample data and test parameters. Number of drops and interval may differ depending on "
                "the product standard - please check it. The test voltage corresponds to the CTI/PTI value."),
         fields=[
             dict(key="operator", label=T("Prüfer", "Operator")),
             dict(key="sample_id", label=T("Proben-/Auftragsnummer", "Sample / order no.")),
             dict(key="material", label=T("Material", "Material")),
             dict(key="solution", label=T("Prüflösung", "Test solution"), default="A", optional=True),
             dict(key="voltage_v", label=T("Prüfspannung (CTI/PTI)", "Test voltage (CTI/PTI)"), unit="V", default="250"),
             dict(key="drops", label=T("Anzahl Tropfen", "Number of drops"), default=meta_default_drops),
             dict(key="pause_s", label=T("Intervall / Pause", "Interval / pause"), unit="s", default=meta_default_pause),
             dict(key="specimens_n", label=T("Anzahl Proben", "Number of specimens"), default=str(LIMITS["default_specimens"])),
         ],
         validate=v_meta),

    dict(id="prep", sop="5.1 / 5.2",
         title=T("Messmittel & Proben vorbereiten", "Equipment & specimens"),
         text=T("Prüfgrundlage: DIN VDE 0303 Teil 1 / IEC 60112.", "Basis: DIN VDE 0303 part 1 / IEC 60112."),
         checks=[
             T("Messmittel vorhanden: O0778 Tracking-Testapparat inkl. Waage Conrad PS-1, O1180 Mettler Toledo Waage, "
               "O1282 Voltcraft Leitfähigkeitsprüfstift, O1112 Messschieber (o. ä.)",
               "Equipment available: O0778 tracking test apparatus incl. scale Conrad PS-1, O1180 Mettler Toledo scale, "
               "O1282 Voltcraft conductivity pen, O1112 caliper (or similar)"),
             T("Pro Material und Spannung 5 Proben, min. 20 x 20 mm", "5 specimens per material and voltage, min. 20 x 20 mm"),
             T("Proben mind. 24 h bei 23 °C ± 5 K, 50 % r.F. ± 10 % r.F. konditioniert",
               "Specimens conditioned at least 24 h at 23 °C ± 5 K, 50 % r.h. ± 10 % r.h."),
         ],
         fields=[dict(key="thickness_mm", label=T("Probendicke (ggf. gestapelt)", "Specimen thickness (stacked if needed)"), unit="mm")],
         validate=v_specimen),

    dict(id="electrodes", sop="5.3.1",
         title=T("Elektroden einstellen", "Adjust electrodes"),
         text=T("Jede Elektrode muss mit 1 N auf die Probe drücken (Waage PS-1 anzeigen ca. 100 g, genau 102 g ± 5 g).",
                "Each electrode must press on the specimen with 1 N (scale PS-1 shows approx. 100 g, exactly 102 g ± 5 g)."),
         checks=[
             T("Elektrode [1] steht 25–26 mm aus der Halterung [2] hervor (gemessen von der Spitze)",
               "Electrode [1] protrudes 25-26 mm from the holder [2] (measured from the tip)"),
             T("Elektrodenspitzen liegen parallel auf der Probe auf, kein Lichtspalt; Vorderkanten parallel (Schrauben [6])",
               "Electrode tips rest parallel on the specimen, no light gap; front edges parallel (screws [6])"),
             T("Abstandslehre [11] eingelegt, Elektroden liegen beidseitig direkt an (Schraube 10), 4 mm Abstand",
               "Spacing gauge [11] inserted, both electrodes touch it directly (screw 10), 4 mm gap"),
             T("Abstand Stange [5] zu Stange [3] gleich wie bei der vorherigen Kalibrierung",
               "Distance rod [5] to rod [3] same as in previous calibration"),
         ],
         fields=[
             dict(key="force_left", label=T("Waagenanzeige linke Elektrode", "Scale reading left electrode"), unit="g"),
             dict(key="force_right", label=T("Waagenanzeige rechte Elektrode", "Scale reading right electrode"), unit="g"),
         ],
         validate=v_force),

    dict(id="drip_prep", sop="5.3.2",
         title=T("Tropfeinheit vorbereiten", "Prepare dripping unit"),
         text=T("Nach jeder Reinigung oder vor der ersten Füllung: Blasenbildung vermeiden, sonst blockieren Blasen den Abfluss.",
                "After every cleaning or before the first filling: avoid bubbles, otherwise they block the flow."),
         checks=[
             T("Zusammengebaute Tropfeinheit an der Achse im Gehäuse befestigt", "Assembled dripping unit mounted on the axis in the housing"),
             T("Zylinder über Öffnung (7) mit Prüflösung gefüllt (z. B. Einwegspritze mit Nadel)",
               "Cylinder filled with test solution via opening (7) (e.g. disposable syringe with needle)"),
             T("Stange mit Dichtungsgummi (Elektromagnet) angehoben, bis sich in der Ausgangsöffnung Tropfen bilden; keine Bläschen",
               "Rod with sealing rubber (electromagnet) lifted until drops form at the outlet; no bubbles"),
             T("Dosiernadel mit Prüflösung gefüllt und angeschraubt; Stange nochmals kurz angehoben",
               "Dosing needle filled with test solution and screwed on; rod lifted briefly once more"),
             T("Taster 12 mehrmals betätigt, Tropfen werden erzeugt", "Button 12 pressed several times, drops are generated"),
         ]),

    dict(id="cond", sop="5.3.3",
         title=T("Leitfähigkeit der Prüflösung", "Conductivity of test solution"),
         text=T("Vor jeder Prüfung mit dem Voltcraft Test Pen (O1282) messen. Soll: spez. Widerstand 3,95 Ωm = 0,25316 S/m. "
                "Das Display muss 253 anzeigen (Auflösung 10 µS/cm). Zu hoch: mit dest. Wasser verdünnen; "
                "zu niedrig: konzentrierte Prüflösung zugeben.",
                "Measure before every test with the Voltcraft test pen (O1282). Target: resistivity 3.95 Ωm = 0.25316 S/m. "
                "The display must show 253 (resolution 10 µS/cm). Too high: dilute with distilled water; "
                "too low: add concentrated test solution."),
         fields=[dict(key="cond_display", label=T("Anzeige Test Pen", "Test pen display"))],
         validate=v_cond),

    dict(id="height", sop="5.3.4",
         title=T("Tropfhöhe einstellen", "Set drop height"),
         text=T("Die Tropfen müssen mittig zwischen die Elektroden aus 35 mm ± 5 mm fallen.",
                "Drops must fall centrally between the electrodes from 35 mm ± 5 mm."),
         checks=[
             T("Schraube an der Drehachse der Tropfeinheit gelöst", "Screw on the rotation axis of the dripping unit loosened"),
             T("Tropfengeber vertikal verschoben, Nadelspitze auf 35 mm ± 5 mm über Probe", "Drop dispenser moved vertically, needle tip 35 mm ± 5 mm above specimen"),
             T("Nadelspitze mittig zwischen den Elektroden (Beleuchtung & Hilfslinien an der Rückwand)",
               "Needle tip centred between electrodes (lighting & guide lines on rear wall)"),
             T("Schraube an der Drehachse festgedreht", "Screw on the rotation axis tightened"),
         ],
         fields=[dict(key="height_mm", label=T("Gemessene Tropfhöhe", "Measured drop height"), unit="mm")],
         validate=v_height),

    dict(id="weight", sop="5.3.5",
         title=T("Tropfengewicht prüfen (50 Tropfen)", "Check drop weight (50 drops)"),
         text=T("Nach IEC 60112 Pkt. 7.4 muss das Gewicht von 50 Tropfen zwischen 0,997 g und 1,147 g liegen. "
                "Elektroden nach oben klappen, Plastikschale unter die Tropfeinheit stellen. "
                "Schale vorher auf der Mettler Toledo O1180 wiegen und tarieren, 50 Tropfen sammeln und sofort wiegen. "
                "Startwert für 'drip': 0,28 s. Bei Abweichung 'drip' am Microcontroller ändern und wiederholen.",
                "According to IEC 60112 item 7.4, the weight of 50 drops must be between 0.997 g and 1.147 g. "
                "Fold the electrodes up, place a plastic dish under the dripping unit. "
                "Weigh and tare the dish on the Mettler Toledo O1180, collect 50 drops and weigh immediately. "
                "Start value for 'drip': 0.28 s. If out of range, change 'drip' on the microcontroller and repeat."),
         checks=[
             T("Elektroden nach oben geklappt, Schale unter der Tropfeinheit, Waage tariert",
               "Electrodes folded up, dish under dripping unit, scale tared"),
             T("50 Tropfen gesammelt und unmittelbar danach gewogen", "50 drops collected and weighed immediately afterwards"),
         ],
         fields=[
             dict(key="drip_s", label=T("Eingestellter 'drip'-Wert", "'drip' value used"), unit="s", default=str(LIMITS["drip_start_s"])),
             dict(key="mass_50", label=T("Gewicht von 50 Tropfen", "Weight of 50 drops"), unit="g"),
         ],
         validate=v_weight),

    dict(id="micro", sop="5.3.6",
         title=T("Microcontroller einstellen (Siemens LOGO!)", "Set microcontroller (Siemens LOGO!)"),
         text=T("ESC > 2 s halten, mit Pfeiltasten Parameter wählen, OK, Wert ändern, OK, kurz ESC zum Verlassen. "
                "drip = Zeitimpuls pro Tropfen, pause = Pause zwischen zwei Tropfen, DROPS = Anzahl Tropfen, "
                "drops = bereits abgegebene Tropfen. Taste 7 (OFF) >= 2 s setzt den Zähler zurück.",
                "Hold ESC > 2 s, select parameter with arrow keys, OK, change value, OK, short ESC to exit. "
                "drip = pulse per drop, pause = pause between drops, DROPS = number of drops, "
                "drops = drops already applied. Button 7 (OFF) >= 2 s resets the counter."),
         checks=[
             T("Werte am Display eingestellt und kontrolliert", "Values set and checked on the display"),
             T("Zähler 'drops' steht auf 0 (Taste 7 > 2 s)", "Counter 'drops' is at 0 (button 7 > 2 s)"),
         ],
         fields=[
             dict(key="drip_s", label=T("drip", "drip"), unit="s",
                  default=lambda app: app.step_fields("weight").get("drip_s", "")),
             dict(key="pause_s", label=T("pause", "pause"), unit="s",
                  default=lambda app: app.step_fields("meta").get("pause_s", "")),
             dict(key="drops", label=T("DROPS", "DROPS"),
                  default=lambda app: app.step_fields("meta").get("drops", "")),
         ],
         validate=v_micro),

    dict(id="voltage", sop="6.2",
         title=T("Spannung einstellen", "Set voltage"),
         text=T("Spannung liegt nur bei geschlossener Türe an!", "Voltage is only applied with the door closed!"),
         checks=[
             T("Drehknöpfe Spannung (15) und Strom (19) auf MIN", "Knobs voltage (15) and current (19) at MIN"),
             T("Tropfenzähler steht auf 0 (Taste 7 > 2 s)", "Drop counter at 0 (button 7 > 2 s)"),
             T("Prüfkammertür geschlossen", "Test chamber door closed"),
             T("Taste 6 (ON) gedrückt, Signallampe (17) leuchtet", "Button 6 (ON) pressed, signal lamp (17) is on"),
             T("Spannung mit Knopf (15) eingestellt (Anzeige 16); manuelles Abschalten mit Taste 7",
               "Voltage set with knob (15) (display 16); manual switch-off with button 7"),
         ],
         fields=[dict(key="volt_read", label=T("Angezeigte Spannung", "Displayed voltage"), unit="V")],
         validate=v_voltage),

    dict(id="current", sop="6.3",
         title=T("Strom einstellen (1 A)", "Set current (1 A)"),
         text=T("Der Vorgang muss kürzer als 1 Minute dauern, sonst erhitzen sich die Widerstände zu stark "
                "(automatische Gerätesicherung stoppt sonst).",
                "The procedure must take less than 1 minute, otherwise the resistors overheat "
                "(the automatic device fuse will stop the process)."),
         checks=[
             T("Drehschalter (19) steht auf MIN", "Knob (19) is at MIN"),
             T("Taster (9) gedrückt (Stromkreis geschlossen)", "Button (9) pressed (circuit closed)"),
             T("Strom mit Drehschalter (19) auf 1 A eingestellt (A-Meter 20)", "Current set to 1 A with knob (19) (A-meter 20)"),
         ],
         timer=LIMITS["current_time_limit_s"],
         timer_label=T("Zeitlimit Stromeinstellung", "Time limit current setting"),
         fields=[dict(key="current_read", label=T("Angezeigter Strom", "Displayed current"), unit="A")],
         validate=v_current),

    dict(id="relay", sop="6.4",
         title=T("Überstrom-Zeitrelais-Test", "Overcurrent time relay test"),
         text=T("Das Relais schaltet ab, wenn mind. 500 mA für 2 s fließen.",
                "The relay switches off when at least 500 mA flow for 2 s."),
         checks=[
             T("Strom ist auf 1 A eingestellt", "Current is set to 1 A"),
             T("Taste 8 betätigt", "Button 8 pressed"),
             T("Nach 2 s: Spannung abgeschaltet, Anzeige (17) erloschen", "After 2 s: voltage switched off, indicator (17) off"),
             T("Fehleranzeige (18) leuchtet (Test nicht bestanden = Relais hat ausgelöst)", "Fault indicator (18) is on (relay has tripped)"),
             T("Gerät mit Taste 7 zurückgesetzt", "Device reset with button 7"),
         ]),

    dict(id="run", sop="6.5", repeat=True,
         title=T("Prüfung durchführen", "Run test"),
         text=T("Für jede Probe diesen Schritt durchlaufen. Ergebnis speichern startet automatisch die nächste Probe.",
                "Run this step for every specimen. Saving the result automatically starts the next specimen."),
         warning=T("WARNUNG: Während des Tests kann eine Probe zu brennen anfangen. Die Prüfung muss die ganze Zeit "
                   "sorgfältig überwacht werden. Übermäßige Flammen unverzüglich löschen, um Geräteschäden zu vermeiden.",
                   "WARNING: A specimen may catch fire during the test. The test must be supervised carefully "
                   "at all times. Extinguish excessive flames immediately to prevent damage to the device."),
         checks=[
             T("Neue Probe auf den Probentisch gelegt; Einstellungen nach 5.3 durchgeführt; Tropfenzähler = 0",
               "New specimen on the sample table; settings per 5.3 done; drop counter = 0"),
             T("Elektrodenabstand und Anpresskraft geprüft", "Electrode distance and contact force checked"),
             T("Nadel mittig zwischen den Elektroden ausgerichtet, Tropfhöhe beachtet", "Needle centred between electrodes, drop height checked"),
             T("Prüfkammertür geschlossen", "Test chamber door closed"),
             T("Taste 6 gedrückt, dann Test mit Knopf 10 gestartet", "Button 6 pressed, then test started with button 10"),
             T("Prüfung wird überwacht (Brand-/Durchschlag-/Stromkriterium beobachten)", "Test is supervised (watch fire / breakdown / current criterion)"),
         ],
         timer="auto",
         timer_label=T("Erwartete Restdauer", "Expected remaining time"),
         fields=[
             dict(key="result", label=T("Ergebnis", "Result"), kind="combo",
                  values=[("PASS", T("Bestanden", "Passed")), ("FAIL", T("Nicht bestanden", "Failed"))]),
             dict(key="drops_done", label=T("Abgegebene Tropfen (Anzeige 'drops')", "Drops applied ('drops' display)")),
             dict(key="notes", label=T("Bemerkung (Brand, Durchschlag, >500 mA ...)", "Remarks (fire, breakdown, >500 mA ...)"), optional=True),
         ],
         validate=v_run),

    dict(id="finish", sop="6.5 / 7",
         title=T("Abschluss & Bericht", "Finish & report"),
         text=T("Nach Testende Testlösung ablaufen lassen, Behälter mit destilliertem Wasser füllen und einige Sequenzen "
                "zur Reinigung durchlaufen lassen (verhindert Ablagerungen). Vor jedem Test eine Sequenz mit dest. Wasser starten.",
                "After the test let the test solution drain, fill the container with distilled water and run some sequences "
                "to clean the nozzles (prevents deposits). Before each test run one sequence with distilled water."),
         checks=[
             T("Testlösung aus der Tropfeinheit abgelassen", "Test solution drained from the dripping unit"),
             T("Mit destilliertem Wasser gespült", "Flushed with distilled water"),
             T("Spannung aus, Gerät zurückgesetzt, Proben entnommen", "Voltage off, device reset, specimens removed"),
         ],
         final=True),
]


# ----------------------------------------------------------------------------
# Small UI building blocks
# ----------------------------------------------------------------------------
class ScrollArea(tk.Frame):
    """Vertically scrollable container. Put widgets into `.inner`."""

    def __init__(self, master, bg, on_width=None):
        super().__init__(master, bg=bg)
        self.on_width = on_width
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, yscrollincrement=20)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._position)
        self.canvas.pack(side="left", fill="both", expand=True, padx=(0, 12))
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_canvas)

    def _position(self, first, last):
        self.vsb.set(first, last)
        if float(last) - float(first) >= 0.9999:
            self.vsb.place_forget()
        elif not self.vsb.winfo_manager():
            self.vsb.place(relx=1, anchor="ne", width=12, relheight=1)

    def _on_canvas(self, e):
        self.canvas.itemconfigure(self._win, width=e.width)
        if self.on_width:
            self.on_width(e.width)


# ----------------------------------------------------------------------------
# Application
# ----------------------------------------------------------------------------
class App(tk.Tk):
    COLORS = {"ok": "#1b7f3b", "warn": "#b36b00", "fail": "#c0221c"}   # kept for compatibility

    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.theme = self.cfg.get("theme") if self.cfg.get("theme") in PALETTES else "dark"
        self.pal = PALETTES[self.theme]
        self.lang = self.cfg.get("language") if self.cfg.get("language") in ("de", "en") else "de"
        self._init_fonts()
        self.title("PTI/CTI Tracking Test Assistant – SOP M 2855")
        self._place_window()

        self.idx = 0
        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.state = {"started": datetime.now().isoformat(timespec="seconds"), "steps": {}, "results": []}
        self._timers = {}
        self._vars_checks = []
        self._vars_fields = {}
        self._entries = {}
        self._check_lbls = []
        self._wrap_list = []
        self._eval = dict(results=[])
        self._ui_queue = queue.Queue()
        self.detector = None
        self.alarm = None
        self._cam_auto_started = False
        self._cam_user_off = False
        self._last_png = None
        self._cam_img = None
        self.phone = None
        self._rendering = False
        self._save_job = None
        self._toast = None
        self._toast_job = None
        self._fb_sig = None
        self._content_w = 760
        self._beeping = False
        self._pulse_on = False
        self.lbl_timer = None
        self.fb_frame = None
        self._row_timer = {}
        self._gauges = {}
        self.ring = None

        self._apply_style()
        self._build_layout()
        self._bind_keys()
        self.render()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_phone_server()
        self.after(100, self._pump)
        self._start_splash()                      # animated start screen; offers session resume afterwards

    # ---- basics -----------------------------------------------------------
    def tr(self, de, en):
        return de if self.lang == "de" else en

    def t(self, d):
        return d[self.lang] if isinstance(d, dict) else d

    def px(self, n):
        return int(round(n * self._scale))

    def step_state(self, sid):
        return self.state["steps"].setdefault(sid, {"checks": [], "fields": {}, "done": False})

    def step_fields(self, sid):
        return self.step_state(sid)["fields"]

    def _spec_n(self):
        return max(1, int(num(self.step_fields("meta").get("specimens_n")) or 1))

    def _on_close(self):
        try:
            self.save_autosave()
        except Exception:
            pass
        if self.detector:
            self.detector.stop()
        if self.phone:
            self.phone.stop()
        self.destroy()

    def _start_phone_server(self):
        if not self.cfg["phone_enabled"]:
            return
        try:
            self.phone = PhoneServer(self, self.cfg["phone_port"], self.cfg["phone_token"])
            self.phone.start()
            print("Phone control URL:", self.phone.url())
        except OSError as exc:
            print("Phone server could not start:", exc)

    def _place_window(self):
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1480, sw - 48), min(920, sh - 96)
        self.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(0, (sh - h) // 2 - 20)}")
        self.minsize(min(1040, w), min(720, h))
        try:
            self._scale = max(1.0, self.winfo_fpixels("1i") / 96.0)
        except tk.TclError:
            self._scale = 1.0

    def _init_fonts(self):
        fams = set(tkfont.families(self))
        base = next((f for f in ("Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Helvetica Neue", "Inter",
                                 "Ubuntu", "DejaVu Sans") if f in fams), "Helvetica")
        mono = next((f for f in ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "DejaVu Sans Mono") if f in fams),
                    "Courier")
        minor = 10 if self.winfo_fpixels("1i") < 110 else 9
        self.F = dict(base=(base, 10), small=(base, minor), smallb=(base, minor, "bold"), bold=(base, 10, "bold"),
                      big=(base, 11), section=(base, 12, "bold"), h1=(base, 24, "bold"), brand=(base, 16, "bold"),
                      index=(mono, 9, "bold"), mono=(mono, 10), timer=(mono, 32, "bold"))

    # ---- styling ----------------------------------------------------------
    def _field_glyph(self, name, color):
        def paint(dr, k):
            ratio = self._scale * k
            def pt(x, y):
                return round((x + 8) * ratio), round((y + 1) * ratio)

            def edge(*points):
                dr.line([pt(*q) for q in zip(points[::2], points[1::2])], fill=color, width=round(1.8 * ratio), joint="curve")

            def ring(x, y, r):
                dr.ellipse([pt(x-r, y-r), pt(x+r, y+r)], outline=color, width=round(1.8 * ratio))

            if name == "operator":
                ring(12, 7, 4.5)
                dr.arc([pt(4, 13), pt(20, 26)], 180, 360, fill=color, width=round(1.8 * ratio))
            elif name == "sample_id":
                edge(3, 4, 12, 4, 21, 13, 13, 21, 3, 11, 3, 4)
                ring(8, 8, 1.6)
            elif name == "material":
                edge(3,7,12,2,21,7,21,17,12,22,3,17,3,7,12,12,21,7)
                edge(12,12,12,22)
            elif name == "solution":
                edge(7,3,17,3)
                edge(9,3,9,10,3,20,21,20,15,10,15,3)
                edge(7,14,17,14)
            elif name == "drops":
                edge(12,2,6,11,5,14,6,18,9,21,15,21,18,18,19,14,18,11,12,2)
                edge(9,14,10,17,12,18)
            elif name == "time":
                ring(12,12,9.5)
                edge(12,6,12,13,16,15)
            elif name == "specimens_n":
                for j in [4,10,16]:
                    edge(3,j,12,j+4,21,j)
                edge(3,4,12,1,21,4)
            elif name == "volts":
                edge(14,2,4,14,11,14,10,22,20,10,13,10,14,2)
            elif name == "note":
                edge(3,21,4,16,17,3,21,7,8,20,3,21)
                edge(14,6,18,10)
            elif name == "mass":
                ring(12,5,3)
                edge(3,20,6,9,18,9,21,20,3,20)
            elif name == "length":
                edge(2,15,15,2,22,9,9,22,2,15)
                for i in range(3):
                    edge(6+i*3,11-i*3,9+i*3,14-i*3)
            elif name == "down":
                edge(6,10,12,16,18,10)
            elif name == "up":
                edge(6,14,12,8,18,14)
            else:
                edge(3,12,7,12,10,4,14,20,17,12,21,12)

        return self._aa(self.px(32), self.px(26), paint)

    def _input_styles(self, s, skin):
        p = self.pal
        unit_icons = {"mm":"length", "g":"mass", "V":"volts", "s":"time"}
        def glyph(name, role="glyph"):
            element = f"{self.theme}.{name}.{role}"
            if element not in s.element_names():
                icon = self._field_glyph(name, p["muted"])
                if icon is None:
                    return None
                self._skins[element] = icon
                s.element_create(element, "image", icon, sticky="w")
            return element

        def border(name, col, focus):
            face = self.theme + "." + name + ".field"
            if face not in s.element_names():
                base = skin(face, p["surface2"], col)
                over = skin(face + ".hover", p["surface2"], blend(col, p["link"], .65) if name == "TEntry" else col)
                selected = skin(face + ".selected", p["surface2"], focus, 2)
                s.element_create(face, "image", base, ("focus", selected), ("active", over),
                                 border=self.px(10), padding=2, sticky="nswe")
            return face

        def content(kind):
            return (kind + ".padding", {"sticky":"nswe", "children":[(kind + ".textarea", {"sticky":"nswe"})]})

        if skin("test", p["surface2"], p["edge"]) is None:
            for step in STEPS:
                for spec in step.get("fields", []):
                    if spec.get("unit"):
                        for status in ("TEntry", "Ok.TEntry", "Warn.TEntry", "Bad.TEntry"):
                            s.configure(spec["key"] + "." + status, padding=(12, 8, self.px(44), 8))
            return
        for widget in ("TEntry", "TCombobox", "TSpinbox"):
            s.configure(widget, background=p["surface"])
            s.map(widget, background=[("!disabled", p["surface"]), ("disabled", p["surface"])])
        fields = {f["key"]: f for step in STEPS for f in step.get("fields", []) if f.get("kind") != "combo"}
        for name, col in (("TEntry", p["edge"]), ("Ok.TEntry", p["ok"]), ("Warn.TEntry", p["warn"]), ("Bad.TEntry", p["fail"])):
            face = border(name, col, p["link"] if name == "TEntry" else col)
            s.configure(name, background=p["surface"])
            s.layout(name, [(face, {"sticky":"nswe", "children":[content("Entry")]})])
            for key, spec in fields.items():
                unit = spec.get("unit")
                icon = unit_icons.get(unit, key)
                if key in ("orientation", "cleaning_note", "surface_note", "notes"):
                    icon = "note"
                if key in ("layers", "drops_done"):
                    icon = "specimens_n" if key == "layers" else "drops"
                prefix = glyph(icon)
                style = key + "." + name
                s.configure(style, padding=(self.px(8), max(10,self.px(8)), self.px(52 if unit else 12), max(10,self.px(8))))
                children = [(prefix, {"side":"left", "sticky":"w"}), content("Entry")] if prefix else [content("Entry")]
                s.layout(style, [(face, {"sticky":"nswe", "children":children})])
        arrow = glyph("down", "downarrow")
        face = border("TEntry", p["edge"], p["link"])
        if arrow:
            s.configure("TCombobox", padding=(12, max(11,self.px(9)), 0, max(11,self.px(9))))
            s.layout("TCombobox", [(face, {"sticky":"nswe", "children":[
                (arrow, {"side":"right", "sticky":"e"}), content("Combobox")]})])
        arrows = []
        for orientation, sign in (("uparrow", -1), ("downarrow", 1)):
            key = self.theme + ".spin." + orientation
            if key not in s.element_names():
                def caret(draw, k):
                    u = self._scale * k
                    draw.line([(6*u,(7-sign*2)*u),(10*u,(7+sign*2)*u),(14*u,(7-sign*2)*u)],
                              fill=p["text"], width=round(1.8*u), joint="curve")
                self._skins[key] = self._aa(self.px(26), self.px(14), caret)
                s.element_create(key, "image", self._skins[key])
            arrows.append((key, {"side":"top" if sign < 0 else "bottom", "sticky":"e"}))
        s.layout("TSpinbox", [(face, {"sticky":"nswe", "children":[
            ("null", {"side":"right", "sticky":"", "children":arrows}), content("Spinbox")]})])
        tick = self.theme + ".box.indicator"
        if tick not in s.element_names():
            def box(selected, focus):
                def draw(dr, k):
                    u = self._scale * k
                    dr.rounded_rectangle((u,u,19*u,19*u), radius=5*u, fill=SIGNAL if selected else p["surface2"],
                                         outline=p["link"] if focus else p["edge"], width=round((2 if focus else 1.2)*u))
                    if selected:
                        dr.line([(5*u,10*u),(9*u,14*u),(15*u,6.5*u)], fill=INK, width=round(2.2*u), joint="curve")
                return self._aa(self.px(28), self.px(20), draw)
            images = [box(sel, focus) for sel in [False, True] for focus in [False, True]]
            if not all(images):
                return
            self._skins[tick] = images
            s.element_create(tick, "image", images[0], ("selected", "focus", images[3]), ("selected", images[2]),
                             ("focus", images[1]), ("active", images[1]), sticky="w")
        s.layout("Card.TCheckbutton", [("Checkbutton.padding", {"sticky":"nswe", "children":[
            (tick, {"side":"left", "sticky":"w"}), ("Checkbutton.label", {"side":"left", "sticky":"w"})]})])

    def _apply_style(self):
        p, F = self.pal, self.F
        s = ttk.Style(self)
        s.theme_use("clam")
        self.configure(bg=p["bg"])
        s.configure(".", background=p["bg"], foreground=p["text"], font=F["base"], bordercolor=p["border"],
                    lightcolor=p["bg"], darkcolor=p["bg"], troughcolor=p["surface2"], focuscolor=p["bg"],
                    insertcolor=p["text"])
        s.configure("TFrame", background=p["bg"])
        s.configure("TLabel", background=p["bg"], foreground=p["text"])
        s.configure("Muted.TLabel", background=p["bg"], foreground=p["muted"], font=F["small"])
        s.configure("H1.TLabel", background=p["surface"], foreground=p["text"], font=F["h1"])

        if not hasattr(self, "_skins"):
            self._skins = {}

        def skin(key, fill, edge=None, width=1):
            key = self.theme + "." + key
            if key not in self._skins:
                if edge:
                    size = self.px(24)
                    def paint(draw, k):
                        draw.rounded_rectangle((0, 0, size * k - 1, size * k - 1),
                                               radius=self.px(10) * k, fill=fill, outline=edge, width=width * k)
                    image = self._aa(size, size, paint)
                    if image is None:
                        return None
                else:
                    image = tk.PhotoImage(width=2, height=2)
                    image.put(fill, to=(0, 0, 2, 2))
                self._skins[key] = image
            return self._skins[key]

        def button(name, bg, fg, hover, dbg, dfg, pad, font, border=None):
            b = border or bg
            s.configure(name, background=bg, foreground=fg, bordercolor=b, lightcolor=bg, darkcolor=bg,
                        focuscolor=fg, relief="flat", borderwidth=1, padding=pad, font=font)
            s.map(name,
                  background=[("disabled", dbg), ("pressed", hover), ("active", hover)],
                  foreground=[("disabled", dfg)],
                  bordercolor=[("disabled", dbg), ("active", border and p["muted"] or hover)],
                  lightcolor=[("disabled", dbg), ("active", hover)],
                  darkcolor=[("disabled", dbg), ("active", hover)])

            element = self.theme + "." + name + ".face"
            if element not in s.element_names():
                faces = [skin(name + ".base", bg, b), skin(name + ".off", dbg, p["border"]),
                         skin(name + ".down", hover, fg, 2), skin(name + ".focus", hover, fg if not border else p["link"], 2),
                         skin(name + ".hover", hover, p["muted"] if border else hover)]
                if not all(faces):
                    return
                s.element_create(element, "image", faces[0], ("disabled", faces[1]), ("pressed", faces[2]),
                                 ("focus", faces[3]), ("active", faces[4]), border=self.px(10), padding=1, sticky="nswe")
            surround = p["rail"] if name in ("Icon.TButton", "Seg.TButton", "SegOn.TButton") else p["surface"]
            s.configure(name, background=surround)
            s.map(name, background=[("!disabled", surround), ("disabled", surround)])
            s.layout(name, [(element, {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})]})])

            for n in range(1,7):
                phase = f"Fade{n}." + name
                face = self.theme + "." + phase + ".face"
                if face not in s.element_names():
                    tint = blend(bg,hover,n/6)
                    edge = blend(b,p["muted"] if border else hover,n/6)
                    tile = skin(phase,tint,edge)
                    s.element_create(face,"image",tile,("disabled",faces[1]),("pressed",faces[2]),
                                     ("focus",faces[3]),border=self.px(10),padding=1,sticky="nswe")
                s.layout(phase,[(face,s.layout(name)[0][1])])

        button("Accent.TButton", p["accent"], p["accent_fg"], p["accent_h"], p["surface2"], p["muted"], (24, 11), F["bold"])
        button("Ghost.TButton", p["surface"], p["text"], p["border"], p["surface2"], p["muted"], (16, 10), F["base"], border=p["edge"])
        button("Seg.TButton", "#292C31", "#ECEEEB", "#40444A", INK, "#C2C4C6", (8, 6), F["smallb"])
        button("SegOn.TButton", "#65E5BA", INK, "#A7F7DB", SIGNAL, INK, (8, 6), F["smallb"])
        button("Icon.TButton", "#292C31", "#FFFFFF", "#40444A", INK, "#C2C4C6", (8, 4), F["big"])

        def entry(name, col, focus):
            s.configure(name, fieldbackground=p["surface2"], foreground=p["text"], insertcolor=p["text"],
                        bordercolor=col, lightcolor=col, darkcolor=col, padding=(12, 8), relief="flat")
            s.map(name, bordercolor=[("focus", focus)], lightcolor=[("focus", focus)], darkcolor=[("focus", focus)],
                  fieldbackground=[("readonly", p["surface2"]), ("disabled", p["surface"])],
                  foreground=[("readonly", p["text"])])
        entry("TEntry", p["edge"], p["link"])
        entry("Ok.TEntry", p["ok"], p["ok"])
        entry("Warn.TEntry", p["warn"], p["warn"])
        entry("Bad.TEntry", p["fail"], p["fail"])
        entry("TSpinbox", p["edge"], p["link"])
        s.configure("TSpinbox", arrowcolor=p["muted"], background=p["surface2"])

        s.configure("TCombobox", fieldbackground=p["surface2"], background=p["surface2"], foreground=p["text"],
                    arrowcolor=p["text"], bordercolor=p["edge"], lightcolor=p["edge"], darkcolor=p["edge"],
                    padding=(12, 8), selectbackground=p["surface2"], selectforeground=p["text"])
        s.map("TCombobox", fieldbackground=[("readonly", p["surface2"])], background=[("active", p["border"])],
              bordercolor=[("focus", p["link"])], lightcolor=[("focus", p["link"])],
              darkcolor=[("focus", p["link"])], foreground=[("readonly", p["text"])],
              selectbackground=[("readonly", p["surface2"])], selectforeground=[("readonly", p["text"])])
        self.option_add("*TCombobox*Listbox.background", p["surface2"])
        self.option_add("*TCombobox*Listbox.foreground", p["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", p["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", p["accent_fg"])
        self.option_add("*TCombobox*Listbox.font", F["base"])

        s.configure("Card.TCheckbutton", indicatorsize=self.px(16), background=p["surface"], foreground=p["text"], focuscolor=p["link"],
                    indicatorbackground=p["surface2"], indicatorforeground=INK, indicatorcolor=p["surface2"],
                    upperbordercolor=p["muted"], lowerbordercolor=p["muted"], indicatormargin=(0, 2, 8, 2))
        s.map("Card.TCheckbutton", background=[("active", p["surface"])],
              indicatorbackground=[("selected", p["accent"]), ("pressed", p["accent_h"])],
              indicatorcolor=[("selected", p["accent"]), ("pressed", p["accent_h"])],
              upperbordercolor=[("selected", p["accent"])], lowerbordercolor=[("selected", p["accent"])])

        self._input_styles(s, skin)

        for nm, col in (("Thin", SIGNAL if self.theme=="dark" else p["link"]), ("Ok", p["ok"]), ("Bad", p["fail"])):
            s.configure(f"{nm}.Horizontal.TProgressbar", troughcolor=p["border"], background=col,
                        bordercolor=p["border"], lightcolor=col, darkcolor=col, thickness=4)
            prefix = self.theme + "." + nm
            trough, bar = prefix + ".trough", prefix + ".pbar"
            if bar not in s.element_names():
                s.element_create(trough, "image", skin(trough, "#3D4149" if nm == "Thin" and self.theme=="dark" else p["border"]), sticky="nswe")
                s.element_create(bar, "image", skin(bar, col), sticky="nswe")
            s.layout(f"{nm}.Horizontal.TProgressbar", [(trough, {"sticky": "nswe", "children": [
                (bar, {"side": "left", "sticky": "ns"})]})])

        s.configure("Vertical.TScrollbar", background=p["edge"], troughcolor=p["bg"], bordercolor=p["bg"],
                    lightcolor=p["edge"], darkcolor=p["edge"], arrowcolor=p["text"], gripcount=0, width=8)
        s.map("Vertical.TScrollbar", background=[("active", p["muted"])])
        for variant, trough_color, thumb_color in (("", p["surface"], p["edge"]), ("Paper.", PAPER, "#84898D")):
            prefix = self.theme + "." + variant + "Scroll."
            if prefix + "thumb" not in s.element_names():
                for key, fill in (("trough", trough_color), ("thumb", thumb_color)):
                    image = tk.PhotoImage(width=12, height=16)
                    image.put(trough_color, to=(0, 0, 12, 16))
                    if key == "thumb":
                        image.put(fill, to=(4, 2, 9, 14))
                        image.put(fill, to=(5, 1, 8, 15))
                    self._skins[prefix + key] = image
                    s.element_create(prefix + key, "image", image, border=4, sticky="nswe")
                for key, sign in (("uparrow", -1), ("downarrow", 1)):
                    image = tk.PhotoImage(width=12, height=12)
                    image.put(trough_color, to=(0,0,12,12))
                    for n in range(4):
                        y = 5 + sign * (2-n)
                        image.put(thumb_color, to=(5-n,y,7-n,y+2))
                        image.put(thumb_color, to=(5+n,y,7+n,y+2))
                    self._skins[prefix + key] = image
                    s.element_create(prefix + key, "image", image)
            s.layout(variant + "Vertical.TScrollbar", [(prefix+"trough", {"sticky":"ns", "children":[
                (prefix+"uparrow", {"side":"top"}), (prefix+"downarrow", {"side":"bottom"}),
                (prefix+"thumb", {"sticky":"nswe"})]})])


    # ---- layout -----------------------------------------------------------
    def _build_menu(self):
        menubar = tk.Menu(self)
        m_file = tk.Menu(menubar, tearoff=0)
        m_file.add_command(label="Export report…", command=self.export_report, accelerator="Ctrl+E")
        m_file.add_command(label="Open reports folder / Berichtordner öffnen", command=self.open_reports_folder)
        m_file.add_command(label="New session / Neue Sitzung", command=self.new_session)
        m_file.add_separator()
        m_file.add_command(label="Quit", command=self._on_close)
        menubar.add_cascade(label="File", menu=m_file)
        m_lang = tk.Menu(menubar, tearoff=0)
        m_lang.add_command(label="Deutsch", command=lambda: self.set_lang("de"))
        m_lang.add_command(label="English", command=lambda: self.set_lang("en"))
        menubar.add_cascade(label="Language", menu=m_lang)
        m_view = tk.Menu(menubar, tearoff=0)
        m_view.add_command(label="Dark / Light theme", command=self.toggle_theme, accelerator="Ctrl+T")
        menubar.add_cascade(label="View", menu=m_view)
        m_cam = tk.Menu(menubar, tearoff=0)
        m_cam.add_command(label="Flame monitoring on/off  |  Flammenüberwachung an/aus", command=self.camera_toggle,
                          accelerator="F5")
        m_cam.add_command(label="Camera / Phone settings…  |  Kamera / Handy Einstellungen…", command=self.open_settings)
        menubar.add_cascade(label="Camera / Phone", menu=m_cam)
        m_help = tk.Menu(menubar, tearoff=0)
        m_help.add_command(label="Shortcuts / Tastenkürzel", command=self.show_help, accelerator="F1")
        menubar.add_cascade(label="Help", menu=m_help)
        self.config(menu=menubar)

    def _build_layout(self):
        p, F = self.pal, self.F
        self._build_menu()
        root = tk.Frame(self, bg=p["bg"])
        root.pack(fill="both", expand=True)
        self.sidebar = tk.Frame(root, bg=p["rail"], width=self.px(312))
        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)
        self.sidebar.grid(row=0, column=0, sticky="ns")
        self.sidebar.pack_propagate(False)
        brand=tk.Frame(self.sidebar,bg=p["rail"])
        brand.pack(fill="x",padx=16,pady=(20,12))
        top=tk.Frame(brand,bg=p["rail"])
        top.pack(fill="x")
        self._brand=self._mark(self.px(42))
        if self._brand:
            self.iconphoto(False,self._brand,self._mark(16),self._mark(32))
            tk.Label(top,image=self._brand,bg=p["rail"],bd=0).pack(side="left",padx=(0,8))
        tk.Label(top,text="PTI / CTI",font=F["brand"],bg=p["rail"],fg=p["text"]).pack(side="left")
        tk.Label(brand,text="Tracking Test · SOP M 2855",bg=p["rail"],fg=p["muted"],font=F["small"]).pack(anchor="w",pady=(4,16))
        right=tk.Frame(brand,bg=p["rail"])
        right.pack(fill="x")
        self.btn_de = ttk.Button(right, text="DE", style="Seg.TButton", command=lambda: self.set_lang("de"), width=3)
        self.btn_en = ttk.Button(right, text="EN", style="Seg.TButton", command=lambda: self.set_lang("en"), width=3)
        self.btn_de.pack(side="left")
        self.btn_en.pack(side="left", padx=(2, 10))
        self.btn_theme = ttk.Button(right, style="Icon.TButton", command=self.toggle_theme, width=3)
        self.btn_theme.pack(side="right")

        cam = tk.Frame(self.sidebar, bg=p["rail"], highlightthickness=0, highlightbackground=p["border"])
        cam.pack(side="bottom", fill="x", padx=4, pady=(4, 8))
        tk.Frame(cam, bg=p["border"], height=1).pack(fill="x", padx=12)
        ch = tk.Frame(cam, bg=p["rail"])
        ch.pack(fill="x", padx=12, pady=(10, 4))
        lens = tk.Canvas(ch, width=self.px(20), height=self.px(16), bg=p["rail"], highlightthickness=0)
        lens.pack(side="left", padx=(0, 8))
        lens.create_rectangle(self.px(1), self.px(3), self.px(13), self.px(13), outline=p["link"], width=self.px(2))
        lens.create_line(*(self.px(v) for v in (13, 7, 18, 4, 18, 12, 13, 9)), fill=p["link"], width=self.px(2))
        self.lbl_cam_title = tk.Label(ch, text="Camera", font=F["bold"], bg=p["rail"], fg=p["text"])
        self.lbl_cam_title.pack(side="left")
        self.cam_label = tk.Label(cam, text="—", bg=p["rail"], fg=p["muted"],font=F["small"])
        self.cam_label.pack(fill="x", padx=4)
        self.cam_status = tk.Label(ch, text="", wraplength=self.px(148), justify="right", anchor="e",
                                   bg=p["rail"], fg=p["muted"], font=F["small"])
        self.cam_status.pack(side="right", fill="x", expand=True, padx=(8, 0))
        self.cam_status.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(120, e.width - 8)))
        self.btn_cam = ttk.Button(cam, style="Ghost.TButton", command=self.camera_toggle)
        self.btn_cam.pack(fill="x", padx=12, pady=(8, 12))


        self.rail = ScrollArea(self.sidebar, p["rail"])
        self.rail.pack(fill="both",expand=True,pady=(8,0),padx=(8,0))
        self.rail.canvas.configure(yscrollincrement=1)
        self.steps_frame = self.rail.inner

        main = tk.Frame(root, bg=p["bg"])
        main.grid(row=0, column=1, sticky="nsew")
        self.alarm_slot = tk.Frame(main, bg=p["bg"])
        self.alarm_slot.pack(fill="x")
        self.alarm_bar = tk.Frame(self.alarm_slot, bg="#A71529")
        tk.Label(self.alarm_bar, text="🔥", bg="#A71529", fg="white", font=(F["base"][0], 20)).pack(side="left", padx=(14, 4))
        self.alarm_lbl = tk.Label(self.alarm_bar, bg="#A71529", fg="white", font=F["bold"], justify="left",
                                  anchor="w", wraplength=700)
        self.alarm_lbl.pack(side="left", fill="x", expand=True, padx=8, pady=10)
        self.btn_ack = ttk.Button(self.alarm_bar, style="Ghost.TButton", command=self.ack_alarm)
        self.btn_ack.pack(side="right", padx=12, before=self.alarm_lbl)
        self.alarm_lbl.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(120, e.width - 8)))


        footer = tk.Frame(main, bg=p["surface"])
        footer.pack(side="bottom", fill="x")
        tk.Frame(footer, height=1, bg=p["border"]).pack(fill="x")
        bar = tk.Frame(footer, bg=p["surface"])
        bar.pack(fill="x", padx=24, pady=12)
        self.btn_back = ttk.Button(bar, style="Ghost.TButton", command=self.go_back)
        self.btn_back.pack(side="left")
        self.btn_next = ttk.Button(bar, style="Accent.TButton", command=self.go_next)
        self.btn_next.pack(side="right")
        self.lbl_hint = tk.Label(bar, text="", bg=p["surface"], fg=p["muted"], font=F["base"], anchor="e", justify="right")
        self.lbl_hint.pack(side="right", fill="x", expand=True, padx=16)
        self.lbl_hint.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(80, e.width - 8)))


        self._stage_header(main)
        self.dock = tk.Frame(main,width=self.px(336),bg=p["bg"])
        self.dock.pack(side="right", fill="y")
        self.dock.pack_propagate(False)
        self.book = ScrollArea(self.dock, p["bg"])
        self.book.pack(fill="both", expand=True)
        self.scroll = ScrollArea(main, p["bg"], on_width=self._on_content_width)
        self.scroll.pack(fill="both", expand=True)
        self.content = tk.Frame(self.scroll.inner, bg=p["bg"])
        self.content.pack(fill="x", padx=(20, 8), pady=(0, 0))
        self._wide = True

        def arrange(event):
            width = event.width
            self.sidebar.configure(width=max(296, min(self.px(284), max(self.px(228), int(width * .212)))))
            self.dock.configure(width=min(self.px(344),max(self.px(232),int(width*.238))))
            height = max(self.px(108),min(self.px(148),round(event.height*.17)))
            self.banner.configure(height=height)
            wide = width >= max(1072,self.px(916))
            if self._wide != wide:
                self._wide = wide
                if wide:
                    self.dock.pack(side="right", fill="y", before=self.scroll)
                else:
                    self.dock.pack_forget()
                if hasattr(self, "_add_norm_card") and self.content.winfo_children():
                    self._add_norm_card()

        root.bind("<Configure>", arrange)

    def _button_transition(self, event):
        widget = event.widget
        name = str(widget.cget("style"))
        base = name.split(".",1)[1] if name.startswith("Fade") else name
        if self.theme + ".Fade1." + base not in self._skins:
            return
        if getattr(widget, "_fade", None):
            self.after_cancel(widget._fade)
        first = getattr(widget,"_shade",0)
        last = 6 if event.type == tk.EventType.Enter else 0
        start = time.monotonic()
        def paint():
            widget._fade = None
            if not widget.winfo_exists() or str(widget.cget("style")) not in (base, f"Fade{getattr(widget,'_shade',0)}."+base):
                return
            t = min(1,(time.monotonic()-start)/.12)
            n = round(last+(first-last)*(1-t)**2)
            widget._shade = n
            widget.configure(style=f"Fade{n}."+base if n else base)
            if t<1:
                widget._fade = self.after(16,paint)
        paint()

    def _bind_keys(self):
        self.bind_class("TButton","<Enter>",self._button_transition,add="+")
        self.bind_class("TButton","<Leave>",self._button_transition,add="+")
        self.bind_all("<Control-Return>", lambda e: self._shortcut_next())
        self.bind_all("<Alt-Left>", lambda e: self.go_back())
        self.bind_all("<F5>", lambda e: self.camera_toggle())
        self.bind_all("<F1>", lambda e: self.show_help())
        self.bind_all("<Control-t>", lambda e: self.toggle_theme())
        self.bind_all("<Control-l>", lambda e: self.set_lang("en" if self.lang == "de" else "de"))
        self.bind_all("<Control-e>", lambda e: self.export_report())
        self.bind_all("<MouseWheel>", self._on_wheel)
        self.bind_all("<Button-4>", self._on_wheel)
        self.bind_all("<Button-5>", self._on_wheel)

    def _on_wheel(self, e):
        try:
            w = self.winfo_containing(e.x_root, e.y_root)
        except Exception:
            return
        if w is None or isinstance(w, tk.Text):
            return
        cur = w
        while cur is not None and not isinstance(cur, ScrollArea):
            cur = getattr(cur, "master", None)
        if cur is None:
            return
        canvas = cur.canvas
        if getattr(e, "num", None) == 4:
            step = -1
        elif getattr(e, "num", None) == 5:
            step = 1
        elif sys.platform == "darwin":
            step = -1 if e.delta > 0 else 1
        else:
            step = -1 if e.delta > 0 else 1
        canvas.yview_scroll(step * (48 if cur is self.rail else 3), "units")

    def _on_content_width(self, w):
        self._content_w = max(160, w - 28)
        self._wrap_list = [(l, o) for l, o in self._wrap_list if l.winfo_exists()]
        for lbl, off in self._wrap_list:
            lbl.config(wraplength=max(120, self._content_w - off))

    def _shortcut_next(self):
        if str(self.btn_next["state"]) == "disabled":
            self.toast(self.lbl_hint.cget("text") or self.tr("Noch nicht möglich.", "Not possible yet."), "warn")
        else:
            self.go_next()

    def _update_chrome(self):
        self.btn_back.config(text=self.tr("◀ Zurück", "◀ Back"))
        self.lbl_cam_title.config(text=self.tr("Kamera", "Camera"))
        self.btn_ack.config(text=self.tr("Quittieren", "Acknowledge"))
        self.btn_de.config(style="SegOn.TButton" if self.lang == "de" else "Seg.TButton")
        self.btn_en.config(style="SegOn.TButton" if self.lang == "en" else "Seg.TButton")
        self.btn_theme.config(text="☀" if self.theme == "dark" else "☾")

    # ---- card helpers -----------------------------------------------------
    def _panel(self, parent, fill):
        shell = tk.Frame(parent, bg=parent.cget("bg"))
        canvas = tk.Canvas(shell, highlightthickness=0, bg=parent.cget("bg"))
        canvas.place(relwidth=1, relheight=1)

        def corners(event):
            w, h = event.width, event.height
            radius = min(RADIUS, w // 2, h // 2)
            canvas.delete("all")
            key = ("corners",fill,radius)
            if radius and key not in self._skins:
                def paint(draw,k):
                    d = radius*2*k
                    draw.ellipse((0,0,d-1,d-1),fill=fill)
                self._skins[key] = self._aa(radius*2,radius*2,paint)
            for x in (0, w - 2 * radius):
                for y in (0, h - 2 * radius):
                    if self._skins.get(key):
                        canvas.create_image(x,y,image=self._skins[key],anchor="nw")
                    else:
                        canvas.create_oval(x, y, x + 2 * radius, y + 2 * radius, fill=fill, outline="")
            canvas.create_rectangle(radius, 0, w - radius, h, fill=fill, outline="")
            canvas.create_rectangle(0, radius, w, h - radius, fill=fill, outline="")

        canvas.bind("<Configure>", corners)
        return shell

    def _section_icon(self, parent, kind):
        p = self.pal
        paths = {
            "reference": [(3, 4, 9, 4, 12, 6, 15, 4, 21, 4, 21, 18, 15, 18, 12, 20, 9, 18, 3, 18, 3, 4), (12, 6, 12, 20)],
            "checks": [(3, 6, 5, 8, 9, 3), (12, 6, 21, 6), (3, 16, 5, 18, 9, 13), (12, 16, 21, 16)],
            "form": [(3, 7, 7, 7), (13, 7, 21, 7), (3, 17, 11, 17), (17, 17, 21, 17),
                     (7, 4, 13, 4, 13, 10, 7, 10, 7, 4), (11, 14, 17, 14, 17, 20, 11, 20, 11, 14)],
            "sheet": [(5, 3, 15, 3, 20, 8, 20, 21, 5, 21, 5, 3), (9, 12, 16, 12), (9, 16, 14, 16)],
            "timer": [(9, 2, 15, 2), (12, 9, 12, 14, 15, 16)],
            "series": [(3, 8, 12, 3, 21, 8, 12, 13, 3, 8), (3, 13, 12, 18, 21, 13), (3, 17, 12, 22, 21, 17)]
        }
        icon = tk.Canvas(parent, width=self.px(24), height=self.px(24), highlightthickness=0, bg=parent.cget("bg"))
        icon.pack(side="left", padx=(0, 8))
        for path in paths[kind]:
            icon.create_line(*(self.px(v) for v in path), width=self.px(2), fill=p["link"], joinstyle="round", capstyle="round")
        if kind == "timer":
            icon.create_oval(*(self.px(v) for v in (4, 5, 20, 21)), outline=p["link"], width=self.px(2))

    def _card(self, title=None, pady=(0, 12), icon="sheet"):
        p, F = self.pal, self.F
        c = self._panel(self.content, p["surface"])
        c.pack(fill="x", pady=pady)
        body = tk.Frame(c, bg=p["surface"])
        body.pack(fill="x",padx=20,pady=16)
        body.hdr = None
        if title:
            hdr = tk.Frame(body, bg=p["surface"])
            hdr.pack(fill="x", pady=(0, 12))
            self._section_icon(hdr, icon)
            label = tk.Label(hdr, text=title, font=F["section"], fg=p["text"], bg=p["surface"], justify="left")
            label.pack(side="left")
            label.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(100, e.width - 4)))
            body.hdr = hdr
        return body

    def _stage_header(self, main):
        F = self.F
        self.banner = tk.Canvas(main, height=self.px(136), bg=self.pal["bg"], highlightthickness=0)
        self.banner.pack(fill="x", padx=20, pady=(16,16))
        self._reel_job = None
        self._scene = None
        self._header_image = None
        self.lbl_progress = tk.Label(self.banner, bg=self.pal["bg"], fg=self.pal["muted"], font=F["index"], padx=0)
        self.lbl_sop = tk.Label(self.banner, bg=self.pal["bg"], fg=self.pal["link"], font=F["index"])
        self.lbl_title = tk.Label(self.banner, bg=self.pal["bg"], fg=self.pal["text"], font=F["h1"], justify="left", anchor="w")
        self.track = tk.Frame(self.banner, bg=self.pal["bg"], height=self.px(5))
        self.progress = ttk.Progressbar(self.track, maximum=len(STEPS), style="Thin.Horizontal.TProgressbar")
        self.progress.place(relwidth=1,relheight=1)
        for n in range(1,len(STEPS)):
            tk.Frame(self.track, bg=self.pal["bg"],width=3).place(relx=n/len(STEPS),relheight=1)
        self.banner.bind("<Configure>", self._fit_stage)
        def stop_motion(event):
            if self._reel_job:
                self.after_cancel(self._reel_job)
                self._reel_job = None
        self.banner.bind("<Destroy>", stop_motion)

    def _fit_stage(self, event=None):
        cv = self.banner
        if not cv.winfo_exists():
            return
        w,h = cv.winfo_width(),cv.winfo_height()
        if w<60 or not self._scene:
            return
        cv.delete("all")
        art = int(min(w*.42, h*11/6))
        x = w-art//2
        u = min(self._scale,w/820,h/148)
        pad = 4
        room = max(180,w-art-2*pad)
        title=self._scene[1]
        size=max(15,int(min(38*u,h*.252)))
        while True:
            font=tkfont.Font(self,family=self.F["base"][0],size=-size,weight="bold")
            if size<=15 or font.measure(title)<room-8 or (font.measure(title)<room*1.46 and font.metrics("linespace")*2<h*.43):
                break
            size-=1
        self.lbl_progress.place(x=pad,rely=.16,anchor="w")
        dx=pad+self.lbl_progress.winfo_reqwidth()+16
        cv.create_line(dx,h*.10,dx,h*.22,fill=self.pal["edge"])
        self.lbl_sop.place(x=dx+16,rely=.16,anchor="w")
        self.lbl_title.configure(text=title,wraplength=room-6,font=(self.F["base"][0],-size,"bold"))
        self.lbl_title.place(x=pad-2,rely=.51,anchor="w",width=min(room,font.measure(title)+10))
        self.track.place(x=pad,rely=.86,width=min(room-8, max(160,int(w*.52))))
        self._art_width=art
        self._art_item=cv.create_image(x,h//2)
        self._display_frame()

    def _display_frame(self):
        if self._reel_job:
            self.after_cancel(self._reel_job)
            self._reel_job=None
        if not self._scene or not self.banner.winfo_exists():
            return
        step,_,start=self._scene
        if start is None:
            start=time.monotonic()
            self._scene=(step,self._scene[1],start)
        elapsed=max(0,time.monotonic()-start)
        frame=min(23,int(elapsed*30))
        try:
            if not HAVE_PIL:
                raise OSError
            if not getattr(self, "_equipment", None):
                self._equipment = zipfile.ZipFile(ASSETS/"instruments.frames")
                self.bind("<Destroy>", lambda event: self._equipment.close() if event.widget is self else None, add="+")
            self._header_image=self._motion_image(self._equipment,step*24+frame,self._art_width)
            self.banner.itemconfigure(self._art_item,image=self._header_image)
        except (OSError,ValueError,KeyError,zipfile.BadZipFile):
            self.banner.itemconfigure(self._art_item,image=self._brand or "")
            return
        if frame<23:
            delay=max(1,round(1000*((frame+1)/30-(time.monotonic()-start))))
            self._reel_job=self.after(delay,self._display_frame)

    def _instructions(self, step, title):
        p,F=self.pal,self.F
        self.lbl_sop.configure(text=f"SOP {step['sop']}")
        start=None if self._scene is None or self._scene[0]!=self.idx else self._scene[2]
        self._scene=(self.idx,title,start)
        self.after_idle(self._fit_stage)
        intro=self._card(self.tr("Anleitung","Instructions"),icon="reference")
        self._wlabel(intro,self.t(step["text"]),font=F["base"],off=48,fg=p["text"]).pack(fill="x")
        if step.get("warning"):
            self._callout(intro,self.t(step["warning"]),"fail",pady=(12,0))
        self._inline_reference=tk.Frame(self.content,bg=p["bg"])
        self._inline_reference.pack(fill="x")

    def _wlabel(self, parent, text, off=60, **kw):
        kw.setdefault("bg", parent.cget("bg"))
        kw.setdefault("fg", self.pal["text"])
        kw.setdefault("font", self.F["base"])
        lbl = tk.Label(parent, text=text, justify="left", anchor="w",
                       wraplength=max(200, self._content_w - off), **kw)
        self._wrap_list.append((lbl, off))
        return lbl

    def _callout(self, parent, text, kind, pady=(0, 0)):
        p, F = self.pal, self.F
        box = tk.Frame(parent, bg=p[kind + "_bg"])
        box.pack(fill="x", pady=pady)
        tk.Frame(box, bg=p[kind], width=4).pack(side="left", fill="y")
        self._wlabel(box, text, off=64, bg=p[kind + "_bg"], fg=p[kind], font=F["bold"],
                     padx=14, pady=10).pack(side="left", fill="x", expand=True)

    # ---- sidebar ----------------------------------------------------------
    def _reachable(self):
        return max([i for i, s in enumerate(STEPS) if self.step_state(s["id"])["done"]] + [-1]) + 1

    def _build_steps(self):
        p, F = self.pal, self.F
        for w in self.steps_frame.winfo_children():
            w.destroy()
        self._row_timer = {}
        reachable = self._reachable()
        for i, s in enumerate(STEPS):
            done = self.step_state(s["id"])["done"]
            sel = i == self.idx
            locked = i > reachable
            bg = p["sel"] if sel else p["rail"]
            row = tk.Frame(self.steps_frame, bg=bg, cursor="arrow" if locked else "hand2")
            row.pack(fill="x",pady=2)
            if sel:
                row.bind("<Configure>", self._reveal_step)
            stripe = tk.Frame(row, width=4, bg=bg)
            stripe.pack(side="left", fill="y")
            if sel:
                self._round_selection(row, p["rail"], bg)
            d = max(34,self.px(28))
            cv = tk.Canvas(row, width=d, height=d + 2, bg=bg, highlightthickness=0)
            cv.pack(side="left", padx=(6, 8), fill="y")
            cv.bind("<Configure>", lambda e, n=i, active=sel, checked=done: self._marker(e, n, active, checked))
            fg = p["muted"] if locked and not sel else p["text"]
            index = tk.Label(row, text=f"{i+1:02}", font=F["index"], fg=p["link"] if sel else p["muted"], bg=bg)
            index.pack(side="right",padx=(4,8))
            tl = tk.Label(row, text="", bg=bg, fg=p["link"], font=F["smallb"])
            tl.pack(side="right")
            lbl = tk.Label(row, text=self.t(s["title"]), bg=bg, fg=fg, font=F["smallb"] if sel else F["small"],
                           anchor="w", justify="left", wraplength=self.px(224))
            lbl.pack(side="left", fill="x", expand=True, pady=4)
            def wrap_title(event, title=self.t(s["title"])):
                width = max(80,event.width-8)
                if "-" in title and " " not in title:
                    font = tkfont.Font(self,font=event.widget.cget("font"))
                    if font.measure(title)>width:
                        left, right = title.rsplit("-",1)
                        if font.measure(left+"-")>width:
                            left,right = title.split("-",1)
                        title = left+"-\n"+right
                event.widget.configure(text=title,wraplength=width)
            lbl.bind("<Configure>", wrap_title)
            self._row_timer[s["id"]] = tl
            parts = row, cv, lbl, tl, stripe, index
            for widget in parts:
                if locked:
                    widget.bind("<Button-1>", lambda e: self.toast(
                        self.tr("Bitte zuerst die vorherigen Schritte abschließen.",
                                "Please complete the previous steps first."), "warn"))
                else:
                    widget.bind("<Button-1>", lambda e, i=i: self.goto_step(i))
                    if not sel:
                        widget.bind("<Enter>", lambda e, parts=parts: self._hover(parts, self.pal["sel"]))
                        widget.bind("<Leave>", lambda e, parts=parts: self._hover(parts, self.pal["rail"]))

    def _round_selection(self, row, outside, fill):
        size = self.px(10)
        for x in (0,1):
            for y in (0,1):
                edge = tk.Canvas(row,width=size,height=size,bg=outside,highlightthickness=0)
                edge.place(relx=x,rely=y,anchor=("s" if y else "n")+("e" if x else "w"))
                edge.create_oval(-size*x,-size*y,2*size-size*x,2*size-size*y,outline="",fill=fill)
                edge.bind("<Button-1>",lambda e:row.event_generate("<Button-1>"))

    def _marker(self, event, i, active, checked):
        cv, p = event.widget, self.pal
        cv.delete("all")
        x,y = event.width//2, event.height//2
        key = ("step",self.theme,i,active,checked)
        if key not in self._skins:
            def paint(dr,k):
                u = self._scale*k*.875
                color = p["ok"] if checked else (p["link"] if active else p["muted"])
                def path(*coords):
                    dr.line([(u*(a+4),u*(b+4)) for a,b in zip(coords[::2],coords[1::2])],
                            fill=color,width=round(1.8*u),joint="curve")
                def ring(a,b,r):
                    dr.ellipse([(4+a-r)*u,(4+b-r)*u,(4+a+r)*u,(4+b+r)*u],outline=color,width=round(1.8*u))
                if checked:
                    dr.rounded_rectangle([0,0,32*u-1,32*u-1],radius=9*u,fill=p["ok_bg"] if checked else p["surface"])
                if checked:
                    path(4,12,10,18,20,6)
                elif i == 0:
                    path(8,4,4,4,4,21,20,21,20,4,16,4)
                    path(8,2,16,2,16,7,8,7,8,2)
                    path(8,12,16,12)
                    path(8,16,14,16)
                elif i == 1:
                    path(2,7,12,2,22,7,12,12,2,7)
                    path(2,12,12,17,22,12)
                    path(2,17,12,22,22,17)
                elif i == 2:
                    path(2,6,5,3,11,12,10,17,2,6)
                    path(22,6,19,3,13,12,14,17,22,6)
                    path(4,21,20,21)
                elif i == 3:
                    path(6,3,18,3)
                    path(8,3,8,8,12,11,16,8,16,3)
                    path(12,13,9,17,9,20,12,22,15,20,15,17,12,13)
                elif i == 4:
                    path(7,2,17,2)
                    path(9,2,9,10,3,20,21,20,15,10,15,2)
                    path(7,14,17,14)
                elif i == 5:
                    path(4,2,4,22,12,22,12,2,4,2)
                    for j in range(6,21,4):path(4,j,8,j)
                    path(15,6,18,3,21,6)
                    path(18,3,18,21)
                    path(15,18,18,21,21,18)
                elif i == 6:
                    ring(12,5,3)
                    path(6,9,18,9,21,21,3,21,6,9)
                    path(10,14,14,14)
                elif i == 7:
                    for a,b in [(5,19),(9,15)]:path(a,a,a,b,b,b,b,a,a,a)
                    for j in [8,12,16]:
                        path(j,2,j,5);path(j,19,j,22);path(2,j,5,j);path(19,j,22,j)
                elif i == 8:
                    path(14,1,4,14,11,14,10,23,20,10,13,10,14,1)
                elif i == 9:
                    path(1,12,6,12,10,3,15,21,18,12,23,12)
                elif i == 10:
                    ring(12,13,9)
                    path(9,1,15,1);path(12,7,12,13,16,15)
                elif i == 11:
                    ring(12,12,10)
                    path(10,7,17,12,10,17,10,7)
                else:
                    path(5,2,15,2,20,7,20,22,5,22,5,2)
                    path(9,17,9,13);path(12,17,12,9);path(15,17,15,11)
            self._skins[key] = self._aa(self.px(28),self.px(28),paint)
        if self._skins[key]:
            cv.create_image(x,y,image=self._skins[key])
        else:
            cv.create_text(x,y,text="✓" if checked else f"{i+1:02}",font=self.F["index"],fill=p["link"])

    def _reveal_step(self, event):
        row = event.widget
        canvas = self.steps_frame.master
        top = canvas.canvasy(0)
        height = canvas.winfo_height()
        if event.y < top or event.y + event.height > top + height:
            offset = event.y - max(0, height - event.height) // 2
            canvas.yview_moveto(max(0, offset) / max(1, self.steps_frame.winfo_reqheight()))

    def _hover(self, parts, color):
        row = parts[0]
        if getattr(row, "_fade", None):
            self.after_cancel(row._fade)
        origin = row.cget("bg")
        start = time.monotonic()
        def paint():
            row._fade = None
            if not row.winfo_exists():
                return
            t = min(1, (time.monotonic()-start)/.13)
            tint = blend(origin,color,1-(1-t)**3)
            for widget in parts:
                widget.configure(bg=tint)
            if t<1:
                row._fade = self.after(16,paint)
        paint()

    def goto_step(self, i):
        if i <= self._reachable() and i != self.idx:
            self.idx = i
            self.render()

    # ---- actions ----------------------------------------------------------
    def set_lang(self, lang):
        self.lang = lang
        self.cfg["language"] = lang
        save_config(self.cfg)
        self.render()

    def toggle_theme(self):
        self.theme = "light" if self.theme == "dark" else "dark"
        self.cfg["theme"] = self.theme
        save_config(self.cfg)
        self.pal = PALETTES[self.theme]
        for w in list(self.winfo_children()):
            w.destroy()
        self._toast = None
        self._cam_img = None
        self._last_png = None
        self._apply_style()
        self._build_layout()
        self.render()
        if self.alarm:
            self._show_alarm()

    def new_session(self):
        if messagebox.askyesno("Reset", "Start a new session? Current data stays in the autosave file."):
            self.save_autosave()
            self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.state = {"started": datetime.now().isoformat(timespec="seconds"), "steps": {}, "results": []}
            self._timers = {}
            self.idx = 0
            self.render()

    def go_back(self):
        if self.idx > 0:
            self.idx -= 1
            self.render()

    def go_next(self):
        step = STEPS[self.idx]
        st = self.step_state(step["id"])
        if step.get("final"):
            self.export_report()
            return
        if step.get("repeat"):
            n = self._spec_n()
            if not (st["done"] and len(self.state["results"]) >= n):
                self.save_specimen_result(step)
                self._timers.pop(step["id"], None)
                if len(self.state["results"]) < n:
                    last = self.state["results"][-1]
                    st["checks"], st["fields"], st["done"] = [], {}, False   # next specimen
                    self.save_autosave()
                    self.toast(self.tr(f"Probe {last['specimen']} gespeichert: {last['result']}",
                                       f"Specimen {last['specimen']} saved: {last['result']}"), "ok")
                    self.render()
                    return
        st["done"] = True
        st["completed"] = datetime.now().isoformat(timespec="seconds")
        self.save_autosave()
        if self.idx < len(STEPS) - 1:
            self.idx += 1
        self.render()

    def save_specimen_result(self, step):
        f = self.step_fields(step["id"])
        self.state["results"].append({
            "specimen": len(self.state["results"]) + 1,
            "result": f.get("result"),
            "drops_done": f.get("drops_done"),
            "notes": f.get("notes", ""),
            "time": datetime.now().isoformat(timespec="seconds"),
        })

    # ---- autosave / resume ---------------------------------------------------
    def save_autosave(self):
        try:
            self.state["idx"] = self.idx
            REPORT_DIR.mkdir(exist_ok=True)
            tmp = REPORT_DIR / f"session_{self.session_id}.json.tmp"
            tmp.write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, REPORT_DIR / f"session_{self.session_id}.json")   # atomic: no half-written file
        except OSError:
            pass

    def _schedule_save(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(800, self._do_scheduled_save)

    def _do_scheduled_save(self):
        self._save_job = None
        self.save_autosave()

    def _offer_resume(self):
        try:
            files = sorted(REPORT_DIR.glob("session_*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
            if not files:
                return
            f = files[0]
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("finished") or time.time() - f.stat().st_mtime > 48 * 3600:
                return
            if not any(s.get("done") for s in data.get("steps", {}).values()):
                return
            if any(s.get("done") for s in self.state["steps"].values()):
                return
        except (OSError, ValueError, AttributeError):
            return
        meta = (data.get("steps", {}).get("meta") or {}).get("fields", {})
        info = f"{meta.get('sample_id', '-')} / {meta.get('material', '-')}   ({data.get('started', '')})"
        if not messagebox.askyesno(self.tr("Sitzung fortsetzen?", "Resume session?"),
                                   self.tr("Eine nicht abgeschlossene Prüfung wurde gefunden:\n\n",
                                           "An unfinished test was found:\n\n") + info + "\n\n"
                                   + self.tr("Jetzt fortsetzen?", "Resume it now?")):
            return
        data.setdefault("steps", {})
        data.setdefault("results", [])
        self.state = data
        self.session_id = f.stem[len("session_"):]
        idx = data.get("idx")
        if not isinstance(idx, int) or not 0 <= idx < len(STEPS):
            idx = min(self._reachable(), len(STEPS) - 1)
        self.idx = min(idx, self._reachable())
        self.render()
        self.toast(self.tr("Sitzung wiederhergestellt.", "Session restored."), "ok")

    # ---- toast --------------------------------------------------------------
    def toast(self, text, kind="info", ms=3800):
        p, F = self.pal, self.F
        col = {"info": p["accent"], "ok": p["ok"], "warn": p["warn"], "fail": p["fail"]}.get(kind, p["accent"])
        if self._toast is not None:
            try:
                self._toast.destroy()
            except tk.TclError:
                pass
        if self._toast_job:
            self.after_cancel(self._toast_job)
        box = tk.Frame(self, bg=p["surface2"], highlightthickness=1, highlightbackground=p["border"])
        tk.Frame(box, bg=col, width=5).pack(side="left", fill="y")
        tk.Label(box, text=text, bg=p["surface2"], fg=p["text"], font=F["bold"], wraplength=420,
                 justify="left", padx=14, pady=12).pack(side="left")
        box.place(relx=1.0, rely=1.0, x=-28, y=-28, anchor="se")
        box.lift()
        self._toast = box

        def hide():
            try:
                box.destroy()
            except tk.TclError:
                pass
            if self._toast is box:
                self._toast = None
        self._toast_job = self.after(ms, hide)

    # ---- rendering --------------------------------------------------------
    def render(self):
        self._rendering = True
        p, F = self.pal, self.F
        step = STEPS[self.idx]
        st = self.step_state(step["id"])
        if step.get("repeat") and st["done"] and len(self.state["results"]) < self._spec_n():
            st.update(checks=[], fields={}, done=False)      # more specimens were added later

        self._update_chrome()
        self._build_steps()
        self.progress["value"] = sum(self.step_state(s["id"])["done"] for s in STEPS)

        title = self.t(step["title"])
        if step.get("repeat"):
            shown = min(len(self.state["results"]) + 1, self._spec_n())
            title += f"  –  {self.tr('Probe', 'Specimen')} {shown}/{self._spec_n()}"
        self.lbl_progress.config(text=self.tr(f"Schritt {self.idx + 1} von {len(STEPS)}",
                                              f"Step {self.idx + 1} of {len(STEPS)}"))

        for w in self.content.winfo_children():
            w.destroy()
        self._wrap_list, self._vars_checks, self._vars_fields = [], [], {}
        self._entries, self._check_lbls, self._fb_sig = {}, [], None
        self._gauges = {}
        self.ring = None
        self.lbl_timer = None

        # --- instructions
        self._instructions(step, title)

        if step.get("repeat"):
            self._build_spec_strip()

        # --- checklist
        if step.get("checks"):
            saved_checks = st["checks"] or [False] * len(step["checks"])
            body = self._card(self.tr("Checkliste", "Checklist"), icon="checks")
            self.lbl_count = tk.Label(body.hdr, text="", font=F["smallb"], bg=p["surface"], fg=p["link"])
            self.lbl_count.pack(side="right")
            link = tk.Label(body.hdr, text=self.tr("Alle abhaken", "Tick all"), font=F["small"], bg=p["surface"],
                            fg=p["link"], cursor="hand2")
            link.pack(side="right", padx=14)
            link.bind("<Button-1>", lambda e: self._tick_all())
            for i, c in enumerate(step["checks"]):
                var = tk.BooleanVar(value=saved_checks[i] if i < len(saved_checks) else False)
                var.trace_add("write", lambda *_: self.on_change())
                self._vars_checks.append(var)
                row = tk.Frame(body, bg=p["surface"])
                row.pack(fill="x", pady=8)
                ttk.Checkbutton(row, variable=var, style="Card.TCheckbutton").pack(side="left", anchor="n")
                lbl = self._wlabel(row, self.t(c), off=84, cursor="hand2")
                lbl.pack(side="left", fill="x", expand=True)
                lbl.bind("<Button-1>", lambda e, v=var: v.set(not v.get()))
                self._check_lbls.append(lbl)

        # --- timer
        if step.get("timer"):
            self._build_timer_card(step)

        # --- fields
        if step.get("fields"):
            body = self._card(self.tr("Eingaben & Messwerte", "Inputs & measurements"), icon="form")
            form = tk.Frame(body, bg=p["surface"])
            form.pack(anchor="w", fill="x")
            cells = []
            two_up = not step.get("repeat")
            paired_width = self.px(470 if any(f.get("kind") == "combo" for f in step["fields"]) else 442)

            def arrange_fields(event):
                count = 2 if two_up and event.width >= paired_width else 1
                if getattr(form, "columns", None) == count:
                    return
                form.columns = count
                for col in range(2):
                    form.columnconfigure(col, weight=int(col < count), uniform="input" if col < count else "")
                for n, widget in enumerate(cells):
                    pad = (0, 8) if not n % 2 else (8, 0)
                    widget.grid(row=n // count, column=n % count, sticky="new", padx=pad if count == 2 else 0, pady=(0, 8))

            form.bind("<Configure>", arrange_fields)
            for r, f in enumerate(step["fields"]):
                cell = tk.Frame(form, bg=p["surface"])
                cells.append(cell)
                cell.grid(row=r, column=0, sticky="ew")
                cell.columnconfigure(0, weight=1)
                caption = tk.Label(cell, text=self.t(f["label"]), bg=p["surface"], fg=p["muted"], font=F["smallb"],
                                   anchor="sw", justify="left", wraplength=self.px(184))
                caption.grid(row=0, column=0, columnspan=2, sticky="sew", pady=(0, 4))
                caption.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(80, e.width - 8)))
                cell.rowconfigure(0, weight=1)
                saved = st["fields"].get(f["key"])
                if saved is None:
                    d = f.get("default", "")
                    saved = d(self) if callable(d) else d
                var = tk.StringVar(value=saved)
                var.trace_add("write", lambda *_: self.on_change())
                self._vars_fields[f["key"]] = var
                if f.get("kind") == "combo":
                    labels = [self.t(l) for _, l in f["values"]]
                    cb = ttk.Combobox(cell, state="readonly", values=labels, width=1, font=F["base"])
                    for c, l in f["values"]:
                        if c == saved:
                            cb.set(self.t(l))
                    cb.bind("<<ComboboxSelected>>", lambda e, cb=cb, f=f, var=var: var.set(
                        next(c for c, l in f["values"] if self.t(l) == cb.get())))
                    cb.grid(row=1, column=0, sticky="ew")
                else:
                    ent = ttk.Entry(cell, textvariable=var, font=F["big"], width=1)
                    ent.grid(row=1, column=0, sticky="ew")
                    ent.bind("<Return>", self._focus_next)
                    self._entries[f["key"]] = ent
                control = cb if f.get("kind") == "combo" else ent
                for trigger in ("<FocusIn>", "<FocusOut>", "<Enter>", "<Leave>"):
                    control.bind(trigger, lambda e, c=caption: self._tint_caption(e.widget, c), add="+")
                if f.get("unit"):
                    suffix = tk.Label(cell, text=f["unit"], bg=p["surface2"], fg=p["link"], font=F["index"], padx=4, pady=2)
                    suffix.place(in_=ent, relx=1, rely=.5, x=-self.px(12), anchor="e")
                    suffix.bind("<Button-1>", lambda e, entry=ent: entry.focus_set())
                if f["key"] in GAUGES:
                    gc = tk.Canvas(cell, width=self.px(176), height=self.px(26), bg=p["surface"], highlightthickness=0)
                    gc.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
                    self._gauges[f["key"]] = gc

        # --- feedback area
        self.fb_frame = tk.Frame(self.content, bg=p["bg"])
        self.fb_frame.pack(fill="x", pady=(0, 8))

        if step.get("final"):
            self._build_summary()

        self._rendering = False
        self._camera_auto(step)
        self.on_change()
        self.scroll.canvas.yview_moveto(0)
        self.after_idle(self._focus_first)

    @staticmethod
    def _focus_next(event):
        nxt = event.widget.tk_focusNext()
        if nxt:
            nxt.focus_set()
        return "break"

    def _tint_caption(self, widget, caption):
        if not caption.winfo_exists():
            return
        if getattr(caption, "_fade", None):
            self.after_cancel(caption._fade)
        origin = caption.cget("fg")
        start = time.monotonic()
        def tick():
            caption._fade = None
            if not caption.winfo_exists() or not widget.winfo_exists():
                return
            p = self.pal
            states = widget.state()
            target = p["link"] if "focus" in states else p["text"] if "active" in states else p["muted"]
            t = min(1,(time.monotonic()-start)/.12)
            caption.configure(fg=blend(origin,target,1-(1-t)**3))
            if t < 1:
                caption._fade = self.after(16,tick)
        caption._fade = self.after_idle(tick)

    def _focus_first(self):
        try:
            for f in STEPS[self.idx].get("fields", []):
                ent = self._entries.get(f["key"])
                if ent is not None and ent.winfo_exists() and not self._vars_fields[f["key"]].get().strip():
                    ent.focus_set()
                    return
        except (tk.TclError, KeyError):
            pass

    def _tick_all(self):
        for v in self._vars_checks:
            v.set(True)

    def _build_spec_strip(self):
        p, F = self.pal, self.F
        body = self._card(self.tr("Proben dieser Serie", "Specimens of this series"), icon="series")
        row = tk.Frame(body, bg=p["surface"])
        row.pack(fill="x")
        res = self.state["results"]
        for i in range(self._spec_n()):
            if i < len(res):
                ok = res[i]["result"] == "PASS"
                text, bg, fg = f"#{i + 1}  {'✔' if ok else '✘'}", p["ok_bg" if ok else "fail_bg"], p["ok" if ok else "fail"]
            elif i == len(res):
                text, bg, fg = f"#{i + 1}  ●", p["sel"], p["link"]
            else:
                text, bg, fg = f"#{i + 1}", p["surface2"], p["muted"]
            tk.Label(row, text=text, bg=bg, fg=fg, font=F["bold"], padx=8, pady=6).grid(
                row=i // 5, column=i % 5, sticky="ew", padx=(0, 4), pady=2)
            row.columnconfigure(i % 5, weight=1)

    def _build_summary(self):
        p, F = self.pal, self.F
        body = self._card(self.tr("Zusammenfassung", "Summary"))
        box = tk.Text(body, height=18, wrap="word", font=F["mono"], bg=p["surface2"], fg=p["text"], relief="flat",
                      spacing1=4, spacing3=4, padx=16, pady=12, highlightthickness=1, highlightbackground=p["border"],
                      insertbackground=p["text"])
        box.pack(fill="x")
        box.insert("1.0", self.build_report_text())
        box.config(state="disabled")
        btns = tk.Frame(body, bg=p["surface"])
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text=self.tr("Text kopieren", "Copy text"), style="Ghost.TButton",
                   command=self._copy_report).pack(side="left")
        ttk.Button(btns, text=self.tr("Berichtordner öffnen", "Open reports folder"), style="Ghost.TButton",
                   command=self.open_reports_folder).pack(side="left", padx=8)

    def _copy_report(self):
        self.clipboard_clear()
        self.clipboard_append(self.build_report_text())
        self.toast(self.tr("Bericht in die Zwischenablage kopiert.", "Report copied to clipboard."), "ok")

    def open_reports_folder(self):
        try:
            REPORT_DIR.mkdir(exist_ok=True)
            if sys.platform.startswith("win"):
                os.startfile(str(REPORT_DIR))      # noqa
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(REPORT_DIR)])
            else:
                subprocess.Popen(["xdg-open", str(REPORT_DIR)])
        except Exception as exc:
            messagebox.showerror("Folder", str(exc))

    def show_help(self):
        messagebox.showinfo(
            self.tr("Tastenkürzel", "Keyboard shortcuts"),
            self.tr("Strg+Enter\tWeiter / Ergebnis speichern\nAlt+Links\tZurück\nEnter\tnächstes Feld\n"
                    "F5\t\tFlammenüberwachung an/aus\nStrg+T\tDunkel / Hell\nStrg+L\tSprache DE/EN\n"
                    "Strg+E\tBericht exportieren\nF1\t\tDiese Hilfe",
                    "Ctrl+Enter\tNext / save result\nAlt+Left\tBack\nEnter\tnext field\n"
                    "F5\t\tFlame monitoring on/off\nCtrl+T\tDark / light\nCtrl+L\tLanguage DE/EN\n"
                    "Ctrl+E\tExport report\nF1\t\tThis help"))

    # ---- timers ------------------------------------------------------------
    @staticmethod
    def _fmt(s):
        return f"{int(s) // 60:02d}:{int(s) % 60:02d}"

    def _timer_total(self, step):
        t = step["timer"]
        if t == "auto":
            meta = self.step_fields("meta")
            return int((num(meta.get("drops")) or LIMITS["default_drops"]) *
                       (num(meta.get("pause_s")) or LIMITS["default_pause_s"]))
        return int(t)

    def _timer(self, step):
        total = self._timer_total(step)
        tm = self._timers.get(step["id"])
        if tm is None:
            tm = self._timers[step["id"]] = dict(total=total, left=float(total), end=None, running=False, fired=False)
        elif not tm["running"] and abs(tm["left"] - tm["total"]) < 1e-9:
            tm.update(total=total, left=float(total))       # untouched timer follows changed parameters
        return tm

    @staticmethod
    def _remaining(tm):
        return max(0.0, tm["end"] - time.monotonic()) if tm["running"] else tm["left"]

    def _build_timer_card(self, step):
        p, F = self.pal, self.F
        tm = self._timer(step)
        body = self._card(self.t(step["timer_label"]), icon="timer")
        row = tk.Frame(body, bg=p["surface"])
        row.pack(fill="x")
        if step["id"] == "run":
            self.ring = tk.Canvas(row, width=self.px(120), height=self.px(120), bg=p["surface"], highlightthickness=0)
            self.ring.pack(side="left", padx=(0, 24))
        self.lbl_timer = tk.Label(row, text=self._fmt(self._remaining(tm)), font=F["timer"], bg=p["surface"], fg=p["text"])
        self.lbl_timer.pack(side="left")
        btns = tk.Frame(row, bg=p["surface"])
        btns.pack(side="right")

        def fit_timer(event):
            needed = self.lbl_timer.winfo_reqwidth() + btns.winfo_reqwidth() + self.px(24)
            if step["id"] == "run":
                needed += self.px(144)
            if event.width < needed:
                btns.pack_configure(side="bottom", before=self.ring if step["id"] == "run" else self.lbl_timer, pady=(8, 0))
            else:
                btns.pack_configure(side="right", after=self.lbl_timer, pady=0)

        row.bind("<Configure>", fit_timer)
        self.btn_timer = ttk.Button(btns, style="Accent.TButton", command=self._timer_toggle)
        self.btn_timer.pack(side="left")
        ttk.Button(btns, text="Reset", style="Ghost.TButton", command=self._timer_reset).pack(side="left", padx=(8, 0))
        track = tk.Frame(body, height=self.px(8), bg=p["border"])
        track.pack(fill="x", pady=(12, 0))
        self.timer_bar = ttk.Progressbar(track, style="Thin.Horizontal.TProgressbar", maximum=100)
        self.timer_bar.place(relwidth=1, relheight=1)
        if step["id"] == "current":
            self._wlabel(body, self.tr("Hinweis: Das Limit darf nicht überschritten werden.",
                                       "Note: the limit must not be exceeded."),
                         fg=p["muted"], font=F["small"]).pack(fill="x", pady=(8, 0))
        self._refresh_timer_ui()

    def _timer_toggle(self):
        step = STEPS[self.idx]
        tm = self._timer(step)
        if tm["running"]:
            tm.update(left=self._remaining(tm), running=False)
        else:
            if tm["left"] <= 0:
                tm.update(left=float(tm["total"]))
            tm.update(running=True, end=time.monotonic() + tm["left"], fired=False)
        self._refresh_timer_ui()

    def _timer_reset(self):
        tm = self._timer(STEPS[self.idx])
        tm.update(running=False, left=float(tm["total"]), fired=False, end=None)
        self._refresh_timer_ui()

    def _update_timers(self):
        now = time.monotonic()
        for sid, tm in self._timers.items():
            if tm["running"] and tm["end"] - now <= 0:
                tm.update(running=False, left=0.0, fired=True)
                self._timer_expired(sid)
        self._refresh_timer_ui()

    def _timer_expired(self, sid):
        self.bell()
        if sid == "run":
            self.toast(self.tr("Prüfdauer abgelaufen – bitte Ergebnis kontrollieren.",
                               "Test duration elapsed - please check the result."), "ok", 8000)
            notify.send_async(self.cfg, "PTI/CTI test", "Test duration elapsed - please check the result.",
                              priority="default", tags="white_check_mark")
        else:
            self.toast(self.tr("Zeitlimit überschritten! Gerätesicherung kann auslösen.",
                               "Time limit exceeded! The device fuse may trip."), "fail", 8000)

    def _refresh_timer_ui(self):
        p = self.pal
        for sid, tl in list(self._row_timer.items()):
            tm = self._timers.get(sid)
            try:
                tl.config(text=("⏱ " + self._fmt(self._remaining(tm))) if tm and tm["running"] else "")
            except tk.TclError:
                pass
        step = STEPS[self.idx]
        if not step.get("timer") or self.lbl_timer is None:
            return
        try:
            if not self.lbl_timer.winfo_exists():
                return
            tm = self._timer(step)
            rem = self._remaining(tm)
            bad = tm["fired"] or (tm["running"] and rem <= 10)
            self.lbl_timer.config(text=self._fmt(rem), fg=p["fail"] if bad else p["text"])
            frac = 100.0 * (tm["total"] - rem) / tm["total"] if tm["total"] else 100.0
            self.timer_bar.config(value=frac, style="Bad.Horizontal.TProgressbar" if bad else "Thin.Horizontal.TProgressbar")
            if tm["running"]:
                label = self.tr("Pause", "Pause")
            elif tm["fired"] or tm["left"] <= 0:
                label = self.tr("Neustart", "Restart")
            elif tm["left"] < tm["total"]:
                label = self.tr("Fortsetzen", "Resume")
            else:
                label = "Start"
            self.btn_timer.config(text=label)
            if self.ring is not None:
                self._draw_ring(tm, rem, bad)
        except tk.TclError:
            pass

    # ---- validation -------------------------------------------------------
    def on_change(self):
        if self._rendering:
            return
        p = self.pal
        step = STEPS[self.idx]
        st = self.step_state(step["id"])
        st["checks"] = [v.get() for v in self._vars_checks]
        st["fields"] = {k: v.get() for k, v in self._vars_fields.items()}

        n_open = sum(1 for c in st["checks"] if not c)
        all_checks = n_open == 0
        fields = step.get("fields", [])
        missing = [f for f in fields if not f.get("optional") and st["fields"].get(f["key"], "").strip() == ""]
        invalid = [f["key"] for f in fields
                   if f["key"] not in TEXT_KEYS and f.get("kind") != "combo"
                   and st["fields"].get(f["key"], "").strip() != "" and num(st["fields"].get(f["key"])) is None]
        required_ok = not missing and not invalid
        results, blocked = None, False
        if step.get("validate") and required_ok:
            results = step["validate"](st["fields"], self)
            if results is None:
                required_ok = False
            elif any(s == "fail" for s, _ in results):
                blocked = True

        # checklist counter / dimming
        if step.get("checks") and getattr(self, "lbl_count", None) is not None:
            try:
                self.lbl_count.config(text=f"{len(st['checks']) - n_open}/{len(st['checks'])}")
                for lbl, v in zip(self._check_lbls, st["checks"]):
                    lbl.config(fg=p["muted"] if v else p["text"])
            except tk.TclError:
                pass

        # entry border colours
        worst = None
        if results:
            worst = "fail" if blocked else ("warn" if any(s == "warn" for s, _ in results) else "ok")
        for key, ent in self._entries.items():
            try:
                val = st["fields"].get(key, "").strip()
                if key in invalid:
                    style = "Bad.TEntry"
                elif val and key not in TEXT_KEYS and worst:
                    style = {"fail": "Bad.TEntry", "warn": "Warn.TEntry", "ok": "Ok.TEntry"}[worst]
                else:
                    style = "TEntry"
                ent.config(style=key + "." + style)
            except tk.TclError:
                pass

        # tolerance gauges
        for key, gc in self._gauges.items():
            self._draw_gauge(gc, key, num(st["fields"].get(key)))

        # messages
        if self.fb_frame is not None and self.fb_frame.winfo_exists():
            self._render_feedback(results or [])

        # hint + next button
        if not all_checks:
            hint, col = self.tr(f"Noch {n_open} Punkt(e) offen", f"{n_open} item(s) left"), p["muted"]
        elif missing:
            hint, col = self.tr("Bitte alle Felder ausfüllen", "Please fill in all fields"), p["muted"]
        elif invalid:
            hint, col = self.tr("Ungültige Zahl – bitte prüfen", "Invalid number - please check"), p["fail"]
        elif blocked:
            hint, col = self.tr("Wert außerhalb der Grenzen – bitte korrigieren", "Value out of limits - please correct"), p["fail"]
        elif not required_ok:
            hint, col = self.tr("Bitte alle Felder ausfüllen", "Please fill in all fields"), p["muted"]
        else:
            hint, col = self.tr("Bereit · Strg+Enter zum Fortfahren", "Ready · Ctrl+Enter to continue"), p["ok"]
        self.lbl_hint.config(text=hint, fg=col)

        if step.get("final"):
            label = "Bericht exportieren" if self.lang == "de" else "Export report"
        elif step.get("repeat"):
            last = len(self.state["results"]) + 1 >= self._spec_n()
            label = (("Ergebnis speichern & abschließen" if last else "Ergebnis speichern & nächste Probe")
                     if self.lang == "de" else
                     ("Save result & finish" if last else "Save result & next specimen"))
        else:
            label = "Weiter ▶" if self.lang == "de" else "Next ▶"
        self.btn_next.config(text=label, state="normal" if (all_checks and required_ok and not blocked) else "disabled")
        self._eval = dict(results=results or [])
        self._schedule_save()

    # ---- high-resolution (supersampled) graphics ---------------------------
    def _to_photo(self, im):
        if ImageTk is not None:
            try:
                return ImageTk.PhotoImage(im)
            except Exception:
                pass
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))

    def _aa(self, w, h, painter, ss=4):
        """Draw at ss-times resolution and scale down -> smooth anti-aliased edges. None without Pillow."""
        if not HAVE_PIL:
            return None
        try:
            im = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
            painter(ImageDraw.Draw(im), ss)
            return self._to_photo(im.resize((w, h), RES))
        except Exception:
            return None

    def _mark(self, size):
        asset = "pt-mint.png" if self.theme == "dark" or size > self.px(48) else "pt-ink.png"
        try:
            if HAVE_PIL:
                with Image.open(ASSETS / asset) as artwork:
                    return self._to_photo(artwork.resize((size,size),RES))
            source = tk.PhotoImage(file=str(ASSETS / asset))
            return source.subsample(max(1,round(source.width()/size)))
        except (OSError,tk.TclError):
            return None

    def _motion_image(self, reel, n, width):
        with Image.open(io.BytesIO(reel.read(f"{n:03d}.webp"))) as frame:
            frame = frame.resize((width, round(width*frame.height/frame.width)), RES)
            if reel is getattr(self, "_equipment", None):
                frame = frame.convert("RGB")
                mask = Image.new("L",frame.size)
                ImageDraw.Draw(mask).rounded_rectangle((0,0,width-1,frame.height-1),radius=self.px(16),fill=255)
                frame = Image.composite(frame,Image.new("RGB",frame.size,self.pal["bg"]),mask)
            return self._to_photo(frame)

    def _draw_gauge(self, cv, key, val):
        spec = self._gauge_spec(key)
        if not spec or not HAVE_PIL:
            return self._draw_gauge_cv(cv, key, val)
        try:
            if not cv.winfo_exists():
                return
            p = self.pal
            lo, hi, smin, smax = spec
            w, h = self.px(176), self.px(26)
            pad, tw, mid = self.px(8), self.px(6), self.px(26) / 2
            span = max(1e-9, smax - smin)
            X = lambda v: pad + (min(max(v, smin), smax) - smin) / span * (w - 2 * pad)

            def paint(d, k):
                def bar(x0, x1, col):
                    d.rounded_rectangle([x0 * k, (mid - tw / 2) * k, x1 * k, (mid + tw / 2) * k],
                                        radius=tw * k / 2, fill=hex_rgb(col))
                bar(pad, w - pad, p["border"])
                bar(X(lo), max(X(hi), X(lo) + tw), p["ok"])
                if val is not None:
                    col = p["ok"] if lo <= val <= hi else p["fail"]
                    x, r = X(val), self.px(8)
                    d.ellipse([(x - r - 2) * k, (mid - r - 2) * k, (x + r + 2) * k, (mid + r + 2) * k],
                              fill=hex_rgb(p["surface"]))
                    d.ellipse([(x - r) * k, (mid - r) * k, (x + r) * k, (mid + r) * k], fill=hex_rgb(col))
            img = self._aa(w, h, paint)
            if img is None:
                return self._draw_gauge_cv(cv, key, val)
            cv.delete("all")
            cv.create_image(0, 0, image=img, anchor="nw")
            cv._img = img
        except tk.TclError:
            pass

    def _draw_ring(self, tm, rem, bad):
        cv = self.ring
        try:
            if cv is None or not cv.winfo_exists():
                return
            if not HAVE_PIL:
                return self._draw_ring_cv(tm, rem, bad)
            p, F = self.pal, self.F
            s = self.px(120)
            frac = (tm["total"] - rem) / tm["total"] if tm["total"] else 0.0
            frac = max(0.0, min(1.0, frac))
            col = p["ok"] if frac >= 0.999 else (p["fail"] if bad else p["accent"])
            meta = self.step_fields("meta")
            drops = int(num(meta.get("drops")) or LIMITS["default_drops"])
            pause = num(meta.get("pause_s")) or LIMITS["default_pause_s"]
            done = min(drops, int((tm["total"] - rem) / pause)) if pause else 0
            sig = (round(frac, 3), done, col, self.lang, self.theme)
            if getattr(cv, "_sig", None) == sig:
                return
            tw, m = self.px(9), self.px(8)

            def paint(d, k):
                inset = m + tw / 2
                box = [inset * k, inset * k, (s - inset) * k, (s - inset) * k]
                d.ellipse(box, outline=hex_rgb(p["surface2"]), width=int(tw * k))
                if frac > 0:
                    d.arc(box, start=-90, end=-90 + 360 * frac, fill=hex_rgb(col), width=int(tw * k))
                    R, c = s / 2 - inset, s / 2
                    for ang in (-90, -90 + 360 * frac):          # round caps
                        x, y = c + R * math.cos(math.radians(ang)), c + R * math.sin(math.radians(ang))
                        d.ellipse([(x - tw / 2) * k, (y - tw / 2) * k, (x + tw / 2) * k, (y + tw / 2) * k],
                                  fill=hex_rgb(col))
            img = self._aa(s, s, paint)
            if img is None:
                return self._draw_ring_cv(tm, rem, bad)
            cv.delete("all")
            cv.create_image(0, 0, image=img, anchor="nw")
            cv._img = img
            cv._sig = sig
            cv.create_text(s // 2, s // 2 - self.px(8), text=str(done), fill=p["text"],
                           font=(F["base"][0], 22, "bold"))
            cv.create_text(s // 2, s // 2 + self.px(16), text=f"/ {drops} " + self.tr("Tropfen", "drops"),
                           fill=p["muted"], font=F["small"])
        except tk.TclError:
            pass

    # ---- animated splash screen ---------------------------------------------
    def _start_splash(self):
        if not self.cfg.get("splash", True):
            self.after(500, self._offer_resume)
            return
        p = self.pal
        fr = tk.Frame(self, bg=INK)
        fr.place(x=0, y=0, relwidth=1, relheight=1)
        fr.lift()
        cv = tk.Canvas(fr, bg=INK, highlightthickness=0, cursor="hand2")
        cv.pack(fill="both", expand=True)
        self._splash = dict(frame=fr, cv=cv, img=None)
        if HAVE_PIL:
            try:
                self._splash["reel"] = zipfile.ZipFile(ASSETS / "startup.frames")
            except (OSError, zipfile.BadZipFile):
                pass
        self._splash_t0, self._splash_T = time.monotonic(), 3.6
        cv.bind("<Button-1>", lambda e: self._splash_end())
        self._splash_key = self.bind("<Key>", lambda e: self._splash_end(), "+")
        self._splash_tick()

    def _splash_end(self):
        s = getattr(self, "_splash", None)
        if not s:
            return
        self._splash = None
        if s.get("reel"):
            s["reel"].close()
        try:
            self.unbind("<Key>", self._splash_key)
        except Exception:
            pass
        try:
            s["frame"].destroy()
        except tk.TclError:
            pass
        self.after(300, self._offer_resume)
        if self._scene:
            self._scene=(*self._scene[:2],None)
            self._fit_stage()

    def _splash_status(self, prog):
        cam = self.tr("bereit", "ready") if flame_camera.HAVE_CV else self.tr("OpenCV fehlt", "OpenCV missing")
        steps = [(0.0, self.tr("SOP-Grenzwerte werden geladen …", "Loading SOP limits …")),
                 (0.35, self.tr("Kamera-Modul: ", "Camera module: ") + cam),
                 (0.62, self.tr("Handy-Steuerung: ", "Phone control: ")
                  + (self.tr("bereit", "ready") if self.phone else self.tr("aus", "off"))),
                 (0.88, self.tr("Bereit", "Ready"))]
        return [t for th, t in steps if prog >= th][-1]

    def _splash_tick(self):
        s = getattr(self, "_splash", None)
        if not s:
            return
        try:
            t = time.monotonic() - self._splash_t0
            T = self._splash_T
            if t >= T:
                self._splash_end()
                return
            cv = s["cv"]
            w, h = cv.winfo_width(), cv.winfo_height()
            if min(w,h) > 64:
                if s.get("extent") != (w,h):
                    cv.delete("all")
                    s["extent"] = w,h
                    s["frame_no"] = None
                    u = min(self._scale, w/1060, h/630)
                    base = self.F["base"][0]
                    def font(px, weight="normal"):
                        return (base, -round(px*u), weight)
                    x = round(w*.085)
                    cy = h//2
                    s["width"] = min(int(w*.56), int(h*1.16))
                    s["art"] = cv.create_image(int(w*.706), cy)
                    s["mark"] = self._mark(round(74*u))
                    if s["mark"]:
                        cv.create_image(x-4, cy-146*u, image=s["mark"], anchor="w")
                    cv.create_text(x-4,cy-64*u,text="PTI / CTI",fill="#F6FBFF",font=font(62,"bold"),anchor="w")
                    cv.create_text(x,cy-6*u,text="Tracking Test Assistant  ·  SOP M 2855",
                                   font=font(17),fill="#BCD3E4",anchor="w")
                    length = round(312*u)
                    y = cy+80*u
                    s["bars"] = []
                    for i in range(len(STEPS)):
                        start = x + length*i/len(STEPS)
                        end = x + length*(i+1)/len(STEPS) - 4*u
                        s["bars"].append(cv.create_rectangle(start,y,end,y+5*u,fill="#253C50",outline=""))
                    s["status"] = cv.create_text(x, y+32*u, text="",font=font(15),fill="#BDD3DF",anchor="w")
                    cv.create_line(x,h-80*u,w-x,h-80*u,fill="#22384C")
                    cv.create_text(x,h-44*u,anchor="w",text=self.tr("Klicken oder beliebige Taste zum Überspringen",
                                   "Click or press any key to skip"),font=font(14),fill="#A5BBCA")
                prog = smooth(t / (T - .4))
                for i,bar in enumerate(s["bars"]):
                    cv.itemconfigure(bar,fill=SIGNAL if i < prog*len(STEPS) else "#253C50")
                cv.itemconfigure(s["status"],text=self._splash_status(prog))
                n = min(107, int(t*30))
                if s.get("reel") and n != s.get("frame_no"):
                    try:
                        s["img"] = self._motion_image(s["reel"],n,s["width"])
                        s["frame_no"] = n
                        cv.itemconfigure(s["art"],image=s["img"])
                    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                        s.pop("reel").close()
                if not s.get("reel"):
                    x, y = int(w*.706), h//2
                    cv.delete("fallback")
                    for sign in (-1,1):
                        cv.create_line(x+sign*128, y-100, x+sign*18, y+35, fill="#90AEC3", width=12, tags="fallback")
                    cv.create_line(x-92,y+44,x+92,y+44,fill="#5AC8C4",width=8,tags="fallback")
                    dy = y-120+150*(t%1)**2
                    cv.create_oval(x-9,dy-9,x+9,dy+9,fill=SIGNAL,outline="",tags="fallback")
            elapsed = time.monotonic()-self._splash_t0
            self.after(max(1,round(1000*(min(T,(int(t*30)+1)/30)-elapsed))),self._splash_tick)
        except tk.TclError:
            self._splash_end()

    def _gauge_spec(self, key):
        spec = GAUGES.get(key)
        if spec is None and key == "volt_read":
            t = num(self.step_fields("meta").get("voltage_v"))
            if t:
                d = t * LIMITS["volt_tol_pct"] / 100
                return (t - d, t + d, t * 0.8, t * 1.2)
        return spec

    def _draw_gauge_cv(self, cv, key, val):
        """Mini tolerance gauge: green target window on a track, marker shows the measured value."""
        try:
            if not cv.winfo_exists():
                return
            p = self.pal
            cv.delete("all")
            spec = self._gauge_spec(key)
            w, h = self.px(176), self.px(26)
            if not spec:
                return
            lo, hi, smin, smax = spec
            pad = self.px(6)
            span = max(1e-9, smax - smin)
            X = lambda v: pad + (min(max(v, smin), smax) - smin) / span * (w - 2 * pad)
            mid = h // 2
            cv.create_line(pad, mid, w - pad, mid, fill=p["border"], width=self.px(6), capstyle="round")
            cv.create_line(X(lo), mid, max(X(hi), X(lo) + 3), mid, fill=p["ok"], width=self.px(6), capstyle="round")
            if val is not None:
                good = lo <= val <= hi
                col = p["ok"] if good else p["fail"]
                x = X(val)
                r = self.px(7)
                cv.create_oval(x - r, mid - r, x + r, mid + r, fill=col, outline=p["surface"], width=2)
        except tk.TclError:
            pass

    def _draw_ring_cv(self, tm, rem, bad):
        """Live ring for the run step: elapsed time as arc, estimated drops in the centre."""
        cv = self.ring
        try:
            if cv is None or not cv.winfo_exists():
                return
            p, F = self.pal, self.F
            s = self.px(120)
            cv.delete("all")
            m = self.px(10)
            cv.create_oval(m, m, s - m, s - m, outline=p["surface2"], width=self.px(9))
            frac = (tm["total"] - rem) / tm["total"] if tm["total"] else 0
            col = p["fail"] if bad else p["accent"]
            if frac >= 0.999:
                col = p["ok"]
            if frac > 0:
                cv.create_arc(m, m, s - m, s - m, start=90, extent=-359.9 * min(frac, 1.0),
                              style="arc", outline=col, width=self.px(9))
            meta = self.step_fields("meta")
            drops = int(num(meta.get("drops")) or LIMITS["default_drops"])
            pause = num(meta.get("pause_s")) or LIMITS["default_pause_s"]
            done = min(drops, int((tm["total"] - rem) / pause)) if pause else 0
            cv.create_text(s // 2, s // 2 - self.px(8), text=str(done), fill=p["text"],
                           font=(F["base"][0], 22, "bold"))
            cv.create_text(s // 2, s // 2 + self.px(16), text=f"/ {drops} " + self.tr("Tropfen", "drops"),
                           fill=p["muted"], font=F["small"])
        except tk.TclError:
            pass

    def _render_feedback(self, results):
        sig = (self.lang, self.theme, tuple((s, self.t(m)) for s, m in results))
        if sig == self._fb_sig:
            return
        self._fb_sig = sig
        p, F = self.pal, self.F
        for w in self.fb_frame.winfo_children():
            w.destroy()
        icons = {"ok": "✔", "warn": "⚠", "fail": "✘"}
        for s, m in results:
            box = tk.Frame(self.fb_frame, bg=p[s + "_bg"])
            box.pack(fill="x", pady=3)
            tk.Frame(box, bg=p[s], width=4).pack(side="left", fill="y")
            tk.Label(box, text=icons[s], bg=p[s + "_bg"], fg=p[s], font=F["bold"]).pack(side="left", padx=(14, 6), pady=11)
            self._wlabel(box, self.t(m), off=80, bg=p[s + "_bg"], fg=p["text"]).pack(
                side="left", fill="x", expand=True, pady=11, padx=(0, 14))

    # ---- bridge to background threads (camera, phone web server) ------------
    def run_on_ui(self, fn, timeout=4.0):
        """Run fn in the Tk thread and return its result (called from the web server threads)."""
        done, box = threading.Event(), {}

        def job():
            try:
                box["r"] = fn()
            except Exception as exc:
                box["e"] = exc
            finally:
                done.set()
        self._ui_queue.put(job)
        if not done.wait(timeout):
            raise TimeoutError("UI busy")
        if "e" in box:
            raise box["e"]
        return box.get("r")

    def _pump(self):
        try:
            while True:
                self._ui_queue.get_nowait()()
        except queue.Empty:
            pass
        except Exception as exc:                  # a failing job must never stop the pump
            print("UI job failed:", exc)
        try:
            self._update_timers()
            self._poll_camera()
        except Exception as exc:
            print("UI refresh failed:", exc)
        self.after(100, self._pump)

    # ---- camera / flame monitoring ------------------------------------------
    def camera_running(self):
        return bool(self.detector and self.detector.running)

    def camera_start(self, auto=False):
        if self.camera_running():
            return True
        if not flame_camera.HAVE_CV:
            self.cam_status.config(text=self.tr("OpenCV fehlt: pip install opencv-python",
                                                "OpenCV missing: pip install opencv-python"))
            return False
        self.detector = flame_camera.FlameDetector(self.cfg["camera_index"], self.cfg["sensitivity"],
                                                   self.cfg["alarm_cooldown_s"])
        self.detector.start()
        self._cam_auto_started = auto
        return True

    def camera_stop(self):
        if self.detector:
            self.detector.stop()
        self._last_png = None
        self.cam_label.config(image="", text="—")
        self._cam_img = None

    def camera_toggle(self):
        if self.camera_running():
            self._cam_user_off = True
            self.camera_stop()
        else:
            self._cam_user_off = False
            self.camera_start()

    def _camera_auto(self, step):
        if step["id"] == "run":
            if self.cfg["auto_camera"] and not self.camera_running() and not self._cam_user_off \
                    and flame_camera.HAVE_CV:
                self.camera_start(auto=True)
        else:
            self._cam_user_off = False
            if self.camera_running() and self._cam_auto_started:
                self.camera_stop()

    def _poll_camera(self):
        p = self.pal
        d = self.detector
        running = self.camera_running()
        self.btn_cam.config(text=self.tr("Flammenüberwachung AUS", "Stop flame monitoring") if running
                            else self.tr("Flammenüberwachung EIN", "Start flame monitoring"))
        if not d:
            self.cam_status.config(text=self.cam_status.cget("text") or self.tr("Kamera aus", "Camera off"))
            return
        snap = d.snapshot()
        if running and snap["png"] and snap["png"] is not self._last_png:
            self._last_png = snap["png"]
            self._cam_img = tk.PhotoImage(data=base64.b64encode(snap["png"]))
            self.cam_label.config(image=self._cam_img, text="")
        if snap["error"]:
            self.cam_status.config(text="⚠ " + snap["error"], fg=p["fail"])
        elif running:
            self.cam_status.config(text="● " + self.tr("Überwachung aktiv", "Monitoring active")
                                   + f" – {snap['area'] * 100:.2f}% / {snap['flicker']:.2f}", fg=p["ok"])
        else:
            self.cam_status.config(text=self.tr("Kamera aus", "Camera off"), fg=p["muted"])
        for ev in d.pop_alarms():
            self.on_flame(ev)

    def on_flame(self, ev):
        when = ev["time"].strftime("%Y-%m-%d %H:%M:%S")
        sample = self.step_fields("meta").get("sample_id", "") or "-"
        spec = len(self.state["results"]) + 1
        snap_path, jpeg = None, None
        try:
            ok, buf = flame_camera.cv2.imencode(".jpg", ev["frame"])
            if ok:
                jpeg = buf.tobytes()
                REPORT_DIR.mkdir(exist_ok=True)
                snap_path = REPORT_DIR / f"flame_{self.session_id}_{ev['time'].strftime('%H%M%S')}.jpg"
                snap_path.write_bytes(jpeg)
        except Exception:
            pass
        record = {"time": when, "type": "flame", "specimen": spec, "snapshot": str(snap_path or ""),
                  "push": "sending"}
        self.state.setdefault("events", []).append(record)
        self.alarm = {"time": when, "text": self.tr(f"FLAMME ERKANNT um {when[11:]} (Probe {spec}) – Prüfung sofort kontrollieren!",
                                                    f"FLAME DETECTED at {when[11:]} (specimen {spec}) - check the test NOW!")}
        self._show_alarm()
        self.save_autosave()

        def done(ok, err):
            record["push"] = "sent" if ok else f"FAILED: {err}"
            self._ui_queue.put(lambda: (self._show_alarm(), self.save_autosave()))
        notify.send_async(self.cfg, "PTI/CTI FLAME ALARM",
                          f"Flame detected! Sample {sample}, specimen {spec}, {when}. Check the test chamber NOW.",
                          image_jpeg=jpeg if self.cfg["attach_image"] else None, callback=done)

    def _show_alarm(self):
        if not self.alarm:
            return
        push = (self.state.get("events") or [{}])[-1].get("push", "")
        info = {"sending": self.tr("Push wird gesendet …", "sending push …"),
                "sent": self.tr("Push an Handy gesendet", "push sent to phone")}.get(push, "⚠ Push: " + push)
        self.alarm_lbl.config(text=self.alarm["text"] + "\n" + info)
        self.alarm_bar.pack(fill="x", pady=(0, 12))
        if not self._beeping:
            self._beeping = True
            self._beep()
            self._pulse()

    def _beep(self):
        if self.alarm:
            self.bell()
            self.after(1500, self._beep)
        else:
            self._beeping = False

    def _pulse(self):
        """Gentle blinking of the alarm banner while it is not acknowledged."""
        if not self.alarm:
            return
        try:
            self._pulse_on = not self._pulse_on
            col = "#CC2335" if self._pulse_on else "#A71529"
            self.alarm_bar.config(bg=col)
            for w in self.alarm_bar.winfo_children():
                if isinstance(w, tk.Label):
                    w.config(bg=col)
            self.after(600, self._pulse)
        except tk.TclError:
            pass

    def ack_alarm(self):
        self.alarm = None
        self.alarm_bar.pack_forget()

    # ---- settings dialog (camera + phone) -----------------------------------
    def open_settings(self):
        p, F = self.pal, self.F
        dlg = tk.Toplevel(self)
        dlg.title("Camera / Phone")
        dlg.configure(bg=p["bg"])
        dlg.transient(self)
        dlg.resizable(False, False)
        v_cam = tk.StringVar(value=str(self.cfg["camera_index"]))
        v_sens = tk.StringVar(value=self.cfg["sensitivity"])
        v_cd = tk.StringVar(value=str(self.cfg["alarm_cooldown_s"]))
        v_auto = tk.BooleanVar(value=self.cfg["auto_camera"])
        v_img = tk.BooleanVar(value=self.cfg["attach_image"])

        wrap = tk.Frame(dlg, bg=p["bg"])
        wrap.pack(padx=16, pady=16)

        def card(col, title):
            outer = self._panel(wrap, p["surface"])
            outer.grid(row=0, column=col, padx=(0, 14) if col == 0 else 0, sticky="nsew")
            body = tk.Frame(outer, bg=p["surface"])
            body.pack(padx=18, pady=16, fill="both")
            head = tk.Frame(body, bg=p["surface"])
            head.pack(fill="x", pady=(0, 12))
            tk.Frame(head, bg=SIGNAL, width=4).pack(side="left", fill="y", padx=(0, 8))
            tk.Label(head, text=title, font=F["section"], fg=p["text"], bg=p["surface"]).pack(side="left")
            tk.Frame(body, bg=p["border"], height=1).pack(fill="x", pady=(0, 12))
            return body

        def label(parent, text, **kw):
            kw.setdefault("fg", p["text"])
            return tk.Label(parent, text=text, bg=p["surface"], font=kw.pop("font", F["base"]),
                            wraplength=kw.pop("wraplength", 360), justify="left", anchor="w", **kw)

        def checkrow(parent, var, text):
            r = tk.Frame(parent, bg=p["surface"])
            r.pack(fill="x", pady=3)
            ttk.Checkbutton(r, variable=var, style="Card.TCheckbutton").pack(side="left", anchor="n")
            lb = label(r, text, cursor="hand2", wraplength=330)
            lb.pack(side="left")
            lb.bind("<Button-1>", lambda e: var.set(not var.get()))

        f1 = card(0, self.tr("Kamera / Flammenerkennung", "Camera / flame detection"))
        r = tk.Frame(f1, bg=p["surface"])
        r.pack(fill="x", pady=3)
        label(r, self.tr("Kamera-Nr. (0 = Laptop, 1 = USB …)", "Camera no. (0 = laptop, 1 = USB …)")).pack(side="left")
        ttk.Spinbox(r, from_=0, to=9, width=5, textvariable=v_cam).pack(side="right")
        lbl_found = label(f1, "", fg=p["muted"])
        lbl_found.pack(fill="x", pady=3)

        def detect():
            if self.camera_running():
                self.camera_stop()
            lbl_found.config(text=self.tr("Suche …", "Searching …"))
            dlg.update()
            found = flame_camera.probe_cameras()
            lbl_found.config(text=(self.tr("Gefunden: ", "Found: ") + ", ".join(map(str, found))) if found
                             else self.tr("Keine Kamera gefunden (OpenCV installiert?)", "No camera found (OpenCV installed?)"))
        ttk.Button(f1, text=self.tr("Kameras suchen", "Detect cameras"), style="Ghost.TButton", command=detect).pack(fill="x", pady=4)
        r = tk.Frame(f1, bg=p["surface"])
        r.pack(fill="x", pady=3)
        label(r, self.tr("Empfindlichkeit", "Sensitivity")).pack(side="left")
        ttk.Combobox(r, state="readonly", width=8, values=["low", "medium", "high"], textvariable=v_sens).pack(side="right")
        r = tk.Frame(f1, bg=p["surface"])
        r.pack(fill="x", pady=3)
        label(r, self.tr("Alarm-Pause (s)", "Alarm cooldown (s)")).pack(side="left")
        ttk.Spinbox(r, from_=5, to=600, increment=5, width=5, textvariable=v_cd).pack(side="right")
        checkrow(f1, v_auto, self.tr("Automatisch im Schritt 'Prüfung durchführen' starten",
                                     "Start automatically in the 'Run test' step"))
        checkrow(f1, v_img, self.tr("Foto an die Push-Nachricht anhängen (läuft über den ntfy-Server!)",
                                    "Attach photo to the push (goes via the ntfy server!)"))

        f2 = card(1, self.tr("Handy", "Phone"))
        label(f2, self.tr("1) Push-Nachrichten: App 'ntfy' installieren und dieses Topic abonnieren:",
                          "1) Push alerts: install the 'ntfy' app and subscribe to this topic:")).pack(fill="x", pady=(0, 4))
        r = tk.Frame(f2, bg=p["surface"])
        r.pack(fill="x", pady=3)
        e1 = ttk.Entry(r, width=30)
        e1.insert(0, self.cfg["ntfy_topic"])
        e1.config(state="readonly")
        e1.pack(side="left", fill="x", expand=True)
        ttk.Button(r, text=self.tr("Kopieren", "Copy"), style="Ghost.TButton",
                   command=lambda: (self.clipboard_clear(), self.clipboard_append(self.cfg["ntfy_topic"]))).pack(side="left", padx=(6, 0))
        lbl_test = label(f2, "", fg=p["muted"])

        def test_push():
            lbl_test.config(text=self.tr("Sende …", "Sending …"))
            notify.send_async(self.cfg, "PTI/CTI test", "Test notification from the PTI/CTI assistant.",
                              priority="default", tags="white_check_mark",
                              callback=lambda ok, err: self._ui_queue.put(lambda: lbl_test.config(
                                  text=self.tr("Push gesendet – Handy prüfen.", "Push sent - check your phone.") if ok else "⚠ " + err)))
        ttk.Button(f2, text=self.tr("Test-Push senden", "Send test push"), style="Ghost.TButton", command=test_push).pack(fill="x", pady=4)
        lbl_test.pack(fill="x")
        label(f2, self.tr("2) Bedienung per Handy (gleiches WLAN): Link öffnen / QR scannen:",
                          "2) Control from the phone (same Wi-Fi): open link / scan QR:")).pack(fill="x", pady=(10, 4))
        url = self.phone.url() if self.phone else self.tr("Server nicht gestartet", "server not running")
        r = tk.Frame(f2, bg=p["surface"])
        r.pack(fill="x", pady=3)
        e2 = ttk.Entry(r, width=40)
        e2.insert(0, url)
        e2.config(state="readonly")
        e2.pack(side="left", fill="x", expand=True)
        ttk.Button(r, text=self.tr("Kopieren", "Copy"), style="Ghost.TButton",
                   command=lambda: (self.clipboard_clear(), self.clipboard_append(url))).pack(side="left", padx=(6, 0))
        self._draw_qr(f2, url).pack(anchor="w", pady=8)

        def save():
            try:
                idx = int(v_cam.get())
            except ValueError:
                idx = 0
            try:
                cd = max(5, int(v_cd.get()))
            except ValueError:
                cd = self.cfg["alarm_cooldown_s"]
            changed = idx != self.cfg["camera_index"] or cd != self.cfg["alarm_cooldown_s"]
            self.cfg.update(camera_index=idx, sensitivity=v_sens.get(), alarm_cooldown_s=cd,
                            auto_camera=v_auto.get(), attach_image=v_img.get())
            save_config(self.cfg)
            if self.detector:
                self.detector.set_sensitivity(v_sens.get())
            if changed and self.camera_running():
                self.camera_stop()
                self.camera_start()
            dlg.destroy()
            self.toast(self.tr("Einstellungen gespeichert.", "Settings saved."), "ok")
        ttk.Button(dlg, text=self.tr("Speichern", "Save"), style="Accent.TButton", command=save).pack(pady=(0, 18))

    def _draw_qr(self, parent, url):
        try:
            import qrcode
            qr = qrcode.QRCode(border=1)
            qr.add_data(url)
            qr.make(fit=True)
            m = qr.get_matrix()
            s = 5
            c = tk.Canvas(parent, width=len(m) * s, height=len(m) * s, bg="white", highlightthickness=0)
            for y, row in enumerate(m):
                for x, v in enumerate(row):
                    if v:
                        c.create_rectangle(x * s, y * s, x * s + s, y * s + s, fill="black", width=0)
            return c
        except Exception:
            return tk.Label(parent, text=self.tr("(QR-Code: pip install qrcode)", "(QR code: pip install qrcode)"),
                            bg=self.pal["surface"], fg=self.pal["muted"])

    # ---- phone API (always executed in the Tk thread via run_on_ui) -----------
    def phone_state(self, notice=None):
        step = STEPS[self.idx]
        st = self.step_state(step["id"])
        checks = step.get("checks", [])
        flags = (st["checks"] or [False] * len(checks))
        fields = []
        for f in step.get("fields", []):
            d = dict(key=f["key"], label=self.t(f["label"]), unit=f.get("unit", ""),
                     numeric=f["key"] not in TEXT_KEYS, value=st["fields"].get(f["key"], ""))
            if f.get("kind") == "combo":
                d["choices"] = [{"code": c, "label": self.t(l)} for c, l in f["values"]]
            fields.append(d)
        running = self.camera_running()
        return dict(
            key=f"{self.idx}:{len(self.state['results']) if step.get('repeat') else 0}",
            step_index=self.idx, step_count=len(STEPS), title=self.t(step["title"]), sop=step["sop"],
            text=self.t(step["text"]), warning=self.t(step["warning"]) if step.get("warning") else "",
            checks=[{"text": self.t(c), "checked": bool(flags[i]) if i < len(flags) else False} for i, c in enumerate(checks)],
            fields=fields,
            messages=[{"status": s, "text": self.t(m)} for s, m in self._eval.get("results", [])],
            can_next=str(self.btn_next["state"]) != "disabled", next_label=self.btn_next.cget("text"),
            can_back=self.idx > 0,
            steps=[{"title": self.t(s["title"]), "done": self.step_state(s["id"])["done"]} for s in STEPS],
            alarm=self.alarm,
            camera=dict(running=running, available=flame_camera.HAVE_CV),
            ui=dict(back=self.tr("◀ Zurück", "◀ Back"),
                    cam_on=self.tr("Überwachung EIN", "Start monitoring"), cam_off=self.tr("Überwachung AUS", "Stop monitoring"),
                    cam_running=self.tr("🎥 Flammenüberwachung aktiv", "🎥 Flame monitoring active"),
                    cam_stopped=self.tr("Flammenüberwachung aus", "Flame monitoring off"),
                    ack=self.tr("Alarm quittieren", "Acknowledge alarm")),
            summary=self.build_report_text() if step.get("final") else "",
            notice=notice,
        )

    def phone_set(self, key, value):
        var = self._vars_fields.get(key)
        if var is None:
            return self.phone_state(notice="unknown field")
        var.set(str(value))
        f = next((f for f in STEPS[self.idx].get("fields", []) if f["key"] == key), {})
        if f.get("kind") == "combo":
            self.render()                      # refresh the combobox text on the PC
        return self.phone_state()

    def phone_check(self, index, value):
        if 0 <= index < len(self._vars_checks):
            self._vars_checks[index].set(value)
        return self.phone_state()

    def phone_next(self):
        if str(self.btn_next["state"]) == "disabled":
            return self.phone_state(notice=self.tr("Noch nicht möglich: alle Punkte abhaken / Werte prüfen.",
                                                   "Not possible yet: tick all items / check the values."))
        if STEPS[self.idx].get("final"):
            p = self.export_report(auto=True)
            return self.phone_state(notice=self.tr(f"Bericht gespeichert: {p}", f"Report saved: {p}"))
        self.go_next()
        return self.phone_state()

    def phone_back(self):
        self.go_back()
        return self.phone_state()

    def phone_camera(self, on):
        if on:
            self._cam_user_off = False
            self.camera_start()
        else:
            self._cam_user_off = True
            self.camera_stop()
        return self.phone_state()

    def phone_ack(self):
        self.ack_alarm()
        return self.phone_state()

    # ---- report -----------------------------------------------------------
    def build_report_text(self):
        meta = self.step_fields("meta")
        L = []
        L.append("PTI/CTI TRACKING TEST – SOP M 2855 V03 (IEC 60112)")
        L.append("=" * 60)
        L.append(f"Started   : {self.state['started']}")
        L.append(f"Operator  : {meta.get('operator', '')}")
        L.append(f"Sample    : {meta.get('sample_id', '')}   Material: {meta.get('material', '')}")
        L.append(f"Solution  : {meta.get('solution', '')}   Voltage: {meta.get('voltage_v', '')} V")
        L.append(f"Drops     : {meta.get('drops', '')}   Interval: {meta.get('pause_s', '')} s")
        L.append("")
        L.append("Setup values")
        L.append("-" * 60)
        L.append(f"Thickness            : {self.step_fields('prep').get('thickness_mm', '')} mm")
        e = self.step_fields("electrodes")
        L.append(f"Electrode force L/R  : {e.get('force_left', '')} / {e.get('force_right', '')} g  (102 ± 5 g)")
        L.append(f"Conductivity display : {self.step_fields('cond').get('cond_display', '')}  (253)")
        L.append(f"Drop height          : {self.step_fields('height').get('height_mm', '')} mm  (35 ± 5 mm)")
        w = self.step_fields("weight")
        L.append(f"50 drops weight      : {w.get('mass_50', '')} g  (0.997–1.147 g), drip {w.get('drip_s', '')} s")
        L.append(f"Voltage displayed    : {self.step_fields('voltage').get('volt_read', '')} V")
        L.append(f"Current displayed    : {self.step_fields('current').get('current_read', '')} A")
        L.append("")
        L.append("Compliance checks (against SOP limits)")
        L.append("-" * 60)
        for s in STEPS:
            if not s.get("validate") or s["id"] in ("run", "meta"):
                continue
            try:
                res = s["validate"](self.step_fields(s["id"]), self)
            except Exception:
                res = None
            if res is None:
                tag = "n/a"
            elif any(x == "fail" for x, _ in res):
                tag = "OUT OF LIMITS"
            elif any(x == "warn" for x, _ in res):
                tag = "WARNING"
            else:
                tag = "OK"
            L.append(f"{s['sop']:<10} {s['title']['en']:<44} {tag}")
        L.append("")
        L.append("Specimen results")
        L.append("-" * 60)
        for r in self.state["results"]:
            L.append(f"#{r['specimen']}: {str(r['result']):<5} drops={r['drops_done']}  {r['notes']}")
        events = self.state.get("events", [])
        if events:
            L.append("")
            L.append("Events (camera / flame monitoring)")
            L.append("-" * 60)
            for ev in events:
                L.append(f"{ev['time']}  FLAME ALARM during specimen #{ev['specimen']}  push: {ev.get('push', '?')}  {ev.get('snapshot') or ''}")
        passed = sum(r["result"] == "PASS" for r in self.state["results"])
        total = len(self.state["results"])
        L.append("")
        L.append(f"Summary: {passed} of {total} specimens passed at {meta.get('voltage_v', '')} V")
        return "\n".join(L)

    def export_report(self, auto=False):
        REPORT_DIR.mkdir(exist_ok=True)
        sid = "".join(c for c in (self.step_fields('meta').get('sample_id') or 'sample') if c.isalnum() or c in "-_") or "sample"
        default = f"report_{sid}_{self.session_id}.txt"
        path = str(REPORT_DIR / default) if auto else filedialog.asksaveasfilename(
            initialdir=REPORT_DIR, initialfile=default, defaultextension=".txt", filetypes=[("Text", "*.txt")])
        if not path:
            return None
        p = Path(path)
        self.state["finished"] = True
        self.state["finished_at"] = datetime.now().isoformat(timespec="seconds")
        p.write_text(self.build_report_text(), encoding="utf-8")
        p.with_suffix(".json").write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")
        with p.with_suffix(".csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["specimen", "result", "drops_done", "notes", "time"])
            w.writeheader()
            w.writerows(self.state["results"])
        self.save_autosave()
        if not auto:
            messagebox.showinfo("Export", f"Saved:\n{p}\n{p.with_suffix('.json')}\n{p.with_suffix('.csv')}")
        else:
            self.toast(self.tr("Bericht gespeichert.", "Report saved."), "ok")
        return p


def _enable_hidpi():
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


# ============================================================================
# IEC 60112:2003 conformity layer (limits, validators, norm key points, report)
# ============================================================================
# ----------------------------------------------------------------------------
# Limits taken from IEC 60112:2003
# ----------------------------------------------------------------------------
NL = dict(
    volt_min=100.0, volt_max=600.0, volt_step=25.0,        # 4, 7.2, 8.2
    pause_nom=30.0, pause_tol=5.0,                         # 7.4
    drops_ok=(50, 100),                                    # 8.3
    thick_min=3.0, thick_max=10.0,                         # 5, 4
    ambient_nom=23.0, ambient_tol=5.0,                     # 8.1
    current_a=1.0, current_tol=0.1, load_drop_pct=10.0,    # 7.2
    trip_a=0.50, trip_s=2.00, trip_tol=0.10,               # 7.2
    mass20_min=0.380, mass20_max=0.480,                    # 7.4
    end_wait_s=25.0,                                       # 8.3
)


# ----------------------------------------------------------------------------
# Key points of the standard shown in every step
# ----------------------------------------------------------------------------
NORM = {
    "meta": [
        T("§4 Prinzip: 2 Platinum-Elektroden, 4 mm Abstand, auf waagerechter Probe; Wechselspannung 100–600 V (48–62 Hz); "
          "Tropfen (ca. 20 mg) alle 30 s ± 5 s aus 35 ± 5 mm Höhe mittig zwischen die Elektroden.",
          "§4 Principle: 2 platinum electrodes, 4 mm apart, on a horizontal specimen; a.c. 100-600 V (48-62 Hz); "
          "drops (approx. 20 mg) every 30 s ± 5 s from 35 ± 5 mm centrally between the electrodes."),
        T("§8.3 Ein Test endet beim ERSTEN Ereignis: Überstromeinrichtung löst aus (≥ 0,5 A für ≥ 2 s), persistierende Flamme "
          "(brennt > 2 s) oder ≥ 25 s nach dem 50. (100.) Tropfen.",
          "§8.3 A test ends at the FIRST event: over-current device operates (>= 0.5 A for >= 2 s), persistent flame "
          "(burns > 2 s) or >= 25 s after the 50th (100th) drop."),
        T("§10 PTI: eine feste Prüfspannung (ganzzahliges Vielfaches von 25 V); alle geforderten Proben (empfohlen: 5) müssen "
          "50 Tropfen bestehen. Ergebnis z. B. „Pass PTI 175“.",
          "§10 PTI: one fixed proof voltage (integer multiple of 25 V); all required specimens (recommended: 5) must withstand "
          "50 drops. Result e.g. 'Pass PTI 175'."),
        T("§11 CTI: höchste Spannung, bei der 5 Proben 50 Tropfen bestehen, plus Aussage zum 100-Tropfen-Test. Startspannung bei "
          "unbekanntem Material 350 V; Steigerung in 25-V-Stufen (über 400 V bei unbekannten Proben max. 50 V je Schritt).",
          "§11 CTI: highest voltage at which 5 specimens withstand 50 drops, plus a statement on the 100-drop test. Start at "
          "350 V if the material is unknown; raise in 25 V steps (above 400 V max. 50 V per step for unknown specimens)."),
        T("§7.3 Lösung A (ca. 0,1 % NH4Cl, 3,95 ± 0,05 Ωm bei 23 ± 1 °C). Lösung B (zusätzlich 0,5 % Na-di-butyl-naphthalinsulfonat, "
          "1,98 ± 0,05 Ωm) → Ergebnis mit „M“ kennzeichnen.",
          "§7.3 Solution A (approx. 0.1 % NH4Cl, 3.95 ± 0.05 Ωm at 23 ± 1 °C). Solution B (plus 0.5 % sodium-di-butyl-naphthalene "
          "sulfonate, 1.98 ± 0.05 Ωm) → mark the result with 'M'."),
    ],
    "prep": [
        T("§5 Probe: ebene Fläche, empfohlen ≥ 20 × 20 mm (keine Flüssigkeit über den Rand); Dicke ≥ 3 mm (Stapeln erlaubt, "
          "Lagenzahl im Bericht); Wiederholungen bei Lochbildung bis max. 10 mm.",
          "§5 Specimen: flat surface, >= 20 x 20 mm recommended (no liquid over the edge); thickness >= 3 mm (stacking allowed, "
          "report the number of layers); retests after a hole up to max. 10 mm."),
        T("§5 / §6.2 Oberfläche glatt, nicht texturiert, sauber. Reinigung, Bearbeitung (z. B. Schleifen), Beschichtung und "
          "Oberflächenfehler im Bericht angeben.",
          "§5 / §6.2 Surface smooth, untextured, clean. Report cleaning, machining (e.g. grinding), coating and surface imperfections."),
        T("§6.1 Konditionierung mind. 24 h bei 23 °C ± 5 K und (50 ± 10) % r.F.; Prüfung bei (23 ± 5) °C Umgebung (§8.1).",
          "§6.1 Condition for at least 24 h at 23 °C ± 5 K and (50 ± 10) % RH; test at (23 ± 5) °C ambient (§8.1)."),
        T("§5 / §8.1 Anisotrope Werkstoffe: Elektroden in Richtung des Merkmals und quer dazu prüfen; die Richtung mit dem "
          "niedrigeren Wert wird berichtet.",
          "§5 / §8.1 Anisotropic materials: test along and across the feature; the direction with the lower value is reported."),
        T("§7.6 Probe und Elektroden in zugfreiem Raum (Gehäuse); geeignete Rauchabsaugung zum sicheren Lüften nach dem Test.",
          "§7.6 Specimen and electrodes in an essentially draught-free enclosure; suitable fume extraction for safe venting after the test."),
    ],
    "electrodes": [
        T("§7.1 Platin ≥ 99 % rein; Querschnitt 5 × 2 mm; ein Ende keilförmig 30° ± 2°, scharfe Kante abgetragen → plane Fläche "
          "0,01–0,1 mm breit. Form nach Tests wiederherstellen.",
          "§7.1 Platinum >= 99 % pure; cross-section 5 x 2 mm; one end chisel-edged 30° ± 2°, sharp edge removed to a flat "
          "surface 0.01-0.1 mm wide. Restore the shape after tests."),
        T("§7.1 / Bild 2: Elektroden symmetrisch in einer senkrechten Ebene, Gesamtwinkel 60° ± 5°, Abstand auf der Probe "
          "4,0 ± 0,1 mm (Endmaß/Lehre). Elektroden müssen sich frei bewegen.",
          "§7.1 / Fig. 2: electrodes symmetric in a vertical plane, total angle 60° ± 5°, gap on the specimen 4.0 ± 0.1 mm "
          "(slip gauge). Electrodes must move freely."),
        T("§7.1 Anpresskraft je Elektrode 1,00 N ± 0,05 N (≈ 102 ± 5 g), durch Schwerkraft; in geeigneten Abständen prüfen.",
          "§7.1 Force per electrode 1.00 N ± 0.05 N (approx. 102 ± 5 g), generated by gravity; verify at appropriate intervals."),
        T("§8.2 Keilkanten müssen mit voller Breite und der geforderten Kraft aufliegen (Licht hinter die Elektroden hilft).",
          "§8.2 Chisel edges must touch over their full width with the required force (a light behind the electrodes helps)."),
    ],
    "drip_prep": [
        T("§7.4 Tropfen fallen ungefähr mittig zwischen die Elektroden aus 35 ± 5 mm. Für Lösung A: dünnwandiges Edelstahlrohr "
          "(Kanüle) mit 0,9–1,2 mm Außendurchmesser.",
          "§7.4 Drops fall more or less centrally between the electrodes from 35 ± 5 mm. For solution A: thin-walled stainless "
          "steel tubing (needle), outer diameter 0.9-1.2 mm."),
        T("§7.4 Anm. 3: Tropfenzähler/-detektor empfohlen, um doppelte oder fehlende Tropfen zu erkennen.",
          "§7.4 Note 3: a drop detector/counter is recommended to detect double or missing drops."),
        T("§8.2 Anm. 1: Rückstände und Verdunstung verfälschen (niedrigere Werte) – vor jedem Test 10–20 Tropfen mit "
          "normgerechter Lösung durchspülen.",
          "§8.2 Note 1: residues and evaporation give lower than true values - flush 10-20 drops of conforming solution "
          "before each test."),
    ],
    "cond": [
        T("§7.3 Lösung A: spez. Widerstand (3,95 ± 0,05) Ωm bei (23 ± 1) °C; entionisiertes Wasser ≤ 1 mS/m; NH4Cl ≥ 99,8 % rein. "
          "(SOP: Stift zeigt 253.)",
          "§7.3 Solution A: resistivity (3.95 ± 0.05) Ωm at (23 ± 1) °C; de-ionised water <= 1 mS/m; NH4Cl >= 99.8 % pure. "
          "(SOP: pen shows 253.)"),
        T("§7.3 / §8.2 Leitfähigkeit mit Wechselspannung 1–2 kHz messen (IEC 60589); regelmäßig oder unmittelbar vor dem Test prüfen.",
          "§7.3 / §8.2 Measure conductivity with a.c. at 1-2 kHz (IEC 60589); check regularly or immediately before the test."),
        T("§7.3 Lösung B (1,98 ± 0,05 Ωm) nur bei Bedarf eines aggressiveren Mediums – dann Ergebnis mit „M“.",
          "§7.3 Solution B (1.98 ± 0.05 Ωm) only where a more aggressive contaminant is required - result then carries 'M'."),
    ],
    "height": [
        T("§7.4 Fallhöhe 35 mm ± 5 mm; Tropfen fallen ungefähr mittig zwischen die Elektroden.",
          "§7.4 Drop height 35 mm ± 5 mm; drops fall more or less centrally between the electrodes."),
    ],
    "weight": [
        T("§7.4 Masse von 50 Tropfen: 0,997–1,147 g. Masse von 20 Tropfen: 0,380–0,480 g. In geeigneten Zeitabständen prüfen.",
          "§7.4 Mass of 50 drops: 0.997-1.147 g. Mass of 20 drops: 0.380-0.480 g. Check at appropriate time intervals."),
        T("§7.4 Zeit für 50 Tropfen: (24,5 ± 2) min; Tropfenabstand 30 s ± 5 s.",
          "§7.4 Time for 50 drops: (24.5 ± 2) min; drop interval 30 s ± 5 s."),
    ],
    "micro": [
        T("§7.4 Tropfenintervall 30 s ± 5 s (25–35 s). 50 Tropfen ≈ 24,5 min, 100 Tropfen ≈ 49,5 min (Test < 1 h).",
          "§7.4 Drop interval 30 s ± 5 s (25-35 s). 50 drops ≈ 24.5 min, 100 drops ≈ 49.5 min (test < 1 h)."),
        T("§8.3 Nach dem letzten Tropfen mindestens 25 s weiter beobachten.",
          "§8.3 Keep observing for at least 25 s after the last drop."),
    ],
    "voltage": [
        T("§7.2 Nahezu sinusförmige Spannung 100–600 V, 48–62 Hz; Effektivwert-Messgerät (true r.m.s.) mit max. 1,5 % Fehler; "
          "Quellenleistung ≥ 0,6 kVA; Eingangsspannung ausreichend stabil.",
          "§7.2 Substantially sinusoidal voltage 100-600 V, 48-62 Hz; true r.m.s. meter with max. 1.5 % error; source power "
          ">= 0.6 kVA; input supply adequately stable."),
        T("§8.2 Prüfspannung = ganzzahliges Vielfaches von 25 V.", "§8.2 Test voltage = integer multiple of 25 V."),
    ],
    "current": [
        T("§7.2 Kurzschlussstrom zwischen den kurzgeschlossenen Elektroden mit Vorwiderstand auf (1,0 ± 0,1) A einstellen; "
          "die Spannung darf dabei um höchstens 10 % einbrechen. Strommessfehler max. ±3 %.",
          "§7.2 Set the current between the short-circuited electrodes to (1.0 ± 0.1) A with the variable resistor; the voltage "
          "must not drop by more than 10 % when this current flows. Ammeter error max. ±3 %."),
    ],
    "relay": [
        T("§7.2 Die Überstromeinrichtung muss bei 0,50 A (±10 %) auslösen, wenn dieser Strom 2,00 s (±10 %) andauert "
          "(0,45–0,55 A, 1,8–2,2 s).",
          "§7.2 The over-current device must operate when 0.50 A (±10 %) has persisted for 2.00 s (±10 %) "
          "(0.45-0.55 A, 1.8-2.2 s)."),
        T("§3.2 / §10.1 Kriechstromversagen = Auslösung durch Strom über die Oberfläche/in der Probe. Auslösung durch einen "
          "Luftlichtbogen ist KEIN Kriechstromversagen (Test ungültig).",
          "§3.2 / §10.1 Tracking failure = operation due to current across the surface/within the specimen. Operation by an "
          "air arc is NOT a tracking failure (test invalid)."),
    ],
    "run": [
        T("§8.3 Ende beim ersten Ereignis: Überstromauslösung; persistierende Flamme (> 2 s); ≥ 25 s nach dem 50. (100.) Tropfen. "
          "Eine nicht persistierende Flamme ist zulässig (kein Versagen), flammenfreie Werkstoffe sind aber vorzuziehen.",
          "§8.3 Ends at the first event: over-current trip; persistent flame (> 2 s); >= 25 s after the 50th (100th) drop. "
          "A non-persistent flame is allowed (not a failure), but flame-free materials are preferred."),
        T("§10.1 / §11.2 Luftlichtbogen über der Probe → Auslösung ist UNGÜLTIG: gleiche Spannung mit neuer Probe/Stelle nach "
          "Reinigung wiederholen; tritt es erneut auf, Spannung schrittweise senken. Im Bericht vermerken.",
          "§10.1 / §11.2 Air arc above the specimen → the trip is INVALID: repeat at the same voltage on a new specimen/site "
          "after cleaning; if it recurs, lower the voltage step by step. Report it."),
        T("§8.1 Lochbildung: Ergebnis gültig, aber Loch und Tiefe (Probendicke) berichten; weitere Tests mit dickeren Proben (bis 10 mm) möglich.",
          "§8.1 Hole formation: result is valid, but report the hole and its depth (specimen thickness); further tests on thicker "
          "specimens (up to 10 mm) are possible."),
        T("§8.2 Nach jedem Test Elektroden mit Lösungsmittel reinigen, mit entionisiertem Wasser spülen, ggf. abkühlen; "
          "§8.3 Kammer von giftigen Rauchgasen lüften, dann Probe entnehmen.",
          "§8.2 After every test clean the electrodes with solvent, rinse with de-ionised water, cool if necessary; "
          "§8.3 vent the chamber of noxious fumes, then remove the specimen."),
        T("§9 Erosion (falls gefordert): maximale Tiefe mit 1,0-mm-Halbkugeltaster, 0,1 mm Genauigkeit, größter von 5 Werten; < 1 mm → „<1 mm“.",
          "§9 Erosion (if required): maximum depth with a 1.0 mm hemispherical probe, 0.1 mm accuracy, maximum of five values; < 1 mm → '<1 mm'."),
    ],
    "finish": [
        T("§10.2 / §11.4 Bericht: Material & Konditionierung; Dicke & Lagenzahl; Oberfläche, Reinigung, Bearbeitung, Beschichtung; "
          "Reinigung von Elektroden/Tropfer; Luftströmung (falls nicht zugfrei); Elektrodenorientierung; Ergebnis.",
          "§10.2 / §11.4 Report: material & conditioning; thickness & number of layers; surface, cleaning, machining, coating; "
          "cleaning of electrodes/dropper; air flow (if not draught-free); electrode orientation; result."),
        T("Ergebnisformat: „Pass PTI 175“ / „Fail PTI 175 M“; mit Erosion „Fail PTI 250 - 3“; CTI z. B. „CTI 400(350) M - 3,4“. "
          "Loch, Flamme (Erosion nicht messbar) und ungültige Tests (Luftlichtbogen) ebenfalls angeben.",
          "Result format: 'Pass PTI 175' / 'Fail PTI 175 M'; with erosion 'Fail PTI 250 - 3'; CTI e.g. 'CTI 400(350) M - 3,4'. "
          "Also report a hole, flaming (erosion not measurable) and invalid tests (air arcs)."),
        T("§7.6 Kammer sicher entlüften.", "§7.6 Vent the enclosure safely."),
    ],
}


# ----------------------------------------------------------------------------
# Installer
# ----------------------------------------------------------------------------
def install(mod):
    steps = {s["id"]: s for s in mod.STEPS}
    App = mod.App

    # --- limits / gauges / text keys ------------------------------------------------
    mod.LIMITS.update(current_tol_a=NL["current_tol"], volt_tol_pct=1.5)
    mod.GAUGES["current_read"] = (NL["current_a"] - NL["current_tol"], NL["current_a"] + NL["current_tol"], 0.0, 1.5)
    mod.GAUGES["mass_20"] = (NL["mass20_min"], NL["mass20_max"], 0.3, 0.55)
    mod.GAUGES["ambient_c"] = (NL["ambient_nom"] - NL["ambient_tol"], NL["ambient_nom"] + NL["ambient_tol"], 10.0, 35.0)
    mod.TEXT_KEYS.update({"test_type", "fail_mode", "surface_note", "cleaning_note", "orientation"})

    def insert_after(step, key, new_fields):
        idx = next((i for i, f in enumerate(step["fields"]) if f["key"] == key), len(step["fields"]) - 1)
        step["fields"][idx + 1:idx + 1] = new_fields

    # --- meta -----------------------------------------------------------------------
    meta = steps["meta"]
    for f in meta["fields"]:
        if f["key"] == "solution":
            f["label"] = T("Prüflösung (A / B)", "Test solution (A / B)")
    insert_after(meta, "solution", [dict(
        key="test_type", label=T("Prüfart", "Test type"), kind="combo", default="PTI",
        values=[("PTI", T("PTI – feste Prüfspannung (§10)", "PTI - fixed proof voltage (§10)")),
                ("CTI", T("CTI – Spannungsreihe (§11)", "CTI - voltage series (§11)"))])])

    def v_meta(v, app):
        volt, drops, pause, n = (num(v.get(k)) for k in ("voltage_v", "drops", "pause_s", "specimens_n"))
        if None in (volt, drops, pause, n):
            return None
        if volt <= 0 or drops < 1 or pause <= 0 or n < 1:
            return [("fail", T("Alle Werte müssen größer als 0 sein.", "All values must be greater than 0."))]
        if drops != int(drops) or n != int(n):
            return [("fail", T("Anzahl Tropfen und Proben müssen ganze Zahlen sein.",
                               "Number of drops and specimens must be whole numbers."))]
        out = []
        mins = ((drops - 1) * pause + NL["end_wait_s"]) / 60
        out.append(("ok", T(f"Erwartete Prüfdauer pro Probe: ca. {mins:.1f} min (bis 25 s nach dem letzten Tropfen).",
                            f"Expected duration per specimen: approx. {mins:.1f} min (up to 25 s after the last drop).")))
        if not NL["volt_min"] <= volt <= NL["volt_max"]:
            out.append(("fail", T(f"Prüfspannung {volt:g} V außerhalb 100–600 V (IEC 60112 §4/§7.2).",
                                  f"Test voltage {volt:g} V outside 100-600 V (IEC 60112 §4/§7.2).")))
        elif volt % NL["volt_step"] != 0:
            out.append(("fail", T("Prüfspannung muss ein ganzzahliges Vielfaches von 25 V sein (§8.2).",
                                  "Test voltage must be an integer multiple of 25 V (§8.2).")))
        sol = (v.get("solution") or "A").strip().upper()
        if sol not in ("A", "B"):
            out.append(("fail", T("Prüflösung muss A oder B sein (§7.3).", "Test solution must be A or B (§7.3).")))
        elif sol == "B":
            out.append(("warn", T("Lösung B: Ergebnis mit „M“ kennzeichnen (§7.3). SOP M 2855 beschreibt nur Lösung A.",
                                  "Solution B: mark the result with 'M' (§7.3). SOP M 2855 only describes solution A.")))
        if drops not in NL["drops_ok"]:
            out.append(("warn", T(f"Tropfenzahl {drops:g}: die Norm kennt 50 (PTI/CTI) und 100 Tropfen (CTI) – Produktnorm prüfen.",
                                  f"Number of drops {drops:g}: the standard uses 50 (PTI/CTI) and 100 drops (CTI) - check the product standard.")))
        lo, hi = NL["pause_nom"] - NL["pause_tol"], NL["pause_nom"] + NL["pause_tol"]
        if not lo <= pause <= hi:
            out.append(("fail", T(f"Intervall {pause:g} s außerhalb {lo:.0f}–{hi:.0f} s (§7.4: 30 s ± 5 s).",
                                  f"Interval {pause:g} s outside {lo:.0f}-{hi:.0f} s (§7.4: 30 s ± 5 s).")))
        elif pause != NL["pause_nom"]:
            out.append(("warn", T(f"Intervall {pause:g} s weicht von 30 s ab (zulässig 25–35 s).",
                                  f"Interval {pause:g} s differs from 30 s (allowed 25-35 s).")))
        if n != 5:
            out.append(("warn", T(f"Anzahl Proben {n:g}: die Norm empfiehlt fünf (§10.1 / Anhang A).",
                                  f"Number of specimens {n:g}: the standard recommends five (§10.1 / Annex A).")))
        if (v.get("test_type") or "PTI") == "CTI":
            out.append(("ok", T("CTI: jede Spannungsstufe ist eine eigene Serie (5 Proben); Startspannung 350 V bei unbekanntem Material.",
                                "CTI: every voltage level is a separate series (5 specimens); start at 350 V for unknown material.")))
        return out
    meta["validate"] = v_meta

    # --- prep -----------------------------------------------------------------------
    prep = steps["prep"]
    prep["fields"] += [
        dict(key="layers", label=T("Anzahl Lagen (gestapelt)", "Number of layers (stacked)"), default="1"),
        dict(key="ambient_c", label=T("Umgebungstemperatur beim Test", "Ambient temperature during test"), unit="°C", optional=True),
        dict(key="surface_note", label=T("Oberflächenzustand / Fehler", "Surface state / imperfections"), optional=True),
        dict(key="cleaning_note", label=T("Reinigung (Probe, Elektroden, Tropfer)", "Cleaning (specimen, electrodes, dropper)"), optional=True),
        dict(key="orientation", label=T("Elektrodenorientierung zum Material", "Electrode orientation vs. material"), optional=True),
    ]
    prep["checks"] += [
        T("Oberfläche glatt, untexturiert, sauber (Reinigung/Bearbeitung/Beschichtung unten notieren)",
          "Surface smooth, untextured, clean (note cleaning/machining/coating below)"),
        T("Prüfraum zugfrei (Gehäuse) mit Rauchabsaugung", "Test space draught-free (enclosure) with fume extraction"),
    ]

    def v_specimen(v, app):
        t = num(v.get("thickness_mm"))
        if t is None:
            return None
        if t < NL["thick_min"]:
            return [("fail", T(f"Dicke {t} mm < {NL['thick_min']:g} mm: Proben stapeln (§5).",
                               f"Thickness {t} mm < {NL['thick_min']:g} mm: stack specimens (§5)."))]
        out = [("ok", T(f"Dicke {t} mm OK (min. {NL['thick_min']:g} mm).", f"Thickness {t} mm OK (min. {NL['thick_min']:g} mm)."))]
        if t > NL["thick_max"]:
            out.append(("warn", T(f"Dicke {t} mm > 10 mm: Norm nennt max. 10 mm für Wiederholungen (§4).",
                                  f"Thickness {t} mm > 10 mm: the standard allows max. 10 mm for retests (§4).")))
        amb = num(v.get("ambient_c"))
        lo, hi = NL["ambient_nom"] - NL["ambient_tol"], NL["ambient_nom"] + NL["ambient_tol"]
        if amb is not None and not lo <= amb <= hi:
            out.append(("fail", T(f"Umgebung {amb:g} °C außerhalb {lo:.0f}–{hi:.0f} °C (§8.1).",
                                  f"Ambient {amb:g} °C outside {lo:.0f}-{hi:.0f} °C (§8.1).")))
        lay = num(v.get("layers"))
        if lay is None or lay < 1 or lay != int(lay):
            out.append(("fail", T("Lagenzahl muss eine ganze Zahl ≥ 1 sein.", "Number of layers must be a whole number >= 1.")))
        return out
    prep["validate"] = v_specimen

    # --- electrodes -----------------------------------------------------------------
    steps["electrodes"]["checks"] += [
        T("Elektroden: Platin ≥ 99 %, 5 × 2 mm, Keil 30° ± 2°, Endfläche 0,01–0,1 mm (§7.1)",
          "Electrodes: platinum >= 99 %, 5 x 2 mm, chisel 30° ± 2°, end face 0.01-0.1 mm (§7.1)"),
        T("Elektrodenwinkel gesamt 60° ± 5°, symmetrisch in senkrechter Ebene; Abstand 4,0 ± 0,1 mm (§7.1)",
          "Total electrode angle 60° ± 5°, symmetric in a vertical plane; gap 4.0 ± 0.1 mm (§7.1)"),
    ]

    # --- cond -----------------------------------------------------------------------
    cond = steps["cond"]
    cond["checks"] = [T("Lösungstemperatur (23 ± 1) °C (§7.3)", "Solution temperature (23 ± 1) °C (§7.3)")]
    orig_cond = cond["validate"]

    def v_cond(v, app):
        if (app.step_fields("meta").get("solution") or "A").strip().upper() == "B":
            if num(v.get("cond_display")) is None:
                return None
            return [("warn", T("Lösung B: die 253-Prüfung der SOP gilt nur für Lösung A. Für B gilt (1,98 ± 0,05) Ωm bei (23 ± 1) °C – manuell prüfen (§7.3).",
                               "Solution B: the SOP '253' check applies to solution A only. For B the requirement is (1.98 ± 0.05) Ωm at (23 ± 1) °C - verify manually (§7.3)."))]
        return orig_cond(v, app)
    cond["validate"] = v_cond

    # --- weight ---------------------------------------------------------------------
    weight = steps["weight"]
    weight["fields"].append(dict(key="mass_20", label=T("Gewicht von 20 Tropfen (§7.4)", "Weight of 20 drops (§7.4)"),
                                 unit="g", optional=True))
    orig_weight = weight["validate"]

    def v_weight(v, app):
        out = orig_weight(v, app)
        if out is None:
            return None
        m20 = num(v.get("mass_20"))
        if m20 is not None:
            if NL["mass20_min"] <= m20 <= NL["mass20_max"]:
                out.append(("ok", T(f"20 Tropfen = {m20} g OK (0,380–0,480 g).", f"20 drops = {m20} g OK (0.380-0.480 g).")))
            else:
                out.append(("fail", T(f"20 Tropfen = {m20} g außerhalb 0,380–0,480 g (§7.4).",
                                      f"20 drops = {m20} g outside 0.380-0.480 g (§7.4).")))
        return out
    weight["validate"] = v_weight

    # --- micro ----------------------------------------------------------------------
    orig_micro = steps["micro"]["validate"]

    def v_micro(v, app):
        out = orig_micro(v, app)
        if out is None:
            return None
        pause = num(v.get("pause_s"))
        lo, hi = NL["pause_nom"] - NL["pause_tol"], NL["pause_nom"] + NL["pause_tol"]
        if pause is not None and not lo <= pause <= hi:
            out.append(("fail", T(f"pause {pause:g} s außerhalb {lo:.0f}–{hi:.0f} s (§7.4).",
                                  f"pause {pause:g} s outside {lo:.0f}-{hi:.0f} s (§7.4).")))
        return out
    steps["micro"]["validate"] = v_micro

    # --- current --------------------------------------------------------------------
    cur = steps["current"]
    cur["fields"].append(dict(key="volt_under_load", label=T("Spannung bei fließendem Kurzschlussstrom", "Voltage with short-circuit current flowing"),
                              unit="V", optional=True))

    def v_current(v, app):
        x = num(v.get("current_read"))
        if x is None:
            return None
        lo, hi = NL["current_a"] - NL["current_tol"], NL["current_a"] + NL["current_tol"]
        if lo <= x <= hi:
            out = [("ok", T(f"Strom {x:g} A OK (1,0 ± 0,1 A).", f"Current {x:g} A OK (1.0 ± 0.1 A)."))]
        else:
            out = [("fail", T(f"Strom {x:g} A außerhalb {lo:.1f}–{hi:.1f} A (§7.2) – mit Regler (19) nachstellen.",
                              f"Current {x:g} A outside {lo:.1f}-{hi:.1f} A (§7.2) - adjust with knob (19)."))]
        vl = num(v.get("volt_under_load"))
        ref = num(app.step_fields("voltage").get("volt_read")) or num(app.step_fields("meta").get("voltage_v"))
        if vl is not None and ref:
            drop = (ref - vl) / ref * 100
            if drop > NL["load_drop_pct"]:
                out.append(("fail", T(f"Spannungseinbruch {drop:.1f} % > 10 % bei {x:g} A (§7.2).",
                                      f"Voltage drop {drop:.1f} % > 10 % at {x:g} A (§7.2).")))
            else:
                out.append(("ok", T(f"Spannungseinbruch {max(drop, 0):.1f} % ≤ 10 %.", f"Voltage drop {max(drop, 0):.1f} % <= 10 %.")))
        return out
    cur["validate"] = v_current

    # --- relay ----------------------------------------------------------------------
    relay = steps["relay"]
    relay["fields"] = [dict(key="trip_s", label=T("Gemessene Auslösezeit (optional)", "Measured trip time (optional)"), unit="s", optional=True)]

    def v_relay(v, app):
        t = num(v.get("trip_s"))
        lo, hi = NL["trip_s"] * (1 - NL["trip_tol"]), NL["trip_s"] * (1 + NL["trip_tol"])
        if t is None:
            return [("ok", T("Erwartet: Auslösung nach 2,00 s ± 10 % bei 0,50 A ± 10 % (§7.2).",
                             "Expected: trip after 2.00 s ± 10 % at 0.50 A ± 10 % (§7.2)."))]
        if lo <= t <= hi:
            return [("ok", T(f"Auslösezeit {t:g} s OK.", f"Trip time {t:g} s OK."))]
        return [("fail", T(f"Auslösezeit {t:g} s außerhalb {lo:.1f}–{hi:.1f} s (§7.2).", f"Trip time {t:g} s outside {lo:.1f}-{hi:.1f} s (§7.2)."))]
    relay["validate"] = v_relay

    # --- run ------------------------------------------------------------------------
    run = steps["run"]
    run["checks"] += [
        T("Elektroden gereinigt (Lösungsmittel + entionisiertes Wasser) und abgekühlt; Tropfer mit 10–20 Tropfen durchgespült (§8.2)",
          "Electrodes cleaned (solvent + de-ionised water) and cooled; dropper flushed with 10-20 drops (§8.2)"),
        T("Prüfraum zugfrei, Absaugung bereit (§7.6)", "Test space draught-free, fume extraction ready (§7.6)"),
    ]
    for f in run["fields"]:
        if f["key"] == "result":
            f["values"] = f["values"] + [("INVALID", T("Ungültig (Luftlichtbogen) – wiederholen", "Invalid (air arc) - repeat"))]
    insert_after(run, "result", [dict(
        key="fail_mode", label=T("Versagensart (bei 'Nicht bestanden')", "Failure mode (if 'Failed')"), kind="combo", optional=True,
        default="",
        values=[("", T("– nicht zutreffend –", "- not applicable -")),
                ("TRACKING", T("Überstromauslösung durch Kriechstrom (≥ 0,5 A, ≥ 2 s)", "Over-current trip by tracking (>= 0.5 A, >= 2 s)")),
                ("FLAME", T("Persistierende Flamme (> 2 s)", "Persistent flame (> 2 s)"))])])
    run["fields"].append(dict(key="erosion_mm", label=T("Max. Erosionstiefe (nur wenn gefordert, §9)", "Max. erosion depth (only if required, §9)"),
                              unit="mm", optional=True))

    def v_run(v, app):
        res, done = v.get("result"), num(v.get("drops_done"))
        if not res or done is None:
            return None
        drops = num(app.step_fields("meta").get("drops")) or 50
        if done < 0 or done != int(done):
            return [("fail", T("Abgegebene Tropfen müssen eine ganze Zahl ≥ 0 sein.", "Applied drops must be a whole number >= 0."))]
        mode = v.get("fail_mode") or ""
        out = []
        if res == "PASS":
            if done < drops:
                out.append(("fail", T(f"'Bestanden' nur möglich, wenn alle {drops:g} Tropfen abgegeben wurden (+ 25 s Wartezeit, §8.3).",
                                      f"'Passed' only possible if all {drops:g} drops were applied (+ 25 s wait, §8.3).")))
            if mode:
                out.append(("fail", T("'Bestanden' widerspricht der gewählten Versagensart.", "'Passed' contradicts the selected failure mode.")))
        elif res == "FAIL":
            if not mode:
                out.append(("fail", T("Bitte Versagensart wählen (Überstrom oder persistierende Flamme).",
                                      "Please select the failure mode (over-current or persistent flame).")))
            if not (v.get("notes") or "").strip():
                out.append(("warn", T("Bitte Bemerkung ergänzen (Loch, Brand, Durchschlag ...).", "Please add a remark (hole, fire, breakdown ...).")))
        elif res == "INVALID":
            out.append(("warn", T("Ungültiger Test (Luftlichtbogen): zählt nicht. Mit gleicher Spannung neue Probe/Stelle nach Reinigung prüfen; "
                                  "bei Wiederholung Spannung schrittweise senken (§10.1/§11.2).",
                                  "Invalid test (air arc): does not count. Repeat at the same voltage on a new specimen/site after cleaning; "
                                  "if it recurs lower the voltage step by step (§10.1/§11.2).")))
        if done > drops:
            out.append(("warn", T(f"Angezeigte Tropfen ({done:g}) > Vorgabe ({drops:g}) – bitte prüfen.",
                                  f"Displayed drops ({done:g}) > planned ({drops:g}) - please check.")))
        return out or [("ok", T("Ergebnis plausibel.", "Result plausible."))]
    run["validate"] = v_run

    # ------------------------------------------------------------------------------
    # App patches
    # ------------------------------------------------------------------------------
    def _timer_total(self, step):
        t = step["timer"]
        if t == "auto":      # (n-1) intervals + at least 25 s after the last drop (§8.3 c)
            m = self.step_fields("meta")
            drops = num(m.get("drops")) or mod.LIMITS["default_drops"]
            pause = num(m.get("pause_s")) or mod.LIMITS["default_pause_s"]
            return int((drops - 1) * pause + NL["end_wait_s"])
        return int(t)
    App._timer_total = _timer_total

    def wrap_ring(orig):      # first drop falls at t = 0 -> counter = floor(elapsed/pause) + 1
        def wrapper(self, tm, rem, bad):
            orig(self, tm, rem, bad)
            try:
                cv = self.ring
                if cv is None or not cv.winfo_exists():
                    return
                m = self.step_fields("meta")
                drops = int(num(m.get("drops")) or 50)
                pause = num(m.get("pause_s")) or 30.0
                elapsed = tm["total"] - rem
                done = min(drops, int(elapsed / pause) + 1) if (tm["running"] or elapsed > 0.5) else 0
                texts = [i for i in cv.find_all() if cv.type(i) == "text"]
                if len(texts) >= 2:
                    cv.itemconfigure(texts[-2], text=str(done))
            except tk.TclError:
                pass
        return wrapper
    App._draw_ring = wrap_ring(App._draw_ring)
    App._draw_ring_cv = wrap_ring(App._draw_ring_cv)

    orig_render = App.render

    def render(self):
        orig_render(self)
        def reveal():
            if self.scroll.canvas.winfo_exists():
                self.scroll.canvas.yview_moveto(0)
                self.book.canvas.yview_moveto(0)
        self.after_idle(lambda: self.after_idle(reveal))
        try:
            self._add_norm_card()
        except Exception as exc:
            print("Norm card failed:", exc)
    App.render = render

    def _add_norm_card(self):
        step = mod.STEPS[self.idx]
        points = NORM.get(step["id"])
        for holder in (self.book.inner, self._inline_reference):
            for child in holder.winfo_children():
                child.destroy()
        self._inline_reference.configure(bg=self.pal["bg"])
        self._inline_reference.pack_configure(pady=(0, 0 if self._wide else 16))
        if not points:
            return
        holder = self.book.inner if self._wide else self._inline_reference
        p,F=self.pal,self.F
        panel=self._panel(holder,p["surface"])
        panel.pack(fill="x",padx=(0,8 if self._wide else 0),pady=(0,16))
        body=tk.Frame(panel,bg=p["surface"])
        body.pack(fill="x",padx=16,pady=16)
        top=tk.Frame(body,bg=p["surface"])
        top.pack(fill="x",pady=(0,12))
        self._section_icon(top,"sheet")
        heading=tk.Label(top,text=self.tr("IEC 60112:2003 – Kernpunkte","IEC 60112:2003 - key points"),
                         bg=p["surface"],fg=p["text"],font=F["bold"],anchor="w",justify="left",wraplength=210)
        heading.pack(side="left",fill="x",expand=True)
        heading.bind("<Configure>",lambda e:e.widget.configure(wraplength=max(100,e.width-6)))
        for n, pt in enumerate(points):
            tk.Frame(body, bg=p["border"], height=1).pack(fill="x")
            item = tk.Frame(body, bg=p["surface"])
            item.pack(fill="x", pady=12)
            tk.Label(item, text=f"{n + 1:02}", fg=p["link"], bg=p["surface"], padx=4, pady=3, font=F["index"]).pack(side="left", anchor="n", padx=(0, 8))
            label = tk.Label(item, text=self.t(pt), bg=p["surface"], fg=p["muted"], font=self.F["small"], anchor="w",
                             justify="left", wraplength=216)
            label.pack(side="left", fill="x", expand=True)
            label.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(100, e.width - 6)))
        self.book.canvas.yview_moveto(0)
    App._add_norm_card = _add_norm_card

    def show_norm_overview(self):
        txt = "\n\n".join("• " + self.t(p) for p in NORM["meta"] + NORM["run"])
        messagebox.showinfo(self.tr("IEC 60112:2003 – Überblick", "IEC 60112:2003 - overview"), txt)
    App.show_norm_overview = show_norm_overview

    orig_keys = App._bind_keys

    def _bind_keys(self):
        orig_keys(self)
        self.bind_all("<F2>", lambda e: self.show_norm_overview())
    App._bind_keys = _bind_keys

    orig_go_next = App.go_next

    def go_next(self):
        step = mod.STEPS[self.idx]
        if step.get("repeat"):
            st = self.step_state(step["id"])
            if st["fields"].get("result") == "INVALID" and not st["done"]:
                f = st["fields"]
                self.state.setdefault("invalid", []).append({
                    "specimen": len(self.state["results"]) + 1, "drops_done": f.get("drops_done"),
                    "notes": f.get("notes", ""), "time": mod.datetime.now().isoformat(timespec="seconds")})
                st["checks"], st["fields"], st["done"] = [], {}, False
                self._timers.pop(step["id"], None)
                self.save_autosave()
                self.toast(self.tr("Ungültiger Test notiert – bitte mit neuer Probe/Stelle wiederholen.",
                                   "Invalid test recorded - please repeat on a new specimen/site."), "warn", 6000)
                self.render()
                return
        orig_go_next(self)
    App.go_next = go_next

    orig_save = App.save_specimen_result

    def save_specimen_result(self, step):
        orig_save(self, step)
        f = self.step_fields(step["id"])
        self.state.setdefault("details", []).append(
            {"specimen": len(self.state["results"]), "fail_mode": f.get("fail_mode", ""), "erosion_mm": f.get("erosion_mm", "")})
    App.save_specimen_result = save_specimen_result

    orig_report = App.build_report_text

    def build_report_text(self):
        base = orig_report(self)
        try:
            return base + "\n\n" + norm_report(self)
        except Exception as exc:
            return base + f"\n\n(IEC 60112 section failed: {exc})"
    App.build_report_text = build_report_text


# ----------------------------------------------------------------------------
# Report section (clauses 10.2 / 11.4)
# ----------------------------------------------------------------------------
def norm_report(app):
    meta, prep = app.step_fields("meta"), app.step_fields("prep")
    sol = (meta.get("solution") or "A").strip().upper()
    suffix = " M" if sol == "B" else ""
    ttype = (meta.get("test_type") or "PTI").upper()
    volt, drops = meta.get("voltage_v", ""), meta.get("drops", "")
    res = app.state["results"]
    det = app.state.get("details", [])
    invalid = app.state.get("invalid", [])
    n_plan = app._spec_n()
    passed = sum(1 for r in res if r["result"] == "PASS")
    eros = [e for e in (num(d.get("erosion_mm")) for d in det) if e is not None]
    ero_txt = ""
    if eros:
        m = max(eros)
        ero_txt = " - <1" if m < 1 else f" - {m:g}"
    cond_ok = bool(app.step_state("prep")["checks"]) and all(app.step_state("prep")["checks"])

    L = ["IEC 60112:2003 - RESULT (clauses 10.2 / 11.4)", "=" * 60,
         f"Test type            : {ttype}   Solution: {sol}   Voltage: {volt} V   Drops: {drops}",
         f"Thickness / layers   : {prep.get('thickness_mm', '')} mm / {prep.get('layers', '')}",
         f"Ambient temperature  : {prep.get('ambient_c') or 'n/a'} °C   (23 ± 5 °C)",
         f"Conditioning/prep OK : {'confirmed in checklist' if cond_ok else 'NOT fully confirmed'} (24 h, 23 °C ± 5 K, 50 ± 10 % RH)",
         f"Surface state        : {prep.get('surface_note') or '-'}",
         f"Cleaning             : {prep.get('cleaning_note') or '-'}",
         f"Electrode orientation: {prep.get('orientation') or '-'}",
         f"Valid specimens      : {len(res)} of {n_plan}   passed: {passed}   invalid (air arc) tests: {len(invalid)}"]
    for i, r in enumerate(res):
        d = det[i] if i < len(det) else {}
        extra = []
        if d.get("fail_mode"):
            extra.append("persistent flame" if d["fail_mode"] == "FLAME" else "over-current / tracking")
        if d.get("erosion_mm"):
            extra.append(f"erosion {d['erosion_mm']} mm")
        L.append(f"  #{r['specimen']}: {r['result']}  drops={r['drops_done']}  {', '.join(extra)}  {r.get('notes', '')}".rstrip())
    for iv in invalid:
        L.append(f"  invalid test (air arc) before specimen #{iv['specimen']}: {iv.get('notes', '')}".rstrip())
    L.append("")
    if len(res) < n_plan:
        L.append(f"VERDICT: INCOMPLETE - {len(res)} of {n_plan} specimens tested")
    elif ttype == "PTI":
        L.append(f"VERDICT: {'Pass' if passed == len(res) else 'Fail'} PTI {volt}{suffix}{ero_txt}")
        if str(drops) != "50":
            L.append("Note: the PTI is defined with 50 drops (§10.1) - check the number of drops.")
    else:
        L.append(f"SERIES RESULT: {passed} of {len(res)} specimens passed at {volt} V{suffix} ({drops} drops)")
        if passed == len(res):
            L.append("-> Voltage withstood. Next series: higher voltage (+25 V; above 400 V max. +50 V per step for unknown "
                     "material) until the first failure within five tests (§11.2/11.3).")
        else:
            L.append("-> Failure at this voltage. Next series: lower voltage (-25 V) on new specimens/sites (§11.2/11.3).")
        L.append("CTI = highest voltage at which five specimens passed 50 drops; add the 100-drop value in brackets if it is more "
                 "than 25 V lower, e.g. 'CTI 400(350) M' (§11.4). Start voltage if unknown: 350 V.")
    L.append("Reminders: report holes (+ depth), flaming (erosion not measurable) and air-arc invalid tests; "
             "report approximate air flow if the enclosure was not draught-free.")
    return "\n".join(L)


if __name__ == "__main__":
    _enable_hidpi()
    install(sys.modules[__name__])      # IEC 60112:2003 conformity layer
    App().mainloop()