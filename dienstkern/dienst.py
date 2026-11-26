"""Ein verwalteter Dienst: starten, anhalten, beobachten.

Isolation je Dienst: eigene Sitzung und Prozessgruppe (Anhalten trifft genau diese Gruppe), eigener Arbeitsordner,
eigene Umgebung (nur Pfad, Heimordner, Sprache und was die Vorlage nennt), eigene Protokolldatei.
Ein Dienst, der schon auf seinem Port antwortet, ohne von hier gestartet zu sein, gilt als fremd gestartet: er wird
übernommen, nicht doppelt gestartet; Anhalten trifft dann den lauschenden Prozess und seine Nachfahren, nie dessen
ganze Gruppe. Befehlsdienste (steuerung = befehle) werden per Befehl geprüft und angehalten, nie per Signal.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

from pydantic import BaseModel

from .messen import GIB, Prozesstabelle, lauschender_prozess, prozess_bytes
from .vorlage import Steuerung, Vorlage, erweitern, umgebung_lesen
from .zustand import DienstStand, Soll, Zustand

PROTOKOLL_GRENZE = 20 * 1024 * 1024
WARTESCHRITT_S = 0.5
ARBEITSSPITZEN = 30            # so viele Arbeitsphasen zählen für den Bedarf
BEDARF_ANTEIL = 0.8            # Bedarf: dieser Anteil der Phasen kam damit aus
FORTSCHRITT_TAKT_S = 2.0       # so oft misst ein Start, ob der Dienst vorankommt
FORTSCHRITT_MIB = 32           # so weit muss der Fußabdruck über den bisher höchsten wachsen, damit es als Fortschritt zählt
ANTWORT_HOECHSTENS = 16 * 1024  # so viel einer Antwort der Prüfadresse wird gelesen

# Gesundheitsantwort: Antwortet die Prüfadresse mit 500 oder mehr und einem JSON-Objekt, dessen `zustand` hier steht, wird
# der Dienst ohne neuen Start nicht mehr bereit (etwa: sein Modell fehlt); der Start endet dann sofort mit `meldung`.
# So antworten Klangwerk und Bildwerk; jede andere Antwort heißt weiter nur "noch nicht erreichbar".
ENDGUELTIG = {"gestoert": "gestört", "ohne_zugang": "ohne Zugang"}


def endgueltiger_grund(koerper: bytes) -> str | None:
    """Grund aus der Antwort einer Prüfadresse, wenn sie einen endgültigen Zustand meldet; sonst None."""
    try:
        d = json.loads(koerper)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("zustand") not in ENDGUELTIG:
        return None
    meldung = str(d.get("meldung") or "").strip()[:300]
    return f"{ENDGUELTIG[d['zustand']]}: {meldung}" if meldung else ENDGUELTIG[d["zustand"]]


class Erreichbarkeit(BaseModel):
    erreichbar: bool
    aufgegeben: str | None = None       # der Dienst meldet einen endgültigen Zustand (Gesundheitsantwort): der Grund


class Fortschritt:
    """Ob ein startender Dienst vorankommt: er rechnet (Prozessorlast ab `aktiv_ab_prozent`) oder sein Fußabdruck wächst
    über den bisher höchsten hinaus. Beides zählt, weil Laden nicht immer rechnet: Whisper 8 Bit über Links aufs
    Hauptlager (SMB) rechnete beim Laden nur 1 bis 4 % eines Kerns, sein Fußabdruck wuchs aber stetig um rund 50 MB/s
    (gemessen am 26.11.2026, MR-8)."""

    def __init__(self, aktiv_ab_prozent: float, beginn: float) -> None:
        self.aktiv_ab_prozent = aktiv_ab_prozent
        self.zuletzt = beginn                                # Zeitpunkt des letzten Fortschritts
        self._hoechst = 0                                    # höchster Fußabdruck bisher (Bytes)
        self._rechenzeit: tuple[float, float] | None = None  # (Uhrzeit, Summe Rechenzeit) der letzten Messung

    def messen(self, pids: list[int], tabelle: Prozesstabelle, jetzt: float) -> None:
        fuss = sum(prozess_bytes(p) for p in pids)
        summe = sum(tabelle.rechenzeit_s.get(p, 0.0) for p in pids)
        rechnet = (self._rechenzeit is not None and jetzt > self._rechenzeit[0]
                   and (summe - self._rechenzeit[1]) / (jetzt - self._rechenzeit[0]) * 100 >= self.aktiv_ab_prozent)
        if rechnet or fuss >= self._hoechst + FORTSCHRITT_MIB * 1024 * 1024:
            self.zuletzt = jetzt
        self._hoechst = max(self._hoechst, fuss)
        self._rechenzeit = (jetzt, summe)


def anteilswert(werte: list[float], anteil: float) -> float:
    """Der kleinste Wert, mit dem `anteil` der Werte auskommt (Rangverfahren); 0 ohne Werte."""
    if not werte:
        return 0.0
    s = sorted(werte)
    return s[max(0, min(len(s) - 1, math.ceil(anteil * len(s)) - 1))]


class Bericht(BaseModel):
    """Stand eines Dienstes, wie ihn Oberflächen und Anbindungen sehen."""

    kennung: str
    name: str
    port: int | None = None
    zustand: Zustand
    fremd: bool = False                 # läuft, aber nicht von hier gestartet
    gb_jetzt: float | None = None       # gemessen, solange er läuft; sonst None
    bedarf_gb: float                    # was er bei der Arbeit braucht (siehe Dienst.bedarf_gb); damit wird geplant
    spitze_gb: float | None = None      # höchste der gemerkten Arbeitsspitzen (zur Anzeige)
    cpu_prozent: float | None = None    # Prozessorlast, Prozent eines Kerns, solange er läuft
    aktiv: bool = False                 # arbeitet gerade (Prozessorlast über der Schwelle des Dienstes)
    soll: Soll | None = None
    sperre: str | None = None           # von der Speicherwache gesperrt: der Grund; startet erst wieder, wenn ein Mensch sie aufhebt
    meldung: str = ""


def _lebt(pgid: int, tabelle: Prozesstabelle) -> bool:
    return bool(tabelle.in_gruppe(pgid))


def _signal_gruppe(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):   # macOS: Gruppe nur noch aus Zombies meldet "nicht erlaubt"
        pass


def _signal_prozesse(pids: list[int], sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


class Dienst:
    """Ein verwalteter Dienst; `herkunft` steht im Protokoll bei jedem Start, etwa "vom Maschinenraum"."""

    def __init__(self, vorlage: Vorlage, protokolle: Path, stand: DienstStand, herkunft: str = "vom Dienstkern") -> None:
        self.vorlage = vorlage
        self.protokolle = protokolle
        self.stand = stand
        self.herkunft = herkunft
        self.zustand = Zustand.AUS
        self.fremd_pid: int | None = None
        self.prozess: subprocess.Popen | None = None    # nur zum Abholen des Rückgabewerts
        self.meldung = ""
        self.gb: float | None = None
        self.sperre = asyncio.Lock()
        self.abstuerze: deque[float] = deque()
        self.neustart_um: float | None = None
        self.cpu_prozent: float | None = None             # Prozessorlast seit der letzten Prüfung, Prozent eines Kerns
        self._rechenzeit: tuple[float, float] | None = None  # (Uhrzeit, Summe Rechenzeit) der letzten Prüfung
        self._phase_spitze: float | None = None              # höchster Speicher der laufenden Arbeitsphase

    @property
    def kennung(self) -> str:
        return self.vorlage.kennung

    # ── Beobachten ───────────────────────────────────────────────────────
    def erreichbar(self) -> bool:
        return self.erreichbarkeit().erreichbar

    def erreichbarkeit(self) -> Erreichbarkeit:
        """Erreichbar nach Prüfbefehl, Prüfadresse (Antwort unter 500) oder offenem Port; bei der Prüfadresse dazu, ob
        der Dienst einen endgültigen Zustand meldet (siehe `endgueltiger_grund`)."""
        v = self.vorlage
        if v.pruefbefehl:
            try:
                return Erreichbarkeit(erreichbar=subprocess.run(
                    [erweitern(t, self.umgebung()) for t in v.pruefbefehl], cwd=v.ordner, env=self.umgebung(),
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=15).returncode == 0)
            except (OSError, subprocess.SubprocessError):
                return Erreichbarkeit(erreichbar=False)
        if v.pruefadresse:
            try:
                with urllib.request.urlopen(v.pruefadresse, timeout=2) as antwort:
                    return Erreichbarkeit(erreichbar=antwort.status < 500)
            except urllib.error.HTTPError as f:
                if f.code < 500:
                    return Erreichbarkeit(erreichbar=True)
                try:
                    koerper = f.read(ANTWORT_HOECHSTENS)
                except OSError:
                    koerper = b""
                return Erreichbarkeit(erreichbar=False, aufgegeben=endgueltiger_grund(koerper))
            except (OSError, ValueError):
                return Erreichbarkeit(erreichbar=False)
        return Erreichbarkeit(erreichbar=self._port_oder_gruppe())

    def _port_oder_gruppe(self) -> bool:
        v = self.vorlage
        if v.port:
            for familie, adresse in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
                try:
                    with socket.socket(familie, socket.SOCK_STREAM) as s:
                        s.settimeout(0.5)
                        if s.connect_ex((adresse, v.port)) == 0:
                            return True
                except OSError:
                    continue
            return False
        return self.stand.gruppe is not None

    def pruefen(self, tabelle: Prozesstabelle) -> str | None:
        """Stand aus der Prozesstabelle und der Erreichbarkeit. Rückgabe: Absturzmeldung, wenn eine eigene Gruppe
        unerwartet endete."""
        if self.vorlage.steuerung == Steuerung.BEFEHLE:
            return self._pruefen_befehle(tabelle)
        if self.prozess and self.prozess.poll() is not None:
            code, self.prozess = self.prozess.returncode, None
        else:
            code = None
        g = self.stand.gruppe
        if g is not None and _lebt(g, tabelle):
            self.fremd_pid = None
            if self.zustand == Zustand.AUS or self.zustand == Zustand.GESTOERT:
                self.zustand = Zustand.LAEUFT
            self._messen(tabelle.in_gruppe(g), tabelle)
            return None
        if g is not None:                                   # eigene Gruppe ist weg
            self.stand.gruppe = None
            self._messen([], tabelle)
            if self.zustand in (Zustand.LAEUFT, Zustand.STARTET):
                self.zustand = Zustand.GESTOERT
                self.meldung = f"unerwartet beendet{f' (Code {code})' if code is not None else ''}{self._letzte_zeile()}"
                return self.meldung
            self.zustand = Zustand.AUS
            return None
        if self.zustand == Zustand.GESTOERT:
            return None
        if self.vorlage.port and self.erreichbar():
            self.fremd_pid = lauschender_prozess(self.vorlage.port)
            self.zustand = Zustand.LAEUFT
            self._messen(tabelle.mit_nachfahren(self.fremd_pid) if self.fremd_pid else [], tabelle)
            self.meldung = "von außen gestartet" if self.fremd_pid else "von außen gestartet, Prozess nicht lesbar"
        else:
            self.fremd_pid = None
            self._messen([], tabelle)
            if self.zustand == Zustand.LAEUFT:
                self.meldung = "von außen beendet"
            self.zustand = Zustand.AUS
        return None

    def prozesse(self, tabelle: Prozesstabelle) -> list[int]:
        """Die Prozesse, die zum Dienst zählen, nach dem, was über ihn bekannt ist (ohne seinen Zustand zu ändern): die
        eigene Gruppe, sonst der übernommene Prozess samt Nachfahren, bei Befehlsdiensten was zum Prozessmuster passt."""
        if self.vorlage.steuerung == Steuerung.BEFEHLE:
            return tabelle.passend(self.vorlage.prozessmuster) if self.vorlage.prozessmuster else []
        if self.stand.gruppe is not None:
            return tabelle.in_gruppe(self.stand.gruppe)
        if self.fremd_pid:
            return tabelle.mit_nachfahren(self.fremd_pid)
        return []

    def _pruefen_befehle(self, tabelle: Prozesstabelle) -> None:
        """Befehlsdienst: er läuft, wenn die Prüfung gelingt; gemessen wird, was zum Prozessmuster passt."""
        if self.erreichbar():
            if self.zustand != Zustand.LAEUFT:
                self.zustand, self.meldung = Zustand.LAEUFT, ""
            self._messen(tabelle.passend(self.vorlage.prozessmuster) if self.vorlage.prozessmuster else [], tabelle)
        else:
            if self.zustand == Zustand.LAEUFT:
                self.meldung = "läuft nicht mehr"
            if self.zustand != Zustand.GESTOERT:
                self.zustand = Zustand.AUS
            self._messen([], tabelle)
        return None

    def _befehl_ausfuehren(self, befehl: list[str], grenze_s: float) -> None:
        """Einmaliger Befehl (Start oder Anhalten eines Befehlsdienstes), Ausgabe ins Protokoll des Dienstes, in eigener
        Sitzung, damit nichts davon an der Prozessgruppe des Programms hängt."""
        env = self.umgebung()
        with self._protokoll_oeffnen() as aus:
            aus.write(f"\n--- {' '.join(befehl)} ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n".encode())
            aus.flush()
            subprocess.run([erweitern(t, env) for t in befehl], cwd=self.vorlage.ordner, env=env, stdin=subprocess.DEVNULL, stdout=aus,
                           stderr=subprocess.STDOUT, timeout=grenze_s, check=True, start_new_session=True)

    def _messen(self, pids: list[int], tabelle: Prozesstabelle) -> None:
        """Speicher und Prozessorlast der Prozesse des Dienstes; ohne Prozesse ist beides leer."""
        if not pids:
            self.gb, self.cpu_prozent, self._rechenzeit = None, None, None
            return
        self.gb = sum(prozess_bytes(p) for p in pids) / GIB
        jetzt, summe = time.monotonic(), sum(tabelle.rechenzeit_s.get(p, 0.0) for p in pids)
        if self._rechenzeit and jetzt > self._rechenzeit[0]:
            self.cpu_prozent = round(max(0.0, summe - self._rechenzeit[1]) / (jetzt - self._rechenzeit[0]) * 100, 1)
        self._rechenzeit = (jetzt, summe)

    @property
    def aktiv(self) -> bool:
        return self.cpu_prozent is not None and self.cpu_prozent >= self.vorlage.aktiv_ab_prozent

    @property
    def bedarf_gb(self) -> float:
        """Was der Dienst bei der Arbeit braucht: der 80-%-Wert seiner jüngsten Arbeitsspitzen (je Arbeitsphase der
        höchste Speicher), mindestens die Schätzung der Dienstdatei und der Wert jetzt. Ein einzelner Ausreißer (etwa ein
        durchgegangenes Modell) fällt so heraus und verfällt mit neuen Phasen; braucht der Dienst wirklich mehr, steigt
        der Wert von selbst. Früher galt der höchste je gemessene Wert und sank nie (Stimmklon 13,7 statt 4,7 GB, die
        Leitstelle entlud dafür ein großes Modell; 18.10.2026)."""
        spitzen = self.stand.arbeitsspitzen + ([self._phase_spitze] if self._phase_spitze is not None else [])
        return round(max(anteilswert(spitzen, BEDARF_ANTEIL), self.vorlage.speicher_gb, self.gb or 0.0), 2)

    def spitzen_verwerfen(self) -> None:
        self.stand.arbeitsspitzen = []
        self._phase_spitze = None

    def arbeit_messen(self) -> None:
        """Je Prüfung: arbeitet er, wächst die Spitze der laufenden Phase; endet die Phase, kommt sie in die Liste."""
        if self.aktiv and self.gb is not None:
            self._phase_spitze = max(self._phase_spitze or 0.0, self.gb)
        elif self._phase_spitze is not None:
            self.stand.arbeitsspitzen = [*self.stand.arbeitsspitzen, round(self._phase_spitze, 2)][-ARBEITSSPITZEN:]
            self._phase_spitze = None

    def _protokolldatei(self) -> Path:
        return self.protokolle / f"{self.kennung}.log"

    def _letzte_zeile(self) -> str:
        try:
            zeilen = [z for z in self._protokolldatei().read_text(encoding="utf-8", errors="replace").splitlines() if z.strip()]
            return f"; zuletzt: {zeilen[-1].strip()[:160]}" if zeilen else ""
        except OSError:
            return ""

    # ── Starten ──────────────────────────────────────────────────────────
    def umgebung(self) -> dict[str, str]:
        """Die Umgebung, die der Dienst beim Start bekommt (nur Pfad, Heimordner, Sprache und was die Vorlage nennt); auch
        für Befehle, die ein Programm auf dem Kern in seinem Namen ausführt (etwa eine Modellprüfung)."""
        v = self.vorlage
        env = {"PATH": v.pfad, "HOME": os.environ.get("HOME", ""), "USER": os.environ.get("USER", ""),
               "LANG": os.environ.get("LANG", "de_DE.UTF-8"), "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
        if v.umgebung_datei:
            env.update(umgebung_lesen(v.umgebung_datei))
        for name, wert in v.umgebung.items():
            env[name] = erweitern(wert, env)
        return env

    def _protokoll_oeffnen(self):
        datei = self._protokolldatei()
        datei.parent.mkdir(parents=True, exist_ok=True)
        if datei.exists() and datei.stat().st_size > PROTOKOLL_GRENZE:
            datei.replace(datei.with_suffix(".log.1"))
        return open(datei, "ab")

    def protokoll_kuerzen(self) -> bool:
        """Im laufenden Betrieb: ist das Protokoll über der Grenze, wandert es nach .log.1 und die Datei wird geleert.
        Der Dienst schreibt mit O_APPEND weiter (Modus "ab" beim Start) und landet danach am neuen Anfang; ohne das
        wüchse das Protokoll eines Dienstes, der wochenlang ohne Neustart läuft, ohne Ende. Zeilen, die genau zwischen
        Kopieren und Leeren entstehen, gehen verloren; das ist der Preis dafür, den Dienst nicht anzuhalten."""
        datei = self._protokolldatei()
        try:
            if datei.stat().st_size <= PROTOKOLL_GRENZE:
                return False
            shutil.copyfile(datei, datei.with_suffix(".log.1"))
            os.truncate(datei, 0)
            return True
        except OSError:
            return False

    def _vorher(self, env: dict[str, str]) -> None:
        v = self.vorlage
        if not v.vorher:
            return
        befehl = [erweitern(t, env) for t in v.vorher]
        if "/" in befehl[0] and not os.path.isabs(befehl[0]):
            befehl[0] = str(v.ordner / befehl[0])
        with self._protokoll_oeffnen() as aus:
            subprocess.run(befehl, cwd=v.ordner, env=env, stdin=subprocess.DEVNULL, stdout=aus, stderr=subprocess.STDOUT,
                           timeout=v.startzeit_s, check=True)

    def _ausfuehren(self) -> None:
        v = self.vorlage
        env = self.umgebung()
        self._vorher(env)
        with self._protokoll_oeffnen() as aus:
            aus.write(f"\n--- gestartet {self.herkunft} {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
            aus.flush()
            self.prozess = subprocess.Popen(v.programm(env), cwd=v.ordner, env=env, stdin=subprocess.DEVNULL, stdout=aus, stderr=subprocess.STDOUT,
                                            start_new_session=True)
        self.stand.gruppe = self.prozess.pid

    @property
    def sperrsatz(self) -> str | None:
        s = self.stand.sperre
        return f"gesperrt: {s.grund}; startet erst wieder, wenn die Sperre von Hand aufgehoben ist" if s else None

    async def starten(self) -> tuple[bool, str]:
        async with self.sperre:
            self.neustart_um = None
            if self.sperrsatz:
                return False, self.sperrsatz
            if self.zustand == Zustand.LAEUFT:
                return True, "läuft bereits"
            if self.vorlage.port and await asyncio.to_thread(self.erreichbar):
                return True, "läuft bereits (von außen gestartet)"
            if not self.vorlage.ordner.is_dir():
                return self._gestoert(f"Arbeitsordner fehlt: {self.vorlage.ordner}")
            self.zustand, self.meldung = Zustand.STARTET, ""
            if self.vorlage.steuerung == Steuerung.BEFEHLE:
                return await self._starten_befehle()
            try:
                await asyncio.to_thread(self._ausfuehren)
            except subprocess.CalledProcessError as f:
                return self._gestoert(f"Vorlauf scheiterte mit Code {f.returncode}{self._letzte_zeile()}")
            except (OSError, subprocess.SubprocessError) as f:
                return self._gestoert(f"Start scheiterte: {f}")
            return await self._warten_bis_erreichbar(time.monotonic(), pruefbar=bool(self.vorlage.port or self.vorlage.pruefadresse))

    async def _starten_befehle(self) -> tuple[bool, str]:
        v = self.vorlage
        beginn = time.monotonic()
        try:
            await asyncio.to_thread(self._vorher, self.umgebung())
            await asyncio.to_thread(self._befehl_ausfuehren, v.befehl, v.startzeit_s)
        except subprocess.CalledProcessError as f:
            return self._gestoert(f"Startbefehl endete mit Code {f.returncode}{self._letzte_zeile()}")
        except (OSError, subprocess.SubprocessError) as f:
            return self._gestoert(f"Startbefehl scheiterte: {f}")
        return await self._warten_bis_erreichbar(beginn, pruefbar=True, schritt_s=1.0)

    async def _warten_bis_erreichbar(self, beginn: float, pruefbar: bool, schritt_s: float = WARTESCHRITT_S) -> tuple[bool, str]:
        """Bis der Dienst erreichbar ist (`pruefbar`: Port, Prüfadresse oder Prüfbefehl; sonst gilt ein Prozess, der eine
        Sekunde lebt, als gestartet). Meldet die Prüfadresse einen endgültigen Zustand, endet der Start sofort. Die
        Startzeit zählt nur, solange der Dienst nicht vorankommt; auch mit Fortschritt endet er an der Obergrenze."""
        fortschritt = Fortschritt(self.vorlage.aktiv_ab_prozent, beginn)
        gemessen: float | None = None
        while True:
            jetzt = time.monotonic()
            if self.prozess and self.prozess.poll() is not None:
                code = self.prozess.returncode
                self.prozess, self.stand.gruppe = None, None
                return self._gestoert(f"beim Start beendet mit Code {code}{self._letzte_zeile()}")
            if pruefbar:
                e = await asyncio.to_thread(self.erreichbarkeit)
                if e.erreichbar:
                    break
                if e.aufgegeben:
                    return await self._start_aufgeben(f"meldet nach {jetzt - beginn:.0f} s {e.aufgegeben}", mit_zeile=False)
            elif jetzt - beginn >= 1:
                break
            if gemessen is None or jetzt - gemessen >= FORTSCHRITT_TAKT_S:
                tabelle = await asyncio.to_thread(Prozesstabelle)
                fortschritt.messen(self.prozesse(tabelle), tabelle, jetzt)
                gemessen = jetzt
                if grund := self._startzeit_um(fortschritt, beginn, jetzt):
                    return await self._start_aufgeben(grund)
            await asyncio.sleep(schritt_s)
        self.zustand, self.meldung = Zustand.LAEUFT, ""
        return True, f"gestartet in {time.monotonic() - beginn:.1f} s"

    def _startzeit_um(self, f: Fortschritt, beginn: float, jetzt: float) -> str | None:
        """Grund zum Aufgeben, wenn die Zeit um ist: die Startzeit ohne Fortschritt oder die Obergrenze; sonst None."""
        v = self.vorlage
        if jetzt - beginn >= v.start_obergrenze_s:
            return f"nach {jetzt - beginn:.0f} s nicht erreichbar, obwohl er noch vorankam (Obergrenze {v.start_obergrenze_s:.0f} s)"
        if jetzt - f.zuletzt < v.startzeit_s:
            return None
        if f.zuletzt - beginn < 1:
            return f"nach {jetzt - beginn:.0f} s nicht erreichbar"
        return f"nach {jetzt - beginn:.0f} s nicht erreichbar, seit {v.startzeit_s:.0f} s ohne Fortschritt"

    async def _start_aufgeben(self, grund: str, mit_zeile: bool = True) -> tuple[bool, str]:
        """Den Start beenden: die eigene Gruppe wird beendet (ein Befehlsdienst hat keine), der Dienst ist gestört."""
        if self.stand.gruppe is not None:
            await self._gruppe_beenden()
            grund += "; wieder beendet"
        return self._gestoert(grund + (self._letzte_zeile() if mit_zeile else ""))

    def _gestoert(self, meldung: str) -> tuple[bool, str]:
        self.zustand, self.meldung = Zustand.GESTOERT, meldung
        return False, meldung

    # ── Anhalten ─────────────────────────────────────────────────────────
    async def anhalten(self) -> tuple[bool, str]:
        async with self.sperre:
            self.neustart_um = None
            if self.vorlage.anhaltebefehl and (self.vorlage.steuerung == Steuerung.BEFEHLE or self.fremd_pid):
                return await self._anhalten_befehl()
            if self.stand.gruppe is not None:
                self.zustand = Zustand.STOPPT
                hart = await self._gruppe_beenden()
            elif self.fremd_pid:
                self.zustand = Zustand.STOPPT
                hart = await self._fremd_beenden(self.fremd_pid)
            else:
                self.zustand = Zustand.AUS
                return True, "war schon aus"
            self.zustand, self.gb, self.fremd_pid, self.meldung = Zustand.AUS, None, None, ""
            return True, "hart beendet" if hart else "beendet"

    async def sofort_beenden(self) -> str:
        """Für die Speicherwache: sofort und hart (SIGKILL, ohne Frist zum Aufräumen), auch mitten im Start (ohne auf die
        Sperre des Starts zu warten). Befehlsdienste mit ihrem Anhaltebefehl. Die laufende Arbeitsphase zählt nicht als
        Bedarf (ein durchgegangener Dienst soll die Planung nicht verzerren). Danach gestört; der Aufrufer setzt die Sperre."""
        v = self.vorlage
        self.neustart_um = None
        self._phase_spitze = None
        if v.steuerung == Steuerung.BEFEHLE or (v.anhaltebefehl and self.fremd_pid):
            try:
                await asyncio.to_thread(self._befehl_ausfuehren, v.anhaltebefehl, v.anhaltezeit_s)
                wie = "mit dem Anhaltebefehl beendet"
            except (OSError, subprocess.SubprocessError) as f:
                wie = f"Anhaltebefehl scheiterte: {f}"
        elif (g := self.stand.gruppe) is not None:
            _signal_gruppe(g, signal.SIGKILL)
            await self._warten(lambda t: not _lebt(g, t))
            if self.prozess and self.prozess.poll() is not None:
                self.prozess = None
            self.stand.gruppe = None
            wie = "hart beendet"
        elif self.fremd_pid:
            pids = (await asyncio.to_thread(Prozesstabelle)).mit_nachfahren(self.fremd_pid)
            _signal_prozesse(pids, signal.SIGKILL)
            await self._warten(lambda t: not any(p in t.eltern for p in pids))
            wie = "hart beendet"
        else:
            wie = "lief schon nicht mehr"
        self.zustand, self.gb, self.cpu_prozent, self._rechenzeit, self.fremd_pid = Zustand.GESTOERT, None, None, None, None
        return wie

    def protokoll_vermerken(self, text: str) -> None:
        """Eine Zeile im Protokoll des Dienstes, damit dort steht, warum er endete."""
        try:
            with self._protokoll_oeffnen() as aus:
                aus.write(f"\n--- {text} ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n".encode())
        except OSError:
            pass

    async def _anhalten_befehl(self) -> tuple[bool, str]:
        """Anhalten mit dem eigenen Befehl, nie per Signal: bei Containern träfe ein Signal sonst die Portweiterleitung."""
        if not await asyncio.to_thread(self.erreichbar):
            self.zustand = Zustand.AUS
            return True, "war schon aus"
        self.zustand = Zustand.STOPPT
        try:
            await asyncio.to_thread(self._befehl_ausfuehren, self.vorlage.anhaltebefehl, self.vorlage.anhaltezeit_s)
        except (OSError, subprocess.SubprocessError) as f:
            return self._gestoert(f"Anhaltebefehl scheiterte: {f}{self._letzte_zeile()}")
        beginn = time.monotonic()
        while time.monotonic() - beginn < self.vorlage.anhaltezeit_s:
            if not await asyncio.to_thread(self.erreichbar):
                self.zustand, self.gb, self.fremd_pid, self.meldung = Zustand.AUS, None, None, ""
                return True, "beendet"
            await asyncio.sleep(1.0)
        return self._gestoert(f"läuft nach dem Anhaltebefehl noch ({self.vorlage.anhaltezeit_s:.0f} s gewartet)")

    async def _gruppe_beenden(self) -> bool:
        g = self.stand.gruppe
        if g is None:
            return False
        _signal_gruppe(g, signal.SIGTERM)
        hart = not await self._warten(lambda t: not _lebt(g, t))
        if hart:
            _signal_gruppe(g, signal.SIGKILL)
            await self._warten(lambda t: not _lebt(g, t))
        if self.prozess:
            await asyncio.to_thread(self.prozess.wait)
            self.prozess = None
        self.stand.gruppe = None
        return hart

    async def _fremd_beenden(self, pid: int) -> bool:
        pids = (await asyncio.to_thread(Prozesstabelle)).mit_nachfahren(pid)
        _signal_prozesse(pids, signal.SIGTERM)
        hart = not await self._warten(lambda t: not any(p in t.eltern for p in pids))
        if hart:
            _signal_prozesse(pids, signal.SIGKILL)
            await self._warten(lambda t: not any(p in t.eltern for p in pids))
        return hart

    async def _warten(self, fertig) -> bool:
        beginn = time.monotonic()
        while time.monotonic() - beginn < self.vorlage.anhaltezeit_s:
            if self.prozess:
                self.prozess.poll()                         # eigenes Kind abholen, sonst bleibt es als Zombie in der Tabelle
            if fertig(await asyncio.to_thread(Prozesstabelle)):
                return True
            await asyncio.sleep(WARTESCHRITT_S)
        return False

    # ── Bericht ──────────────────────────────────────────────────────────
    def bericht(self) -> Bericht:
        laeuft = self.zustand in (Zustand.LAEUFT, Zustand.STARTET, Zustand.STOPPT)
        gemessen = laeuft and self.gb is not None
        return Bericht(kennung=self.kennung, name=self.vorlage.name, port=self.vorlage.port, zustand=self.zustand, fremd=self.fremd_pid is not None,
                       gb_jetzt=round(self.gb, 2) if gemessen else None, bedarf_gb=self.bedarf_gb,
                       spitze_gb=max(self.stand.arbeitsspitzen, default=None),
                       cpu_prozent=self.cpu_prozent if gemessen else None, aktiv=laeuft and self.aktiv, soll=self.stand.soll,
                       sperre=self.stand.sperre.grund if self.stand.sperre else None, meldung=self.sperrsatz or self.meldung)

    def protokolldatei(self) -> Path:
        return self._protokolldatei()
