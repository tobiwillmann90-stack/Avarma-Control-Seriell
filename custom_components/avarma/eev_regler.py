"""EEV-Regelung durch Home Assistant (optional, Techniker-Funktion).

Die WP regelt ihr Expansionsventil normalerweise selbst (P32 = 3, Sauggas-Überhitzung). Dabei arbeiten ihr
langsamer Überhitzungsregler und ihre Heißgas-Überwachung (P76) gegeneinander: Das EEV fährt im 20-min-Takt
bis zur Mindestöffnung (P64) und wieder auf, die Überhitzung pendelt zwischen 1 und 15 K.

Dieser Regler übernimmt das Ventil über den manuellen Modus der WP (P32 = 2, Öffnung P33):

* PI-Regler auf die Sauggas-Überhitzung (Ts − Verdampfungstemperatur, beides von der WP), dazu eine
  Vorsteuerung nach Kompressorfrequenz (mehr Hz → mehr Öffnung), die ein Großteil der Störungen abfängt.
* Schutzschicht vor dem Regler: zu wenig Überhitzung → zügig schließen; Heißgas-Überhitzung zu klein → Soll
  anheben; Heißgas zu heiß → Soll absenken; Not-Rückgabe an die WP bei anhaltend nassem Ansaugen.
* Rückgabe an die WP (P32 = 3) bei Abtauen, Ölrückführung, Kompressor aus, Kühlen, Anlauf, unplausiblen Werten,
  fehlender Kommunikation, Ausschalten, Neuladen und Herunterfahren von Home Assistant.
* P33 wird höchstens alle 30 s und nur bei mindestens 2 Schritten Änderung geschrieben (Speicher der WP schonen).
* Selbstlernend: Im ruhigen Betrieb kleine Sprungversuche (erst zu, dann wieder auf – die sichere Richtung),
  daraus Strecke erster Ordnung mit Totzeit, PI-Werte nach SIMC, getrennt je Frequenzbereich und behutsam
  gemittelt. Die Vorsteuerung lernt aus ruhigen Betriebspunkten (Öffnung über Frequenz).

⚠️ Stürzt Home Assistant ab oder fällt der Rechner/Stick aus, kann niemand mehr P32 = 3 schreiben: Das EEV
bleibt auf der letzten Öffnung stehen, bis Home Assistant wieder läuft (dann wird sofort zurückgegeben).

Dieses Modul enthält nur die Logik (ohne Home Assistant), damit sie sich simulieren und testen lässt.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# ------------------------------------------------------------------ Grundwerte
TAKT = 5.0               # s Abtastung
SCHREIB_ABSTAND = 30.0   # s zwischen zwei P33-Schreibvorgängen
SCHREIB_MIN = 2          # Schritte Mindeständerung
UEBERNAHME_NACH = 60.0   # s, so lange müssen alle Bedingungen erfüllt sein, bevor HA übernimmt
ANLAUF = 300.0           # s nach Kompressorstart regelt die WP (Anfangsöffnung P103, Einschwingen)
ANLAUF_MIN = 90.0        # s – frühestens dann endet der Anlauf über die Frequenz (P103 Haltezeit 60 s + Reserve)
DATEN_MAX_ALTER = 15.0   # s ohne gültige Werte → Rückgabe, sobald wieder geschrieben werden kann
HZ_MIN = 1               # Hz: erst wenn der Kompressor steht, regelt die WP (auch bei Mindestfrequenz regelt HA,
                         # damit die Vorsteuerung bei schlagartigem Frequenzabfall das Ventil mitschließt)
DSH_SCHNELL = 4.0        # K: so weit unter „Heißgas-Überhitzung mindestens“ → zügig schließen
RUECKGABE_PAUSE = 120.0  # s nach einer normalen Rückgabe
SCHLIESS_RATE = 0.5      # Schritte/s zügiges Schließen bei zu wenig Überhitzung (15 je Schreibvorgang)
FOLGE_TOL = 10           # Schritte: so weit darf die Ist-Öffnung vom geschriebenen P33 abweichen …
FOLGE_DAUER = 90.0       # s … bevor gilt: Die WP folgt P33 nicht → Rückgabe und Fehler
FOLGE_FEHLER_PAUSE = 1800.0
NOT_HYST = 0.3           # K Hysterese der Not-Rückgabe

# Grenzen und Standardwerte der Einstellungen: Schlüssel → (Name, Einheit, min, max, Schritt, Standard)
EINST = {
    "soll": ("Soll-Überhitzung", "K", 2.0, 10.0, 0.1, 4.5),
    "min_oeffnung": ("Mindestöffnung", "P", 50, 300, 1, 80),
    "max_oeffnung": ("Höchstöffnung", "P", 150, 480, 1, 400),
    "sh_min": ("Schließen unter Überhitzung", "K", 0.5, 4.0, 0.1, 1.5),
    "dsh_min": ("Heißgas-Überhitzung mindestens", "K", 5.0, 30.0, 0.5, 12.0),
    "td_hoch": ("Heißgas: ab hier mehr Öffnung", "°C", 70.0, 105.0, 1.0, 90.0),
    # Not-Rückgabe: bleibt die Überhitzung so lange unter der Schwelle, regelt wieder die WP (danach Pause)
    "not_sh": ("Not-Rückgabe unter Überhitzung", "K", 0.0, 3.0, 0.1, 0.5),
    "not_dauer": ("Not-Rückgabe nach", "s", 10, 600, 5, 60),
    "not_pause": ("Not-Rückgabe Pause", "min", 1, 240, 1, 10),
    # Früher übernehmen: Anlauf gilt als beendet, sobald der Kompressor diese Frequenz erreicht hat
    # (frühestens ANLAUF_MIN nach dem Start). 0 = immer die volle Anlaufzeit abwarten.
    "anlauf_hz": ("Übernahme ab Frequenz", "Hz", 0, 90, 1, 30),
}
STANDARD_KC = 6.0        # Schritte je K Regelabweichung
STANDARD_TI = 180.0      # s Nachstellzeit
STANDARD_FF = 2.0        # Schritte je Hz
KC_GRENZEN = (1.0, 40.0)
TI_GRENZEN = (30.0, 900.0)
FF_GRENZEN = (0.0, 8.0)

# Lernen
BAENDER = [(0, 35), (35, 45), (45, 55), (55, 200)]  # Frequenzbereiche (Hz) mit eigenen Reglerwerten
TEST_SCHRITTE = 15       # Sprunghöhe
TEST_HALTEN = 360.0      # s je Halbversuch
TEST_RUHE = 300.0        # s ruhiger Betrieb vor einem Versuch
TEST_RUHE_FEHLER = 1.5   # K höchstens Regelabweichung in der Ruhezeit (einzelne Ausschläge) …
TEST_RUHE_MITTEL = 0.5   # K … und im Mittel höchstens so weit vom Soll
TEST_HZ_SPANNE = 4       # Hz höchstens Frequenzänderung in der Ruhezeit
TEST_HZ_ABBRUCH = 6      # Hz Frequenzänderung im Versuch → Abbruch
TEST_ABSTAND = 7200.0    # s zwischen zwei Versuchen
TEST_BAND_ABSTAND = 43200.0  # s je Frequenzbereich, wenn dort schon ≥ 3 Ergebnisse vorliegen
FIT_R2_MIN = 0.5
FIT_HUB_MIN = 0.8        # K Mindestreaktion, sonst geht sie im Rauschen unter
FIT_K_GRENZEN = (0.005, 1.0)  # K je Schritt
FF_PUNKT_ABSTAND = 300.0  # s zwischen zwei Betriebspunkten für die Vorsteuerung
FF_PUNKTE = 60
FF_HZ_SPANNE_MIN = 8


@dataclass
class Messung:
    t: float                 # monotone Zeit (s)
    hz: int                  # Kompressor-Istfrequenz
    ts: float                # Sauggas °C
    te: float                # Verdampfungstemperatur °C (von der WP berechnet)
    td: float                # Heißgas °C
    tc: float                # Kondensationstemperatur °C
    eev: int                 # Ist-Öffnung (Schritte)
    p32: int | None          # aktuelle Regelart laut WP (None = unbekannt)
    heizen: bool             # 4-Wege-Ventil in Heizstellung
    abtauen: bool
    oelrueck: bool
    komp_seit: float         # s seit Kompressorstart

    @property
    def sh(self) -> float:
        return self.ts - self.te

    @property
    def dsh(self) -> float:
        return self.td - self.tc


def standard_zustand() -> dict[str, Any]:
    return {
        "an": False, "lernen": True, "aktiv": False,  # aktiv = HA hat das Ventil (P32 = 2 geschrieben)
        "einst": {k: v[5] for k, v in EINST.items()},
        "baender": [{"kc": STANDARD_KC, "ti": STANDARD_TI, "n": 0, "ts": 0.0} for _ in BAENDER],
        "ff": STANDARD_FF, "ff_punkte": [], "fits": [],
    }


def band_index(hz: float) -> int:
    for i, (lo, hi) in enumerate(BAENDER):
        if lo <= hz < hi:
            return i
    return len(BAENDER) - 1


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


# ------------------------------------------------------------------ Modell-Anpassung
def fit_fopdt(punkte: list[tuple[float, float]], du: float) -> dict[str, float] | None:
    """Strecke erster Ordnung mit Totzeit an eine Sprungantwort anpassen.

    punkte: (s seit dem Sprung, Abweichung der Überhitzung vom Ausgangswert in K); du: Sprunghöhe (Schritte).
    Ergebnis: k (K je Schritt, Vorzeichen wie gemessen), theta (s), tau (s), r2 – oder None.
    """
    if len(punkte) < 12 or du == 0:
        return None
    ys = [y for _, y in punkte]
    ym = sum(ys) / len(ys)
    sst = sum((y - ym) ** 2 for y in ys)
    if sst <= 1e-9:
        return None
    best = None
    for theta in range(0, 155, 5):
        for tau in range(15, 615, 15):
            xs = [du * (1 - math.exp(-(t - theta) / tau)) if t > theta else 0.0 for t, _ in punkte]
            sxx = sum(x * x for x in xs)
            if sxx <= 1e-9:
                continue
            k = sum(x * y for x, y in zip(xs, ys)) / sxx
            sse = sum((y - k * x) ** 2 for x, y in zip(xs, ys))
            if best is None or sse < best[0]:
                best = (sse, k, float(theta), float(tau))
    if best is None:
        return None
    sse, k, theta, tau = best
    return {"k": k, "theta": theta, "tau": tau, "r2": 1 - sse / sst}


def simc_pi(k: float, theta: float, tau: float) -> tuple[float, float]:
    """PI-Werte nach SIMC (Skogestad). Totzeit um die halbe Schreibpause und halbe Abtastung erweitert."""
    theta_e = theta + SCHREIB_ABSTAND / 2 + TAKT / 2
    tau_c = max(theta_e, 45.0)  # ruhige, robuste Auslegung
    kc = tau / (abs(k) * (tau_c + theta_e))
    ti = min(tau, 4 * (tau_c + theta_e))
    return _clamp(kc, *KC_GRENZEN), _clamp(ti, *TI_GRENZEN)


def ff_regression(punkte: list[list[float]]) -> float | None:
    """Steigung Öffnung über Frequenz aus ruhigen Betriebspunkten [hz, eev]."""
    if len(punkte) < 10:
        return None
    hz = [p[0] for p in punkte]
    if max(hz) - min(hz) < FF_HZ_SPANNE_MIN:
        return None
    ev = [p[1] for p in punkte]
    mh, me = sum(hz) / len(hz), sum(ev) / len(ev)
    sxx = sum((h - mh) ** 2 for h in hz)
    if sxx <= 0:
        return None
    return _clamp(sum((h - mh) * (e - me) for h, e in zip(hz, ev)) / sxx, *FF_GRENZEN)


# ------------------------------------------------------------------ Regler
class EevRegler:
    """Zustandsautomat AUS/WP/HA (+ Lernversuch). `schritt()` liefert, was geschrieben werden soll."""

    def __init__(self, zustand: dict[str, Any]) -> None:
        self.z = zustand                    # dauerhaft gespeichert (Einstellungen, Lernwerte, aktiv-Merker)
        for k, v in standard_zustand().items():
            self.z.setdefault(k, v)
        for k, v in EINST.items():
            self.z["einst"].setdefault(k, v[5])
        self.modus = "aus"                  # aus / wp / ha / test
        self.grund = "ausgeschaltet"
        self.i = 0.0                        # Integralanteil (inkl. Vorsteuerung), in Schritten
        self.u = None                       # aktuelle Stellgröße
        self.geschrieben: int | None = None  # zuletzt geschriebenes P33
        self.schreib_t = -1e9
        self.ok_seit: float | None = None
        self.pause_bis = 0.0
        self.letzte_daten = -1e9
        self.rueckgabe_offen = False       # Rückgabe nötig, sobald wieder geschrieben werden kann
        self.nass_seit: float | None = None
        self.folge_seit: float | None = None
        self.hz_alt: int | None = None
        self.sp_eff: float | None = None
        self.eingriff = ""                 # aktive Schutzfunktion
        self.verlauf: list[tuple[float, float, int, float, float]] = []  # (t, Regelabweichung, hz, eingriff 0/1, sh)
        self._band_test_t: dict[int, float] = {}
        self.test: dict[str, Any] | None = None
        self.test_t = -1e9
        self._anlauf_fertig = False         # Übernahme-Frequenz in diesem Kompressorlauf schon erreicht
        self._anlauf_alt = 1e9              # komp_seit des letzten Takts (fällt bei neuem Start)
        self.ff_t = -1e9
        self.meldungen: list[str] = []     # für das Logbuch (werden vom Aufrufer abgeholt)

    # -------------------------------------------------------------- Helfer
    @property
    def e(self) -> dict[str, float]:
        return self.z["einst"]

    def werte(self, hz: float) -> tuple[float, float]:
        b = self.z["baender"][band_index(hz)]
        return b["kc"], b["ti"]

    def _melde(self, text: str) -> None:
        self.meldungen.append(text)

    def _rueckgabe(self, now: float, grund: str, pause: float) -> dict[str, Any]:
        self.modus, self.grund = "wp", grund
        self.pause_bis = now + pause
        self.ok_seit = None
        self.test = None
        self.z["aktiv"] = False
        self.rueckgabe_offen = False
        self._melde(f"EEV-Regelung zurück an die WP: {grund}")
        return {"p32": 3}

    def uebernahme_fehlgeschlagen(self, now: float) -> None:
        """P33 oder P32 = 2 ließ sich nicht schreiben: WP regelt weiter, später neu versuchen."""
        self.modus, self.grund = "wp", "Übernahme fehlgeschlagen (Schreiben)"
        # Vielleicht hat die WP P32 = 2 doch übernommen (Antwort verloren): als aktiv merken, dann gibt der
        # nächste Takt zurück, falls P32 tatsächlich auf 2 steht.
        self.z["aktiv"] = True
        self.ok_seit = None
        self.pause_bis = now + RUECKGABE_PAUSE

    def _bedingungen(self, m: Messung) -> str | None:
        """None = HA darf regeln, sonst Grund, warum nicht."""
        if not m.heizen:
            return "nicht im Heizbetrieb"
        if m.abtauen:
            return "Abtauung"
        if m.oelrueck:
            return "Ölrückführung"
        if m.hz < HZ_MIN:
            return "Kompressor aus"
        if m.komp_seit < ANLAUF:
            # Pro Kompressorlauf merken, dass die Übernahme-Frequenz erreicht war – sinkt die Frequenz danach
            # wieder, gilt der Anlauf trotzdem als beendet (sonst Rückgabe/Übernahme im Wechsel).
            if m.komp_seit < self._anlauf_alt:
                self._anlauf_fertig = False
            self._anlauf_alt = m.komp_seit
            hz_grenze = self.e.get("anlauf_hz", 0)
            if hz_grenze and m.komp_seit >= ANLAUF_MIN and m.hz >= hz_grenze:
                self._anlauf_fertig = True
            if not self._anlauf_fertig:
                return "Anlauf"
        else:
            self._anlauf_alt = m.komp_seit
        if not (-5 <= m.sh <= 40 and 0 <= m.td <= 130 and -40 <= m.te <= 30 and 0 <= m.tc <= 80 and 0 <= m.eev <= 500):
            return "unplausible Messwerte"
        return None

    # -------------------------------------------------------------- Hauptschritt
    def schritt(self, m: Messung | None, now: float) -> dict[str, Any]:
        """Ein Takt. m = None: keine gültigen Daten. Ergebnis: {'p32': …, 'p33': …} (nur, was zu schreiben ist)."""
        if m is not None:
            self.letzte_daten = now
        an = bool(self.z["an"])

        # Keine Daten: nichts schreiben können; Rückgabe vormerken
        if m is None:
            if self.modus in ("ha", "test") and now - self.letzte_daten > DATEN_MAX_ALTER:
                self.rueckgabe_offen = True
                self.grund = "keine Daten von der WP"
            return {}

        # Vorgemerkte Rückgabe (Kommunikation war weg) oder Absturz-Rest: WP steht noch auf manuell
        if self.rueckgabe_offen or (self.modus not in ("ha", "test") and self.z.get("aktiv") and m.p32 == 2):
            return self._rueckgabe(now, "Kommunikation war unterbrochen" if self.rueckgabe_offen
                                   else "Rest eines früheren Laufs (P32 stand noch auf manuell)", RUECKGABE_PAUSE)

        if self.modus not in ("ha", "test") and self.z.get("aktiv") and m.p32 is not None and m.p32 != 2:
            self.z["aktiv"] = False  # WP regelt nachweislich selbst

        if not an:
            if self.modus in ("ha", "test"):
                out = self._rueckgabe(now, "ausgeschaltet", 0)
                self.modus, self.grund = "aus", "ausgeschaltet"
                return out
            self.modus, self.grund = "aus", "ausgeschaltet"
            return {}

        nicht = self._bedingungen(m)

        # ---------------------------------------------------------- WP regelt
        if self.modus in ("aus", "wp"):
            self.modus = "wp"
            if m.p32 == 2 and not self.z.get("aktiv"):
                self.grund = "P32 steht auf manuell (von Hand gesetzt) – nicht übernommen"
                return {}
            if nicht:
                self.grund, self.ok_seit = nicht, None
                return {}
            if now < self.pause_bis:
                self.grund = "Pause nach Rückgabe"
                return {}
            if self.ok_seit is None:
                self.ok_seit = now
            if now - self.ok_seit < UEBERNAHME_NACH:
                self.grund = "Übernahme vorbereitet"
                return {}
            # stoßfrei übernehmen: Stellgröße = Ist-Öffnung der WP
            self.modus, self.grund = "ha", "regelt"
            self.u = float(m.eev)
            self.i = self.u
            self.hz_alt = m.hz
            self.geschrieben, self.schreib_t = m.eev, now
            self.nass_seit = self.folge_seit = None
            self.verlauf.clear()
            self.z["aktiv"] = True
            self._melde(f"EEV-Regelung übernommen bei {m.eev} Schritten, Überhitzung {m.sh:.1f} K")
            return {"p33": m.eev, "p32": 2}

        # ---------------------------------------------------------- HA regelt (oder Lernversuch)
        if nicht:
            return self._rueckgabe(now, nicht, RUECKGABE_PAUSE if nicht in ("Anlauf", "Abtauung", "Ölrückführung",
                                                                           "Kompressor aus") else 300)
        if m.p32 is not None and m.p32 != 2:
            self.z["an"] = False
            self.modus, self.grund = "aus", "P32 wurde von außen umgestellt – Regelung ausgeschaltet"
            self.z["aktiv"] = False
            self._melde(self.grund)
            return {}

        # nasses Ansaugen dauerhaft → Not-Rückgabe
        if m.sh < self.e["not_sh"]:
            self.nass_seit = self.nass_seit or now
            if now - self.nass_seit >= self.e["not_dauer"]:
                return self._rueckgabe(now, f"Überhitzung {self.e['not_dauer']:.0f} s unter {self.e['not_sh']:g} K "
                                       "(Not-Rückgabe)", self.e["not_pause"] * 60)
        elif m.sh >= self.e["not_sh"] + NOT_HYST:  # Messrauschen an der Schwelle setzt die Zeit nicht zurück
            self.nass_seit = None

        # folgt die WP dem geschriebenen Wert?
        if self.geschrieben is not None and now - self.schreib_t > 60 and abs(m.eev - self.geschrieben) > FOLGE_TOL:
            self.folge_seit = self.folge_seit or now
            if now - self.folge_seit >= FOLGE_DAUER:
                return self._rueckgabe(now, f"WP folgt P33 nicht (Ist {m.eev}, geschrieben {self.geschrieben})",
                                       FOLGE_FEHLER_PAUSE)
        else:
            self.folge_seit = None

        if self.modus == "test":
            return self._test_schritt(m, now)

        out = self._regeln(m, now)
        return self._lernen(m, now) or out

    # -------------------------------------------------------------- PI + Vorsteuerung + Schutz
    def _regeln(self, m: Messung, now: float) -> dict[str, Any]:
        e = self.e
        dt = TAKT if self.verlauf == [] else max(1.0, min(30.0, now - self.verlauf[-1][0]))
        sp = e["soll"]
        anheben = _clamp(0.5 * (e["dsh_min"] - m.dsh), 0, 4)     # Heißgas zu kalt → mehr Überhitzung
        senken = _clamp(0.3 * (m.td - e["td_hoch"]), 0, 2)       # Heißgas zu heiß → weniger Überhitzung
        self.sp_eff = sp + anheben - senken
        fehler = m.sh - self.sp_eff                              # > 0: zu viel Überhitzung → öffnen
        kc, ti = self.werte(m.hz)

        # Schnellschluss: zu wenig Sauggas-Überhitzung oder Heißgas deutlich zu kalt (nasses Ansaugen)
        nass_sh = m.sh < e["sh_min"]
        # nur wenn auch die Sauggas-Überhitzung klein ist (kalte Druckleitung nach dem Start ist kein Nassbetrieb)
        nass_dsh = m.dsh < e["dsh_min"] - DSH_SCHNELL and m.sh < sp
        schnell = nass_sh or nass_dsh

        # Vorsteuerung: Frequenzänderung sofort in Öffnung umsetzen – beim Schnellschluss aber nicht öffnen
        if self.hz_alt is not None:
            d = self.z["ff"] * (m.hz - self.hz_alt)
            if not (schnell and d > 0):
                self.i += d
        self.hz_alt = m.hz

        self.eingriff = "Heißgas zu kalt" if anheben > 0.2 else "Heißgas heiß" if senken > 0.2 else ""
        if schnell:
            # zügig und gleichmäßig schließen, Integral mitführen
            self.eingriff = ("zu wenig Überhitzung – schließt" if nass_sh
                             else "Heißgas viel zu kalt – schließt")
            self.i -= SCHLIESS_RATE * dt
            u = self.i
        else:
            self.i += kc / ti * fehler * dt
            u = self.i + kc * fehler
        lo, hi = float(e["min_oeffnung"]), float(e["max_oeffnung"])
        u_b = _clamp(u, lo, hi)
        if u_b != u:  # Anti-Windup: Integral so zurückrechnen, dass es genau an der Grenze steht
            self.i = u_b - (0 if schnell else kc * fehler)
        self.u = u_b
        self.verlauf.append((now, fehler, m.hz, 1.0 if self.eingriff else 0.0, m.sh))
        del self.verlauf[:-120]
        return self._schreib(int(round(u_b)), now)

    def _schreib(self, ziel: int, now: float) -> dict[str, Any]:
        if self.geschrieben is not None and abs(ziel - self.geschrieben) < SCHREIB_MIN:
            return {}
        if now - self.schreib_t < SCHREIB_ABSTAND:
            return {}
        self.geschrieben, self.schreib_t = ziel, now
        return {"p33": ziel}

    # -------------------------------------------------------------- Lernen
    def _ruhig(self, now: float, dauer: float) -> bool:
        pts = [p for p in self.verlauf if now - p[0] <= dauer]
        if not pts or now - pts[0][0] < dauer - 2 * TAKT:
            return False
        hz = [p[2] for p in pts]
        mittel = sum(p[1] for p in pts) / len(pts)
        return (max(abs(p[1]) for p in pts) <= TEST_RUHE_FEHLER and abs(mittel) <= TEST_RUHE_MITTEL
                and max(hz) - min(hz) <= TEST_HZ_SPANNE and not any(p[3] for p in pts))

    def _lernen(self, m: Messung, now: float) -> dict[str, Any]:
        if not self.z.get("lernen") or self.geschrieben is None:
            return {}
        # Vorsteuerung: ruhige Betriebspunkte sammeln
        if self._ruhig(now, 180) and now - self.ff_t >= FF_PUNKT_ABSTAND:
            self.ff_t = now
            pts = self.z.setdefault("ff_punkte", [])
            pts.append([m.hz, self.geschrieben])
            del pts[:-FF_PUNKTE]
            b = ff_regression(pts)
            if b is not None:
                self.z["ff"] = round(0.7 * self.z["ff"] + 0.3 * b, 3)
        # Sprungversuch starten?
        if now - self.test_t < TEST_ABSTAND or not self._ruhig(now, TEST_RUHE):
            return {}
        bi = band_index(m.hz)
        if self.z["baender"][bi]["n"] >= 3 and now - self._band_test_t.get(bi, -1e12) < TEST_BAND_ABSTAND:
            return {}
        if now - self.schreib_t < SCHREIB_ABSTAND or self.geschrieben - TEST_SCHRITTE < self.e["min_oeffnung"]:
            return {}
        u0 = self.geschrieben
        letzte = self.verlauf[-12:]
        sh0 = sum(p[4] for p in letzte) / len(letzte)
        self.test = {"u0": u0, "sh0": sh0, "phase": 1, "start": now, "punkte": [], "hz": [m.hz], "ergebnisse": []}
        self.modus, self.grund = "test", f"Lernversuch: schließt um {TEST_SCHRITTE} Schritte"
        self.test_t = self._band_test_t[bi] = now
        self.geschrieben, self.schreib_t = u0 - TEST_SCHRITTE, now
        self.u = float(self.geschrieben)
        return {"p33": self.geschrieben}

    def _test_schritt(self, m: Messung, now: float) -> dict[str, Any]:
        t = self.test
        assert t is not None
        self.hz_alt = m.hz
        t["hz"].append(m.hz)
        abbruch = None
        if max(t["hz"]) - min(t["hz"]) > TEST_HZ_ABBRUCH:
            abbruch = "Frequenz hat sich geändert"
        elif m.sh < self.e["sh_min"]:
            abbruch = "Überhitzung zu klein"
        elif m.sh > t["sh0"] + 10:
            abbruch = "Überhitzung zu groß"
        elif m.dsh < self.e["dsh_min"] - 3:
            abbruch = "Heißgas zu kalt"
        if abbruch:
            return self._test_ende(now, f"Lernversuch abgebrochen: {abbruch}", m)
        t["punkte"].append((now - t["start"], m.sh))
        if now - t["start"] < TEST_HALTEN:
            return {}
        # Halbversuch auswerten: Ausgangswert = Mittel vor dem Sprung bzw. Ende des 1. Halbversuchs
        du = -TEST_SCHRITTE if t["phase"] == 1 else TEST_SCHRITTE
        basis = t["sh0"] if t["phase"] == 1 else t["sh_ende1"]
        fit = fit_fopdt([(s, y - basis) for s, y in t["punkte"]], du)
        if fit:
            t["ergebnisse"].append(fit)
        if t["phase"] == 1:
            t["sh_ende1"] = sum(y for _, y in t["punkte"][-12:]) / len(t["punkte"][-12:])
            t.update(phase=2, start=now, punkte=[])
            self.grund = f"Lernversuch: öffnet wieder um {TEST_SCHRITTE} Schritte"
            self.geschrieben, self.schreib_t = t["u0"], now
            self.u = float(t["u0"])
            return {"p33": t["u0"]}
        return self._test_ende(now, None, m)

    def _test_ende(self, now: float, abbruch: str | None, m: Messung) -> dict[str, Any]:
        t = self.test or {}
        self.test = None
        self.modus, self.grund = "ha", "regelt"
        # stoßfrei weiter: Integral auf die aktuelle Öffnung
        kc, _ = self.werte(m.hz)
        cur = float(self.geschrieben if self.geschrieben is not None else m.eev)
        self.i = cur - kc * (m.sh - (self.sp_eff or self.e["soll"]))
        self.verlauf.clear()
        if abbruch:  # nicht blind zurückfahren – der Regler übernimmt stoßfrei ab der aktuellen Öffnung
            self._melde(abbruch)
            return {}
        gute = [f for f in t.get("ergebnisse", [])
                if f["r2"] >= FIT_R2_MIN and f["k"] < 0 and FIT_K_GRENZEN[0] <= -f["k"] <= FIT_K_GRENZEN[1]
                and -f["k"] * TEST_SCHRITTE >= FIT_HUB_MIN]
        if not gute:
            self._melde("Lernversuch ohne verwertbares Ergebnis (Reaktion zu klein oder zu unruhig)")
            return {}
        k = sum(f["k"] for f in gute) / len(gute)
        theta = sum(f["theta"] for f in gute) / len(gute)
        tau = sum(f["tau"] for f in gute) / len(gute)
        kc_neu, ti_neu = simc_pi(k, theta, tau)
        bi = band_index(sum(t["hz"]) / len(t["hz"]))
        b = self.z["baender"][bi]
        w = 0.5 if b["n"] < 3 else 0.3
        kc = _clamp((1 - w) * b["kc"] + w * kc_neu, b["kc"] / 1.5, b["kc"] * 1.5)
        ti = _clamp((1 - w) * b["ti"] + w * ti_neu, b["ti"] / 1.5, b["ti"] * 1.5)
        b.update(kc=round(_clamp(kc, *KC_GRENZEN), 2), ti=round(_clamp(ti, *TI_GRENZEN), 1), n=b["n"] + 1)
        fits = self.z.setdefault("fits", [])
        fits.append({"band": bi, "k": round(k, 4), "theta": theta, "tau": tau,
                     "r2": round(min(f["r2"] for f in gute), 2), "kc": b["kc"], "ti": b["ti"]})
        del fits[:-20]
        lo, hi = BAENDER[bi]
        self._melde(f"Gelernt ({lo}–{hi} Hz): Strecke {k:.3f} K/Schritt, Totzeit {theta:.0f} s, "
                    f"Zeitkonstante {tau:.0f} s → Kc {b['kc']:.1f} Schritte/K, Ti {b['ti']:.0f} s")
        return {}

    # -------------------------------------------------------------- Status
    def info(self) -> dict[str, Any]:
        return {
            "modus": self.modus, "grund": self.grund, "soll_wirksam": None if self.sp_eff is None else round(self.sp_eff, 1),
            "stellgroesse": None if self.u is None else round(self.u), "geschrieben": self.geschrieben,
            "schutz": self.eingriff, "vorsteuerung": self.z["ff"],
            "baender": [{"hz": f"{lo}–{hi}", "kc": b["kc"], "ti": b["ti"], "gelernt": b["n"]}
                        for (lo, hi), b in zip(BAENDER, self.z["baender"])],
            "letzte_lernergebnisse": list(reversed(self.z.get("fits", [])[-5:])),
        }
