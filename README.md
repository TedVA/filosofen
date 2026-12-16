# Filosofen: kaart, staafdiagram en tijdlijn

Eén Python-script (`build.py`) maakt uit een CSV-bestand met filosofen een interactieve
HTML-pagina (`docs/index.html`). Levens- en plaatsgegevens komen uit
[Wikidata](https://www.wikidata.org), opgehaald als RDF. Een GitHub Action bouwt de pagina
automatisch en publiceert hem op GitHub Pages.

## Bestanden

| Bestand | Inhoud |
|---|---|
| `data/filosofen.csv` | **Invoer.** Eén regel per voorkomen: `Filosoof`, `Jaar`. Een filosoof die vaker voorkomt (ook binnen hetzelfde jaar) staat op meerdere regels; dat bepaalt de frequentie in de grafieken. Andere kolommen, zoals een oude `Subdiscipline`, worden genegeerd. |
| `data/wikidata_ids.csv` | Q-nummer per filosoof, met een omschrijving uit Wikidata, de kolom `gecontroleerd` (`ja` = door jou vastgezet; het script verandert dat nooit) en `status`. Zie hieronder. |
| `data/wikidata.ttl` | Gecachte RDF uit Wikidata (Turtle). Zo is de bouw herhaalbaar en kun je zien waar de gegevens vandaan komen. |
| `data/fallback_handmatig.csv` | Met de hand verzamelde gegevens (jaren, plaatsen, coördinaten, `gender`). Wordt alleen gebruikt als Wikidata een waarde mist, en dient als controle op Wikidata. |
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

1. Voor elke naam zoekt het script kandidaten via de Wikidata-API en kiest de beste (zie
   "Verkeerde koppelingen voorkomen"). Het resultaat komt in `data/wikidata_ids.csv`.
2. Eén SPARQL `CONSTRUCT`-query haalt voor alle Q-nummers de RDF op: geboorte- en
   sterfdatum (met rang van de statements), geboorte- en sterfplaats, hun coördinaten
   (P625) en land.
3. De RDF wordt in `data/wikidata.ttl` bewaard en met `rdflib` uitgelezen.
4. Heeft Wikidata meerdere gelijkwaardige jaartallen (bijvoorbeeld bij Erasmus), dan wordt het
   **gemiddelde** genomen. Afgekeurde (deprecated) waarden tellen niet mee.


## Kop, beschrijving en 'niet te kiezen'

De kop en de beschrijving bovenaan de pagina staan in `build.py` (`PAGINA_TITEL` en
`PAGINA_BESCHRIJVING`). Eronder staat een overzicht van de filosofen die per jaar niet gekozen mochten
worden. Dat komt uit `data/niet_te_kiezen.csv`: kolommen `Filosoof`, `Geboortejaar` (voor de
volgorde) en een kolom per jaar met een `x` als de filosoof dat jaar niet gekozen mocht worden. Een
nieuw jaar is gewoon een nieuwe kolom.

## Grafieken op de pagina

Alle grafieken volgen het keuzemenu (alle jaren of één jaar).

| Grafiek | Wat je ziet | Gegevens |
|---|---|---|
| Kaart | geboorte- (blauw) en sterfplaatsen (rood) | Wikidata P19, P20, P625 |
| Staafdiagram | hoe vaak elke filosoof voorkomt | `filosofen.csv` |
| Tijdlijn | wanneer ze leefden; kleur = frequentie | Wikidata P569, P570 |
| Gender | twee taartdiagrammen: verschillende filosofen en alle keuzes | Wikidata P21 |
| Eeuwen | geboren per eeuw, per gender | Wikidata P569 |
| Levensduur | leeftijd bij overlijden per gender (boxplot met alle punten) | Wikidata P569, P570 |
| Invloedennetwerk | wie wie beïnvloedde of les gaf, tussen de filosofen in de selectie en de tien canonieke auteurs (oranje ruiten; zie `CANON` in `build.py`) | Wikidata P737, P1066, P184 |
| Bekendheid tegenover keuzes | aantal Wikipedia-taalversies tegenover hoe vaak gekozen | Wikidata sitelinks |
| Filosofen per jaar | alleen bij meerdere jaren: nieuw tegenover eerder voorgekomen | `filosofen.csv` |

Wikidata is niet voor iedereen even compleet, vooral niet voor vrouwen en voor eeuwen geleden. Bij
invloeden en bekendheid staat daarom in de grafiek hoeveel filosofen geen gegevens
hebben. Een filosoof zonder invloeden zegt dus iets over Wikidata, niet over de filosoof.

`data/personen.csv` toont per filosoof wat het script heeft gevonden (jaren, gender, stromingen,
aantal taalversies; de canonieke auteurs staan er niet in). Een oude `data/wikidata.ttl` wordt automatisch opnieuw opgehaald zodra de
query meer gegevens vraagt (de cache heeft een versienummer).

## Gender

Het geslacht komt uit Wikidata (eigenschap P21): `Vrouw`, `Man`, `Anders` (elke andere waarde in
Wikidata) of `Onbekend` (Wikidata heeft niets en `fallback_handmatig.csv` ook niet). De pagina
toont twee taartdiagrammen die het keuzemenu volgen: het aantal **verschillende filosofen** en het
aantal **keuzes** (elke regel in `filosofen.csv`; met `--telling jaren` telt een filosoof één keer per
jaar). Verschilt Wikidata van `fallback_handmatig.csv`, dan staat dat in `data/controle.csv`.

Een oude `data/wikidata.ttl` zonder gender wordt bij de volgende run automatisch opnieuw
opgehaald (de cache heeft een versienummer).

## Verkeerde koppelingen voorkomen

Namen zijn dubbelzinnig (Mary Wollstonecraft wordt ook gevonden als Mary Shelley, en er zijn
meerdere personen met de naam Elisabeth van Bohemen). Daarom werkt het ophalen in lagen:

1. **Slimme keuze.** Kandidaten worden gerangschikt op: levensjaren die passen bij
   `data/fallback_handmatig.csv` (als die persoon daar staat), is volgens Wikidata filosoof,
   label is precies de gezochte naam, aantal Wikipedia-artikelen. Is de keuze niet duidelijk
   (`ambigu`, `geen_filosoof`, `afwijkende_jaren`, `niet_gevonden`), dan wordt **geen**
   koppeling gemaakt. De beste gok staat dan in `kandidaat_id`.
2. **Vangnet op de gegevens.** Wijken de levensjaren uit Wikidata meer dan 5 jaar af van onze eigen
   gegevens, dan worden de Wikidata-gegevens van die persoon niet gebruikt en komt er een melding in
   `data/controle.csv`.
3. **Vastzetten.** Zet `gecontroleerd` op `ja` bij een koppeling die je hebt nagekeken: het script
   verandert die nooit meer, en vertrouwt dan ook Wikidata boven onze eigen gegevens.
4. **Overzicht.** Na elke bouw staat in de samenvatting van de run (Actions → de run → Summary)
   wat je nog moet nakijken: koppelingen die niet gelukt zijn, afgewezen gegevens, en
   automatische koppelingen die je nog niet hebt gecontroleerd, met een link naar het
   Wikidata-item.

Een koppeling corrigeren of aanvullen: zet het juiste Q-nummer in `wikidata_id` in
`data/wikidata_ids.csv`. Het script zet `gecontroleerd` dan zelf op `ja`.

## Meerdere jaren

Voeg lijsten van andere jaren toe door ze onder de bestaande regels in `data/filosofen.csv` te
plakken, met het juiste jaartal in de kolom `Jaar`:

```
Filosoof,Jaar
Mary Wollstonecraft,2026
Blaise Pascal,2025
```

Bij meer dan één jaar komt bovenaan de pagina een keuzemenu: **Alle jaren** of één jaar. Kaart,
staafdiagram en tijdlijn volgen de keuze. Bij "Alle jaren" is het staafdiagram per jaar
gekleurd. Onderaan staat een grafiek met het aantal verschillende filosofen per jaar, en hoeveel
daarvan al in een eerder jaar voorkwamen.

- Verschillende spellingen van dezelfde filosoof die naar hetzelfde Wikidata-item wijzen, worden
  samengevoegd. Dat staat in `data/controle.csv` ("Naamvariant samengevoegd").
- Met `python build.py --telling jaren` telt een filosoof één keer per jaar, ongeacht hoe vaak die in
  dat jaar op de lijst staat.
- Mist Wikidata het geboorte- of sterfjaar van een nieuwe filosoof, dan ontbreekt die in de
  tijdlijn (het script waarschuwt hiervoor). Vul het aan in `data/fallback_handmatig.csv`.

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
