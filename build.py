#!/usr/bin/env python3
"""Bouwt docs/index.html (kaart, staafdiagram, tijdlijn) uit data/filosofen.csv.

Levens- en plaatsgegevens komen uit Wikidata, opgehaald als RDF (SPARQL CONSTRUCT)
en bewaard in data/wikidata.ttl. Waar Wikidata niets heeft, valt het script terug op
data/fallback_handmatig.csv. Verschillen tussen beide komen in data/controle.csv.

Gebruik:
    python build.py             # gebruikt de cache; haalt alleen op wat ontbreekt
    python build.py --refresh   # haalt alles opnieuw op bij Wikidata
    python build.py --offline   # geen internet; alleen cache + fallback
    python build.py --telling jaren   # elk verschillend jaar telt één keer (standaard: elke regel)
"""
import argparse
import io
import math
import os
import re
import sys
import time
import unicodedata
import zlib
from collections import defaultdict
from datetime import date
from html import escape
from pathlib import Path

import networkx as nx
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import requests
from rdflib import RDFS, Graph, Literal, Namespace, URIRef

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CSV_FILOSOFEN = DATA / "filosofen.csv"
CSV_FALLBACK = DATA / "fallback_handmatig.csv"
CSV_IDS = DATA / "wikidata_ids.csv"
TTL_CACHE = DATA / "wikidata.ttl"
CSV_CONTROLE = DATA / "controle.csv"
CSV_PERSONEN = DATA / "personen.csv"
CSV_UITGESLOTEN = DATA / "niet_te_kiezen.csv"

SPARQL_URL = "https://query.wikidata.org/sparql"
API_URL = "https://www.wikidata.org/w/api.php"
# Wikimedia vraagt om een herkenbare User-Agent met contactgegevens.
# In GitHub Actions wordt de repository automatisch ingevuld.
USER_AGENT = os.environ.get(
    "WIKIDATA_USER_AGENT",
    "filosofen-visualisatie/1.0 (https://github.com/"
    + os.environ.get("GITHUB_REPOSITORY", "lokaal-gebruik") + ")")
MAX_POGINGEN = 6

WD = Namespace("http://www.wikidata.org/entity/")
WDT = Namespace("http://www.wikidata.org/prop/direct/")
P = Namespace("http://www.wikidata.org/prop/")
PS = Namespace("http://www.wikidata.org/prop/statement/")
WIKIBASE = Namespace("http://wikiba.se/ontology#")

# 'mul' = de 'meerdere talen'-label van Wikidata: namen die in alle talen gelijk zijn (zoals
# 'Marie Curie') staan vaak alleen daar en niet meer apart bij 'nl' of 'en'.
TAAL_VOORKEUR = ("nl", "en", "mul")
ID_KOLOMMEN = ["Filosoof", "wikidata_id", "wikidata_label", "omschrijving",
               "gecontroleerd", "status", "kandidaat_id"]
JAAR_MARGE = 5   # grotere afwijking in geboorte-/sterfjaar t.o.v. onze eigen gegevens = verdacht
AMBIGU_VERHOUDING = 0.5  # tweede kandidaat met >= zoveel Wikipedia-artikelen als de eerste = ambigu
# Versie van de RDF-cache. Verhogen als de CONSTRUCT-query meer gegevens ophaalt, zodat een
# oude data/wikidata.ttl vanzelf opnieuw wordt opgehaald.
# (2 = met geslacht/gender P21; 3 = met stroming P135, invloeden P737/P1066/P184, sitelinks;
#  4 = ook labels in de taal 'mul')
CACHE_VERSIE = 4
CACHE_ONDERWERP = URIRef("urn:filosofen:cache")
CACHE_EIGENSCHAP = URIRef("urn:filosofen:versie")
GENDER_QID = {"Q6581072": "Vrouw", "Q6581097": "Man"}   # alles anders in P21 = 'Anders'
GENDER_VOLGORDE = ["Vrouw", "Man", "Anders", "Onbekend"]
GENDER_KLEUR = {"Vrouw": "#E69F00", "Man": "#0072B2", "Anders": "#009E73", "Onbekend": "#999999"}
# De 'canonieke' auteurs: die mogen niet gekozen worden, maar staan wel (in een eigen kleur)
# in het invloedennetwerk. De jaren (geboorte, overlijden) dienen alleen om te controleren dat
# het juiste Wikidata-item gekoppeld wordt.
CANON = {"René Descartes": (1596, 1650), "Baruch Spinoza": (1632, 1677),
         "Gottfried Wilhelm Leibniz": (1646, 1716), "John Locke": (1632, 1704),
         "George Berkeley": (1685, 1753), "David Hume": (1711, 1776),
         "Immanuel Kant": (1724, 1804), "Georg Wilhelm Friedrich Hegel": (1770, 1831),
         "Karl Marx": (1818, 1883), "Friedrich Nietzsche": (1844, 1900)}
CANON_KLEUR = "#D55E00"
CANON_LABEL = "Canonieke auteur (niet te kiezen)"
MAX_AFSTAND_KM = 100  # groter verschil met de handmatige gegevens komt in controle.csv


# --------------------------------------------------------------------------- #
# Wikidata ophalen
# --------------------------------------------------------------------------- #
def lees_csv(pad):
    """Leest een CSV ook als regels in verschillende tekstcodering staan (UTF-8 en
    Windows-1252 door elkaar, zoals Excel soms oplevert) en normaliseert accenten."""
    regels = []
    for regel in pad.read_bytes().splitlines():
        try:
            regels.append(regel.decode("utf-8-sig"))
        except UnicodeDecodeError:
            regels.append(regel.decode("cp1252"))
    tekst = unicodedata.normalize("NFC", "\n".join(regels))
    # Nederlandse Excel gebruikt een puntkomma als scheidingsteken; herken dat automatisch.
    kop = regels[0] if regels else ""
    sep = ";" if kop.count(";") > kop.count(",") else ","
    return pd.read_csv(io.StringIO(tekst), dtype=str, keep_default_na=False, sep=sep)


def _sessie():
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def _verzoek(sessie, methode, url, **kw):
    """HTTP-verzoek met herhaalpogingen bij overbelasting (429) en serverfouten (5xx)."""
    kw.setdefault("timeout", 120)
    r, fout = None, None
    for poging in range(1, MAX_POGINGEN + 1):
        try:
            r = sessie.request(methode, url, **kw)
            fout = None
            if r.status_code < 400:
                return r
            if r.status_code not in (429, 500, 502, 503, 504):
                break
            reden = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            r, fout = None, str(e)
            reden = fout
        if poging < MAX_POGINGEN:
            wacht = min(60, 5 * 2 ** (poging - 1))
            if r is not None and r.headers.get("Retry-After", "").isdigit():
                wacht = max(wacht, int(r.headers["Retry-After"]))
            print(f"  Poging {poging} mislukt ({reden}); {wacht}s wachten...", file=sys.stderr)
            time.sleep(wacht)
    if r is not None:
        print(f"FOUT {r.status_code} van {url}:\n{r.text[:500]}", file=sys.stderr)
        r.raise_for_status()
    raise RuntimeError(f"Verzoek aan {url} mislukt: {fout}")


def zoek_kandidaten(sessie, naam):
    """Zoekt Q-nummers bij een naam (labels en aliassen, eerst NL dan EN)."""
    ids = []
    for taal in TAAL_VOORKEUR:
        r = _verzoek(sessie, "GET", API_URL, params={
            "action": "wbsearchentities", "search": naam, "language": taal,
            "uselang": taal, "type": "item", "limit": 10, "format": "json"})
        for hit in r.json().get("search", []):
            if hit["id"] not in ids:
                ids.append(hit["id"])
        time.sleep(0.3)
    return ids


