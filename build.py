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
import math
import os
import re
import sys
import time
from datetime import date
from html import escape
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import requests
from rdflib import RDFS, Graph, Namespace

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CSV_FILOSOFEN = DATA / "filosofen.csv"
CSV_FALLBACK = DATA / "fallback_handmatig.csv"
CSV_IDS = DATA / "wikidata_ids.csv"
TTL_CACHE = DATA / "wikidata.ttl"
CSV_CONTROLE = DATA / "controle.csv"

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

TAAL_VOORKEUR = ("nl", "en")
ID_KOLOMMEN = ["Filosoof", "wikidata_id", "wikidata_label", "bron"]
MAX_AFSTAND_KM = 100  # groter verschil met de handmatige gegevens komt in controle.csv


# --------------------------------------------------------------------------- #
# Wikidata ophalen
# --------------------------------------------------------------------------- #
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


def kies_mensen(sessie, kandidaten_per_naam):
    """Kiest per naam de mens met de meeste Wikipedia-artikelen (één SPARQL-aanvraag)."""
    alle = sorted({q for lijst in kandidaten_per_naam.values() for q in lijst})
    if not alle:
        return {}
    waarden = " ".join(f"wd:{q}" for q in alle)
    q = f"""PREFIX wd: <{WD}> PREFIX wdt: <{WDT}> PREFIX wikibase: <{WIKIBASE}>
    PREFIX rdfs: <{RDFS}>
    SELECT ?item ?label ?links WHERE {{
      VALUES ?item {{ {waarden} }}
      ?item wdt:P31 wd:Q5 ; wikibase:sitelinks ?links .
      OPTIONAL {{ ?item rdfs:label ?label . FILTER(LANG(?label) IN ("nl","en")) }}
    }}"""
    r = _verzoek(sessie, "POST", SPARQL_URL, data={"query": q, "format": "json"},
                 headers={"Accept": "application/sparql-results+json"})
    mensen = {}  # qid -> (aantal sitelinks, label)
    for rij in r.json()["results"]["bindings"]:
        qid = rij["item"]["value"].rsplit("/", 1)[-1]
        label = rij.get("label", {})
        if qid not in mensen or label.get("xml:lang") == "nl":
            mensen[qid] = (int(rij["links"]["value"]), label.get("value", ""))
    keuze = {}
    for naam, lijst in kandidaten_per_naam.items():
        mens = [(mensen[q][0], q) for q in lijst if q in mensen]
        if mens:
            qid = max(mens)[1]
            keuze[naam] = (qid, mensen[qid][1])
    return keuze


def bepaal_ids(namen, offline):
    """Leest data/wikidata_ids.csv en vult ontbrekende namen aan via de Wikidata-API.

    Dit bestand is tegelijk cache en correctieplek: pas een Q-nummer daar met de hand
    aan en zet bij 'bron' het woord 'handmatig'; het script overschrijft dat nooit.
    """
    ids = (pd.read_csv(CSV_IDS, dtype=str, keep_default_na=False)
           if CSV_IDS.exists() else pd.DataFrame(columns=ID_KOLOMMEN))
    bekend = set(ids.loc[ids["wikidata_id"] != "", "Filosoof"])
    ontbreekt = [n for n in namen if n not in bekend]
    if ontbreekt and not offline:
        sessie = _sessie()
        print(f"Wikidata-nummers zoeken voor {len(ontbreekt)} namen...")
        kandidaten = {}
        for naam in ontbreekt:
            kandidaten[naam] = zoek_kandidaten(sessie, naam)
        gekozen = kies_mensen(sessie, kandidaten)
        nieuw = []
        for naam in ontbreekt:
            if naam in gekozen:
                nieuw.append([naam, gekozen[naam][0], gekozen[naam][1], "automatisch"])
                print(f"  {naam} -> {gekozen[naam][0]} ({gekozen[naam][1]})")
            else:
                print(f"  WAARSCHUWING: geen Wikidata-item gevonden voor '{naam}'",
                      file=sys.stderr)
        ids = pd.concat([ids[ids["Filosoof"].isin(namen) | (ids["bron"] == "handmatig")],
                         pd.DataFrame(nieuw, columns=ID_KOLOMMEN)], ignore_index=True)
        ids.drop_duplicates("Filosoof", keep="first").to_csv(CSV_IDS, index=False)
    return {r.Filosoof: r.wikidata_id for r in ids.itertuples() if r.wikidata_id}


