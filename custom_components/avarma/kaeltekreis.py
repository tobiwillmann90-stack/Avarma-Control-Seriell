"""Kältekreis-Ampel: bewertet über ein gleitendes Fenster, wie gut der Kältekreis gerade läuft.

Grün = alles im guten Bereich, Gelb = ein Wert außerhalb, aber unkritisch, Rot = ein Wert kritisch.
Bewertet wird nur im Heizbetrieb bei laufendem Kompressor nach dem Anlauf, nicht beim Abtauen und nicht in den
ersten Minuten danach. Gemittelt wird über FENSTER_S, damit kurze Ausreißer nicht blinken.

Die Grenzen hängen von der Last ab: Bei hoher Kompressorfrequenz brauchen Verdampfer und Verflüssiger mehr
Temperaturdifferenz, und die Unterkühlung steigt (gemessen am LHT/Avarma 6 kW, Dez. 2026: unter 45 Hz
Unterkühlung ~5 K und Kondensation 1–2 K über Vorlauf; bei 75–90 Hz 10–20 K bzw. bis 13 K).
"""

from __future__ import annotations

from collections import deque
from typing import Any

FENSTER_S = 120
ANLAUF_S = 600       # so lange nach dem Kompressorstart nicht bewerten (Druckleitung noch kalt)
NACH_ABTAU_S = 300   # so lange nach einer Abtauung nicht bewerten (4-Wege-Ventil, Übergangswerte)
VOLLLAST_HZ = 45     # ab dieser mittleren Frequenz gelten die Volllast-Grenzen

GRUEN, GELB, ROT, GRAU = "grün", "gelb", "rot", "grau"
_RANG = {GRUEN: 0, GELB: 1, ROT: 2}
EINHEIT = {"td": "°C"}


def _bereich(wert: float, gruen: tuple[float, float], gelb: tuple[float, float]) -> str:
    if gruen[0] <= wert <= gruen[1]:
        return GRUEN
    if gelb[0] <= wert <= gelb[1]:
        return GELB
    return ROT


def grenzen(volllast: bool, dsh_min: float = 12.0, td_hoch: float = 90.0) -> dict[str, tuple[str, tuple, tuple]]:
    """Name → (Bezeichnung, grüner Bereich, gelber Bereich); außerhalb des gelben = rot."""
    return {
        "sh": ("Sauggas-Überhitzung", (1.5, 8.0), (0.8, 12.0)),
        "dsh": ("Heißgas-Überhitzung", (dsh_min, 45.0), (dsh_min - 4.0, 55.0)),
        "td": ("Heißgastemperatur", (-50.0, td_hoch), (-50.0, td_hoch + 10.0)),
        "uk": ("Unterkühlung", (1.0, 20.0) if volllast else (1.0, 10.0), (0.5, 25.0) if volllast else (0.5, 15.0)),
        "abstand": ("Abstand Luft–Verdampfung", (-5.0, 11.0) if volllast else (-5.0, 8.0),
                    (-10.0, 15.0) if volllast else (-10.0, 12.0)),
        "th_vl": ("Kondensation über Vorlauf", (-1.0, 10.0) if volllast else (-1.0, 4.0),
                  (-3.0, 15.0) if volllast else (-3.0, 8.0)),
        "spreizung": ("Spreizung Heizwasser", (2.0, 8.0), (1.0, 10.0)),
    }


class Ampel:
    def __init__(self) -> None:
        self.werte: deque[tuple[float, dict[str, float]]] = deque()
        self.farbe = GRAU
        self.text = "Kompressor aus"
        self.details: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self._abtau_ende: float | None = None
        self._abtau_vorher = False

    def bewerte(self, now: float, *, laeuft: bool | None, heizen: bool, abtauen: bool, laufzeit: float | None,
                messung: dict[str, float | None], hz: float | None = None, hub: float | None = None,
                warmwasser: bool = False,
                dsh_min: float = 12.0, td_hoch: float = 90.0) -> str:
        if abtauen:
            self._abtau_vorher = True
            return self._grau("Abtauung")
        if self._abtau_vorher:
            self._abtau_vorher, self._abtau_ende = False, now
        if not laeuft:
            return self._grau("Kompressor aus")
        if warmwasser:
            # Speicherwendel, hoher Vorlauf: andere Verhältnisse als im Heizbetrieb – nicht bewerten
            return self._grau("Warmwasserbereitung (wird nicht bewertet)")
        if not heizen:
            return self._grau("nicht im Heizbetrieb")
        if laufzeit is not None and laufzeit < ANLAUF_S:
            return self._grau(f"Anlauf ({int(laufzeit // 60)} von {ANLAUF_S // 60} min)")
        if self._abtau_ende is not None and now - self._abtau_ende < NACH_ABTAU_S:
            return self._grau("nach der Abtauung")
        if any(v is None for v in messung.values()) or hz is None:
            return self._grau("Messwerte fehlen")
        self.werte.append((now, {**messung, "_hz": hz}))  # type: ignore[dict-item]
        while self.werte and self.werte[0][0] < now - FENSTER_S:
            self.werte.popleft()
        mittel = {k: sum(w[k] for _, w in self.werte) / len(self.werte) for k in (*messung, "_hz")}
        volllast = mittel["_hz"] >= VOLLLAST_HZ
        g = grenzen(volllast, dsh_min, td_hoch)
        bewertung = {k: _bereich(mittel[k], g[k][1], g[k][2]) for k in g}
        schlimmste = max(bewertung.values(), key=_RANG.get)
        gruende = [f"{g[k][0]} {mittel[k]:.1f}".replace(".", ",") + f" {EINHEIT.get(k, 'K')}"
                   for k in g if bewertung[k] == schlimmste and schlimmste != GRUEN]
        self.farbe = schlimmste
        self.text = "Kältekreis läuft gut" if schlimmste == GRUEN else ", ".join(gruende)
        self.details = {g[k][0]: {"mittel": round(mittel[k], 1), "einheit": EINHEIT.get(k, "K"),
                                  "bewertung": bewertung[k], "gruen": list(g[k][1]), "gelb": list(g[k][2])}
                        for k in g}
        self.info = {"frequenz_mittel": round(mittel["_hz"]), "grenzen": "Volllast" if volllast else "Teillast",
                     "temperaturhub": None if hub is None else round(hub, 1)}
        return self.farbe

    def _grau(self, text: str) -> str:
        self.werte.clear()
        self.farbe, self.text, self.details, self.info = GRAU, text, {}, {}
        return GRAU
