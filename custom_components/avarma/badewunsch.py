"""Badewunsch: Brauchwasser auf Knopfdruck auf Badetemperatur bringen.

Ablauf (reine Logik, ohne Home Assistant; die Schreibvorgänge führt der Coordinator aus):
1. Start: Warmwasser-Soll P04 kurz auf die Anstoß-Temperatur (60 °C), damit die WP trotz Hysterese (P07)
   sofort mit der Warmwasserbereitung beginnt.
2. Nach der Anstoßzeit (5 min) P04 auf die Badetemperatur (50 °C) – die WP heizt bis dahin weiter.
3. Ist das Brauchwasser warm genug, P04 auf den Normalwert (45 °C). Fertig.
Sicherheitsnetz: Nach der Höchstdauer wird ebenfalls auf den Normalwert gestellt.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

EINST = {  # Schlüssel: (Name, Einheit, min, max, Schritt, Standard)
    "ziel": ("Badewunsch Temperatur", "°C", 35, 60, 1, 50),
    "normal": ("Brauchwasser Normal-Soll", "°C", 30, 60, 1, 45),
    "anstoss": ("Badewunsch Anstoß-Temperatur", "°C", 40, 65, 1, 60),
    "anstoss_min": ("Badewunsch Anstoßdauer", "min", 1, 30, 1, 5),
    "max_min": ("Badewunsch Höchstdauer", "min", 30, 360, 10, 180),
}
P04 = 4  # Warmwasser-Soll
WP_FERTIG_S = 120     # so lange nicht mehr im Warmwasserbetrieb → die WP hat die Bereitung beendet
WP_FERTIG_K = 1.5     # … dann reicht auch ein Wert bis so weit unter dem Ziel (Fühler zeigt 0,5-K-Schritte)


def standard() -> dict[str, Any]:
    return {k: v[5] for k, v in EINST.items()} | {"phase": None, "start": None, "anstoss_bis": None,
                                                   "ergebnis": None, "ende": None}


def _f(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


class Badewunsch:
    def __init__(self, z: dict[str, Any]) -> None:
        for k, v in standard().items():
            z.setdefault(k, v)
        self.z = z

    @property
    def aktiv(self) -> bool:
        return self.z["phase"] in ("anstoss", "heizt")

    def starten(self, jetzt: datetime, tdhw: float | None) -> tuple[list[tuple[int, int]], str]:
        """Ergebnis: (Schreibvorgänge [(P, Wert)], Logbuch-Text)."""
        z = self.z
        if self.aktiv:
            return [], "Badewunsch läuft schon"
        if tdhw is not None and tdhw >= z["ziel"]:
            z.update(phase=None, ergebnis=f"Wasser war schon warm ({_f(tdhw)} °C)", ende=jetzt.isoformat())
            return [], f"Badewunsch: Brauchwasser hat schon {_f(tdhw)} °C – kein Aufheizen nötig"
        z.update(phase="anstoss", start=jetzt.isoformat(), ergebnis=None, ende=None, ww_gesehen=False, ww_aus_seit=None,
                 anstoss_bis=(jetzt + timedelta(minutes=z["anstoss_min"])).isoformat())
        return [(P04, int(z["anstoss"]))], (f"Badewunsch gestartet: Warmwasser-Soll {z['anstoss']} °C für "
                                            f"{z['anstoss_min']} min, dann {z['ziel']} °C")

    def tick(self, jetzt: datetime, tdhw: float | None,
             betrieb: str | None = None) -> tuple[list[tuple[int, int]], str | None, bool]:
        """Ergebnis: (Schreibvorgänge, Logbuch-Text oder None, fertig = Badewasser bereit)."""
        z = self.z
        if not self.aktiv:
            return [], None, False
        start = datetime.fromisoformat(z["start"])
        if jetzt - start >= timedelta(minutes=z["max_min"]):
            stand = "?" if tdhw is None else _f(tdhw)
            z.update(phase=None, ergebnis=f"abgebrochen nach {z['max_min']} min bei {stand} °C", ende=jetzt.isoformat())
            return [(P04, int(z["normal"]))], (f"Badewunsch abgebrochen: nach {z['max_min']} min erst {stand} °C – "
                                               f"Warmwasser-Soll wieder {z['normal']} °C"), False
        if z["phase"] == "anstoss" and jetzt >= datetime.fromisoformat(z["anstoss_bis"]):
            z["phase"] = "heizt"
            return [(P04, int(z["ziel"]))], f"Badewunsch: Warmwasser-Soll auf {z['ziel']} °C", False
        if betrieb == "Warmwasser":
            z["ww_gesehen"], z["ww_aus_seit"] = True, None
        elif z.get("ww_gesehen") and betrieb is not None and not z.get("ww_aus_seit"):
            z["ww_aus_seit"] = jetzt.isoformat()
        wp_fertig = (z["phase"] == "heizt" and z.get("ww_aus_seit") and tdhw is not None
                     and tdhw >= z["ziel"] - WP_FERTIG_K
                     and jetzt - datetime.fromisoformat(z["ww_aus_seit"]) >= timedelta(seconds=WP_FERTIG_S))
        if z["phase"] == "heizt" and tdhw is not None and (tdhw >= z["ziel"] or wp_fertig):
            dauer = int((jetzt - start).total_seconds() // 60)
            z.update(phase=None, ergebnis=f"bereit um {jetzt:%H:%M} ({_f(tdhw)} °C nach {dauer} min)",
                     ende=jetzt.isoformat())
            return [(P04, int(z["normal"]))], (f"Badewasser bereit: {_f(tdhw)} °C nach {dauer} min – "
                                               f"Warmwasser-Soll wieder {z['normal']} °C"), True
        return [], None, False

    def abbrechen(self, jetzt: datetime) -> tuple[list[tuple[int, int]], str | None]:
        z = self.z
        if not self.aktiv:
            return [], None
        z.update(phase=None, ergebnis="von Hand beendet", ende=jetzt.isoformat())
        return [(P04, int(z["normal"]))], f"Badewunsch beendet – Warmwasser-Soll wieder {z['normal']} °C"

    def status(self, jetzt: datetime, tdhw: float | None, soll: float | None, betrieb: str | None,
               ww_aktiv: bool | None) -> str:
        z = self.z
        t = "–" if tdhw is None else f"{_f(tdhw)} °C"
        if z["phase"] == "anstoss":
            return f"{t} · 🛁 Badewunsch: Anstoß mit {z['anstoss']} °C bis {datetime.fromisoformat(z['anstoss_bis']):%H:%M}"
        if z["phase"] == "heizt":
            return f"{t} · 🛁 Badewunsch: heizt auf {z['ziel']} °C"
        teile = [t]
        if ww_aktiv is False:
            teile.append("Warmwasser ist an der WP ausgeschaltet")
        elif betrieb == "Warmwasser":
            teile.append("WP heizt Brauchwasser")
        elif soll is not None:
            teile.append(f"Soll {soll:g} °C")
        if z["ergebnis"] and z["ende"] and jetzt - datetime.fromisoformat(z["ende"]) < timedelta(hours=3):
            teile.append(f"Badewunsch {z['ergebnis']}")
        return " · ".join(teile)
