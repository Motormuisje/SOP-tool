# Toegevoegde producten naar de bronbestanden schrijven

Een toegevoegd product ("Dynamische producten", Config) leeft in één instantie:
het staat niet in de vier maandbestanden en niet in de masterdata, en wordt pas
na het inlezen in de planning gezet. Op 26 november 2026 vroeg de klant om de
ingevoerde Excel-bestanden aan te vullen met deze producten. Deze functie maakt
van de toegevoegde producten van een instantie gewone producten: ze komen in de
bestanden en in de masterdata, en de planning blijft precies dezelfde.

## Wat de planner ziet

In Config, kaart **Dynamische producten**, staan twee knoppen:

- **Bronbestanden downloaden**: de vier bestanden waar de open instantie uit
  rekent, als zip. Aanpassingen uit de controle van de upload (zoals een
  kopregel of een gecorrigeerde cel) en de bladkeuze zitten niet in de
  bestanden: die horen bij de instantie. Wie van de zip een nieuwe instantie
  maakt, doet ze in de controle opnieuw. De download is van de instantie die
  het venster toont; loopt er net een schrijven, dan wacht ze tot dat klaar of
  teruggezet is.
- **Naar de bronbestanden schrijven…**: opent eerst een voorvertoning. Er is dan
  nog niets bewaard.

De voorvertoning toont per bestand welke regels erbij komen, met rijnummer en
waarden, en welke gegevens in de masterdata komen. Daaronder staan de meldingen
die de nieuwe bestanden geven en die de planner nog niet had gezien. Zou de
planning veranderen, dan staan de verschillen erbij en is **Schrijven en
doorvoeren** uitgeschakeld.

Na het doorvoeren rekent de instantie uit de nieuwe bestanden, staan de
producten in de masterdata en is de lijst met toegevoegde producten van de
instantie leeg. De planning is dezelfde.

## Wat er geschreven wordt

De bestanden die zijn geüpload, worden nooit gewijzigd. Er komt een nieuwe set
van vier in een eigen uploadmap (`upload_<datum-tijd>_<kenmerk>`) en de instantie
leest voortaan die. Een bestand waar niets bij komt, wordt byte voor byte
overgenomen.

| Bestand | Wat erbij komt |
|---|---|
| BOM (`EXP_BOM`) | Een regel per stuklijstkoppeling, onder de laatste regel. Een nieuwe component van een bestaande ouder krijgt het recept dat de lader van die ouder gebruikt (stuklijstnummer, verbruik, alternatief, productieversie). Een ouder die het bestand nog niet kent, krijgt een eigen stuklijstnummer (het hoogste in het bestand plus één, minstens 90000000), verbruik 1 en alternatief 1. Header-hoeveelheid 1. |
| | Eenheid: elke nieuwe regel krijgt er een. Heeft het bestand een eenheidskolom, dan de eenheid waarin het die component al voert (anders `TO`; ook als die 'eenheid' tekst is die pandas als lege cel leest, zoals `NA` of `N/A`), en de hoeveelheid omgerekend naar die eenheid. Heeft het er geen (zoals de SAP-export van nu), dan krijgt de kopie achteraan een kolom `Component UoM`: de nieuwe regels staan er als `TO` in, de bestaande laten haar leeg en lezen zoals ze lazen. Een regel met een eenheid rekent de lader niet om, dus een omrekenfactor die later voor een component wordt bevestigd, gewijzigd of ingetrokken, verandert het geschreven product niet. |
| | Productieversie (PV): heeft de kolom er bij elke regel een, dan krijgt een nieuwe regel de meest voorkomende, als getal of als tekst zoals de kolom ze heeft (pandas leest ook `0001` als getal; één lege cel zou elke bestaande PV als kommagetal laten lezen). |
| Routing (`EXP_ROUTING`) | Een regel per routing: werkplek, basisaantal, standaardtijd; productieversie zoals bij de BOM. |
| Stock (`SAPUI5 Export`) | Een regel als de startvoorraad niet 0 is: onbeperkte en totale voorraad = de startvoorraad, totale waarde en waarde onbeperkt = voorraad × voorraadwaarde per eenheid. Zo waardeert de planning de voorraad zoals voorheen. |
| Forecast | Een regel per product met forecast, direct onder de laatste materiaalregel; wat eronder stond (totaalregel, notities) schuift mee naar beneden, met samengevoegde cellen, rijhoogte en verborgen rijen. Materiaalcel `<nummer> - <naam>`. |
| Masterdata | Het materiaal (naam, soort, familie, voorraadwaarde), de veiligheidsvoorraad (ook als die 0 is), levertijd, bestelhoeveelheid en lidmaatschap van de inkooplijst, verdeling inkoop en productie, verkoopprijs en grondstofkost, precies zoals de instantie ermee rekende. |
| | Stond het product al in de masterdata, dan overschrijft het schrijven alleen wat het toegevoegde product zelf kent, ook een leeg veld. Wat het niet kent (productielijn, machinegroepen, vrachtwagen-, FTE- en controlekamervelden, SPC-product en cluster, strategische voorraad, doelvoorraad, lotgrootte), blijft staan. De voorvertoning noemt per product elke wijziging, ook van een bewaard veld dat de planning hetzelfde laat lezen (een verkoopprijs van 1000 voor 10 eenheden wordt 100 voor 1; een andere site of naam in het prijs- of kostrecord) en ook van leeg naar 0; alleen lege tekst tegen geen waarde (allebei 'leeg') niet. Twee waarden die er kort hetzelfde uitzien, staan er exact. Raakt wat er blijft staan de planning van deze instantie, dan ziet de toets dat en wordt er niets geschreven. |

