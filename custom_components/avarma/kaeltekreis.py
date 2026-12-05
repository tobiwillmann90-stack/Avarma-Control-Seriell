"""Kältekreis-Ampel: bewertet über ein gleitendes Fenster, wie gut der Kältekreis gerade läuft.

Grün = alles im guten Bereich, Gelb = ein Wert außerhalb, aber unkritisch, Rot = ein Wert kritisch.
Bewertet wird nur im Heizbetrieb bei laufendem Kompressor nach dem Anlauf, nicht beim Abtauen.
Gemittelt wird über FENSTER_S, damit kurze Ausreißer (Frequenzwechsel, Messrauschen) nicht blinken.

Kriterien (Mittelwerte im Fenster):
- Sauggas-Überhitzung (Ts − Te): nasses Ansaugen bzw. Unterversorgung des Verdampfers
- Heißgas-Überhitzung (Td − Tc): nasse Verdichtung (Grenze = EEV-Einstellung „Heißgas-Überhitzung mindestens“)
- Heißgastemperatur Td: Verdichter-/Ölbelastung (Grenze = EEV-Einstellung „Heißgas: ab hier mehr Öffnung“)
- Unterkühlung (Tc − Ty): Füllmenge / Kältemittel im Verflüssiger
- Abstand Außenluft − Verdampfung: Vereisung / Luftseite
"""

from __future__ import annotations

from collections import deque
from typing import Any

FENSTER_S = 120
ANLAUF_S = 600       # so lange nach dem Kompressorstart nicht bewerten (Druckleitung noch kalt)

GRUEN, GELB, ROT, GRAU = "grün", "gelb", "rot", "grau"
_RANG = {GRUEN: 0, GELB: 1, ROT: 2}


def _bereich(wert: float, gruen: tuple[float, float], gelb: tuple[float, float]) -> str:
    if gruen[0] <= wert <= gruen[1]:
        return GRUEN
    if gelb[0] <= wert <= gelb[1]:
        return GELB
    return ROT


def grenzen(dsh_min: float = 12.0, td_hoch: float = 90.0) -> dict[str, tuple[str, tuple, tuple]]:
    """Name → (Bezeichnung, grüner Bereich, gelber Bereich); außerhalb des gelben = rot."""
    return {
        "sh": ("Sauggas-Überhitzung", (1.5, 8.0), (0.8, 12.0)),
        "dsh": ("Heißgas-Überhitzung", (dsh_min, 45.0), (dsh_min - 4.0, 55.0)),
        "td": ("Heißgastemperatur", (-50.0, td_hoch), (-50.0, td_hoch + 10.0)),
        "uk": ("Unterkühlung", (1.0, 15.0), (0.5, 20.0)),
        "abstand": ("Abstand Luft–Verdampfung", (-5.0, 11.0), (-10.0, 15.0)),
    }


class Ampel:
    def __init__(self) -> None:
        self.werte: deque[tuple[float, dict[str, float]]] = deque()
        self.farbe = GRAU
        self.text = "Kompressor aus"
        self.details: dict[str, Any] = {}

    def bewerte(self, now: float, *, laeuft: bool | None, heizen: bool, abtauen: bool, laufzeit: float | None,
                messung: dict[str, float | None], dsh_min: float = 12.0, td_hoch: float = 90.0) -> str:
        if not laeuft:
            return self._grau("Kompressor aus")
        if abtauen:
            return self._grau("Abtauung")
        if not heizen:
            return self._grau("nicht im Heizbetrieb")
        if laufzeit is not None and laufzeit < ANLAUF_S:
            return self._grau(f"Anlauf ({int(laufzeit // 60)} von {ANLAUF_S // 60} min)")
        if any(v is None for v in messung.values()):
            return self._grau("Messwerte fehlen")
        self.werte.append((now, dict(messung)))  # type: ignore[arg-type]
        while self.werte and self.werte[0][0] < now - FENSTER_S:
            self.werte.popleft()
        mittel = {k: sum(w[k] for _, w in self.werte) / len(self.werte) for k in messung}
        g = grenzen(dsh_min, td_hoch)
        bewertung = {k: _bereich(mittel[k], g[k][1], g[k][2]) for k in g}
        schlimmste = max(bewertung.values(), key=_RANG.get)
        gruende = [f"{g[k][0]} {mittel[k]:.1f}".replace(".", ",") + (" °C" if k == "td" else " K")
                   for k in g if bewertung[k] == schlimmste and schlimmste != GRUEN]
        self.farbe = schlimmste
        self.text = "Kältekreis läuft gut" if schlimmste == GRUEN else ", ".join(gruende)
        self.details = {g[k][0]: {"mittel": round(mittel[k], 1), "bewertung": bewertung[k],
                                  "gruen": list(g[k][1]), "gelb": list(g[k][2])} for k in g}
        return self.farbe

    def _grau(self, text: str) -> str:
        self.werte.clear()
        self.farbe, self.text, self.details = GRAU, text, {}
        return GRAU
