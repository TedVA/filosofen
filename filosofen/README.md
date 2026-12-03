# Filosofen: kaart, staafdiagram en tijdlijn

Eén Python-script (`build.py`) maakt uit een CSV-bestand met filosofen een interactieve
HTML-pagina (`docs/index.html`). Levens- en plaatsgegevens komen uit
[Wikidata](https://www.wikidata.org), opgehaald als RDF. Een GitHub Action bouwt de pagina
automatisch en publiceert hem op GitHub Pages.

## Bestanden

| Bestand | Inhoud |
|---|---|
| `data/filosofen.csv` | **Invoer.** Eén regel per voorkomen: `Filosoof`, `Subdiscipline`. Een filosoof die vaker voorkomt staat op meerdere regels (dat bepaalt de frequentie in de grafieken). |
| `data/wikidata_ids.csv` | Q-nummer per filosoof. Wordt automatisch aangevuld. Klopt een koppeling niet? Pas het Q-nummer hier aan en zet bij `bron` het woord `handmatig`; het script overschrijft dat nooit. |
| `data/wikidata.ttl` | Gecachte RDF uit Wikidata (Turtle). Zo is de bouw herhaalbaar en kun je zien waar de gegevens vandaan komen. |
| `data/fallback_handmatig.csv` | Eerder met de hand verzamelde gegevens. Wordt alleen gebruikt als Wikidata een waarde mist. |
| `data/controle.csv` | **Uitvoer.** Verschillen tussen Wikidata en de handmatige gegevens (jaar verschilt, plaats meer dan 100 km uit elkaar). Bekijk dit om foute koppelingen te vinden. |
| `docs/index.html` | **Uitvoer.** De pagina. |

## Lokaal draaien

```bash
pip install -r requirements.txt
python build.py              # gebruikt de cache, haalt alleen ontbrekende gegevens op
python build.py --refresh    # alles opnieuw ophalen bij Wikidata
python build.py --offline    # geen internet nodig (cache + fallback)
```

Stel eventueel een eigen User-Agent in (Wikimedia vraagt om contactgegevens):

```bash
export WIKIDATA_USER_AGENT="filosofen-visualisatie/1.0 (https://github.com/jouw-naam/filosofen)"
```

## Zo werkt het ophalen

1. Voor elke naam zoekt het script kandidaten via de Wikidata-API en kiest de **mens** met de
   meeste Wikipedia-artikelen. Het resultaat komt in `data/wikidata_ids.csv`.
2. Eén SPARQL `CONSTRUCT`-query haalt voor alle Q-nummers de RDF op: geboorte- en
   sterfdatum (met rang van de statements), geboorte- en sterfplaats, hun coördinaten
   (P625) en land.
3. De RDF wordt in `data/wikidata.ttl` bewaard en met `rdflib` uitgelezen.
4. Heeft Wikidata meerdere gelijkwaardige jaartallen (bijvoorbeeld bij Erasmus), dan wordt het
   **gemiddelde** genomen. Afgekeurde (deprecated) waarden tellen niet mee.

De subdiscipline staat niet in Wikidata en blijft een eigen keuze in `filosofen.csv`.

## Een filosoof toevoegen

Voeg een regel toe aan `data/filosofen.csv` en push naar `main`. De Action zoekt het
Q-nummer, haalt de gegevens op en publiceert de nieuwe pagina. Controleer daarna
`data/wikidata_ids.csv` (klopt het gevonden label?) en lokaal `data/controle.csv`.

## Publiceren met GitHub Pages en GitHub Actions

1. Zet de repository op GitHub (openbaar voor een gratis account).
2. Ga naar **Settings → Pages** en kies bij **Source** de optie **GitHub Actions**.
3. Push naar `main`. De workflow `.github/workflows/pages.yml` bouwt en publiceert de pagina.
   Hij draait ook maandelijks (met verse Wikidata-gegevens) en handmatig via
   **Actions → Bouw en publiceer → Run workflow**.

De pagina staat daarna op `https://<gebruikersnaam>.github.io/<repository>/`.

## Licentie van de gegevens

Wikidata-gegevens zijn beschikbaar onder CC0.