**Forecast.** In de kolom die de planning voor een planningsmaand leest, staat
het volume van die maand. Dat geldt ook als het bestand op positie wordt
gelezen (forecast op kalendermaand uit, zoals in Maastricht): dan staat het
volume in de kolom "eerste kolom + actuals-maanden + 1 + i", niet in die van de
eigen maand. In de latere maanden van het bestand komt dezelfde regel (het vaste
volume per maand, of 0), zodat een langere horizon later hetzelfde rekent als
met het toegevoegde product. De maanden vóór de planning blijven leeg. Een
volume voor een maand die het bestand niet heeft, wordt niet geschreven en de
voorvertoning zegt dat.

Daarna is het product een gewone regel van het bestand: een latere wijziging van
hoe de app het forecastbestand leest (op positie of op kalendermaand, het aantal
actualsmaanden), geldt er net zo voor als voor de andere regels.

**Totaalregel.** Een totaalregel die in een maand precies de som van de
materiaalregels was, krijgt de nieuwe volumes erbij. Een totaalregel die al niet
klopte, blijft zoals hij is (het bestand van september 2026 heeft er zo een).
Daarbij tellen de waarden zoals de lezer ze ziet: een correctie uit de controle
van de upload, en een getal dat als tekst in een cel staat.

**Aanpassingen van de planner.** Alles wat naar een rij wijst (rij negeren, rij
als materiaal lezen, celwaarde, einde van de tabel) schuift mee met de
ingevoegde rijen, en de aanpassingen worden gebonden aan het nieuwe bestand.
Een einde van de tabel op de laatste materiaalregel schuift mee, anders vielen
de nieuwe regels erbuiten.

**Getallen.** openpyxl schrijft een kommagetal met 16 cijfers, Excel bewaart
er 17. Een kopie zou zo elk getal in het laatste cijfer veranderen
(1234,5678901234567 werd 1234,567890123457; zo weigerde het echte
forecastbestand eerst). Bij het opslaan van een kopie schrijft
`modules/extract_writer.py` een kommagetal daarom in de kortste vorm die exact
hetzelfde getal teruggeeft.

**Waarden in plaats van formules.** In een bestand dat nieuwe regels krijgt,
staat daarna de laatst berekende uitkomst van een formule, niet de formule.
Onderdelen die de planning niet leest (zoals een Power Pivot-datamodel) kunnen
verdwijnen. Een werkboek met macro's (`.xlsm`) houdt zijn macro's en blijft een
macrowerkboek.

## De toets: dezelfde planning

Voor de voorvertoning én bij het doorvoeren rekent de app twee planningen, met
dezelfde parameters, dezelfde stand van de masterdata en, als de instantie een
eigen werkboek heeft, dat werkboek als basis (zoals elke herberekening):

- A: de bestanden van de instantie, met de toegevoegde producten;
- B: de nieuwe bestanden, zonder toegevoegde producten, met de masterdata waar
  de producten in staan.

Vergeleken wordt:

- elke planningslijn en elke regel van de waardeplanning, per materiaal, beide
  hulpkolommen (de tweede is bij Line 01 de gemiddelde forecast) en maand
  (relatief 1e-12, absoluut 1e-9);
- van elk product de velden van het materiaal die het zelf kent;
- de ingelezen gegevens zelf: de stuklijstregels van de producten (ook zonder
  vraag, waar alle lijnen 0 zijn), de BOM-niveaus, routing, startvoorraad,
  voorraadwaarde per eenheid en forecast van de producten, en voor alle
  materialen de veiligheidsvoorraden, levertijden, bestelhoeveelheden,
  inkooplijst, inkoopontvangsten, verdeling inkoop/productie, verkoopprijzen en
  grondstofkosten (relatief 1e-12, zonder absolute marge: 1e-7 per ton is iets
  anders dan 9e-7 per ton);
