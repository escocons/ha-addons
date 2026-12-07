"""EC Deploy: holt GitHub-main und spielt Änderungen in Home Assistant ein.

Läuft als lokales Add-on auf dem Beelink. Ablauf je Runde (alle `intervall_sekunden`):

1. Beim ersten Start einen SSH-Schlüssel erzeugen. Der öffentliche Teil steht im Sensor
   `sensor.ec_deploy` (Attribut `deploy_key`) und gehört bei GitHub als Deploy Key (nur lesen) ins Repo.
2. Repo klonen bzw. `main` holen. Beim allerersten Mal nur den Stand merken, nichts einspielen
   (HA entspricht dann schon GitHub).
3. Geänderte Dateien seit dem letzten erfolgreichen Stand mit den Werkzeugen aus tools/ einspielen:
   ha/helfer → ha_helfer, ha/scripts → ha_skripte, ha/automations → ha_automationen,
   ha/dashboards → ha_dashboard. ha/packages und custom_components/ec_devices werden nach /config
   kopiert und brauchen einen Neustart (das Add-on startet HA nie selbst neu, es meldet nur).
4. Gelöschte Dateien werden nicht in HA entfernt, nur gemeldet.
5. Ergebnis im Sensor `sensor.ec_deploy`; Fehler, nötiger Neustart und Löschungen als Benachrichtigung.

Schlägt etwas fehl, bleibt der letzte erfolgreiche Stand gemerkt; der nächste Commit spielt alles seit
dort erneut ein (die Werkzeuge sind wiederholbar).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DATA = Path("/data")
REPO = DATA / "repo"
SSH_ORDNER = DATA / "ssh"
SCHLUESSEL = SSH_ORDNER / "id_ed25519"
LETZTER = DATA / "letzter_stand"
FEHLER = DATA / "fehler_stand"
HA_CONFIG = Path("/homeassistant")
CORE = "http://supervisor/core"

# Reihenfolge zählt: Helfer vor Skripten vor Automationen (die sie benutzen), Dashboards zuletzt.
WERKZEUGE = [
    ("ha/helfer/", "tools.ha_helfer"),
    ("ha/scripts/", "tools.ha_skripte"),
    ("ha/automations/", "tools.ha_automationen"),
    ("ha/dashboards/", "tools.ha_dashboard"),
]
INTEGRATION = "custom_components/ec_devices/"
PAKETE = "ha/packages/"


@dataclass
class Plan:
    einspielen: list[tuple[str, str]] = field(default_factory=list)  # (Werkzeug, Pfad)
    pakete: list[str] = field(default_factory=list)
    integration: bool = False
    geloescht: list[str] = field(default_factory=list)

    @property
    def neustart(self) -> bool:
        return bool(self.pakete) or self.integration


def direkt_in(pfad: str, ordner: str) -> bool:
    """YAML-Datei direkt im Ordner (nicht in Unterordnern)."""
    rest = pfad[len(ordner):]
    return pfad.startswith(ordner) and rest.endswith(".yaml") and "/" not in rest


def plane(aenderungen: list[tuple[str, str]]) -> Plan:
    """Aus `git diff --name-status --no-renames` (Status, Pfad) wird, was zu tun ist."""
    plan = Plan()
    for status, pfad in aenderungen:
        geloescht = status.startswith("D")
        if pfad.startswith(INTEGRATION):
            if "__pycache__" not in pfad:
                plan.integration = True
            continue
        if direkt_in(pfad, PAKETE):
            (plan.geloescht if geloescht else plan.pakete).append(pfad)
            continue
        for ordner, werkzeug in WERKZEUGE:
            if direkt_in(pfad, ordner):
                if geloescht:
                    plan.geloescht.append(pfad)
                else:
                    plan.einspielen.append((werkzeug, pfad))
                break
    reihenfolge = [w for _, w in WERKZEUGE]
    plan.einspielen.sort(key=lambda e: (reihenfolge.index(e[0]), e[1]))
    return plan


def lies_diff(text: str) -> list[tuple[str, str]]:
    zeilen = [z.split("\t") for z in text.splitlines() if z.strip()]
    return [(teile[0], teile[-1]) for teile in zeilen]


# --- Home Assistant -------------------------------------------------------------------------------

def ha(pfad: str, daten: dict) -> None:
    anfrage = urllib.request.Request(
        CORE + pfad, data=json.dumps(daten).encode(), method="POST",
        headers={"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}",
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(anfrage, timeout=20):
        pass


def melde(titel: str, text: str, kennung: str) -> None:
    try:
        ha("/api/services/persistent_notification/create",
           {"title": titel, "message": text, "notification_id": kennung})
    except Exception as fehler:  # noqa: BLE001 – melden darf den Lauf nie abbrechen
        log(f"Benachrichtigung fehlgeschlagen: {fehler}")


def setze_sensor(stand: str, **attribute: object) -> None:
    try:
        ha("/api/states/sensor.ec_deploy", {
            "state": stand[:7] if stand else "unbekannt",
            "attributes": {"friendly_name": "EC Deploy", "icon": "mdi:source-branch-sync",
                           "zeit": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), **attribute},
        })
    except Exception as fehler:  # noqa: BLE001
        log(f"Sensor setzen fehlgeschlagen: {fehler}")


def log(text: str) -> None:
    print(f"{datetime.now(timezone.utc).astimezone():%Y-%m-%d %H:%M:%S} {text}", flush=True)


# --- Git ------------------------------------------------------------------------------------------

def git(*argumente: str, ort: Path | None = REPO) -> str:
    umgebung = {**os.environ, "GIT_SSH_COMMAND": (
        f"ssh -i {SCHLUESSEL} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
        f"-o UserKnownHostsFile={SSH_ORDNER / 'known_hosts'}")}
    befehl = ["git", *(["-C", str(ort)] if ort else []), *argumente]
    ergebnis = subprocess.run(befehl, capture_output=True, text=True, env=umgebung, timeout=120, check=False)
    if ergebnis.returncode != 0:
        raise RuntimeError(f"{' '.join(argumente[:2])}: {ergebnis.stderr.strip()[-500:]}")
    return ergebnis.stdout.strip()


def oeffentlicher_schluessel() -> str:
    SSH_ORDNER.mkdir(parents=True, exist_ok=True)
    if not SCHLUESSEL.exists():
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "ec-deploy-beelink",
                        "-f", str(SCHLUESSEL)], check=True, capture_output=True)
        log("Neuer Deploy-Schlüssel erzeugt.")
    return SCHLUESSEL.with_suffix(".pub").read_text().strip()


def schreibe_zugang() -> None:
    """Die Werkzeuge in tools/ lesen ~/.ec-hausautomation.env – hier zeigt sie auf den Supervisor."""
    datei = Path.home() / ".ec-hausautomation.env"
    datei.write_text(
        f"HA_URL={CORE}\nHA_TOKEN={os.environ['SUPERVISOR_TOKEN']}\n"
        "HA_WS_URL=ws://supervisor/core/websocket\n", encoding="utf-8")
    datei.chmod(0o600)


# --- Ablauf ---------------------------------------------------------------------------------------

def fuehre_aus(plan: Plan) -> list[str]:
    fehler: list[str] = []
    for werkzeug, pfad in plan.einspielen:
        lauf = subprocess.run([sys.executable, "-m", werkzeug, pfad], cwd=REPO,
                              capture_output=True, text=True, timeout=300, check=False)
        if lauf.returncode == 0:
            log(f"ok  {pfad}")
        else:
            meldung = (lauf.stderr or lauf.stdout).strip()[-400:]
            log(f"FEHLER {pfad}: {meldung}")
            fehler.append(f"{pfad}: {meldung}")
    for pfad in plan.pakete:
        ziel = HA_CONFIG / "packages" / Path(pfad).name
        ziel.parent.mkdir(exist_ok=True)
        shutil.copy2(REPO / pfad, ziel)
        log(f"kopiert {pfad}")
    if plan.integration:
        shutil.copytree(REPO / INTEGRATION, HA_CONFIG / INTEGRATION, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        log("kopiert custom_components/ec_devices")
    return fehler


def runde(optionen: dict, schluessel: str) -> None:
    zweig = optionen["branch"]
    if not (REPO / ".git").exists():
        try:
            git("clone", "--branch", zweig, "--single-branch", optionen["repo"], str(REPO), ort=None)
        except RuntimeError as fehler:
            log(f"Klonen nicht möglich (Deploy Key eingetragen?): {fehler}")
            setze_sensor("", ergebnis="kein Zugriff auf GitHub", deploy_key=schluessel)
            return
    git("fetch", "--quiet", "origin", zweig)
    neu = git("rev-parse", f"origin/{zweig}")
    letzter = LETZTER.read_text().strip() if LETZTER.exists() else ""
    if not letzter:
        git("reset", "--quiet", "--hard", neu)
        LETZTER.write_text(neu)
        log(f"Ausgangsstand {neu[:7]} gemerkt, nichts eingespielt.")
        setze_sensor(neu, ergebnis="Ausgangsstand", deploy_key=schluessel)
        return
    if neu == letzter or (FEHLER.exists() and FEHLER.read_text().strip() == neu):
        return

    plan = plane(lies_diff(git("diff", "--name-status", "--no-renames", letzter, neu)))
    git("reset", "--quiet", "--hard", neu)
    betreff = git("log", "-1", "--format=%s", neu)
    log(f"Neuer Stand {neu[:7]}: {betreff}")
    fehler = fuehre_aus(plan)
    dateien = [p for _, p in plan.einspielen] + plan.pakete + ([INTEGRATION] if plan.integration else [])

    if fehler:
        FEHLER.write_text(neu)
        melde("EC Deploy: Fehler beim Einspielen",
              f"Stand {neu[:7]} ({betreff}) wurde nicht vollständig eingespielt:\n\n" + "\n".join(fehler),
              "ec_deploy_fehler")
        setze_sensor(letzter, ergebnis="fehler", versuchter_stand=neu[:7], fehler=fehler,
                     deploy_key=schluessel)
        return

    LETZTER.write_text(neu)
    FEHLER.unlink(missing_ok=True)
    if plan.neustart:
        was = plan.pakete + (["Integration ec_devices"] if plan.integration else [])
        melde("EC Deploy: Neustart nötig",
              f"Stand {neu[:7]} ({betreff}) ist kopiert, wirkt aber erst nach einem Neustart von "
              f"Home Assistant: {', '.join(was)}", "ec_deploy_neustart")
    if plan.geloescht:
        melde("EC Deploy: in GitHub gelöscht",
              "Diese Dateien wurden in GitHub gelöscht. Das Add-on entfernt nichts in Home Assistant – "
              "bitte dort von Hand löschen, falls gewollt:\n\n" + "\n".join(plan.geloescht),
              "ec_deploy_geloescht")
    setze_sensor(neu, ergebnis="ok", nachricht=betreff, dateien=dateien, deploy_key=schluessel)


def main() -> None:
    optionen = json.loads((DATA / "options.json").read_text())
    schreibe_zugang()
    schluessel = oeffentlicher_schluessel()
    log(f"EC Deploy läuft. Deploy Key: {schluessel}")
    vorher_fehler = False
    while True:
        try:
            runde(optionen, schluessel)
            if vorher_fehler:  # Fehlermeldung im Sensor löschen, sobald es wieder läuft
                setze_sensor(LETZTER.read_text().strip() if LETZTER.exists() else "",
                             ergebnis="ok", deploy_key=schluessel)
                vorher_fehler = False
        except Exception as fehler:  # noqa: BLE001 – Add-on soll weiterlaufen
            vorher_fehler = True
            log(f"Runde fehlgeschlagen: {fehler}")
            setze_sensor(LETZTER.read_text().strip() if LETZTER.exists() else "",
                         ergebnis=f"Runde fehlgeschlagen: {fehler}"[:250], deploy_key=schluessel)
        time.sleep(optionen["intervall_sekunden"])


if __name__ == "__main__":
    main()
