# Ideen und offene Punkte

Merkliste für die Weiterentwicklung dieses Forks. Stand: 3. Dezember 2026.

## Geplant / vorgemerkt

- **Preissteuerung mit Tibber (Börsenstrompreis):** In günstigen Stunden vorladen (Heizkurve bzw. P09 leicht anheben, Warmwasser), in teuren Stunden absenken oder pausieren. Grundlage: Tibber-Preise in Home Assistant (`tibber_prices` ist installiert) und der vorhandene Einsparungs-/Regelungsteil der Integration. Anlass: Am Morgen des 3.12. musste die WP wegen hoher Börsenpreise von Hand ausgeschaltet werden.

## EEV-Regler

- **Sprunghöhe beim Lernversuch an die gelernte Empfindlichkeit anpassen:** Ziel ±2 K statt fest 15 Schritte (bei 0,2–0,3 K/Schritt also etwa 7–10 Schritte). Abbruch des Versuchs relativ zum Soll (−2 K / +6 K) statt an „Schließen unter Überhitzung“.
- **Kc/Ti je Frequenzbereich als Einstellung**, um gelernte Werte zu prüfen oder von Hand zu setzen.
- **Vorwarnung über den Vorlauf:** Die WP zieht die Frequenz schlagartig aufs Minimum, sobald der Vorlauf 1 K über Soll liegt. Ab etwa 0,7 K Überschreitung das Ventil vorsorglich etwas zurücknehmen (Vorlauf-Soll der WP/OTC dafür zuverlässig auslesen).
- **Watchdog außerhalb von Home Assistant** (z. B. ESP am RS485-Bus), der P32 = 3 schreibt, wenn Home Assistant schweigt – deckt das Restrisiko bei einem Absturz ab.

## Zu klären an der Anlage

- **Wird P33 dauerhaft gespeichert (Speicherverschleiß)?** Test: Regler aus, P33 auf 237, am Display prüfen, WP stromlos, danach erneut ablesen.
- Ergebnis der ersten Nacht (2./3.12.): durchgehend geregelt, Überhitzung im Stundenmittel 3,9–4,3 K, Heißgas-Überhitzung 12–17 K, gelernt 0,19–0,30 K/Schritt, Kc 2,7–2,9, Vorsteuerung 2,7 Schritte/Hz.

## Sonstiges

- **GitHub-Action für Releases** bei jeder Versionsänderung, damit HACS Versionsnummern statt Commit-Kennungen zeigt.
- **Rückmeldung an KaHu85** (Original-Autor) mit Link auf „Was ist neu in diesem Fork“, ggf. Pull Request ins Original.
- Außenfühler der WP: Spitzen von +1–1,5 K beim Hochfahren des Kompressors deuten auf den Einbauort (warme Luft vom Gerät) hin.