def construct_query(qids):
    waarden = " ".join(f"wd:{q}" for q in qids)
    taal = '"nl","en"'
    return f"""PREFIX wd: <{WD}> PREFIX wdt: <{WDT}> PREFIX p: <{P}> PREFIX ps: <{PS}>
PREFIX wikibase: <{WIKIBASE}> PREFIX rdfs: <{RDFS}>
CONSTRUCT {{
  ?p rdfs:label ?pl ; p:P569 ?gs ; p:P570 ?os ; wdt:P19 ?gp ; wdt:P20 ?sp .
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
    ontbreekt = [q for q in qids if (WD[q], RDFS.label, None) not in g]
    if (refresh or ontbreekt) and not offline:
        print(f"Wikidata ophalen als RDF ({len(qids)} personen)...")
        r = _verzoek(_sessie(), "POST", SPARQL_URL,
                     data={"query": construct_query(sorted(qids))},
                     headers={"Accept": "text/turtle"}, timeout=180)
        g = Graph()
        g.parse(data=r.text, format="turtle")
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


def wikidata_gegevens(g, qid):
    pers = WD[qid]
    gb, gb_opm = _jaren(g, pers, P.P569, PS.P569)
    st, st_opm = _jaren(g, pers, P.P570, PS.P570)
    return {"label": _label(g, pers), "geboortejaar": gb, "sterfjaar": st,
            "geboorte": _plaats(g, pers, WDT.P19), "sterf": _plaats(g, pers, WDT.P20),
            "opmerkingen": [o for o in (gb_opm and f"geboortejaar: {gb_opm}",
                                        st_opm and f"sterfjaar: {st_opm}") if o]}


def afstand_km(lat1, lon1, lat2, lon2):
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2 + math.cos(math.radians(lat1))
         * math.cos(math.radians(lat2)) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def stel_personen_samen(namen, ids, g, fallback, varianten=None):
    """Combineert Wikidata en fallback tot één rij per filosoof, plus een controlelijst."""
    rijen, controle = [], []
    for naam in namen:
        bron_naam = next((v for v in (varianten or {}).get(naam, [naam])
                          if v in fallback.index), None)
        fb = fallback.loc[bron_naam] if bron_naam else None
        wd = wikidata_gegevens(g, ids[naam]) if naam in ids else None
        wd = wd if wd and wd["label"] else None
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
                print(f"WAARSCHUWING: geen {veld.lower()} voor {naam}", file=sys.stderr)
                gekozen = (None, None, None)
            elif not w:
                rij["bronnen"].append(f"{veld}: handmatig")
            rij[veld], rij[f"Breedtegraad {veld.lower()}"], rij[f"Lengtegraad {veld.lower()}"] = gekozen
            if w and h:
                km = afstand_km(w[1], w[2], h[1], h[2])
                if km > MAX_AFSTAND_KM:
                    controle.append([naam, veld, w[0], h[0], f"{km:.0f} km"])

        if fb is not None and fb["opmerking"]:
            rij["opmerking"] = " | ".join(x for x in (rij["opmerking"], fb["opmerking"]) if x)
        rij["bronnen"] = "; ".join(rij["bronnen"]) or "wikidata"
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


def maak_figuren(df, label, jaren, telling):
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
    for f in (kaart, staaf, tijd):
        f.update_layout(autosize=True, width=None)
    return [kaart, staaf, tijd]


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


def schrijf_html(selecties, extra, pad, bron_tekst):
    """selecties: [(label, [figuren])]; extra: losse figuren onder de selecties."""
    config = {"responsive": True, "displaylogo": False}
    eerste = True
    blokken = []
    for i, (label, figuren) in enumerate(selecties):
        delen = []
        for f in figuren:
            delen.append("<section>" + f.to_html(
                full_html=False, include_plotlyjs="cdn" if eerste else False,
                config=config) + "</section>")
            eerste = False
        actief = " actief" if i == 0 else ""
        blokken.append(f'<div class="selectie{actief}" data-index="{i}">{"".join(delen)}</div>')
    extra_html = "".join("<section>" + f.to_html(
        full_html=False, include_plotlyjs="cdn" if eerste else False, config=config)
        + "</section>" for f in extra)
    keuze = ""
    if len(selecties) > 1:
        opties = "".join(f'<option value="{i}">{escape(l)}</option>'
                         for i, (l, _) in enumerate(selecties))
        keuze = f'<p class="keuze"><label>Toon: <select id="jaar">{opties}</select></label></p>'
    pad.parent.mkdir(parents=True, exist_ok=True)
    pad.write_text(f"""<!DOCTYPE html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Filosofen</title>
