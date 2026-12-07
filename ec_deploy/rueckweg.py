"""Rückweg Home Assistant → GitHub für das Add-on EC Deploy (seit 0.2.0).

Problem: Wer direkt in HA ändert (HA-Oberfläche, Claude im Browser, andere Personen …), dessen Änderung stand nicht in
GitHub – und EC Deploy konnte sie beim nächsten Einspielen derselben Datei überschreiben.

Lösung: In jeder Runde liest das Add-on HAs eigene Dateien (/homeassistant) und gleicht sie mit dem Stand ab,
den es zuletzt selbst eingespielt hat:
- Automationen (automations.yaml) und Skripte (scripts.yaml): Jeder Eintrag wird über seine `id` in seiner
  Datei unter ha/automations bzw. ha/scripts gesucht und NUR dieser Eintrag ersetzt – Kommentare davor und
  alle anderen Einträge bleiben. Neue Einträge kommen nach `aus_ha.yaml`, in HA gelöschte fliegen raus.
- Dashboards (.storage/lovelace*): ganze Datei neu (Kommentarkopf bleibt); neue Dashboards bekommen eine Datei.
- Helfer (.storage/input_* usw.): nur als Stand in ha/aus_ha/helfer.yaml (wird nicht eingespielt).
- Integrationen (Wetterstation, Kameras …): nur Liste mit Art und Name in ha/aus_ha/integrationen.yaml –
  ohne Zugangsdaten.

Verglichen wird inhaltlich (wie HA es liest), nicht nach Text – Umformatierung allein ist keine Änderung.
Dieses Modul schreibt nur Dateien; Commit und Push macht ec_deploy.py.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

NEU_DATEI = "aus_ha.yaml"
HELFER_DATEI = "ha/aus_ha/helfer.yaml"
HELFER_ARTEN = ("input_boolean", "input_number", "input_text", "input_datetime", "input_select",
                "input_button", "counter", "timer", "schedule")
GENERIERT = "raeume_dashboards.rb"  # Kopfzeile der erzeugten Raum-Dashboards

_ANFANG = re.compile(r"""^- id: *['"]?([^'"\s#]+)""")
_LEER_ODER_KOMMENTAR = re.compile(r"^(#.*)?\s*$")


@dataclass
class Ergebnis:
    aenderungen: list[str] = field(default_factory=list)  # für Commit-Nachricht und Sensor
    hinweise: list[str] = field(default_factory=list)  # für eine Benachrichtigung in HA
    dateien: set[str] = field(default_factory=set)  # geänderte Pfade im Repo (relativ)


# --- YAML lesen und schreiben ---------------------------------------------------------------------

class _Lader(yaml.SafeLoader):
    """Wie HA: unbekannte Tags (!secret, !input …) nicht ablehnen, sondern als Text behalten."""


def _tag(loader: yaml.SafeLoader, suffix: str, knoten: yaml.Node):
    if isinstance(knoten, yaml.ScalarNode):
        return f"!{suffix} {loader.construct_scalar(knoten)}"
    if isinstance(knoten, yaml.SequenceNode):
        return loader.construct_sequence(knoten, deep=True)
    return loader.construct_mapping(knoten, deep=True)


_Lader.add_multi_constructor("!", _tag)


def lade(text: str):
    return yaml.load(text, Loader=_Lader)  # noqa: S506 – SafeLoader-Unterklasse


class _Schreiber(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False):  # Listen eingerückt wie im Repo
        return super().increase_indent(flow, False)

    def ignore_aliases(self, data) -> bool:  # keine &anker/*verweise erzeugen
        return True


def _text(schreiber: yaml.SafeDumper, wert: str):
    stil = "|" if "\n" in wert else None
    return schreiber.represent_scalar("tag:yaml.org,2002:str", wert, style=stil)


_Schreiber.add_representer(str, _text)


def als_yaml(daten) -> str:
    return yaml.dump(daten, Dumper=_Schreiber, sort_keys=False, allow_unicode=True, width=110,
                     default_flow_style=False)


