"""Testdienst für das Warten beim Start: antwortet unter /gesundheit wie Klangwerk und Bildwerk (JSON mit zustand und
meldung, 503, solange er nicht bereit ist).

    python startprobe.py PORT gestoert MELDUNG                meldet sofort "gestoert" mit der Meldung
    python startprobe.py PORT laedt SCHRITT_MB PAUSE_S SCHRITTE   wächst so viele Schritte ("laedt"), danach "bereit"
    python startprobe.py PORT haengt                          meldet "laedt" und tut nichts
"""

from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from wachsend import belegen

STAND = {"zustand": "laedt", "meldung": ""}


class Antwort(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        koerper = json.dumps(STAND).encode()
        self.send_response(200 if STAND["zustand"] == "bereit" else 503)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(koerper)

    def log_message(self, *_: object) -> None:
        pass


def laden(schritt_mb: int, pause_s: float, schritte: int, halten: list[bytearray]) -> None:
    for _ in range(schritte):
        halten.append(belegen(schritt_mb))
        time.sleep(pause_s)
    STAND["zustand"] = "bereit"


if __name__ == "__main__":
    port, art = int(sys.argv[1]), sys.argv[2]
    gehalten: list[bytearray] = []
    if art == "gestoert":
        STAND.update(zustand="gestoert", meldung=sys.argv[3])
    elif art == "laedt":
        Thread(target=laden, args=(int(sys.argv[3]), float(sys.argv[4]), int(sys.argv[5]), gehalten), daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", port), Antwort).serve_forever()