- elke regel die al in het BOM-, routing- en stockbestand stond: de lader moet
  ze precies zo lezen als voorheen (ook welke regels hij overslaat en welk
  recept hij kiest);
- het forecastbestand met de echte lezer: elke bestaande regel leest zoals ze
  las, elke nieuwe regel leest terug zoals ze geschreven is, en het bestand
  krijgt geen nieuwe weigering;
- heeft de instantie bewerkingen, dan worden die op beide planningen
  nagespeeld (elk op een kopie van de sessie) en wordt opnieuw vergeleken; elke
  bewerking moet op beide een plaats vinden.

Eén verschil en er wordt niets geschreven; de voorvertoning toont de verschillen.

Daarnaast moet planning A gelijk zijn aan de planning die nu op het scherm
staat. Is die van vóór een wijziging (bijvoorbeeld in de masterdata, vanuit een
ander venster), dan zou het doorvoeren de getoonde cijfers toch veranderen; de
voorvertoning vraagt dan eerst opnieuw door te rekenen. En na het doorvoeren
wordt de herberekening van de instantie nog eens vergeleken met planning B.

## Weigeringen

| Situatie | Melding in het kort |
|---|---|
| Instantie uit één werkboek | Kan alleen bij een instantie uit de vier maandbestanden. |
| Geen toegevoegde producten | Niets te schrijven. |
| Het nummer staat al in een van de bestanden | Schrijven zou die regels dubbel maken. |
| Een nummer dat pandas als lege cel leest (`NA`, `null`, ...) | Geef het product een ander nummer. |
| Een kolom met nummers waarin cellen leeg zijn | De nummers lezen dan als kommagetal; een nieuwe regel zou de bestaande regels anders laten lezen. |
| Een verplichte kolom ontbreekt | Noemt de kolom. |
| Een planningsmaand zonder kolom in het forecastbestand, terwijl het product er volume heeft | Noemt de maanden. |
| Een Excel-tabel op het forecastblad, of samengevoegde cellen over de laatste materiaalregel heen | Daar is geen regel tussen te voegen. |
| De planning zou veranderen | Toont de verschillen. |
| Iets gewijzigd sinds de voorvertoning (producten, bestanden, masterdata, parameters, bladkeuze) | Toont de nieuwe voorvertoning. |
| De planning op het scherm is van vóór een wijziging (bijvoorbeeld in de masterdata) | Reken de instantie eerst opnieuw door. |
| Intussen is een andere instantie geopend | Er is niets geschreven; open de voorvertoning opnieuw. |

## Doorvoeren, en wat er mis kan gaan

Alles gebeurt onder dezelfde vergrendeling als een herberekening, in deze
volgorde. Vanaf stap 3 tot het einde bewaart ook geen ander verzoek de sessies
(dat bewaart ze allemaal): de tussenstand, de nieuwe map zonder de toegevoegde
producten, komt nooit op schijf.

1. De nieuwe set staat volledig in een tijdelijke map en wordt in één keer de
   nieuwe uploadmap.
2. De masterdata wordt opgeslagen, alleen als niemand haar intussen wijzigde.
   Anders: de nieuwe map gaat weg en er is niets veranderd.
3. De instantie leest de nieuwe bestanden zonder toegevoegde producten en wordt
   opnieuw opgebouwd (met haar bewerkingen). Lukt dat niet, dan gaat ze terug
   naar haar eigen bestanden en de toegevoegde producten (een naam, opmerking of
   materiaalgroep die intussen in een ander venster werd gewijzigd, blijft),
   worden de sessies bewaard en gaat daarna de nieuwe map weg. De masterdata
   kent de producten dan al; dat hindert niet (zie hierna), en opnieuw schrijven
   maakt het af. Bij de instantie staat dat dan (`metadata.write_back_not_converted`).
4. De sessies worden bewaard. Bij de instantie komt een spoor
   (`metadata.written_products`): wanneer, welke map, uit welke bestanden en de
   producten zoals ze waren ingevoerd. De meldingen die de planner in de
   voorvertoning zag, worden niet opnieuw getoond.

Valt de app weg tussen stap 2 en 4, dan start de instantie op haar oude
bestanden met de toegevoegde producten; opnieuw schrijven maakt het af. Er kan
een map blijven staan die niemand leest.

Een instantie dupliceren wacht op een schrijven (of een herberekening) dat nog
loopt: tussendoor is de instantie half omgezet.

