"""Pumpe beim Abtauen hochfahren.

Beim Abtauen holt sich die WP die Wärme aus dem Heizwasser; der Vorlauf fällt dabei einige Kelvin unter den
Rücklauf. Mit mehr Durchfluss fällt er weniger, das kalte Wasser verteilt sich (z. B. über ein Überströmventil in
einen Rücklaufpuffer) und die Abtauung bekommt mehr Wärme.

Umsetzung über den Testbereich des Protokolls (0x1A00 + 11/12, „C1 pump speed enabled / percentage“): Die
Drehzahl wird nur vorgegeben, kein Parameter im EEPROM geändert. Vorgabe beim Ende der Abtauung + Nachlauf
zurücknehmen, ebenso beim Ausschalten der Funktion, beim Start und beim Beenden von Home Assistant.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

REG_EIN = 0x1A00 + 11      # C1 pump speed enabled (0/1)
REG_PROZENT = 0x1A00 + 12  # C1 pump speed percentage (0–100)
PRUEF_S = 45               # nach so vielen Sekunden prüfen, ob die WP die Drehzahl übernommen hat

EINST = {
    "drehzahl": ("Abtaupumpe Drehzahl", "%", 40, 100, 5, 80),
    "nachlauf": ("Abtaupumpe Nachlauf", "s", 0, 600, 30, 120),
}


def standard() -> dict[str, Any]:
    return {"an": False, "drehzahl": 80, "nachlauf": 120, "phase": None, "seit": None, "ende": None,
            "q_vorher": None, "q_max": None, "geprueft": False, "letzt": None, "anzahl": 0}


def _f(x: float | None) -> str:
    return "?" if x is None else f"{x:.1f}".replace(".", ",")


class Abtaupumpe:
    def __init__(self, z: dict[str, Any]) -> None:
        for k, v in standard().items():
            z.setdefault(k, v)
        self.z = z

    @property
    def aktiv(self) -> bool:
        return self.z["phase"] == "aktiv"

    def tick(self, jetzt: datetime, *, abtauen: bool | None, pumpe: float | None,
             q: float | None) -> tuple[list[tuple[int, int]], str | None]:
        """Ergebnis: (Schreibvorgänge [(Register, Wert)], Logbuch-Text)."""
        z = self.z
        if self.aktiv:
            if q is not None:
                z["q_max"] = max(z["q_max"] or 0, q)
            text = None
            if not z["geprueft"] and jetzt - datetime.fromisoformat(z["seit"]) >= timedelta(seconds=PRUEF_S):
                z["geprueft"] = True
                # Register 4611 zeigt nur den Wert der WP-eigenen Regelung, nicht die Vorgabe (gesehen 05.12.:
                # 40 % angezeigt, Durchfluss 14,1 → 24,3 l/min). Deshalb am Durchfluss prüfen.
                if z["q_vorher"] and q is not None and q < z["q_vorher"] * 1.15:
                    text = (f"Abtaupumpe: Der Durchfluss steigt nicht ({_f(z['q_vorher'])} → {_f(q)} l/min) – "
                            f"die WP übernimmt die Drehzahl offenbar nicht")
            if not z["an"]:
                return self._zurueck(jetzt, "Funktion ausgeschaltet")
            if abtauen:
                z["ende"] = None
                return [], text
            if z["ende"] is None:
                z["ende"] = jetzt.isoformat()
            if jetzt - datetime.fromisoformat(z["ende"]) >= timedelta(seconds=z["nachlauf"]):
                return self._zurueck(jetzt, None)
            return [], text
        if z["an"] and abtauen:
            z.update(phase="aktiv", seit=jetzt.isoformat(), ende=None, q_vorher=q, q_max=q, geprueft=False)
            return ([(REG_PROZENT, int(z["drehzahl"])), (REG_EIN, 1)],
                    f"Abtaupumpe: Abtauung – Pumpe auf {z['drehzahl']} %")
        return [], None

    def _zurueck(self, jetzt: datetime, grund: str | None) -> tuple[list[tuple[int, int]], str]:
        z = self.z
        z["anzahl"] = z.get("anzahl", 0) + 1
        z["letzt"] = (f"{datetime.fromisoformat(z['seit']):%d.%m. %H:%M} Abtauung: Pumpe {z['drehzahl']} %, "
                      f"Durchfluss {_f(z['q_vorher'])} → {_f(z['q_max'])} l/min")
        z.update(phase=None, ende=None)
        return [(REG_EIN, 0)], "Abtaupumpe: Vorgabe zurückgenommen" + (f" ({grund})" if grund else "")

    def notaus(self) -> list[tuple[int, int]]:
        """Beim Start und Beenden von HA: Vorgabe immer zurücknehmen (falls ein früherer Lauf sie stehen ließ)."""
        self.z.update(phase=None, ende=None)
        return [(REG_EIN, 0)]