<style>
  body {{ font-family: Arial, Helvetica, sans-serif; margin: 0 auto; max-width: 1100px;
         padding: 16px; color: #222; background: #fff; }}
  section {{ margin-bottom: 48px; }}
  .keuze select {{ font-size: 1rem; padding: 4px 8px; }}
  .selecties {{ position: relative; }}
  .selectie {{ position: absolute; top: 0; left: 0; width: 100%; height: 0;
              overflow: hidden; visibility: hidden; }}
  .selectie.actief {{ position: static; height: auto; overflow: visible; visibility: visible; }}
  footer {{ font-size: 0.85rem; color: #555; margin: 24px 0; }}
</style>
</head>
<body>
{keuze}
<div class="selecties">{"".join(blokken)}</div>
{extra_html}
<footer>{bron_tekst}</footer>
<script>
(function () {{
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

    rijen = pd.read_csv(CSV_FILOSOFEN, dtype=str, keep_default_na=False)
    rijen["Filosoof"] = rijen["Filosoof"].str.strip()
    rijen = rijen[rijen["Filosoof"] != ""].copy()
    if "Jaar" not in rijen.columns:
        rijen["Jaar"] = "Onbekend"
    rijen["Jaar"] = rijen["Jaar"].str.strip().replace("", "Onbekend")
    namen = list(dict.fromkeys(rijen["Filosoof"]))
    fallback = pd.read_csv(CSV_FALLBACK, dtype=str, keep_default_na=False).set_index("Filosoof")
    jaren = sorted(set(rijen["Jaar"]), key=jaar_sleutel)
    print(f"{len(rijen)} regels, {len(namen)} verschillende namen, jaren: {', '.join(jaren)}")

    ids = bepaal_ids(namen, args.offline)

    # Naamvarianten die naar hetzelfde Wikidata-item wijzen samenvoegen.
    eerste_naam, canon = {}, {}
    for naam in namen:
        q = ids.get(naam)
        canon[naam] = eerste_naam.setdefault(q, naam) if q else naam
    varianten = {}
    for n, c in canon.items():
        varianten.setdefault(c, []).append(n)
    samengevoegd = [[c, "Naamvariant samengevoegd", ids[n], n, ""]
                    for n, c in canon.items() if n != c]
    for rij in samengevoegd:
        print(f"  Samengevoegd: '{rij[3]}' -> '{rij[0]}'")
    rijen["Filosoof"] = rijen["Filosoof"].map(canon)
    uniek_namen = list(dict.fromkeys(canon.values()))
    ids_canon = {c: ids[c] for c in uniek_namen if c in ids}

    g = haal_rdf(set(ids.values()), args.refresh, args.offline) if ids else Graph()
    personen, controle = stel_personen_samen(uniek_namen, ids_canon, g, fallback, varianten)
    controle = pd.concat([controle, pd.DataFrame(samengevoegd, columns=controle.columns)],
                         ignore_index=True)
    controle.to_csv(CSV_CONTROLE, index=False)

    uit_wikidata = (personen["bronnen"] == "wikidata").sum()
    print(f"{uit_wikidata}/{len(personen)} personen volledig uit Wikidata; "
          f"{len(controle)} meldingen in {CSV_CONTROLE.name}")
    zonder_jaren = personen[personen[["Geboortejaar", "Sterfjaar"]].isna().any(axis=1)]
    for naam in zonder_jaren["Filosoof"]:
        print(f"WAARSCHUWING: {naam} heeft geen geboorte- of sterfjaar en ontbreekt in de "
              f"tijdlijn (vul aan in {CSV_FALLBACK.name})", file=sys.stderr)

    df = rijen.merge(personen.drop(columns=["bronnen"]), on="Filosoof", how="left")

    selecties = [(ALLE, maak_figuren(df, ALLE, jaren, args.telling))]
    if len(jaren) > 1:
        for j in sorted(jaren, key=jaar_sleutel, reverse=True):
            selecties.append((j, maak_figuren(df[df["Jaar"] == j], j, jaren, args.telling)))
    extra = [maak_overzicht(df, jaren)] if len(jaren) > 1 else []
    schrijf_html(selecties, extra, args.uitvoer,
                 f"Gegevens: <a href='https://www.wikidata.org'>Wikidata</a> (CC0), "
                 f"waar nodig aangevuld met handmatige gegevens. Gebouwd op {date.today():%d-%m-%Y}.")
    print(f"Geschreven: {args.uitvoer}")


if __name__ == "__main__":
    main()
