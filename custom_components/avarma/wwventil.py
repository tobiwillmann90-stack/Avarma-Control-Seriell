"""WW-Ventil zurückstellen: nach der Warmwasserbereitung die WP kurz aus- und wieder einschalten.

Hintergrund (beobachtet 04.12.): Nach der Warmwasserbereitung lässt die WP das Umschaltventil G1 in Stellung
Warmwasser stehen, bis sie wieder heizt. Über das offene Ventil zirkuliert Speicherwasser durch Schwerkraft bis in
die Außeneinheit und kühlt dort ab. Das Ventil hat eine Federrückstellung: Schaltet man die WP kurz aus, fällt es
in die Heizstellung. Nach der Warmwasserbereitung steht der Kompressor ohnehin in der Sperrzeit.

Ablauf (reine Logik, der Coordinator schreibt):
- Lief der Kompressor im Warmwasserbetrieb und steht er jetzt seit WARTEN_S, ist G1 noch an, keine Abtauung,
  WP eingeschaltet → WP aus (P0 = 0).
- Nach der eingestellten Aus-Dauer → WP wieder ein (P0 = 1). Das Wiedereinschalten wird so lange wiederholt, bis es
  klappt; auch nach einem Neustart von Home Assistant und beim Beenden.
- Hat jemand anderes die WP ausgeschaltet, wird nichts angefasst.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

WARTEN_S = 60            # so lange muss der Kompressor nach dem Warmwasser stehen
EINST = {"dauer": ("WW-Ventil Aus-Dauer", "s", 30, 300, 10, 60)}


def standard() -> dict[str, Any]:
    return {"an": False, "dauer": 60, "phase": None, "aus_seit": None, "ww_lief": False, "steht_seit": None,
            "letzt": None, "anzahl": 0}


class WwVentil:
    def __init__(self, z: dict[str, Any]) -> None:
        for k, v in standard().items():
            z.setdefault(k, v)
        self.z = z

    @property
    def wp_ist_aus(self) -> bool:
        """Wir haben die WP ausgeschaltet und noch nicht wieder ein."""
        return self.z["phase"] == "aus"

    def tick(self, jetzt: datetime, *, ein: bool | None, komp: bool | None, modus: int | None, g1: bool | None,
             abtauen: bool, bad_anstoss: bool = False) -> tuple[int | None, str | None]:
        """Ergebnis: (Wert für P0 oder None, Logbuch-Text oder None)."""
        z = self.z
        if z["phase"] == "aus":  # Wiedereinschalten hat immer Vorrang – auch wenn die Funktion inzwischen aus ist
            if jetzt - datetime.fromisoformat(z["aus_seit"]) >= timedelta(seconds=z["dauer"]):
                return 1, None
            return None, None
        if not z["an"] or None in (ein, komp, modus, g1):
            z["steht_seit"] = None
            return None, None
        if komp:
            z["steht_seit"] = None
            if modus == 1 and not abtauen:
                z["ww_lief"] = True
            return None, None
        if not g1:
            z["ww_lief"], z["steht_seit"] = False, None   # Ventil steht schon auf Heizen
            return None, None
        if not z["ww_lief"] or not ein or abtauen or bad_anstoss:
            return None, None
        if z["steht_seit"] is None:
            z["steht_seit"] = jetzt.isoformat()
            return None, None
        if jetzt - datetime.fromisoformat(z["steht_seit"]) < timedelta(seconds=WARTEN_S):
            return None, None
        return 0, f"WW-Ventil zurückstellen: WP für {z['dauer']} s aus (nach der Warmwasserbereitung steht G1 noch auf Warmwasser)"

    def ausgeschaltet(self, jetzt: datetime) -> None:
        self.z.update(phase="aus", aus_seit=jetzt.isoformat(), ww_lief=False, steht_seit=None)

    def eingeschaltet(self, jetzt: datetime) -> str:
        z = self.z
        z.update(phase=None, aus_seit=None, pruefen=(jetzt + timedelta(seconds=30)).isoformat())
        z["anzahl"] = z.get("anzahl", 0) + 1
        z["letzt"] = f"{jetzt:%d.%m. %H:%M}: aus/ein"
        return "WW-Ventil zurückstellen: WP wieder eingeschaltet"

    def pruefen(self, jetzt: datetime, g1: bool | None) -> str | None:
        """30 s nach dem Wiedereinschalten: steht das Ventil auf Heizen? (Ergebnis für Logbuch/Anzeige)"""
        z = self.z
        if not z.get("pruefen") or g1 is None or jetzt < datetime.fromisoformat(z["pruefen"]):
            return None
        z["pruefen"] = None
        z["letzt"] += " – Ventil auf Heizen" if not g1 else " – ⚠️ Ventil steht wieder auf Warmwasser"
        return None if not g1 else ("WW-Ventil zurückstellen: Nach dem Wiedereinschalten hat die WP G1 wieder auf "
                                    "Warmwasser gestellt – das Aus/Ein hilft bei dieser WP nicht")