def _norm(tekst):
    """Hoofdletters, accenten en leestekens negeren bij het vergelijken van namen."""
    t = unicodedata.normalize("NFKD", tekst or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def haal_kandidaten_op(sessie, kandidaten_per_naam):
    """Haalt van alle kandidaat-items label, omschrijving, jaren en beroep op (1 aanvraag)."""
    alle = sorted({q for lijst in kandidaten_per_naam.values() for q in lijst})
    if not alle:
        return {}
    waarden = " ".join(f"wd:{q}" for q in alle)
    q = f"""PREFIX wd: <{WD}> PREFIX wdt: <{WDT}> PREFIX wikibase: <{WIKIBASE}>
    PREFIX rdfs: <{RDFS}> PREFIX schema: <http://schema.org/>
    SELECT ?item ?label ?omschr ?links ?geb ?ov ?filosoof WHERE {{
      VALUES ?item {{ {waarden} }}
      ?item wdt:P31 wd:Q5 ; wikibase:sitelinks ?links .
      OPTIONAL {{ ?item rdfs:label ?label . FILTER(LANG(?label) IN ("nl","en","mul")) }}
      OPTIONAL {{ ?item schema:description ?omschr . FILTER(LANG(?omschr) IN ("nl","en")) }}
      OPTIONAL {{ ?item wdt:P569 ?geb }}
      OPTIONAL {{ ?item wdt:P570 ?ov }}
      BIND(EXISTS {{ ?item wdt:P106 ?beroep . ?beroep wdt:P279* wd:Q4964182 }} AS ?filosoof)
    }}"""
    r = _verzoek(sessie, "POST", SPARQL_URL, data={"query": q, "format": "json"},
                 headers={"Accept": "application/sparql-results+json"})
    mensen = {}
    for rij in r.json()["results"]["bindings"]:
        qid = rij["item"]["value"].rsplit("/", 1)[-1]
        m = mensen.setdefault(qid, {"id": qid, "label": "", "omschrijving": "", "links": 0,
                                    "geb": None, "ov": None, "filosoof": False})
        m["links"] = int(rij["links"]["value"])
        for sleutel, veld in (("label", "label"), ("omschr", "omschrijving")):
            if sleutel in rij and (not m[veld] or rij[sleutel].get("xml:lang") == "nl"):
                m[veld] = rij[sleutel]["value"]
        if "geb" in rij:
            m["geb"] = _jaar(rij["geb"]["value"])
        if "ov" in rij:
            m["ov"] = _jaar(rij["ov"]["value"])
        m["filosoof"] = rij.get("filosoof", {}).get("value") == "true"
    return mensen


def beoordeel(naam, kandidaten, verwacht):
    """Kiest de beste kandidaat voor een naam en geeft ook de reden als het niet zeker is.

    Voorkeur, in deze volgorde: (1) levensjaren passen bij onze eigen gegevens (als die er zijn),
    (2) Wikidata noemt de persoon filosoof, (3) het label is precies de gezochte naam,
    (4) de meeste Wikipedia-artikelen. Is de koppeling niet duidelijk, dan wordt er GEEN
    koppeling gemaakt maar wel de beste kandidaat getoond ter controle.

    Geeft (kandidaat of None, status) terug; status 'ok' betekent: veilig te gebruiken.
    """
    if not kandidaten:
        return None, "niet_gevonden"
    for c in kandidaten:
        c["exact"] = _norm(c["label"]) == _norm(naam)
        c["plausibel"] = False
        if verwacht:
            paren = [(cj, vj) for cj, vj in ((c["geb"], verwacht[0]), (c["ov"], verwacht[1]))
                     if cj is not None]
            c["plausibel"] = bool(paren) and all(abs(cj - vj) <= JAAR_MARGE for cj, vj in paren)

    def sleutel(c):
        return (c["plausibel"], c["filosoof"], c["exact"])

    gerangschikt = sorted(kandidaten, key=lambda c: (sleutel(c), c["links"]), reverse=True)
    beste = gerangschikt[0]
    if verwacht and not beste["plausibel"]:
        return beste, "afwijkende_jaren"
    if not verwacht and not beste["filosoof"]:
        return beste, "geen_filosoof"
    if (len(gerangschikt) > 1 and sleutel(gerangschikt[1]) == sleutel(beste)
            and gerangschikt[1]["links"] >= AMBIGU_VERHOUDING * beste["links"]):
        return beste, "ambigu"
    return beste, "ok"


def lees_ids():
    """Leest data/wikidata_ids.csv (ook het oude formaat) in het huidige formaat."""
    if not CSV_IDS.exists():
        return pd.DataFrame(columns=ID_KOLOMMEN)
    ids = lees_csv(CSV_IDS)
    if "status" not in ids.columns:      # oud formaat: alleen handmatige rijen zijn betrouwbaar
        vast = ids.get("bron", pd.Series("", index=ids.index)) == "handmatig"
        ids = ids[vast].copy()
        ids["gecontroleerd"], ids["status"] = "ja", "ok"
    for kolom in ID_KOLOMMEN:
        if kolom not in ids.columns:
            ids[kolom] = ""
    ids = ids[ID_KOLOMMEN].copy()
    # Heeft iemand zelf een Q-nummer ingevuld bij een niet-gekoppelde rij? Dan geldt dat als vast.
    zelf = (ids["wikidata_id"] != "") & (ids["status"] != "ok")
    ids.loc[zelf, ["gecontroleerd", "status"]] = ["ja", "ok"]
    return ids


def bepaal_ids(namen, offline, verwacht=None):
    """Zoekt per naam het Wikidata-item en bewaart het resultaat in data/wikidata_ids.csv.

    - gecontroleerd = ja: door jou vastgezet; het script verandert dit nooit.
    - gecontroleerd = nee, status = ok: automatisch gekoppeld, nog niet door jou bekeken.
    - status = anders: geen koppeling gemaakt; 'kandidaat_id' toont de beste gok. Klopt die?
      Zet het Q-nummer dan in 'wikidata_id' (het script zet het dan zelf op 'ja').
    Geeft ({naam: qid}, tabel) terug.
    """
    verwacht = verwacht or {}
    ids = lees_ids()
    gebruikbaar = set(ids.loc[(ids["wikidata_id"] != ""), "Filosoof"])
    ontbreekt = [n for n in namen if n not in gebruikbaar]
    if ontbreekt and not offline:
        sessie = _sessie()
        print(f"Wikidata-nummers zoeken voor {len(ontbreekt)} namen...")
        kandidaten = {naam: zoek_kandidaten(sessie, naam) for naam in ontbreekt}
        mensen = haal_kandidaten_op(sessie, kandidaten)
        nieuw = []
        for naam in ontbreekt:
            beste, status = beoordeel(
                naam, [dict(mensen[q]) for q in kandidaten[naam] if q in mensen],
                verwacht.get(naam))
            if beste is None:
                nieuw.append([naam, "", "", "", "nee", status, ""])
                print(f"  WAARSCHUWING: geen geschikt Wikidata-item voor '{naam}'",
                      file=sys.stderr)
            elif status == "ok":
                nieuw.append([naam, beste["id"], beste["label"], beste["omschrijving"],
                              "nee", "ok", ""])
                print(f"  {naam} -> {beste['id']} ({beste['label']}; {beste['omschrijving']})")
            else:
                nieuw.append([naam, "", beste["label"], beste["omschrijving"],
                              "nee", status, beste["id"]])
                print(f"  WAARSCHUWING: '{naam}' niet gekoppeld ({status}); beste gok "
                      f"{beste['id']} ({beste['label']})", file=sys.stderr)
        ids = pd.concat([ids[~ids["Filosoof"].isin(ontbreekt)],
                         pd.DataFrame(nieuw, columns=ID_KOLOMMEN)], ignore_index=True)
    if not offline:
        ids = ids[ids["Filosoof"].isin(namen) | (ids["gecontroleerd"] == "ja")]
        ids.to_csv(CSV_IDS, index=False)
    return ({r.Filosoof: r.wikidata_id for r in ids.itertuples() if r.wikidata_id}, ids)


def construct_query(qids):
    waarden = " ".join(f"wd:{q}" for q in qids)
    taal = ",".join(f'"{t}"' for t in TAAL_VOORKEUR)
    return f"""PREFIX wd: <{WD}> PREFIX wdt: <{WDT}> PREFIX p: <{P}> PREFIX ps: <{PS}>
PREFIX wikibase: <{WIKIBASE}> PREFIX rdfs: <{RDFS}>
CONSTRUCT {{
  ?p rdfs:label ?pl ; p:P569 ?gs ; p:P570 ?os ; wdt:P19 ?gp ; wdt:P20 ?sp ; wdt:P21 ?gender ;
     wikibase:sitelinks ?links ; wdt:P135 ?stroming ;
     wdt:P737 ?inv1 ; wdt:P1066 ?inv2 ; wdt:P184 ?inv3 .
  ?stroming rdfs:label ?strolabel .
  ?gs ps:P569 ?gsv ; wikibase:rank ?gsr .
  ?os ps:P570 ?osv ; wikibase:rank ?osr .
  ?plaats rdfs:label ?plaatslabel ; wdt:P625 ?coord ; wdt:P17 ?land .
  ?land rdfs:label ?landlabel .
}} WHERE {{
  VALUES ?p {{ {waarden} }}
  {{ ?p rdfs:label ?pl . FILTER(LANG(?pl) IN ({taal})) }}
  UNION {{ ?p p:P569 ?gs . ?gs ps:P569 ?gsv ; wikibase:rank ?gsr . }}
  UNION {{ ?p p:P570 ?os . ?os ps:P570 ?osv ; wikibase:rank ?osr . }}
  UNION {{ ?p wdt:P19 ?gp . }}
  UNION {{ ?p wdt:P20 ?sp . }}
  UNION {{ ?p wdt:P21 ?gender . }}
  UNION {{ ?p wikibase:sitelinks ?links . }}
  UNION {{ ?p wdt:P135 ?stroming . }}
  UNION {{ ?p wdt:P135 ?stroming .
           ?stroming rdfs:label ?strolabel . FILTER(LANG(?strolabel) IN ({taal})) }}
  UNION {{ ?p wdt:P737 ?inv1 . }}
  UNION {{ ?p wdt:P1066 ?inv2 . }}
  UNION {{ ?p wdt:P184 ?inv3 . }}
  UNION {{ ?p (wdt:P19|wdt:P20) ?plaats .
           ?plaats rdfs:label ?plaatslabel . FILTER(LANG(?plaatslabel) IN ({taal})) }}
  UNION {{ ?p (wdt:P19|wdt:P20) ?plaats . ?plaats wdt:P625 ?coord . }}
  UNION {{ ?p (wdt:P19|wdt:P20) ?plaats . ?plaats wdt:P17 ?land .
           ?land rdfs:label ?landlabel . FILTER(LANG(?landlabel) IN ({taal})) }}
}}"""


def haal_rdf(qids, refresh, offline):
    """Geeft de RDF-graaf met de gegevens van alle qids; gebruikt data/wikidata.ttl."""
    g = Graph()
    if TTL_CACHE.exists():
        g.parse(TTL_CACHE, format="turtle")
    ontbreekt = [q for q in qids if (WD[q], None, None) not in g]   # staat er iets over in de cache?
    verouderd = len(g) > 0 and (CACHE_ONDERWERP, CACHE_EIGENSCHAP, Literal(CACHE_VERSIE)) not in g
    if verouderd and offline:
        print("Let op: de cache is van een oudere versie (mist gegevens); draai eens zonder "
              "--offline om hem te vernieuwen.")
    if (refresh or ontbreekt or verouderd) and not offline:
        print(f"Wikidata ophalen als RDF ({len(qids)} personen)...")
        r = _verzoek(_sessie(), "POST", SPARQL_URL,
                     data={"query": construct_query(sorted(qids))},
                     headers={"Accept": "text/turtle"}, timeout=180)
        g = Graph()
        g.parse(data=r.text, format="turtle")
        g.add((CACHE_ONDERWERP, CACHE_EIGENSCHAP, Literal(CACHE_VERSIE)))
        g.serialize(TTL_CACHE, format="turtle")
        print(f"  {len(g)} triples opgeslagen in {TTL_CACHE.name}")
    elif ontbreekt:
        print(f"Offline: {len(ontbreekt)} personen niet in de cache, fallback gebruikt.")
    return g


# --------------------------------------------------------------------------- #
# Gegevens uit de RDF-graaf lezen
# --------------------------------------------------------------------------- #
def _label(g, node):
    labels = {lit.language: str(lit) for lit in g.objects(node, RDFS.label)}
    for taal in TAAL_VOORKEUR:
        if taal in labels:
            return labels[taal]
    return next(iter(labels.values()), None)


def _jaar(waarde):
    m = re.match(r"^(-?\d{4,})", str(waarde))
    return int(m.group(1)) if m else None


def _jaren(g, persoon, prop_p, prop_ps):
    """Jaren uit alle niet-afgekeurde statements; gemiddelde als er meer zijn.

    Een 'preferred' waarde wint van 'normal'. Heeft Wikidata meerdere gelijkwaardige
    waarden (bijv. Erasmus: 1466, 1467, 1469) dan wordt het gemiddelde genomen.
    """
    per_rang = {"Preferred": [], "Normal": []}
    for st in g.objects(persoon, prop_p):
        rang = str(g.value(st, WIKIBASE.rank)).rsplit("#", 1)[-1].replace("Rank", "")
        jaar = _jaar(g.value(st, prop_ps))
        if jaar is not None and rang in per_rang:
            per_rang[rang].append(jaar)
    jaren = per_rang["Preferred"] or per_rang["Normal"]
    if not jaren:
        return None, ""
    gem = math.floor(sum(jaren) / len(jaren) + 0.5)
    return gem, (f"gemiddelde van {len(jaren)} waarden in Wikidata ({min(jaren)}-{max(jaren)})"
                 if len(set(jaren)) > 1 else "")


def _plaats(g, persoon, prop):
    node = g.value(persoon, prop)
    if node is None:
        return None
    naam = _label(g, node)
    land = g.value(node, WDT.P17)
    landnaam = _label(g, land) if land is not None else None
    if naam and landnaam and landnaam != naam:
        naam = f"{naam}, {landnaam}"
    coord = g.value(node, WDT.P625)
    m = re.match(r"Point\(\s*(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s*\)", str(coord or ""))
    if not (naam and m):
        return None
    return naam, float(m.group(2)), float(m.group(1))  # (naam, lat, lon)


def _gender(g, persoon):
    """'Vrouw', 'Man', 'Anders' (elke andere waarde in Wikidata) of None als er niets staat."""
    waarden = {str(o).rsplit("/", 1)[-1] for o in g.objects(persoon, WDT.P21)}
    if not waarden:
        return None
    if len(waarden) == 1:
        return GENDER_QID.get(next(iter(waarden)), "Anders")
    return "Anders"


def _stromingen(g, persoon):
    return sorted({_label(g, o) for o in g.objects(persoon, WDT.P135) if _label(g, o)})


def _taalversies(g, persoon):
    """Aantal Wikipedia-taalversies van het artikel: een maat voor bekendheid."""
    waarde = g.value(persoon, WIKIBASE.sitelinks)
    return int(waarde) if waarde is not None else None


def _invloeden(g, persoon):
    """Q-nummers van wie deze persoon beïnvloedde of les gaf (invloed, leraar, promotor)."""
    return sorted({str(o).rsplit("/", 1)[-1]
                   for prop in (WDT.P737, WDT.P1066, WDT.P184)
                   for o in g.objects(persoon, prop)})


def wikidata_gegevens(g, qid):
    """Alle gegevens over één Wikidata-item, of None als de cache er niets over bevat.

    Een ontbrekend label betekent niet dat er geen gegevens zijn: daarom wordt hier alleen
    gekeken of er iets over het item bekend is."""
    pers = WD[qid]
    if (pers, None, None) not in g:
        return None
    gb, gb_opm = _jaren(g, pers, P.P569, PS.P569)
    st, st_opm = _jaren(g, pers, P.P570, PS.P570)
    return {"label": _label(g, pers) or "", "geboortejaar": gb, "sterfjaar": st,
            "gender": _gender(g, pers), "stromingen": _stromingen(g, pers),
            "links": _taalversies(g, pers), "invloed_van": _invloeden(g, pers),
            "geboorte": _plaats(g, pers, WDT.P19), "sterf": _plaats(g, pers, WDT.P20),
            "opmerkingen": [o for o in (gb_opm and f"geboortejaar: {gb_opm}",
                                        st_opm and f"sterfjaar: {st_opm}") if o]}


def afstand_km(lat1, lon1, lat2, lon2):
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2 + math.cos(math.radians(lat1))
         * math.cos(math.radians(lat2)) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def stel_personen_samen(namen, ids, g, fallback, varianten=None, vertrouwd=frozenset(),
                        stil=frozenset()):
    """Combineert Wikidata en fallback tot één rij per filosoof, plus een controlelijst."""
    rijen, controle = [], []
    for naam in namen:
        bron_naam = next((v for v in (varianten or {}).get(naam, [naam])
                          if v in fallback.index), None)
        fb = fallback.loc[bron_naam] if bron_naam else None
        wd = wikidata_gegevens(g, ids[naam]) if naam in ids else None
        # Tweede vangnet: lijken de levensjaren in Wikidata sterk op niets van wat wij weten,
        # dan is waarschijnlijk de verkeerde persoon gekoppeld. Alleen een door jou vastgezet
        # nummer (gecontroleerd = ja) wordt altijd vertrouwd.
        if wd and fb is not None and naam not in vertrouwd:
            verschil = [(w, int(fb[k])) for w, k in ((wd["geboortejaar"], "geboortejaar"),
                                                     (wd["sterfjaar"], "sterfjaar"))
                        if w is not None and abs(w - int(fb[k])) > JAAR_MARGE]
            if verschil:
                controle.append([naam, "Wikidata-gegevens afgewezen (afwijkende jaren)",
                                 f"{ids[naam]}: {wd['label']} ({wd['geboortejaar']}-{wd['sterfjaar']})",
                                 f"handmatig ({fb['geboortejaar']}-{fb['sterfjaar']})", ""])
                print(f"WAARSCHUWING: Wikidata-item {ids[naam]} voor '{naam}' wijkt sterk af van "
                      f"onze gegevens en is niet gebruikt", file=sys.stderr)
                wd = None
        rij = {"Filosoof": naam, "wikidata_id": ids.get(naam, ""),
               "wikidata_label": wd["label"] if wd else "", "bronnen": [],
               "opmerking": " | ".join(wd["opmerkingen"]) if wd else ""}

        for veld, sleutel in (("Geboortejaar", "geboortejaar"), ("Sterfjaar", "sterfjaar")):
            w = wd[sleutel] if wd else None
            h = int(fb[sleutel]) if fb is not None else None
            rij[veld] = w if w is not None else h
            if w is None and h is not None:
                rij["bronnen"].append(f"{veld}: handmatig")
            if w is not None and h is not None and w != h:
                controle.append([naam, veld, w, h, w - h])

        for veld, sleutel, fbnaam, fblat, fblon in (
                ("Geboorteplaats", "geboorte", "geboorteplaats", "geboorte_lat", "geboorte_lon"),
                ("Sterfplaats", "sterf", "sterfplaats", "sterf_lat", "sterf_lon")):
            w = wd[sleutel] if wd else None
            h = ((fb[fbnaam], float(fb[fblat]), float(fb[fblon]))
                 if fb is not None else None)
            gekozen = w or h
            if gekozen is None:
                if naam not in stil:
                    print(f"WAARSCHUWING: geen {veld.lower()} voor {naam}", file=sys.stderr)
                gekozen = (None, None, None)
            elif not w:
                rij["bronnen"].append(f"{veld}: handmatig")
            rij[veld], rij[f"Breedtegraad {veld.lower()}"], rij[f"Lengtegraad {veld.lower()}"] = gekozen
            if w and h:
                km = afstand_km(w[1], w[2], h[1], h[2])
                if km > MAX_AFSTAND_KM:
                    controle.append([naam, veld, w[0], h[0], f"{km:.0f} km"])

        w = wd["gender"] if wd else None
        h = (fb.get("gender") or None) if fb is not None else None
        rij["Gender"] = w or h or "Onbekend"
        if not w and h:
            rij["bronnen"].append("Gender: handmatig")
        if w and h and w != h:
            controle.append([naam, "Gender", w, h, ""])

        rij["Stromingen"] = " | ".join(wd["stromingen"]) if wd else ""
        rij["Wikipedia_talen"] = wd["links"] if wd else None
        rij["invloed_van"] = wd["invloed_van"] if wd else []
        rij["wd_gebruikt"] = bool(wd)

        if fb is not None and fb["opmerking"]:
            rij["opmerking"] = " | ".join(x for x in (rij["opmerking"], fb["opmerking"]) if x)
        rij["bronnen"] = "; ".join(rij["bronnen"]) or ("wikidata" if wd else "geen")
        rijen.append(rij)
    return pd.DataFrame(rijen), pd.DataFrame(
        controle, columns=["Filosoof", "Veld", "Wikidata", "Handmatig", "Verschil"])


# --------------------------------------------------------------------------- #
# Grafieken
# --------------------------------------------------------------------------- #
ALLE = "Alle jaren"
# Kleurenblind-vriendelijk (Okabe-Ito), per jaar vast zodat een jaar overal dezelfde kleur heeft
KLEUREN_JAAR = ["#0072B2", "#E69F00", "#009E73", "#CC79A7", "#D55E00",
                "#56B4E9", "#F0E442", "#999999", "#8c564b", "#17becf"]


def jaar_sleutel(j):
    return (0, int(j)) if str(j).isdigit() else (1, str(j))


def _netwerk_posities(G):
    """Legt elke samenhangende groep apart uit en zet de groepen netjes naast elkaar.

    Een gewone 'spring layout' schuift losse groepjes ver weg en propt de rest op elkaar;
    zo blijft elke groep leesbaar en liggen alle groepen in beeld.
    """
    posities, x, y, rij_hoogte, breedte = {}, 0.0, 0.0, 0.0, 22.0
    for groep in sorted(nx.connected_components(G), key=lambda c: (-len(c), sorted(c)[0])):
        deel = G.subgraph(groep)
        n = len(groep)
        zijde = 3.0 + 1.9 * math.sqrt(n)
        if n == 1:
            lokaal = {next(iter(groep)): (0.0, 0.0)}
        elif n == 2:
            a, b = sorted(groep)
            lokaal = {a: (-0.6, 0.0), b: (0.6, 0.0)}
        else:
            # kamada_kawai heeft scipy nodig (staat in requirements.txt)
            lokaal = nx.kamada_kawai_layout(deel)
        if x + zijde > breedte and x > 0:
            x, y, rij_hoogte = 0.0, y - rij_hoogte - 1.0, 0.0
        for naam, (lx, ly) in lokaal.items():
            posities[naam] = (x + zijde / 2 + lx * zijde / 2, y - zijde / 2 + ly * zijde / 2)
        x += zijde + 1.0
        rij_hoogte = max(rij_hoogte, zijde)
    return posities


def _leeg(titel, tekst, hoogte=300):
    """Lege grafiek met een uitleg, voor selecties waarvoor Wikidata niets heeft."""
    f = go.Figure()
    f.update_layout(title=titel, height=hoogte, xaxis=dict(visible=False),
                    yaxis=dict(visible=False), plot_bgcolor="white",
                    annotations=[dict(text=tekst, showarrow=False, xref="paper", yref="paper",
                                      x=0.5, y=0.5, font=dict(size=14, color="#555"))])
    return f


def maak_extra_figuren(uniek, suffix, kanten, canon=frozenset()):
    """Eeuwen, levensduur, invloedennetwerk en bekendheid tegenover keuzes.

    uniek: één rij per filosoof in de selectie; kanten: {(beïnvloeder, beïnvloede)} met namen;
    canon: namen van de canonieke auteurs die in het netwerk meedoen.
    """
    uniek = uniek.copy()
    uniek["Gender"] = uniek["Gender"].fillna("Onbekend")
    figuren = []
    marge = dict(l=10, r=10, t=70, b=50)

    # 5. Eeuwen: in welke eeuw werden de filosofen geboren?
    t = uniek.dropna(subset=["Geboortejaar"]).copy()
    if t.empty:
        figuren.append(_leeg("Geboren per eeuw" + suffix, "Geen geboortejaren bekend."))
    else:
        t["Eeuw"] = (t["Geboortejaar"].astype(int) - 1) // 100 + 1
        eeuwen = sorted(t["Eeuw"].unique())
        namen_eeuw = {e: f"{e}e eeuw" for e in eeuwen}
        f = go.Figure()
        for gen in GENDER_VOLGORDE:
            d = t[t["Gender"] == gen]
            if d.empty:
                continue
            per = d.groupby("Eeuw").agg(n=("Filosoof", "size"),
                                        namen=("Filosoof", lambda s: "<br>".join(sorted(s))))
            f.add_bar(x=[namen_eeuw[e] for e in per.index], y=per["n"], name=gen,
                      marker_color=GENDER_KLEUR[gen], customdata=per[["namen"]].values,
                      hovertemplate="<b>%{x}</b> (" + gen + "): %{y}<br>%{customdata[0]}"
                                    "<extra></extra>")
        f.update_layout(barmode="stack", title="Geboren per eeuw, per gender" + suffix,
                        xaxis=dict(title="Eeuw van geboorte", categoryorder="array",
                                   categoryarray=[namen_eeuw[e] for e in eeuwen]),
                        yaxis=dict(title="Aantal verschillende filosofen", dtick=1),
                        plot_bgcolor="white", height=450, margin=marge)
        figuren.append(f)

    # 6. Levensduur per gender
    t = uniek.dropna(subset=["Geboortejaar", "Sterfjaar"]).copy()
    if t.empty:
        figuren.append(_leeg("Leeftijd bij overlijden" + suffix, "Geen levensjaren bekend."))
    else:
        t["Leeftijd"] = t["Sterfjaar"] - t["Geboortejaar"]
        f = go.Figure()
        for gen in GENDER_VOLGORDE:
            d = t[t["Gender"] == gen]
            if d.empty:
                continue
            f.add_box(y=d["Leeftijd"], name=f"{gen} (n = {len(d)})", boxpoints="all",
                      jitter=0.5, pointpos=0, boxmean=True, marker_color=GENDER_KLEUR[gen],
                      text=d["Filosoof"], hovertemplate="%{text}: %{y:.0f} jaar<extra></extra>")
        f.update_layout(title="Leeftijd bij overlijden, per gender" + suffix, showlegend=False,
                        yaxis=dict(title="Jaren (sterfjaar minus geboortejaar)",
                                   gridcolor="#e5e5e5"),
                        plot_bgcolor="white", height=480, margin=marge)
        figuren.append(f)

    # 7. Invloedennetwerk (Wikidata P737, P1066, P184): pijl = 'beïnvloedde'
    namen = set(uniek["Filosoof"])
    alle = namen | set(canon)
    kn = sorted({(a, b) for a, b in kanten if a in alle and b in alle and a != b})
    if not kn:
        figuren.append(_leeg("Invloedennetwerk" + suffix,
                             "Wikidata kent geen invloeden of leraar-leerlingrelaties tussen "
                             "deze filosofen."))
    else:
        G = nx.Graph()
        G.add_edges_from(kn)
        pos = _netwerk_posities(G)
        info = uniek.set_index("Filosoof")
        voor, na = defaultdict(list), defaultdict(list)
        for a, b in kn:
            voor[b].append(a)
            na[a].append(b)
        f = go.Figure()
        canon_nodes = [x for x in G.nodes if x in canon and x not in namen]
        if canon_nodes:
            f.add_scatter(
                x=[pos[x][0] for x in canon_nodes], y=[pos[x][1] for x in canon_nodes],
                mode="markers+text", text=canon_nodes, name=CANON_LABEL,
                textfont=dict(size=11, color=CANON_KLEUR),
                textposition=[("top center", "bottom center", "middle right", "middle left")[i % 4]
                              for i in range(len(canon_nodes))],
                marker=dict(size=18, symbol="diamond", color=CANON_KLEUR,
                            line=dict(width=1, color="white")),
                customdata=[["; ".join(voor[x]) or "–", "; ".join(na[x]) or "–"]
                            for x in canon_nodes],
                hovertemplate="<b>%{text}</b> (canoniek)<br>Beïnvloed door: %{customdata[0]}"
                              "<br>Beïnvloedde: %{customdata[1]}<extra></extra>")
        for gen in GENDER_VOLGORDE:
            nodes = [x for x in G.nodes if x in namen and info.loc[x, "Gender"] == gen]
            if not nodes:
                continue
            f.add_scatter(
                x=[pos[x][0] for x in nodes], y=[pos[x][1] for x in nodes],
                mode="markers+text", text=nodes, name=gen, textfont=dict(size=10),
                textposition=[("top center", "bottom center", "middle right", "middle left")[i % 4]
                              for i in range(len(nodes))],
                marker=dict(size=[12 + 5 * math.sqrt(info.loc[x, "Aantal"]) for x in nodes],
                            color=GENDER_KLEUR[gen], line=dict(width=1, color="white")),
                customdata=[["; ".join(voor[x]) or "–", "; ".join(na[x]) or "–"] for x in nodes],
                hovertemplate="<b>%{text}</b><br>Beïnvloed door: %{customdata[0]}"
                              "<br>Beïnvloedde: %{customdata[1]}<extra></extra>")
        pijlen = []
        for a, b in kn:
            (x0, y0), (x1, y1) = pos[a], pos[b]
            pijlen.append(dict(x=x0 + (x1 - x0) * 0.88, y=y0 + (y1 - y0) * 0.88, ax=x0, ay=y0,
                               xref="x", yref="y", axref="x", ayref="y", text="",
                               showarrow=True, arrowhead=2, arrowsize=1.1, arrowwidth=1,
                               arrowcolor="#8a8a8a"))
        xs, ys = [q[0] for q in pos.values()], [q[1] for q in pos.values()]
        x_bereik = [min(xs) - 4.0, max(xs) + 4.0]
        y_bereik = [min(ys) - 1.5, max(ys) + 1.5]
        hoogte = int(min(900, max(340, 170 + 960 * (y_bereik[1] - y_bereik[0])
                                  / (x_bereik[1] - x_bereik[0]))))
        f.update_traces(cliponaxis=False)
        losse = len(uniek) - sum(1 for x in G.nodes if x in namen)
        f.update_layout(
            title=(f"Invloedennetwerk{suffix}<br><sup>Pijl = beïnvloedde of gaf les aan; "
                   f"grootte = hoe vaak gekozen; ruit = canonieke auteur. {losse} van {len(uniek)} filosofen hebben geen "
                   f"verbinding in Wikidata en staan er niet in.</sup>"),
            annotations=pijlen, xaxis=dict(visible=False, range=x_bereik),
            yaxis=dict(visible=False, range=y_bereik),
            plot_bgcolor="white", height=hoogte, margin=dict(l=10, r=10, t=90, b=20))
        figuren.append(f)

    # 8. Bekendheid (taalversies Wikipedia) tegenover aantal keuzes
    t = uniek.dropna(subset=["Wikipedia_talen"]).copy()
    if t.empty:
        figuren.append(_leeg("Bekendheid tegenover keuzes" + suffix,
                             "Wikidata heeft geen gegevens over de bekendheid."))
    else:
        t["x"] = t["Wikipedia_talen"].astype(float)
        t["y"] = t["Aantal"].astype(float)
        t["afwijking"] = t["y"].rank() - t["x"].rank()
        gelabeld = set(t.nlargest(4, "afwijking")["Filosoof"]) | set(
            t.nsmallest(4, "afwijking")["Filosoof"])
        x_per_naam = dict(zip(t["Filosoof"], t["x"]))
        label_plek = {n: ("top center", "bottom center")[k % 2]
                      for k, n in enumerate(sorted(gelabeld, key=lambda n: x_per_naam[n]))}
        f = go.Figure()
        for gen in GENDER_VOLGORDE:
            d = t[t["Gender"] == gen]
            if d.empty:
                continue
            # kleine, vaste verschuiving zodat punten met dezelfde waarden niet precies overlappen
            sprei = [((zlib.crc32(n.encode()) % 1000) / 1000 - 0.5) * 0.3 for n in d["Filosoof"]]
            f.add_scatter(
                x=d["x"], y=d["y"] + sprei, mode="markers+text", name=gen,
                text=[n if n in gelabeld else "" for n in d["Filosoof"]],
                textposition=[label_plek.get(n, "top center") for n in d["Filosoof"]],
                textfont=dict(size=11),
                marker=dict(size=11, color=GENDER_KLEUR[gen], line=dict(width=1, color="white")),
                customdata=[[n, int(a), int(b)] for n, a, b in zip(d["Filosoof"], d["x"], d["y"])],
                hovertemplate="<b>%{customdata[0]}</b><br>%{customdata[1]} taalversies"
                              "<br>%{customdata[2]}x gekozen<extra></extra>")
        weg = len(uniek) - len(t)
        f.update_layout(
            title=(f"Bekendheid tegenover aantal keuzes{suffix}<br><sup>Linksboven: vaker "
                   f"gekozen dan hun bekendheid doet verwachten. Rechtsonder: bekend, maar zelden "
                   f"gekozen." + (f" {weg} filosofen zonder gegevens niet getoond." if weg else "")
                   + "</sup>"),
            xaxis=dict(title="Aantal taalversies van het Wikipedia-artikel (maat voor bekendheid)",
                       type="log", gridcolor="#e5e5e5",
                       tickmode="array", tickvals=[1, 2, 5, 10, 20, 50, 100, 200, 500],
                       ticktext=["1", "2", "5", "10", "20", "50", "100", "200", "500"]),
            yaxis=dict(title="Aantal keuzes", dtick=1, gridcolor="#e5e5e5"),
            plot_bgcolor="white", height=560, margin=dict(l=10, r=10, t=90, b=60))
        figuren.append(f)
    return figuren


def maak_figuren(df, label, jaren, telling, kanten=(), canon=frozenset()):
    """Kaart, staafdiagram en tijdlijn voor één selectie (df = de regels van die selectie)."""
    df = df.copy()
    meerdere = len(jaren) > 1
    suffix = (f" – {label.lower() if label == ALLE else label}") if meerdere else ""
    # Wat telt als 'één keer voorkomen': elke regel, of elk verschillend jaar.
    tel = df.drop_duplicates(["Filosoof", "Jaar"]) if telling == "jaren" else df
    aantallen = tel.groupby("Filosoof").size()
    df["Aantal"] = df["Filosoof"].map(aantallen)
    uniek = df.drop_duplicates("Filosoof")

    # 1. Kaart
    def laag(plaats, breed, lang, naam, kleur):
        d = (tel.dropna(subset=[breed, lang]).groupby([plaats, breed, lang])
                .agg(Rijen=("Filosoof", "size"),
                     Filosofen=("Filosoof", lambda s: "<br>".join(sorted(set(s)))))
                .reset_index())
        return go.Scattergeo(
            lat=d[breed], lon=d[lang], name=naam, mode="markers",
            marker=dict(size=6 + 5 * d["Rijen"] ** 0.7, color=kleur, opacity=0.75,
                        line=dict(width=1, color="white")),
            customdata=d[[plaats, "Filosofen"]],
            hovertemplate="<b>%{customdata[0]}</b><br>" + naam
                          + "<br>%{customdata[1]}<extra></extra>")

    kaart = go.Figure([
        laag("Geboorteplaats", "Breedtegraad geboorteplaats", "Lengtegraad geboorteplaats",
             "Geboorteplaats", "#2c6fb7"),
        laag("Sterfplaats", "Breedtegraad sterfplaats", "Lengtegraad sterfplaats",
             "Sterfplaats", "#d62728")])
    kaart.update_geos(projection_type="natural earth", showcountries=True,
                      countrycolor="#bbbbbb", showland=True, landcolor="#f1efe9",
                      showocean=True, oceancolor="#e3eef6")
    kaart.update_layout(
        title="Geboorteplaatsen (blauw) en sterfplaatsen (rood)" + suffix,
        height=620, margin=dict(l=10, r=10, t=60, b=10),
        legend=dict(orientation="h", y=0.02, x=0.02))

    # 2. Staafdiagram (bij 'alle jaren' gestapeld per jaar)
    totaal = uniek.set_index("Filosoof")["Aantal"]
    volgorde = sorted(totaal.index, key=lambda n: (totaal[n], n))
    staaf = go.Figure()
    if label == ALLE and meerdere:
        for i, j in enumerate(jaren):  # jaren staan chronologisch
            per_jaar = tel[tel["Jaar"] == j].groupby("Filosoof").size()
            if per_jaar.empty:
                continue
            staaf.add_bar(y=per_jaar.index, x=per_jaar.values, orientation="h", name=str(j),
                          marker_color=KLEUREN_JAAR[i % len(KLEUREN_JAAR)],
                          hovertemplate="<b>%{y}</b><br>" + str(j) + ": %{x}x<extra></extra>")
        staaf.add_scatter(y=volgorde, x=[totaal[n] for n in volgorde], mode="text",
                          text=[str(totaal[n]) for n in volgorde], textposition="middle right",
                          showlegend=False, hoverinfo="skip")
        staaf.update_layout(barmode="stack", legend_title_text="Jaar")
    else:
        staaf.add_bar(y=volgorde, x=[totaal[n] for n in volgorde], orientation="h",
                      text=[totaal[n] for n in volgorde], textposition="outside",
                      marker_color="#2c5f8a")
    staaf.update_yaxes(categoryorder="array", categoryarray=volgorde)
    staaf.update_layout(
        title="Hoe vaak komt elke filosoof voor?" + suffix,
        height=max(500, 22 * len(volgorde)),
        xaxis_title=("Aantal verschillende jaren" if telling == "jaren"
                     else "Aantal keer in de lijst(en)"),
        xaxis=dict(dtick=1), margin=dict(l=10, r=30, t=60, b=40))

    # 3. Tijdlijn (filosofen zonder geboorte- of sterfjaar ontbreken hier)
    t = uniek.dropna(subset=["Geboortejaar", "Sterfjaar"]).sort_values(
        "Geboortejaar", ascending=False)
    levens = (t["Geboortejaar"].astype(int).astype(str) + " – "
              + t["Sterfjaar"].astype(int).astype(str))
    tijd = go.Figure(go.Bar(
        y=t["Filosoof"], x=t["Sterfjaar"] - t["Geboortejaar"], base=t["Geboortejaar"],
        orientation="h",
        marker=dict(color=t["Aantal"],
                    colorscale=[[0, "#c5cdd6"], [0.15, "#f4c36b"], [1, "#b2182b"]],
                    cmin=1, cmax=max(2, t["Aantal"].max()) if len(t) else 2,
                    line=dict(width=0.5, color="#555555"),
                    colorbar=dict(title="Aantal keer<br>voorgekomen", dtick=1, tickformat="d")),
        customdata=pd.concat([levens, t["Aantal"]], axis=1).values,
        hovertemplate="<b>%{y}</b><br>%{customdata[0]}<br>"
                      "Komt %{customdata[1]}x voor<extra></extra>"))
    tijd.update_layout(title="Tijdlijn van de filosofen (kleur = hoe vaak ze voorkomen)" + suffix,
                       height=max(600, 22 * len(t)),
                       xaxis=dict(title="Jaar", gridcolor="#e5e5e5"),
                       yaxis=dict(type="category"), plot_bgcolor="white",
                       margin=dict(l=10, r=10, t=60, b=40))
    # 4. Gender: twee taartdiagrammen naast elkaar
    def verdeling(serie):
        n = serie.fillna("Onbekend").value_counts()
        return [(k, int(n[k])) for k in GENDER_VOLGORDE if k in n.index]

    tweede = ("Elke keuze apart geteld" if telling == "regels"
              else "Elke keuze, per jaar één keer geteld")
    reeksen = [("Elke filosoof één keer geteld", verdeling(uniek["Gender"])),
               (tweede, verdeling(tel["Gender"]))]
    taart = make_subplots(rows=1, cols=2, specs=[[{"type": "domain"}, {"type": "domain"}]],
                          subplot_titles=[f"{naam} (n = {sum(v for _, v in data)})"
                                          for naam, data in reeksen])
    for kolom, (naam, data) in enumerate(reeksen, start=1):
        taart.add_trace(go.Pie(
            labels=[k for k, _ in data], values=[v for _, v in data], sort=False,
            marker=dict(colors=[GENDER_KLEUR[k] for k, _ in data],
                        line=dict(color="white", width=2)),
            texttemplate="%{value}<br>(%{percent:.0%})", textposition="inside",
            hovertemplate="%{label}: %{value} (%{percent})<extra></extra>",
            legendgroup="gender", showlegend=(kolom == 1), name=""), row=1, col=kolom)
    taart.update_layout(title="Gender van de filosofen" + suffix, height=460,
                        margin=dict(l=10, r=10, t=90, b=20),
                        legend=dict(orientation="h", y=-0.02, x=0.5, xanchor="center"))

    figuren = [staaf, kaart, tijd, taart] + maak_extra_figuren(uniek, suffix, kanten, canon)
    for f in figuren:
        f.update_layout(autosize=True, width=None)
    return figuren


def maak_overzicht(df, jaren):
    """Per jaar: hoeveel verschillende filosofen, en hoeveel daarvan al eerder voorkwamen."""
    gezien, nieuw, herhaald = set(), [], []
    for j in jaren:
        namen = set(df.loc[df["Jaar"] == j, "Filosoof"])
        nieuw.append(len(namen - gezien))
        herhaald.append(len(namen & gezien))
        gezien |= namen
    f = go.Figure([
        go.Bar(x=[str(j) for j in jaren], y=nieuw, name="Nieuw (niet in een eerder jaar)",
               marker_color="#2c5f8a"),
        go.Bar(x=[str(j) for j in jaren], y=herhaald, name="Ook in een eerder jaar",
               marker_color="#e8a33d")])
    f.update_layout(barmode="stack", title="Verschillende filosofen per jaar",
                    xaxis=dict(type="category", title="Jaar"),
                    yaxis=dict(title="Aantal verschillende filosofen", dtick=1),
                    plot_bgcolor="white", height=450, autosize=True, width=None,
                    margin=dict(l=10, r=10, t=60, b=40), legend=dict(orientation="h", y=-0.25))
    return f


# (anker, kop, vaste ondertitel) per grafiek, in de volgorde waarin maak_figuren ze teruggeeft
KOPPEN = [
    ("gekozen", "Hoe vaak werd een filosoof gekozen?", ""),
    ("kaart", "Waar kwamen de filosofen vandaan?",
     "Blauw: geboorteplaats. Rood: sterfplaats. Een grotere bol betekent dat die plaats vaker "
     "voorkomt."),
    ("tijdlijn", "Wanneer leefden de filosofen?",
     "De kleur geeft aan hoe vaak een filosoof gekozen werd."),
    ("gender", "Hoe verdeelt het gender van de gekozen filosofen zich?",
     "Links telt elke filosoof één keer, rechts telt elke keuze mee, dus ook als dezelfde "
     "filosoof vaker gekozen werd."),
    ("eeuwen", "In welke eeuw werden de filosofen geboren?", ""),
    ("leeftijd", "Hoe oud werden de filosofen?", "Leeftijd bij overlijden, per gender."),
    ("netwerk", "Wie beïnvloedde wie?", ""),
    ("bekendheid", "Hoe bekend zijn de gekozen filosofen?", ""),
]
KOP_OVERZICHT = ("overzicht", "Hoeveel nieuwe filosofen komen er elk jaar bij?")
KOP_UITGESLOTEN = ("uitgesloten", "Wie mocht niet gekozen worden?")


def _sectie(f, anker, kop, onder, met_id, plotlyjs, config):
    """Eén grafiek met een eigen kop; de titel binnen de grafiek zelf vervalt."""
    tekst = (f.layout.title.text or "") if f.layout.title else ""
    m = re.search(r"<sup>(.*)</sup>", tekst, flags=re.S)
    delen = [x for x in (onder, m.group(1) if m else "") if x]
    f.update_layout(title=None)
    f.update_layout(margin=dict(t=50 if f.layout.annotations or f.layout.xaxis.visible is False
                                else 20))
    id_attr = f' id="{anker}"' if met_id else ""
    onder_html = f'<p class="onder">{" ".join(delen)}</p>' if delen else ""
    return (f'<section data-anker="{anker}"{id_attr}><h2>{escape(kop)}</h2>{onder_html}'
            + f.to_html(full_html=False, include_plotlyjs=plotlyjs, config=config)
            + "</section>")


PAGINA_TITEL = "Vergeten filosofen"
PAGINA_BESCHRIJVING = (
    "Welke filosofen uit de moderne filosofie (1450 - 1900) mogen niet vergeten worden? Met die "
    "vraag in het achterhoofd maken studenten van de cursus Geschiedenis van de Moderne Filosofie "
    "aan de Radboud Universiteit elk jaar een videopresentatie. In de video presenteren ze het "
    "leven en denken van een filosoof die niet in de cursus besproken is, maar niet vergeten mag "
    "worden. Op deze pagina zijn de verschillende keuzes door de jaren heen te zien.")


def maak_uitgesloten_html(jaren):
    """Overzicht van de filosofen die per jaar niet gekozen mochten worden (data/niet_te_kiezen.csv).

    Kolommen: Filosoof, Geboortejaar (voor de volgorde) en per jaar een kolom met 'x' als de
    filosoof dat jaar niet gekozen mocht worden."""
    if not CSV_UITGESLOTEN.exists():
        return ""
    t = lees_csv(CSV_UITGESLOTEN)
    t = t[t["Filosoof"].str.strip() != ""].copy()
    jaarkolommen = sorted([c for c in t.columns if c not in ("Filosoof", "Geboortejaar")],
                          key=jaar_sleutel)
    if t.empty or not jaarkolommen:
        return ""
    t["_g"] = pd.to_numeric(t.get("Geboortejaar", ""), errors="coerce").fillna(9999)
    t = t.sort_values(["_g", "Filosoof"])
    kleur = {j: KLEUREN_JAAR[i % len(KLEUREN_JAAR)] for i, j in enumerate(jaren)}
    kop = "".join(f"<th scope='col'>{escape(j)}</th>" for j in jaarkolommen)
    rijen = []
    for r in t.itertuples(index=False):
        cellen = []
        for j in jaarkolommen:
            waarde = str(t.loc[t["Filosoof"] == r.Filosoof, j].iloc[0]).strip().lower()
            aan = waarde in ("x", "ja", "1", "true")
            cellen.append(
                f"<td class='ja' title='Niet te kiezen in {escape(j)}'>"
                f"<span class='stip' style='background:{kleur.get(j, '#2c5f8a')}'></span>"
                f"<span class='sr'>ja</span></td>" if aan else "<td class='nee'></td>")
        rijen.append(f"<tr><th scope='row'>{escape(r.Filosoof)}</th>{''.join(cellen)}</tr>")
    totaal = "".join(
        f"<td>{(t[j].astype(str).str.strip().str.lower().isin(['x', 'ja', '1', 'true'])).sum()}</td>"
        for j in jaarkolommen)
    return (
        "<section class='uitgesloten' id='uitgesloten'><h2>Wie mocht niet gekozen worden?</h2>"
        "<p>De filosofen die al in de cursus besproken worden, kunnen niet gekozen worden. "
        "Per jaar verschilt de lijst een beetje.</p>"
        f"<table><thead><tr><th></th>{kop}</tr></thead><tbody>{''.join(rijen)}</tbody>"
        f"<tfoot><tr><th scope='row'>Aantal</th>{totaal}</tr></tfoot></table></section>")


def schrijf_html(selecties, extra, pad, bron_tekst, uitgesloten=""):
    """selecties: [(label, [figuren])]; extra: losse figuren onder de selecties."""
    config = {"responsive": True, "displaylogo": False}
    eerste = True
    blokken = []
    for i, (label, figuren) in enumerate(selecties):
        delen = []
        for f, (anker, kop, onder) in zip(figuren, KOPPEN):
            # alleen de eerste (zichtbare) selectie krijgt een id, zodat ids uniek blijven
            delen.append(_sectie(f, anker, kop, onder, i == 0,
                                 "cdn" if eerste else False, config))
            eerste = False
        actief = " actief" if i == 0 else ""
        blokken.append(f'<div class="selectie{actief}" data-index="{i}">{"".join(delen)}</div>')
    extra_html = "".join(
        _sectie(f, KOP_OVERZICHT[0], KOP_OVERZICHT[1], "", True,
                "cdn" if eerste else False, config) for f in extra)
    inhoud = []
    if uitgesloten:
        inhoud.append(KOP_UITGESLOTEN)
    inhoud += [(a, k) for a, k, _ in KOPPEN]
    if extra:
        inhoud.append(KOP_OVERZICHT)
    inhoud_html = ('<nav class="inhoud" aria-label="Inhoudsopgave"><h2>Inhoud</h2><ol>'
                   + "".join(f'<li><a href="#{a}" data-anker="{a}">{escape(k)}</a></li>'
                             for a, k in inhoud) + "</ol></nav>")
    keuze = ""
    if len(selecties) > 1:
        opties = "".join(f'<option value="{i}">{escape(l)}</option>'
                         for i, (l, _) in enumerate(selecties))
        keuze = (f'<p class="keuze"><label>Toon de grafieken voor: '
                 f'<select id="jaar">{opties}</select></label></p>')
    pad.parent.mkdir(parents=True, exist_ok=True)
    pad.write_text(f"""<!DOCTYPE html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{PAGINA_TITEL}</title>
<style>
  body {{ font-family: Arial, Helvetica, sans-serif; margin: 0 auto; max-width: 1100px;
         padding: 16px; color: #222; background: #fff; }}
  section {{ margin-bottom: 48px; }}
  .keuze select {{ font-size: 1rem; padding: 4px 8px; }}
  .selecties {{ position: relative; }}
  .selectie {{ position: absolute; top: 0; left: 0; width: 100%; height: 0;
              overflow: hidden; visibility: hidden; }}
  .selectie.actief {{ position: static; height: auto; overflow: visible; visibility: visible; }}
  h1 {{ font-size: 2.2rem; margin: 24px 0 12px; }}
  h2 {{ font-size: 1.4rem; margin: 0 0 8px; }}
  .intro {{ font-size: 1.1rem; line-height: 1.6; max-width: 70ch; margin: 0 0 32px; }}
  .inhoud {{ margin: 0 0 40px; }}
  .inhoud ol {{ margin: 0; padding-left: 1.4em; line-height: 1.8; }}
  .inhoud a {{ color: #2c5f8a; }}
  section {{ scroll-margin-top: 16px; }}
  .onder {{ max-width: 80ch; color: #444; line-height: 1.5; margin: 0 0 8px; }}
  .uitgesloten p {{ max-width: 70ch; line-height: 1.5; margin: 0 0 12px; }}
  .uitgesloten table {{ border-collapse: collapse; }}
  .uitgesloten th, .uitgesloten td {{ padding: 6px 14px; border-bottom: 1px solid #e5e5e5;
                                      text-align: center; }}
  .uitgesloten tbody th {{ text-align: left; font-weight: normal; }}
  .uitgesloten thead th {{ border-bottom: 2px solid #999; }}
  .uitgesloten tfoot th, .uitgesloten tfoot td {{ border-bottom: 0; color: #555; font-size: 0.9rem; }}
  .stip {{ display: inline-block; width: 14px; height: 14px; border-radius: 50%; vertical-align: middle; }}
  .sr {{ position: absolute; left: -9999px; }}
  .uitgesloten {{ overflow-x: auto; }}
  footer {{ font-size: 0.85rem; color: #555; margin: 24px 0; }}
</style>
</head>
<body>
<h1>{PAGINA_TITEL}</h1>
<p class="intro">{PAGINA_BESCHRIJVING}</p>
{inhoud_html}
{uitgesloten}
{keuze}
<div class="selecties">{"".join(blokken)}</div>
{extra_html}
<footer>{bron_tekst}</footer>
<script>
(function () {{
  // Inhoudsopgave: spring naar de grafiek in de geselecteerde periode
  document.querySelectorAll('.inhoud a').forEach(function (a) {{
    a.addEventListener('click', function (e) {{
      var k = a.getAttribute('data-anker');
      var doel = document.querySelector('.selectie.actief section[data-anker="' + k + '"]')
              || document.getElementById(k);
      if (doel) {{ e.preventDefault(); doel.scrollIntoView({{behavior: 'smooth'}}); }}
    }});
  }});
  var sel = document.getElementById('jaar');
  if (!sel) return;
  sel.addEventListener('change', function () {{
    document.querySelectorAll('.selectie').forEach(function (b) {{
      b.classList.toggle('actief', b.getAttribute('data-index') === sel.value);
    }});
    if (window.Plotly) {{
      document.querySelectorAll('.selectie.actief .js-plotly-plot').forEach(function (g) {{
        Plotly.Plots.resize(g);
      }});
    }}
  }});
}})();
</script>
</body>
</html>
""", encoding="utf-8")


# --------------------------------------------------------------------------- #
def toon_overzicht(ids_tabel, controle, personen=None):
    """Schrijft op wat jij nog moet nakijken: in het logboek en in de samenvatting van de Action."""
    def link(q):
        return f"[{q}](https://www.wikidata.org/wiki/{q})" if q else ""

    def cel(t):
        return str(t).replace("|", "/").replace("\n", " ")

    zonder_koppeling = ids_tabel[ids_tabel["wikidata_id"] == ""]
    nog_te_controleren = ids_tabel[(ids_tabel["wikidata_id"] != "")
                                   & (ids_tabel["gecontroleerd"] != "ja")]
    afgewezen = controle[controle["Veld"].str.startswith("Wikidata-gegevens afgewezen")]

    blokken = []
    if personen is not None:
        geen_gender = personen[personen["Gender"] == "Onbekend"]
        if len(geen_gender):
            regels = ["### Gender onbekend", "",
                      "Wikidata heeft geen gender en `fallback_handmatig.csv` ook niet. Vul "
                      "`gender` (Vrouw/Man/Anders) in via een rij in `data/fallback_handmatig.csv`.",
                      "", "| Filosoof | Wikidata |", "|---|---|"]
            regels += [f"| {cel(r.Filosoof)} | {link(r.wikidata_id)} {cel(r.wikidata_label)} |"
                       for r in geen_gender.itertuples()]
            blokken.append("\n".join(regels))
    if len(zonder_koppeling):
        regels = ["### Geen koppeling gemaakt", "",
                  "Zet bij een juiste gok het Q-nummer in `wikidata_id` (data/wikidata_ids.csv), "
                  "of zoek zelf het juiste item op Wikidata.", "",
                  "| Filosoof | Reden | Beste gok | Omschrijving |", "|---|---|---|---|"]
        regels += [f"| {cel(r.Filosoof)} | {r.status} | {link(r.kandidaat_id)} "
                   f"{cel(r.wikidata_label)} | {cel(r.omschrijving)} |"
                   for r in zonder_koppeling.itertuples()]
        blokken.append("\n".join(regels))
    if len(afgewezen):
        regels = ["### Wikidata-gegevens afgewezen (levensjaren wijken sterk af)", "",
                  "Waarschijnlijk is de verkeerde persoon gekoppeld. Zet in "
                  "data/wikidata_ids.csv het juiste Q-nummer bij `wikidata_id` en `gecontroleerd` "
                  "op `ja`. Klopt Wikidata wel en onze eigen gegevens niet? Zet dan alleen "
                  "`gecontroleerd` op `ja`.", "",
                  "| Filosoof | Wikidata | Eigen gegevens |", "|---|---|---|"]
        regels += [f"| {cel(r.Filosoof)} | {cel(r.Wikidata)} | {cel(r.Handmatig)} |"
                   for r in afgewezen.itertuples()]
        blokken.append("\n".join(regels))
    kort = "\n\n".join(blokken)
    if kort:
        print("\n" + kort + "\n", file=sys.stderr)

    if len(nog_te_controleren):
        regels = [f"### Automatisch gekoppeld, nog niet door jou gecontroleerd "
                  f"({len(nog_te_controleren)})", "",
                  "Klopt de koppeling? Zet `gecontroleerd` op `ja` in data/wikidata_ids.csv; "
                  "dan blijft ze vastliggen en verdwijnt ze van deze lijst.", "",
                  "| Filosoof | Wikidata | Omschrijving |", "|---|---|---|"]
        regels += [f"| {cel(r.Filosoof)} | {link(r.wikidata_id)} {cel(r.wikidata_label)} "
                   f"| {cel(r.omschrijving)} |" for r in nog_te_controleren.itertuples()]
        blokken.append("\n".join(regels))
        print(f"{len(nog_te_controleren)} automatische koppelingen wachten op jouw controle "
              f"(zie de samenvatting van de run, of data/wikidata_ids.csv).")
    pad = os.environ.get("GITHUB_STEP_SUMMARY")
    if pad and blokken:
        with open(pad, "a", encoding="utf-8") as f:
            f.write("## Te controleren\n\n" + "\n\n".join(blokken) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="alles opnieuw ophalen")
    ap.add_argument("--offline", action="store_true", help="geen netwerk gebruiken")
    ap.add_argument("--telling", choices=["regels", "jaren"], default="regels",
                    help="'regels': elke regel telt mee (standaard); "
                         "'jaren': elk verschillend jaar telt één keer")
    ap.add_argument("--uitvoer", type=Path, default=ROOT / "docs" / "index.html")
    args = ap.parse_args()

    rijen = lees_csv(CSV_FILOSOFEN)
    rijen["Filosoof"] = rijen["Filosoof"].str.strip()
    rijen = rijen[rijen["Filosoof"] != ""].copy()
    if "Jaar" not in rijen.columns:
        rijen["Jaar"] = "Onbekend"
    rijen["Jaar"] = rijen["Jaar"].str.strip().replace("", "Onbekend")
    namen = list(dict.fromkeys(rijen["Filosoof"]))
    fallback = lees_csv(CSV_FALLBACK).set_index("Filosoof")
    jaren = sorted(set(rijen["Jaar"]), key=jaar_sleutel)
    print(f"{len(rijen)} regels, {len(namen)} verschillende namen, jaren: {', '.join(jaren)}")

    verwacht = {n: (int(fallback.loc[n, "geboortejaar"]), int(fallback.loc[n, "sterfjaar"]))
                for n in namen if n in fallback.index}
    canon_namen = [n for n in CANON if n not in namen]
    verwacht.update({n: CANON[n] for n in canon_namen})
    ids, ids_tabel = bepaal_ids(namen + canon_namen, args.offline, verwacht)
    vertrouwd = set(ids_tabel.loc[ids_tabel["gecontroleerd"] == "ja", "Filosoof"])

    # Naamvarianten die naar hetzelfde Wikidata-item wijzen samenvoegen.
    eerste_naam, canon = {}, {}
    for naam in namen:
        q = ids.get(naam)
        canon[naam] = eerste_naam.setdefault(q, naam) if q else naam
    varianten = {}
    for n, c in canon.items():
        varianten.setdefault(c, []).append(n)
    # Een canonieke auteur die toch in de lijst blijkt te staan, is gewoon een gekozen filosoof.
    gekozen_qids = {ids[n] for n in namen if n in ids}
    canon_namen = [n for n in canon_namen if ids.get(n) not in gekozen_qids]
    samengevoegd = [[c, "Naamvariant samengevoegd", ids[n], n, ""]
                    for n, c in canon.items() if n != c]
    for rij in samengevoegd:
        print(f"  Samengevoegd: '{rij[3]}' -> '{rij[0]}'")
    rijen["Filosoof"] = rijen["Filosoof"].map(canon)
    uniek_namen = list(dict.fromkeys(canon.values()))
    ids_canon = {c: ids[c] for c in uniek_namen + canon_namen if c in ids}

    g = haal_rdf(set(ids_canon.values()), args.refresh, args.offline) if ids_canon else Graph()
    alle_personen, controle = stel_personen_samen(uniek_namen + canon_namen, ids_canon, g,
                                                  fallback, varianten, vertrouwd,
                                                  stil=frozenset(canon_namen))
    personen = alle_personen[alle_personen["Filosoof"].isin(uniek_namen)].reset_index(drop=True)
    canon_in_netwerk = frozenset(
        alle_personen.loc[alle_personen["Filosoof"].isin(canon_namen) & alle_personen["wd_gebruikt"],
                          "Filosoof"])
    for n in canon_namen:
        if n not in canon_in_netwerk:
            print(f"WAARSCHUWING: geen Wikidata-gegevens voor canonieke auteur {n}; "
                  f"hij staat niet in het netwerk (zie {CSV_IDS.name})", file=sys.stderr)
    controle = pd.concat([controle, pd.DataFrame(samengevoegd, columns=controle.columns)],
                         ignore_index=True)
    controle.to_csv(CSV_CONTROLE, index=False)
    toon_overzicht(ids_tabel, controle, personen)
    overzicht = personen[["Filosoof", "wikidata_id", "wikidata_label", "Geboortejaar",
                          "Sterfjaar", "Gender", "Stromingen", "Wikipedia_talen",
                          "Geboorteplaats", "Sterfplaats", "bronnen"]].copy()
    kolommen = ["Geboortejaar", "Sterfjaar", "Wikipedia_talen"]
    overzicht[kolommen] = overzicht[kolommen].astype("Int64")
    overzicht.to_csv(CSV_PERSONEN, index=False, encoding="utf-8")

    uit_wikidata = (personen["bronnen"] == "wikidata").sum()
    print(f"{uit_wikidata}/{len(personen)} personen volledig uit Wikidata; "
          f"{len(controle)} meldingen in {CSV_CONTROLE.name}")
    zonder_jaren = personen[personen[["Geboortejaar", "Sterfjaar"]].isna().any(axis=1)]
    for naam in zonder_jaren["Filosoof"]:
        print(f"WAARSCHUWING: {naam} heeft geen geboorte- of sterfjaar en ontbreekt in de "
              f"tijdlijn (vul aan in {CSV_FALLBACK.name})", file=sys.stderr)

    for naam in personen.loc[personen["Gender"] == "Onbekend", "Filosoof"]:
        print(f"WAARSCHUWING: geen gender bekend voor {naam} (staat als 'Onbekend' in de "
              f"taartdiagrammen; vul aan in {CSV_FALLBACK.name}, kolom gender; "
              f"overzicht in {CSV_PERSONEN.name})", file=sys.stderr)

    df = rijen.merge(personen.drop(columns=["bronnen", "invloed_van", "wd_gebruikt"]),
                     on="Filosoof", how="left")

    qid_naar_naam = {r.wikidata_id: r.Filosoof for r in alle_personen.itertuples()
                     if r.wd_gebruikt and r.wikidata_id}
    kanten = {(qid_naar_naam[q], r.Filosoof) for r in alle_personen.itertuples() if r.wd_gebruikt
              for q in r.invloed_van if q in qid_naar_naam}
    print(f"{len(kanten)} invloedsrelaties tussen de filosofen in Wikidata")

    selecties = [(ALLE, maak_figuren(df, ALLE, jaren, args.telling, kanten,
                                       canon_in_netwerk))]
    if len(jaren) > 1:
        for j in sorted(jaren, key=jaar_sleutel, reverse=True):
            selecties.append((j, maak_figuren(df[df["Jaar"] == j], j, jaren, args.telling,
                                               kanten, canon_in_netwerk)))
    extra = [maak_overzicht(df, jaren)] if len(jaren) > 1 else []
    schrijf_html(selecties, extra, args.uitvoer,
                 f"Gegevens: <a href='https://www.wikidata.org'>Wikidata</a> (CC0), "
                 f"waar nodig aangevuld met handmatige gegevens. Gebouwd op {date.today():%d-%m-%Y}.",
                 maak_uitgesloten_html(jaren))
    print(f"Geschreven: {args.uitvoer}")


if __name__ == "__main__":
    main()
