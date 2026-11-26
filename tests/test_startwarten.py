"""Warten beim Start (MR-8): ein Dienst, der einen endgültigen Zustand meldet, endet sofort; die Startzeit zählt nur, solange
er nicht vorankommt; an der Obergrenze endet jeder Start."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from dienstkern.dienst import endgueltiger_grund
from dienstkern.vorlage import Vorlage
from dienstkern.zustand import Zustand

from hilfen import freier_port, offen, verwalter

STARTPROBE = Path(__file__).with_name("startprobe.py")


def dienst(tmp: Path, port: int, *art: str, startzeit_s: float = 15, mehr: str = "") -> None:
    (tmp / "dienste").mkdir(parents=True, exist_ok=True)
    befehl = ", ".join(f'"{t}"' for t in (sys.executable, str(STARTPROBE), str(port), *art))
    (tmp / "dienste" / "probe.toml").write_text(
        f'name = "Probe"\nordner = "{tmp}"\nbefehl = [{befehl}]\nport = {port}\n'
        f'pruefadresse = "http://127.0.0.1:{port}/gesundheit"\nspeicher_gb = 0.5\nstartzeit_s = {startzeit_s}\nanhaltezeit_s = 5\n{mehr}')


async def gestartet(tmp: Path):
    v = verwalter(tmp)
    await v.runde()
    beginn = time.monotonic()
    e = await v.starten("probe")
    return v, e, time.monotonic() - beginn


async def test_start_endet_sofort_wenn_der_dienst_gestoert_meldet(tmp_path: Path):
    port = freier_port()
    dienst(tmp_path, port, "gestoert", "Modell fehlt im Zwischenspeicher")
    v, e, dauer = await gestartet(tmp_path)
    assert not e.erfolg and dauer < 5, (e.meldung, dauer)            # statt der ganzen Startzeit von 15 s
    assert "gestört: Modell fehlt im Zwischenspeicher" in e.meldung and e.meldung.endswith("wieder beendet")
    assert v.stand.dienste["probe"].gruppe is None and not offen(port)


async def test_start_wartet_solange_der_dienst_vorankommt(tmp_path: Path):
    """Er lädt rund 6 s (wachsender Speicher, kaum Rechenlast) bei einer Startzeit von 2 s: der Start gelingt."""
    port = freier_port()
    dienst(tmp_path, port, "laedt", "24", "0.5", "12", startzeit_s=2)
    v, e, dauer = await gestartet(tmp_path)
    assert e.erfolg, e.meldung
    assert dauer > 4
    await v.anhalten("probe")


async def test_start_ohne_fortschritt_endet_nach_der_startzeit(tmp_path: Path):
    port = freier_port()
    dienst(tmp_path, port, "haengt", startzeit_s=2)
    v, e, dauer = await gestartet(tmp_path)
    assert not e.erfolg and "nicht erreichbar" in e.meldung and "wieder beendet" in e.meldung
    assert dauer < 10
    assert v.stand.dienste["probe"].gruppe is None and not offen(port)


async def test_obergrenze_beendet_auch_einen_start_mit_fortschritt(tmp_path: Path):
    port = freier_port()
    dienst(tmp_path, port, "laedt", "24", "0.5", "60", startzeit_s=2, mehr="startzeit_hoechstens_s = 4\n")
    v, e, dauer = await gestartet(tmp_path)
    assert not e.erfolg and "Obergrenze 4 s" in e.meldung, e.meldung
    assert dauer < 10
    assert v.stand.dienste["probe"].gruppe is None and not offen(port)


def test_obergrenze_aus_der_startzeit_und_nie_darunter(tmp_path: Path):
    grund = {"kennung": "probe", "name": "Probe", "ordner": str(tmp_path), "befehl": ["x"], "startzeit_s": 100}
    assert Vorlage.model_validate(grund).start_obergrenze_s == 300
    assert Vorlage.model_validate({**grund, "startzeit_hoechstens_s": 900}).start_obergrenze_s == 900
    with pytest.raises(ValidationError, match="kleiner als startzeit_s"):
        Vorlage.model_validate({**grund, "startzeit_hoechstens_s": 50})


def test_endgueltiger_grund_nur_aus_den_vereinbarten_zustaenden():
    assert endgueltiger_grund(b'{"zustand": "gestoert", "meldung": "Gewichte fehlen"}') == "gestört: Gewichte fehlen"
    assert endgueltiger_grund(b'{"zustand": "ohne_zugang"}') == "ohne Zugang"
    assert endgueltiger_grund(b'{"zustand": "laedt", "meldung": "noch nicht"}') is None
    assert endgueltiger_grund(b"Server got itself in trouble") is None
    assert endgueltiger_grund(b'["gestoert"]') is None


async def test_startsperre_gilt_fuer_jeden_startweg_und_laesst_den_zustand(tmp_path: Path):
    """Ein Programm auf dem Kern sperrt den Start (etwa: Modell fehlt); der Dienst startet nicht und bleibt aus. Auch als
    Abhängigkeit eines anderen startet er nicht."""
    port = freier_port()
    dienst(tmp_path, port, "laedt", "1", "0.1", "1")
    v = verwalter(tmp_path)

    async def sperre(d):
        return "Modell fehlt: Probe" if d.kennung == "probe" else None

    v.startsperre = sperre
    await v.runde()
    e = await v.starten("probe")
    assert not e.erfolg and e.meldung == "Modell fehlt: Probe"
    assert v.dienste["probe"].zustand == Zustand.AUS and not offen(port)
    (tmp_path / "dienste" / "nutzer.toml").write_text(
        f'name = "Nutzer"\nordner = "{tmp_path}"\nbefehl = ["{sys.executable}", "-c", "import time; time.sleep(30)"]\n'
        f'braucht = ["probe"]\nanhaltezeit_s = 5\n')
    await v.runde()
    e = await v.starten("nutzer")
    assert not e.erfolg and "Modell fehlt: Probe" in e.meldung