def id_zuerst(eintrag: dict) -> dict:
    """Die id gehört an den Anfang – daran erkennt der Rückweg den Eintrag in der Datei („- id: …“)."""
    return {"id": eintrag["id"], **{k: v for k, v in eintrag.items() if k != "id"}}


def gleich(a, b) -> bool:
    """Inhaltlich gleich? (Reihenfolge der Schlüssel egal, Listen-Reihenfolge nicht.)"""
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


# --- Einträge in einer Datei finden und ersetzen --------------------------------------------------

def bereiche(text: str) -> list[tuple[str, int, int]]:
    """(id, erste Zeile, Zeile danach) je `- id:`-Eintrag. Leerzeilen und Kommentare am Spaltenanfang direkt
    vor dem nächsten Eintrag gehören zum nächsten (dort stehen die Erklärungen), nicht zu diesem."""
    zeilen = text.splitlines(keepends=True)
    anfaenge = [(i, m.group(1)) for i, z in enumerate(zeilen) if (m := _ANFANG.match(z))]
    ergebnis = []
    for n, (anfang, kennung) in enumerate(anfaenge):
        ende = anfaenge[n + 1][0] if n + 1 < len(anfaenge) else len(zeilen)
        while ende > anfang + 1 and _LEER_ODER_KOMMENTAR.match(zeilen[ende - 1]):
            ende -= 1
        ergebnis.append((kennung, anfang, ende))
    return ergebnis


def ersetze(text: str, neu: dict[str, str | None]) -> str:
    """Ersetzt die Einträge mit den ids in `neu` durch den neuen YAML-Text (None = löschen)."""
    zeilen = text.splitlines(keepends=True)
    for kennung, anfang, ende in reversed(bereiche(text)):
        if kennung not in neu:
            continue
        ersatz = neu[kennung]
        if ersatz is None:
            # samt Kommentarblock davor (gehört zu diesem Eintrag) und einer Leerzeile
            while anfang > 0 and zeilen[anfang - 1].startswith("#") and not _ist_dateikopf(zeilen, anfang - 1):
                anfang -= 1
            if ende < len(zeilen) and not zeilen[ende].strip():
                ende += 1
            zeilen[anfang:ende] = []
        else:
            zeilen[anfang:ende] = [ersatz if ersatz.endswith("\n") else ersatz + "\n"]
    return "".join(zeilen)


def _ist_dateikopf(zeilen: list[str], i: int) -> bool:
    """Gehört die Kommentarzeile i zum Kopf der Datei (nur Kommentare/Leerzeilen davor bis Zeile 0)?"""
    return all(_LEER_ODER_KOMMENTAR.match(z) for z in zeilen[:i + 1])


# --- Automationen und Skripte ---------------------------------------------------------------------

def _name(eintrag: dict) -> str:
    return str(eintrag.get("alias") or eintrag.get("id"))


