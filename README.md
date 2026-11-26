# Dienstkern

Gemeinsame Grundlage für Programme, die Dienste eines Rechners starten, anhalten und beobachten. Der Kern hält fest,
was laufen soll, startet zuerst, was ein Dienst braucht, startet nach einem Absturz begrenzt neu, misst Speicher und
Prozessorlast je Dienst und schreibt je Dienst ein eigenes Protokoll. Woher die Dienste kommen und wer sie sehen darf,
entscheidet das Programm darüber.

## Zusammenspiel

Der Dienstkern ist die Grundlage von [Maschinenraum](https://github.com/HalloWelt42/maschinenraum) und
[Stellwerk](https://github.com/HalloWelt42/stellwerk). Beide nutzen dieselbe Dienststeuerung, haben aber getrennte
Aufgaben:

| Programm | Verwaltet | Anbindung |
|---|---|---|
| Maschinenraum | KI-Dienste, etwa die des [Klangwerks](https://github.com/HalloWelt42/klangwerk) | meldet Fähigkeiten und Speicherbedarf an die [Leitstelle](https://github.com/HalloWelt42/leitstelle) |
| Stellwerk | eigene Webapps, nativ oder mit Docker | keine; die Webapps nutzen KI nur über die Leitstelle |

## Was der Kern bietet

| Modul | Inhalt |
|---|---|
| `vorlage` | `Vorlage` eines Dienstes (Befehl, Port oder Prüfung, Umgebung, Abhängigkeiten), Lesen von TOML-Dateien mit lesbaren Fehlern; unbekannte Felder sind ein Fehler |
| `dienst` | ein Dienst: starten in eigener Prozessgruppe und Umgebung, prüfen, anhalten (Signal oder eigener Befehl), messen, `Bericht` |
| `verwalter` | alle Dienste eines Programms: Runde, Neustartregeln, Sollzustand, Abhängigkeiten, Reihenfolge |
| `zustand` | Zustände, Sollzustand und Prozessgruppen in einer Datei, die Neustarts übersteht |
| `messen` | Prozesstabelle, Speicher eines Prozesses (fest: physischer Fußabdruck auf dem Mac, PSS auf Linux; dazu auf dem Mac aus demselben Aufruf die eingeblendeten Dateien im Arbeitsspeicher, die das System freigeben kann), lesbarer Programmname aus der Befehlszeile, Prozess hinter einem Port |
| `web` | Schutz der lokalen Schnittstelle, Auslieferung der Oberfläche, Protokollauszüge |
| `speicherwache` | harte Speichergrenze je Dienst und Notaus bei knappem Rechner: misst im eigenen Takt (Vorgabe 1 s) den Fußabdruck aller Prozesse eines Dienstes; über der Grenze (`speicher_grenze_gb`, sonst `speicher_gb` mal Faktor plus Zuschlag) oder wenn der Rechner knapp wird (freier Anteil, kritischer Druck, Auslagerung, die gerade geschieht: zu schnell oder bei Speicherdruck zu lange; belegte Auslagerung nur über der Obergrenze und bei Druck, ruhende zählt nie) wird der Dienst gesperrt und sofort hart beendet; er startet erst wieder, wenn ein Mensch die Sperre aufhebt (`Verwalter.entsperren`). Ohne `speicherschutz` (Vorgabe) läuft keine Wache; Programme schalten sie ein, indem sie die Eigenschaft überschreiben |

Zwei Arten der Steuerung:

- `prozess`: der Befehl ist der Dienst und läuft, bis er angehalten wird.
- `befehle`: der Befehl startet etwas und kehrt zurück, zum Beispiel einen Container; geprüft und angehalten wird
  dann mit eigenen Befehlen, nie per Signal.

## Warten beim Start

Ein Start wartet, bis der Dienst erreichbar ist (Prüfbefehl, Prüfadresse mit einer Antwort unter 500 oder offener Port).

- **Startzeit ohne Fortschritt:** `startzeit_s` zählt nur, solange der Dienst nicht vorankommt. Fortschritt heißt: er
  rechnet (Prozessorlast ab `aktiv_ab_prozent`) oder sein Fußabdruck wächst über den bisher höchsten hinaus. Laden
  rechnet nicht immer: ein Modell über ein Netzlaufwerk lud mit 1 bis 4 % eines Kerns, sein Speicher wuchs aber stetig.
  Gemessen wird alle 2 s an den Prozessen des Dienstes (eigene Gruppe, bei `befehle` das `prozessmuster`; ohne Muster
  zählt die Startzeit fest).
- **Obergrenze:** Länger als `startzeit_hoechstens_s` dauert kein Start, auch mit Fortschritt (leer: das Dreifache der
  `startzeit_s`, nie weniger als sie).
- **Endgültiger Zustand:** Antwortet die Prüfadresse mit 500 oder mehr und einem JSON-Objekt mit `zustand` `gestoert`
  oder `ohne_zugang`, wird der Dienst ohne neuen Start nicht mehr bereit (etwa: sein Modell fehlt). Der Start endet
  sofort, die Meldung nennt `meldung` aus der Antwort. Jede andere Antwort heißt nur "noch nicht erreichbar".

Gibt ein Start auf, wird die eigene Gruppe beendet und der Dienst ist gestört, mit dem Grund und der letzten Zeile
seines Protokolls.

Vor dem Start fragt jeder Startweg (von Hand, von außen, Sollzustand beim Hochfahren, Neustart nach Absturz, als
Abhängigkeit) `Verwalter.startsperre`. Ein Programm auf dem Kern sagt dort, warum ein Dienst gerade nicht starten kann
(der Maschinenraum etwa: sein Modell fehlt); der Start unterbleibt dann, und der Zustand des Dienstes bleibt, wie er ist.
Der Kern selbst sperrt nichts.

## Nutzung

```python
from pathlib import Path

from dienstkern.verwalter import Verwalter
from dienstkern.vorlage import Vorlage, dateien_lesen

ordner = Path("~/Beispiel").expanduser()
verwalter = Verwalter(lambda: dateien_lesen(ordner / "dienste", Vorlage), ordner / "protokolle", ordner / "zustand.json",
                      herkunft="vom Beispiel")
# in einer asyncio-Schleife: await verwalter.schleife(); await verwalter.starten("probe")
```

Ein Programm erweitert `Vorlage` um eigene Felder (Unterklasse) oder baut die Vorlagen aus eigenen Dateien und gibt
sie über die `quelle` an den Verwalter.

## Installieren

Als Abhängigkeit eines Programms:

```bash
pip install "dienstkern @ https://github.com/HalloWelt42/dienstkern/archive/refs/heads/main.tar.gz"
```

## Entwickeln

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[test]"
```

```bash
.venv/bin/python -m pytest
```

Die Tests laufen gegen echte kleine Prozesse (ein HTTP-Server aus der Standardbibliothek spielt den Dienst).

---

## Lizenz

**Nicht-kommerzielle Nutzung** - Siehe [LICENSE](LICENSE)

Erlaubt: Private Nutzung, Installation, persönliche Anpassungen, Teilen mit Quellenangabe

Verboten: Kommerzielle Nutzung, Verkauf, Einbindung in kommerzielle Produkte

---

## Unterstützen

Dienstkern ist ein privates Hobby-Projekt. Kein Tracking, keine Werbung, keine Kompromisse.

Wenn dir das Projekt gefällt, kannst du ihm einen Stern geben - oder direkt hier:

[![Ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/HalloWelt42)

**Crypto:**

| Coin | Adresse |
|------|---------|
| BTC | `bc1qnd599khdkv3v3npmj9ufxzf6h4fzanny2acwqr` |
| DOGE | `DL7tuiYCqm3xQjMDXChdxeQxqUGMACn1ZV` |
| ETH | `0x8A28fc47bFFFA03C8f685fa0836E2dBe1CA14F27` |

Copyright (c) 2026 HalloWelt42