Komt het antwoord op het doorvoeren niet aan (of geeft de server een fout),
dan vraagt de pagina na of het doorgevoerd is: bij de instantie staat elke
geslaagde bevestiging met haar vingerafdruk (`metadata.written_products`). Die
vraag wacht op een bevestiging die nog loopt of nog op haar beurt wacht (ook
een die binnenkomt terwijl de vraag al wachtte), hoogstens een kwartier; ook
het wachten op de vergrendeling (een herberekening in een ander venster) valt
binnen dat kwartier. Kende de masterdata de producten al wel maar is de
instantie niet omgezet, dan zegt de pagina dat. Dat is vastgelegd zodra de
masterdata bewaard is (`metadata.write_back_master_saved`), dus ook na een
onverwachte fout daarna. Is intussen een andere instantie geopend, of loopt de
bevestiging na een kwartier nog, dan zegt de pagina dat de uitkomst onbekend is.
Kent de server de bevestiging niet, dan is er tot dan niets geschreven; een
bevestiging die toch nog aankomt, schrijft niet dubbel (haar vingerafdruk past
dan niet meer bij wat er staat). De Excel-kopie van de masterdata bijwerken mag
mislukken (een geopend werkboek); het schrijven gaat dan gewoon door.

Elk verzoek noemt een instantie: de voorvertoning die van het venster, de
bevestiging die van de voorvertoning. Het doorvoeren bepaalt pas na het wachten
op de vergrendeling welke instantie open staat; is dat een andere (een ander
venster opende ze), dan komt er geen voorvertoning en wordt er niets
geschreven.

Er is bewust geen transactiejournaal: de app draait als één proces voor één
planner, en elke tussenstand rekent.

## Een product dat ook in de masterdata staat

Vóór deze wijziging weigerde elke herberekening van een instantie waarvan een
toegevoegd product ook in de masterdata stond ("bestaat al in het bronbestand").
Dat gebeurde na het vinkje **Ook opnemen in de site-masterdata** in de
productwizard, en zou na het schrijven ook een gedupliceerde instantie raken.

Nu rekent een herberekening met het toegevoegde product als de masterdata het
onder **dezelfde naam** kent en de bestanden het niet noemen, met een melding
dat het product ook in de masterdata staat. Het product rekent dan alleen met
wat het zelf zegt: een levertijd, bestelhoeveelheid, verdeling, prijs of kost
die het leeg laat, komt niet uit de masterdata (een andere instantie kan die er
bij het schrijven in gezet hebben). Een verdeling inkoop/productie die de
instantie zelf instelde, blijft gelden. Onder een andere naam is het een ander
materiaal en blijft het geweigerd, met een melding die dat zegt.

Dezelfde regel geldt bij het toevoegen van een product: een product dat vanuit
een andere instantie naar de bronbestanden is geschreven, kan zo ook in deze
instantie worden toegevoegd en daarna in haar bestanden worden geschreven, ook
als een ander toegevoegd product het als component gebruikt (die stuklijstregel
staat in de planning, niet in de bestanden). Een nummer dat in de bestanden van
de instantie staat, blijft geweigerd.

## Gevolgen buiten deze instantie

- De masterdata geldt voor elke instantie. Een andere instantie die opnieuw
  wordt doorgerekend, kent de producten daarna ook. Haar eigen bestanden hebben
  er geen stuklijst, routing, voorraad of forecast voor, maar een
  veiligheidsvoorraad plant ze wel aan. Een gedupliceerde instantie deelt de
  oude bestanden en houdt haar toegevoegde producten.
- Een volgende maandupload bevat de producten alleen als ze dan ook in de
  extracts uit SAP en in het forecastbestand staan.
- Een maand-over-maandvergelijking die een eerdere instantie opnieuw
  doorrekent, doet dat met de masterdata van nu.
- Een scenario dat vóór het schrijven is bewaard, noemt de geschreven producten
  bij het laden niet als ontbrekend: ze staan nu in de bestanden van de
  instantie.

## Code

| Onderdeel | Plaats |
|---|---|
| Regels in een kopie van een bestand schrijven | `modules/extract_writer.py` |
| Wat er geschreven wordt, de masterdata, de toets | `modules/product_writeback.py` |
| Product dat ook in de masterdata staat | `modules/product_overlay.py` (`validate_added_product`, `master_only_ok`) |
| Planning uit andere bestanden en masterdata | `ui/engine_rebuild.py` (`build_candidate_engine`) |
| Routes | `ui/routes/products.py` (`/api/products/added/write-back`, `/api/products/source-files`) |
| Scherm | `ui/templates/index.html` (`openWriteBackDialog`, `downloadSourceFiles`) |
| Testen | `tests/test_product_writeback.py`, `tests/test_product_writeback_routes.py` |

## Niet in deze versie

- Een instantie uit één werkboek (bijvoorbeeld "NF-01 meting").
- Een controle bij de volgende maandupload op producten die in de masterdata
  staan maar niet in de nieuwe extracts.