def gleiche_liste(art: str, ha_eintraege: dict[str, dict], ordner: Path, repo: Path, erg: Ergebnis) -> None:
    """Gleicht HA-Einträge (id → Inhalt mit id) mit den Dateien in `ordner` ab und schreibt die Dateien."""
    im_repo: dict[str, tuple[Path, dict]] = {}
    for pfad in sorted(ordner.glob("*.yaml")):
        text = pfad.read_text(encoding="utf-8")
        try:
            inhalt = lade(text) or []
        except yaml.YAMLError as fehler:
            erg.hinweise.append(f"{pfad.relative_to(repo)} nicht lesbar, übersprungen: {fehler}")
            continue
        nach_id = {str(e["id"]): e for e in inhalt if isinstance(e, dict) and e.get("id") is not None}
        for kennung, _, _ in bereiche(text):
            if kennung in nach_id:
                im_repo[kennung] = (pfad, nach_id[kennung])

    ersatz: dict[Path, dict[str, str | None]] = {}
    neue: list[dict] = []
    for kennung, eintrag in ha_eintraege.items():
        if kennung not in im_repo:
            neue.append(eintrag)
            erg.aenderungen.append(f"{art} neu: {_name(eintrag)}")
        elif not gleich(im_repo[kennung][1], eintrag):
            ersatz.setdefault(im_repo[kennung][0], {})[kennung] = als_yaml([id_zuerst(eintrag)])
            erg.aenderungen.append(f"{art} geändert: {_name(eintrag)}")
    if ha_eintraege:  # leere HA-Datei = eher Lesefehler als „alles gelöscht“
        for kennung, (pfad, eintrag) in im_repo.items():
            if kennung not in ha_eintraege:
                ersatz.setdefault(pfad, {})[kennung] = None
                erg.aenderungen.append(f"{art} in HA gelöscht: {_name(eintrag)}")

    for pfad, neu in ersatz.items():
        alt_text = pfad.read_text(encoding="utf-8")
        text = ersetze(alt_text, neu)
        if not _stimmt(text, alt_text, neu, ha_eintraege):
            # z. B. ein ersetzter Eintrag hatte einen YAML-Anker (&name), den andere mit *name benutzen:
            # dann die ganze Datei sauber neu schreiben (Kommentarkopf bleibt, Kommentare innen gehen verloren).
            text = _ganz_neu(alt_text, neu, ha_eintraege)
            erg.hinweise.append(f"{pfad.relative_to(repo)} wurde ganz neu geschrieben (YAML-Verweise), "
                                "Kommentare zwischen den Einträgen sind dort weg – im GitHub-Verlauf nachlesbar.")
        pfad.write_text(text, encoding="utf-8")
        erg.dateien.add(str(pfad.relative_to(repo)))
    if neue:
        ziel = ordner / NEU_DATEI
        text = ziel.read_text(encoding="utf-8") if ziel.exists() else (
            f"# {art}en, die direkt in Home Assistant angelegt wurden – vom Add-on EC Deploy übernommen.\n"
            "# Gern in eine passende Datei verschieben (gleiche id behalten).\n")
        for eintrag in neue:
            text = text.rstrip("\n") + "\n\n" + als_yaml([id_zuerst(eintrag)])
        ziel.write_text(text, encoding="utf-8")
        erg.dateien.add(str(ziel.relative_to(repo)))


def _nach_id(text: str) -> dict[str, dict] | None:
    try:
        inhalt = lade(text) or []
    except yaml.YAMLError:
        return None
    return {str(e["id"]): e for e in inhalt if isinstance(e, dict) and e.get("id") is not None}


def _stimmt(text: str, alt_text: str, neu: dict[str, str | None], ha_eintraege: dict[str, dict]) -> bool:
    """Liest die geänderte Datei wie HA: ersetzte Einträge = HA-Fassung, gelöschte weg, alle anderen unverändert."""
    vorher, nachher = _nach_id(alt_text) or {}, _nach_id(text)
    if nachher is None:
        return False
    erwartet = {k: v for k, v in vorher.items() if k not in neu}
    erwartet.update({k: ha_eintraege[k] for k, v in neu.items() if v is not None})
    return gleich(nachher, erwartet)


def _ganz_neu(alt_text: str, neu: dict[str, str | None], ha_eintraege: dict[str, dict]) -> str:
    zeilen = alt_text.splitlines(keepends=True)
    kopf = "".join(zeilen[:_kopf_laenge(alt_text)])
    eintraege = [ha_eintraege.get(k, e) for k, e in (_nach_id(alt_text) or {}).items()
                 if not (k in neu and neu[k] is None)]
    return (kopf.rstrip("\n") + "\n\n" if kopf.strip() else "") + "\n".join(als_yaml([id_zuerst(e)]) for e in eintraege)


def ha_automationen(ha: Path) -> dict[str, dict]:
    daten = lade((ha / "automations.yaml").read_text(encoding="utf-8")) or []
    return {str(a["id"]): a for a in daten if isinstance(a, dict) and a.get("id") is not None}


def ha_skripte(ha: Path) -> dict[str, dict]:
    daten = lade((ha / "scripts.yaml").read_text(encoding="utf-8")) or {}
    return {str(k): {"id": str(k), **v} for k, v in daten.items() if isinstance(v, dict)}


# --- Dashboards -----------------------------------------------------------------------------------

