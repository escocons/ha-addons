"""EC Deploy: holt GitHub-main und spielt Änderungen in Home Assistant ein.

Läuft als lokales Add-on auf dem Beelink. Ablauf je Runde (alle `intervall_sekunden`):

1. Beim ersten Start einen SSH-Schlüssel erzeugen. Der öffentliche Teil steht im Sensor
   `sensor.ec_deploy` (Attribut `deploy_key`) und gehört bei GitHub als Deploy Key (nur lesen) ins Repo.
2. Rückweg (seit 0.2.0, Option `rueckweg`): ZUERST sichern, was direkt in HA geändert wurde (rueckweg.py),
   als Commit „Direkt in HA geändert: …“ auf GitHub-main. „probe“ zeigt es nur im Sensor an.
   /hi und /bye fragen über `sensor.ec_deploy_anfrage` einen sofortigen Abgleich an.
3. Repo klonen bzw. `main` holen. Beim allerersten Mal nur den Stand merken, nichts einspielen
   (HA entspricht dann schon GitHub).
4. Geänderte Dateien seit dem letzten erfolgreichen Stand mit den Werkzeugen aus tools/ einspielen:
   ha/helfer → ha_helfer, ha/scripts → ha_skripte, ha/automations → ha_automationen,
   ha/dashboards → ha_dashboard. ha/packages und custom_components/ec_devices werden nach /config
   kopiert und brauchen einen Neustart (das Add-on startet HA nie selbst neu, es meldet nur).
5. Gelöschte Dateien werden nicht in HA entfernt, nur gemeldet.
6. Ergebnis im Sensor `sensor.ec_deploy`; Fehler, nötiger Neustart und Löschungen als Benachrichtigung.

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

import rueckweg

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


# Letzter Sensorinhalt: der Rückweg und „jetzt abgleichen“ hängen ihre Angaben daran an, ohne den Rest zu löschen.
_SENSOR: dict = {"stand": "", "attribute": {}}
RUECKWEG_INFO: dict = {}


def setze_sensor(stand: str, **attribute: object) -> None:
    _SENSOR.update(stand=stand, attribute=attribute)
    sende_sensor()


def sende_sensor() -> None:
    stand = _SENSOR["stand"]
    try:
        ha("/api/states/sensor.ec_deploy", {
            "state": stand[:7] if stand else "unbekannt",
            "attributes": {"friendly_name": "EC Deploy", "icon": "mdi:source-branch-sync",
                           "zeit": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                           **_SENSOR["attribute"], **RUECKWEG_INFO},
        })
    except Exception as fehler:  # noqa: BLE001
        log(f"Sensor setzen fehlgeschlagen: {fehler}")


def lies_zustand(entity_id: str) -> str | None:
    """Zustand einer Entität (für „jetzt abgleichen“), None wenn es sie nicht gibt."""
    anfrage = urllib.request.Request(
        f"{CORE}/api/states/{entity_id}",
        headers={"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}"})
    try:
        with urllib.request.urlopen(anfrage, timeout=10) as antwort:
            return json.load(antwort).get("state")
    except Exception:  # noqa: BLE001 – 404 oder HA gerade nicht da
        return None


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


# --- Rückweg HA → GitHub (seit 0.2.0, siehe rueckweg.py) ------------------------------------

AUTOR = ["-c", "user.name=EC Deploy (aus HA)", "-c", "user.email=ec-deploy@escocons.invalid"]


def jetzt() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def betreff_aus(aenderungen: list[str]) -> str:
    kurz = "; ".join(aenderungen[:3]) + (f" (+{len(aenderungen) - 3} weitere)" if len(aenderungen) > 3 else "")
    return f"Direkt in HA geändert: {kurz}"[:200]


def rueckweg_runde(letzter: str, zweig: str, modus: str) -> tuple[str | None, set[str]]:
    """Sichert Änderungen, die direkt in HA gemacht wurden, nach GitHub – VOR dem Einspielen.

    Verglichen wird mit `letzter` (dem Stand, den HA zuletzt von hier bekommen hat), damit neue Commits aus
    GitHub nicht als „in HA anders“ gelten und zurückgedreht werden. Danach wird der Commit auf GitHub-main
    gesetzt (rebase) und hochgeladen.
    Rückgabe: (neuer Stand nach dem Push oder None, gesperrte Dateien). Gesperrt sind Dateien mit HA-Änderungen,
    die es nicht nach GitHub geschafft haben – die darf das Einspielen in dieser Runde nicht überschreiben.
    """
    git("reset", "--quiet", "--hard", letzter)
    git("clean", "-fdq", "--", "ha")
    erg = rueckweg.exportiere(HA_CONFIG, REPO)
    git("add", "-A", "--", "ha")
    if not git("status", "--porcelain", "--", "ha"):
        RUECKWEG_INFO.update(rueckweg=f"{modus}: keine Änderungen in HA", rueckweg_zeit=jetzt())
        return None, set()
    betreff = betreff_aus(erg.aenderungen or ["Dateien"])
    if erg.hinweise:
        melde("EC Deploy: Hinweis zum Rückweg", "\n\n".join(erg.hinweise), "ec_deploy_rueckweg_hinweis")

    if modus != "an":  # Probe: nur zeigen, was hochgeladen würde
        statistik = git("diff", "--cached", "--stat", "--", "ha")
        git("reset", "--quiet", "--hard", letzter)
        git("clean", "-fdq", "--", "ha")
        RUECKWEG_INFO.update(rueckweg=f"Probe – würde hochladen: {betreff}", rueckweg_zeit=jetzt(),
                             rueckweg_aenderungen=erg.aenderungen[:60],
                             rueckweg_dateien=statistik.splitlines()[-40:])
        return None, set()

    git(*AUTOR, "commit", "--quiet", "-m", betreff + "\n\n" + "\n".join(f"- {a}" for a in erg.aenderungen)
        + "\n\nAutomatisch vom Add-on EC Deploy (Rückweg HA → GitHub).")
    konflikt = False
    try:
        git(*AUTOR, "rebase", "--quiet", f"origin/{zweig}")
    except RuntimeError:
        _rebase_abbrechen()
        try:  # gleiche Stelle auf beiden Seiten geändert: HA gilt (läuft ja so), GitHub-Fassung bleibt im Verlauf
            git(*AUTOR, "rebase", "--quiet", "-X", "theirs", f"origin/{zweig}")
            konflikt = True
        except RuntimeError:
            _rebase_abbrechen()
            ast = f"aus-ha/{datetime.now():%Y-%m-%d-%H%M}"
            try:
                git("push", "--quiet", "origin", f"HEAD:refs/heads/{ast}")
            except RuntimeError as fehler:
                ast = f"(nicht hochgeladen: {fehler})"
            melde("EC Deploy: HA und GitHub passen nicht zusammen",
                  f"{betreff}\n\nDieselbe Stelle wurde in HA und in GitHub geändert. Die HA-Fassung liegt im Zweig "
                  f"{ast}. Diese Dateien werden nicht eingespielt, bis es zusammengeführt ist: "
                  + ", ".join(sorted(erg.dateien)), "ec_deploy_rueckweg_konflikt")
            RUECKWEG_INFO.update(rueckweg=f"Konflikt, nicht hochgeladen: {betreff}", rueckweg_zeit=jetzt())
            return None, set(erg.dateien)
    try:
        git("push", "--quiet", "origin", f"HEAD:{zweig}")
    except RuntimeError as fehler:
        text = str(fehler)
        if "denied" in text or "read only" in text.lower() or "403" in text:
            melde("EC Deploy: kein Schreibrecht auf GitHub",
                  "Der Rückweg HA → GitHub braucht Schreibrecht: GitHub → escocons/ec-hausautomation → Settings → "
                  "Deploy keys → „ec-deploy-beelink“ → Allow write access. Bis dahin werden Dateien mit "
                  "HA-Änderungen nicht eingespielt (damit nichts überschrieben wird):\n\n"
                  + "\n".join(sorted(erg.dateien)), "ec_deploy_rueckweg_recht")
        RUECKWEG_INFO.update(rueckweg=f"Hochladen fehlgeschlagen ({text[:120]}): {betreff}", rueckweg_zeit=jetzt())
        return None, set(erg.dateien)  # nächste Runde versucht es neu
    neu = git("rev-parse", "HEAD")
    log(f"Rückweg hochgeladen {neu[:7]}: {betreff}")
    if konflikt:
        melde("EC Deploy: HA-Fassung hat gewonnen",
              f"{betreff}\n\nDieselbe Stelle wurde auch in GitHub geändert. Gespeichert ist jetzt die Fassung aus HA "
              "(sie läuft ja so); die andere steht im GitHub-Verlauf.", "ec_deploy_rueckweg_konflikt")
    RUECKWEG_INFO.update(rueckweg=f"hochgeladen {neu[:7]}: {betreff}", rueckweg_zeit=jetzt())
    for kennung in ("ec_deploy_rueckweg_recht",):
        try:
            ha("/api/services/persistent_notification/dismiss", {"notification_id": kennung})
        except Exception:  # noqa: BLE001
            pass
    return neu, set()


def _rebase_abbrechen() -> None:
    try:
        git("rebase", "--abort")
    except RuntimeError:
        pass


# --- Ablauf je Runde ------------------------------------------------------------------------------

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

    # 1. Zuerst sichern, was direkt in HA geändert wurde – erst danach einspielen.
    gesperrt: set[str] = set()
    modus = optionen.get("rueckweg", "aus")
    if modus in ("probe", "an"):
        try:
            hochgeladen, gesperrt = rueckweg_runde(letzter, zweig, modus)
            if hochgeladen:
                neu = hochgeladen
        except Exception as fehler:  # noqa: BLE001 – der Rückweg darf das Einspielen nie verhindern
            log(f"Rückweg fehlgeschlagen: {fehler}")
            RUECKWEG_INFO.update(rueckweg=f"Fehler: {fehler}"[:250], rueckweg_zeit=jetzt())
            _rebase_abbrechen()

    # 2. Einspielen, was neu in GitHub ist (wie bisher).
    if neu == letzter or (FEHLER.exists() and FEHLER.read_text().strip() == neu):
        if not _SENSOR["stand"]:  # nach einem Neustart: eingespielten Stand zeigen statt „unbekannt“
            _SENSOR.update(stand=letzter, attribute={"ergebnis": "ok", "deploy_key": schluessel})
        sende_sensor()
        return

    plan = plane(lies_diff(git("diff", "--name-status", "--no-renames", letzter, neu)))
    if gesperrt:
        log(f"Nicht eingespielt (HA-Änderung nicht in GitHub): {', '.join(sorted(gesperrt))}")
        plan.einspielen = [(w, p) for w, p in plan.einspielen if p not in gesperrt]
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


# --- „Jetzt abgleichen“: /hi und /bye setzen sensor.ec_deploy_anfrage auf eine neue Kennung ---------

ANFRAGE = "sensor.ec_deploy_anfrage"


def warte(sekunden: int, zuletzt: str | None) -> str | None:
    """Wartet bis zur nächsten Runde – oder kürzer, wenn jemand „jetzt abgleichen“ anfragt.
    Gibt die neue Anfrage-Kennung zurück (oder None nach normalem Ablauf)."""
    ende = time.monotonic() + sekunden
    while time.monotonic() < ende:
        zustand = lies_zustand(ANFRAGE)
        if zustand not in (None, "unknown", "unavailable", zuletzt):
            return zustand
        time.sleep(5)
    return None


def main() -> None:
    optionen = json.loads((DATA / "options.json").read_text())
    schreibe_zugang()
    schluessel = oeffentlicher_schluessel()
    log(f"EC Deploy läuft. Rückweg: {optionen.get('rueckweg', 'aus')}. Deploy Key: {schluessel}")
    zuletzt = lies_zustand(ANFRAGE)
    anfrage = None
    while True:
        try:
            runde(optionen, schluessel)
        except Exception as fehler:  # noqa: BLE001 – Add-on soll weiterlaufen
            log(f"Runde fehlgeschlagen: {fehler}")
            setze_sensor(LETZTER.read_text().strip() if LETZTER.exists() else "",
                         ergebnis=f"Runde fehlgeschlagen: {fehler}"[:250], deploy_key=schluessel)
        if anfrage:
            RUECKWEG_INFO["anfrage_erledigt"] = anfrage
            sende_sensor()
        anfrage = warte(optionen["intervall_sekunden"], zuletzt)
        if anfrage:
            zuletzt = anfrage
            log(f"Anfrage „jetzt abgleichen“: {anfrage}")


if __name__ == "__main__":
    main()