def _speicher(ha: Path, name: str):
    datei = ha / ".storage" / name
    return json.loads(datei.read_text(encoding="utf-8"))["data"] if datei.exists() else None


def gleiche_dashboards(ha: Path, repo: Path, erg: Ergebnis) -> None:
    ordner = repo / "ha" / "dashboards"
    im_repo: dict[str, tuple[Path, dict, str]] = {}
    for pfad in sorted(ordner.glob("*.yaml")):
        text = pfad.read_text(encoding="utf-8")
        try:
            daten = lade(text)
        except yaml.YAMLError:
            continue
        if isinstance(daten, dict) and daten.get("url_path"):
            im_repo[daten["url_path"]] = (pfad, daten, text)

    for eintrag in (_speicher(ha, "lovelace_dashboards") or {}).get("items", []):
        if eintrag.get("mode", "storage") != "storage":
            continue
        gespeichert = _speicher(ha, f"lovelace.{eintrag['id']}")
        config = (gespeichert or {}).get("config") or {}
        if "views" not in config:  # z. B. „Karte“: nur eine Strategie, nichts zu sichern
            continue
        url = eintrag["url_path"]
        ist = {"title": eintrag.get("title"), "icon": eintrag.get("icon") or "mdi:view-dashboard",
               "require_admin": bool(eintrag.get("require_admin", False)),
               **{k: v for k, v in config.items() if k != "title"}}  # views, kiosk_mode und was es sonst gibt
        if url in im_repo:
            pfad, alt, text = im_repo[url]
            soll = {"title": alt.get("title"), "icon": alt.get("icon", "mdi:view-dashboard"),
                    "require_admin": bool(alt.get("require_admin", True)),
                    **{k: v for k, v in alt.items() if k not in ("url_path", "title", "icon", "require_admin")}}
            if gleich(soll, ist):
                continue
            kopf = "".join(z for z in text.splitlines(keepends=True)[:_kopf_laenge(text)])
            erg.aenderungen.append(f"Dashboard geändert: {ist['title']}")
            if GENERIERT in kopf:
                erg.hinweise.append(
                    f"Dashboard „{ist['title']}“ wurde direkt in HA geändert, wird aber mit "
                    f"tools/{GENERIERT} erzeugt. Die Änderung ist in GitHub gesichert, geht aber beim nächsten "
                    "Erzeugen verloren – bitte im Werkzeug nachziehen.")
        else:
            pfad = ordner / _dateiname(url, ordner)
            kopf = f"# Dashboard „{ist['title']}“ – direkt in Home Assistant angelegt, vom Add-on EC Deploy übernommen.\n"
            erg.aenderungen.append(f"Dashboard neu: {ist['title']}")
        neu: dict = {"url_path": url, "title": ist["title"], "icon": ist["icon"]}
        if not ist["require_admin"]:
            neu["require_admin"] = False
        neu.update((k, v) for k, v in ist.items() if k not in ("title", "icon", "require_admin"))
        pfad.write_text(kopf + als_yaml(neu), encoding="utf-8")
        erg.dateien.add(str(pfad.relative_to(repo)))


def _kopf_laenge(text: str) -> int:
    zeilen = text.splitlines()
    n = 0
    while n < len(zeilen) and zeilen[n].startswith("#"):
        n += 1
    return n


def _dateiname(url: str, ordner: Path) -> str:
    basis = re.sub(r"-es-cocons$", "", url).replace("-", "_")
    name, n = f"{basis}.yaml", 2
    while (ordner / name).exists():
        name, n = f"{basis}_{n}.yaml", n + 1
    return name


# --- Helfer (nur Stand) ---------------------------------------------------------------------------

def gleiche_helfer(ha: Path, repo: Path, erg: Ergebnis) -> None:
    stand = {}
    for art in HELFER_ARTEN:
        daten = _speicher(ha, art)
        if daten and daten.get("items"):
            stand[art] = sorted(daten["items"], key=lambda h: str(h.get("id", "")))
    ziel = repo / HELFER_DATEI
    alt = (lade(ziel.read_text(encoding="utf-8")) or {}) if ziel.exists() else {}
    if gleich(alt, stand):
        return
    for art in sorted(set(alt) | set(stand)):
        vorher = {str(h.get("id")): h for h in alt.get(art, [])}
        nachher = {str(h.get("id")): h for h in stand.get(art, [])}
        for kennung in sorted(set(vorher) | set(nachher)):
            h = nachher.get(kennung) or vorher[kennung]
            was = ("neu" if kennung not in vorher else "gelöscht" if kennung not in nachher
                   else None if gleich(vorher[kennung], nachher[kennung]) else "geändert")
            if was:
                erg.aenderungen.append(f"Helfer {was}: {h.get('name', kennung)} ({art})")
    ziel.parent.mkdir(parents=True, exist_ok=True)
    ziel.write_text(
        "# Stand der Helfer in Home Assistant – automatisch vom Add-on EC Deploy (Rückweg), NICHT von Hand ändern.\n"
        "# Nur zum Nachlesen und für den Verlauf; eingespielt wird diese Datei nicht (Helfer anlegen: ha/helfer).\n"
        + als_yaml(stand), encoding="utf-8")
    erg.dateien.add(HELFER_DATEI)


# --- Integrationen (nur Liste, ohne Zugangsdaten) -------------------------------------------------

INTEGRATIONEN_DATEI = "ha/aus_ha/integrationen.yaml"


def _ohne_mail(text):
    """E-Mail-Adressen (Konto-Namen, z. B. Meross/Tuya) nicht nach GitHub."""
    return re.sub(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}", "(E-Mail-Konto)", text) if isinstance(text, str) else text


def gleiche_integrationen(ha: Path, repo: Path, erg: Ergebnis) -> None:
    """Welche Integrationen (Wetterstation, Kameras …) es in HA gibt – nur Art, Name, seit wann, ob aus.
    Bewusst OHNE data/options: dort stehen Passwörter und Schlüssel, die nie nach GitHub dürfen."""
    eintraege = (_speicher(ha, "core.config_entries") or {}).get("entries", [])
    stand = sorted(({"integration": e.get("domain"), "name": _ohne_mail(e.get("title")),
                     "seit": str(e.get("created_at", ""))[:10],
                     **({"ausgeschaltet": True} if e.get("disabled_by") else {})}
                    for e in eintraege), key=lambda e: (str(e["integration"]), str(e["name"])))
    ziel = repo / INTEGRATIONEN_DATEI
    alt = (lade(ziel.read_text(encoding="utf-8")) or []) if ziel.exists() else []
    if gleich(alt, stand):
        return
    schluessel = lambda e: (e.get("integration"), e.get("name"))  # noqa: E731
    vorher, nachher = {schluessel(e) for e in alt}, {schluessel(e) for e in stand}
    for art, name in sorted(nachher - vorher, key=str):
        erg.aenderungen.append(f"Integration neu: {name} ({art})")
    for art, name in sorted(vorher - nachher, key=str):
        erg.aenderungen.append(f"Integration entfernt: {name} ({art})")
    if vorher == nachher:
        erg.aenderungen.append("Integrationen: Status geändert (ein-/ausgeschaltet)")
    ziel.parent.mkdir(parents=True, exist_ok=True)
    ziel.write_text(
        "# Integrationen in Home Assistant – automatisch vom Add-on EC Deploy (Rückweg), NICHT von Hand ändern.\n"
        "# Nur Art und Name, ohne Zugangsdaten. Zum Nachlesen, was es gibt und seit wann.\n"
        + als_yaml(stand), encoding="utf-8")
    erg.dateien.add(INTEGRATIONEN_DATEI)


# --- Alles ----------------------------------------------------------------------------------------

def exportiere(ha: Path, repo: Path) -> Ergebnis:
    erg = Ergebnis()
    gleiche_liste("Automation", ha_automationen(ha), repo / "ha" / "automations", repo, erg)
    gleiche_liste("Skript", ha_skripte(ha), repo / "ha" / "scripts", repo, erg)
    gleiche_dashboards(ha, repo, erg)
    gleiche_helfer(ha, repo, erg)
    gleiche_integrationen(ha, repo, erg)
    return erg
