# Controle vóór een upload een instantie wordt

De maandupload (BOM, routing, stock en forecast) gaat sinds november 2026 door
een controle: de planner ziet wat er gelezen is en keurt dat goed voordat er
iets wordt opgeslagen.

Aanleiding was een plan dat in de verkeerde maand begon. De planningsmaand
staat niet in het forecastbestand. Ze is wat er op de pagina in het veld
"Planningsmaand" staat op het moment van uploaden (de pagina vult dat veld
vanuit de instantie die open staat), en anders de begindatum uit de
masterdata. Niets toonde die maand voordat de instantie bestond.

## Wat de planner ziet

Na het kiezen van de vier bestanden opent een pop-up. Er is dan nog niets
opgeslagen.

| Onderdeel | Inhoud |
|---|---|
| Plan | In welke maand het plan begint en tot wanneer het loopt. De planningsmaand is hier aan te passen. Erbij staat waar de maand vandaan komt: zelf ingevuld, al ingevuld op de pagina, of het voorstel uit de masterdata. Ook het bereik van het forecastbestand staat erbij. |
| Forecast | Blad, kopregel en materiaalkolom; aantal materialen en maanden; som van alle volumes; hoeveel materialen gepland worden; welke kolommen van het blad het plan leest. Daaronder het forecastbestand zelf, met de lezing erover getekend (zie hierna). Per planningsmaand de som in het bestand en het deel dat gepland wordt. De materialen die niet gepland worden (niet in de masterdata of inactief) met hun volume. |
| Overige bestanden | Bestandsnaam en aantal regels van BOM, routing en stock; de masterdata waartegen gelezen is. BOM, routing en stock staan ook als blad in de controle, onder hun eigen tab (zie hierna). |
| Beslissingen | Bovenaan, wanneer nodig: componenten waarvan de eenheid in twijfel is. Zie "Beslissen in de controle". |
| Meldingen | Laadwaarschuwingen die niet bij een getoond bestand horen; verwijzingen naar materialen die niet actief in de masterdata staan, met *+ masterdata* voor wat ontbreekt. |
| Weigeringen | Waarom de set niet kan worden opgeslagen. De knop Akkoord is dan uitgeschakeld. |

Twee situaties vragen iets van de planner:

- **Planningsmaanden zonder kolom in het forecastbestand.** Die maanden rekenen
  met forecast 0. Akkoord kan pas nadat de planner heeft aangevinkt dat dit
  bekend is.
- **Meer dan één blad met een forecasttabel.** De pop-up toont de bladen. Heet
  geen ervan `Blad1`, dan kiest de planner het blad; anders is `Blad1` gelezen
  en is het andere blad zichtbaar als keuze.

Staat de instelling "forecast op kalendermaand" in de masterdata uit, dan toont
de tabel per planningsmaand welke kolom werkelijk gelezen wordt.

Annuleren of Escape sluit de pop-up. Er is dan niets gewijzigd en de gekozen
bestanden staan nog klaar.

## Het forecastbestand zelf, met de lezing erover

De pop-up toont het blad zoals het in Excel staat: kolomletters, rijnummers en
de waarden van de cellen. Daaroverheen staat wat het programma ervan maakt.

| Waar | Wat het betekent |
|---|---|
| Tweede kopregel boven de kolommen | Per kolom wat ze is: `materiaal`, of de maand die ze bevat. Een `▸` betekent dat het plan die kolom leest; leest een planningsmaand een andere maand (de instelling "forecast op kalendermaand" staat uit), dan staat die planningsmaand achter de `▸`. `(dubbel)`: dezelfde maand staat verderop nog eens, en per regel telt de laatste kolom met een getal. Een kolom zonder tekst wordt niet gelezen en is gedimd. |
| Kolom "gelezen als" | Per rij wat ermee gebeurt: `kopregel`, `gepland`, `niet in masterdata`, `inactief`, `dubbel` (hetzelfde materiaal staat verderop nog eens; die regel telt), `totaalregel` (overgeslagen), `geen materiaal` (volumes zonder materiaalnummer: niet gelezen), `kopregel herhaald`, `andere tabel` of `niet gelezen`. Rijen boven de kopregel worden niet gelezen. |
| Kleur | Groen: gaat het plan in; de cellen die het plan leest zijn feller. Rood: niet in de masterdata, of volumes zonder materiaal. Amber: inactief. Doorgestreept: overgeslagen. Een cel met een rode rand bevat geen getal of een formule zonder opgeslagen uitkomst en is als leeg gelezen; een amberkleurige rand is een negatief getal. |
| Onderste regel | Onder elke kolom die het plan leest de som van de geplande materialen: de forecast van die planningsmaand, zoals de controle hem berekende. |
| Muis op een cel | Een zin over die cel, bijvoorbeeld "Cel O9: 26,25. Materiaal ... Kolom O: oktober 2026 → planningsmaand oktober 2026. Gaat het plan in." |
| Tabs onder het blad | De andere bladen van het werkboek, zoals ze zijn. Bevat zo'n blad een forecasttabel, dan kan het met "Lees dit blad als forecast" gelezen worden in plaats van het huidige (dezelfde keuze als de keuzelijst erboven). |

Het programma beslist hier niets opnieuw. De lezer legt bij het lezen zelf vast
waarvoor hij elke rij en cel nam (`ForecastTable.row_roles` en `cell_marks`), en
of een materiaal gepland wordt volgt uit dezelfde test als de lijst van wat niet
gepland wordt. De weergave hoort niet bij de vingerafdruk: ze volgt uit de
inhoud van de bestanden, de masterdata en de planningsmaanden, en die zitten er
al in. Een blad wordt getoond tot rij 5.000 en kolom CB, en hoogstens 60.000
cellen; staat er meer, dan zegt de pop-up dat (de lezing gaat over het hele blad).

Wordt het werkboek geweigerd, dan toont de pop-up de bladen zonder lezing,
naast de reden, zodat de planner ziet waarom en het blad kan kiezen.

## BOM, routing en stock

Boven het blad staan tabs per bestand: Forecast, BOM, Routing en Stock. De
forecast staat open; de andere drie zijn er om naar te kijken wanneer nodig.
Een getal op een tab telt wat aandacht vraagt: regels die niet gepland worden
of waarvan de eenheid in twijfel is, cellen zonder getal en meldingen over dat
bestand. Een melding over een bestand staat boven dat blad, niet in de lijst
onderaan.

| Bestand | Wat er over het blad getekend wordt |
|---|---|
| BOM | Per kolom of ze gelezen wordt (recept, component, plant, hoeveelheid, per kopregel, eenheid, ...). Per rij: `gelezen`; `component onbekend` of `recept onbekend` (niet in de masterdata); `inactief`; `eenheid?` (de eenhedencontrole twijfelt, zie hierna); `omgerekend` (een bevestigde factor); `dubbel omgerekend?`; of overgeslagen: `andere plant`, `geen materiaal`, `hoeveelheid 0`. De muis op een cel zegt ook met welke factor de eenheid van die regel telt.; `andere stuklijst` (de ouder heeft meer stuklijsten, bijvoorbeeld voor productie en voor engineering: gerekend wordt met de productiestuklijst, verbruik 1, en een melding boven het blad noemt de ouder) |
| Routing | Per rij `gelezen` of `werkplek onbekend` (de werkplek staat niet in de masterdata), of overgeslagen: `andere plant`, `geen materiaal`, `geen werkplek`. |
| Stock | Per rij `in de planning`, `opgeteld` (hetzelfde materiaal staat hoger; de voorraad telt samen), `alleen voorraad` (materiaal dat niet gepland wordt: een volledige SAP-dump bevat er veel, dat is geen fout) of `andere plant`. Een cel met een rode rand is geen getal en telt als 0. |

Rijen die de lader overslaat (andere plant, geen materiaal, hoeveelheid 0, geen
werkplek) zijn standaard verborgen: in een SAP-extract zijn dat er vaak meer dan
de rijen die wel tellen. Een regel boven het blad zegt hoeveel het er zijn; met
*Toon* staan ze erbij.

De lader legt per rij vast waarvoor hij haar nam (`DataLoader.extract_reading`),
in dezelfde doorgang die leest. De controle brengt alleen die lezing mee; de
cellen van het blad haalt de pagina op wanneer de planner de tab opent
(`POST /api/upload/sheet`: één werkboek, tot 250.000 cellen, slaat niets op) en
houdt ze zolang de pop-up open is. Zo blijft een controle klein en snel: met de
extracts van februari 2026 0,5 MB in 4 seconden in plaats van 2 MB in 8.

De lader las via pandas: kopregel in rij 1, rij i onder de kopregel in rij 2 + i.
Dat wordt nagegaan zodra de cellen er zijn: staat in de kopregel niet de naam van
de kolom, of in een rij niet het materiaal dat de lader las, dan worden de rijen
niet getekend en zegt de pop-up dat (de kolommen wel).

## Beslissen in de controle

Wat vroeger na de upload kwam, gebeurt nu in de controle:

- **Eenheden in de BOM.** De eenhedencontrole (`modules/uom_guard.py`) vroeg na
  de eerste berekening of een component die in kg lijkt ingevoerd terwijl het
  recept in ton staat, omgerekend moet worden. Die vraag staat nu bovenaan de
  controle, per component met het recept en wat omrekenen zou doen: *Omrekenen*
  of *Klopt zo*. Akkoord kan pas als over elke component beslist is. De keuze
  geldt, zoals altijd, voor alle instanties en wordt meteen bewaard
  (`/api/uom/decisions`); daarna worden de bestanden opnieuw gecontroleerd.
- **Ontbrekende masterrecords.** Bij materialen die in de BOM of de forecast
  staan maar niet in de masterdata, kan met *+ masterdata* meteen een minimaal
  record worden toegevoegd, zoals vroeger vanuit de balk boven de planning.
  Ook dat wordt meteen bewaard, waarna opnieuw gecontroleerd wordt.

Annuleren zegt erbij dat zulke beslissingen bewaard blijven; de upload zelf is
niet opgeslagen.

## Na de controle: een schone lei

Wat de planner in de controle heeft gezien en met Akkoord goedgekeurd, wordt
daarna niet opnieuw getoond:

- de melding na het opslaan noemt geen waarschuwingen meer;
- de instantie bewaart wat gezien is (`metadata.acknowledged`): elke
  laadwaarschuwing, met de tussenmap vervangen door de uploadmap waaruit de
  bestanden voortaan gelezen worden; elk materiaal zonder (actief) masterrecord;
  en, wanneer planningsmaanden zonder forecastkolom zijn afgevinkt, de melding
  die elke berekening daarover geeft (`forecast_engine.uncovered_warning`, één
  formulering voor beide);
- de resultaten (`/api/results`) laten die weg uit de balken "Bij het inlezen"
  en "Masterdata-check";
- na de eenhedenbeslissingen in de controle staat er na de berekening geen
  vraag over eenheden meer open.

Wat later nieuw ontstaat, bijvoorbeeld na een andere import van masterdata of
een berekening met een andere planningsmaand, wordt wel getoond. Een upload
zonder controle (oudere pagina, script) toont alles zoals altijd.

## Hoe het werkt

De pagina stuurt de vier bestanden twee keer naar `POST /api/upload`.

| Veld | Gedrag |
|---|---|
| `preview=1` | Leest alles zoals een upload dat doet, slaat niets op, maakt geen instantie en antwoordt met de controle (`{"preview": ...}`). |
| `approved=<vingerafdruk>` | Leest opnieuw en maakt de instantie alleen aan als de controle van dit verzoek dezelfde vingerafdruk heeft als de goedgekeurde. Anders: HTTP 409 met de nieuwe controle, en er is niets opgeslagen. |
| geen van beide | De upload zoals hij altijd was. |
| `forecast_sheet=<naam>` | Lees de forecast van dit blad (de keuze van de planner). |
| `commit_id=<kenmerk>` | Het kenmerk van deze bevestiging, uitgegeven door `POST /api/upload/commit`. Alleen een bevestiging onder een kenmerk dat openstaat slaat iets op; anders HTTP 409 (`commit_spent`). Een upload zonder kenmerk wordt opgeslagen zoals altijd. Zie "Als het antwoord op Akkoord niet aankomt". |

Van de controle bewaart de server niets tussen de twee verzoeken. Er is dus
niets op te ruimen wanneer het tabblad wordt gesloten of de tool herstart. Het
enige wat de server kort onthoudt is welke kenmerken openstaan (in het
geheugen, zie verderop).

De vingerafdruk (`ui/upload_check.py`) is de sha256 van alles wat bepaalt wat
er wordt opgeslagen en hoe het gelezen wordt:

- van elk bestand de naam en de sha256 van de inhoud;
- het gekozen blad;
- planningsmaand, horizon, de maand die elke planningsmaand leest en de
  maandtotalen;
- wat de lezer van de forecast vond en wat niet gepland wordt;
- elke laadwaarschuwing en elke weigering;
- welke instanties een bestand lezen dat wordt vervangen;
- de inhoud van de masterdata en de instellingen waarmee gelezen is.

Niet in de vingerafdruk: wat alleen een naam of een nummer is, zoals de naam
van een instantie en het versienummer van de masterdata. Dezelfde masterdata
onder een ander nummer leest hetzelfde; andere masterdata onder hetzelfde
nummer niet (een verse import begint opnieuw bij 1). De vingerafdruk is een
consistentiecontrole, geen autorisatie.

De controle rekent niets zelf uit. De perioden komen uit de planningsconfiguratie,
de maand die een planningsmaand leest uit `ForecastEngine.source_months`, en de
volumes uit wat de lezer las. Een test legt vast dat de maandtotalen van de
controle gelijk zijn aan de vraag die daarna berekend wordt.

## Het gekozen blad

De keuze reist mee in `extract_files` van de instantie, onder de sleutel
`forecast_sheet`, naast de vier bestandspaden. Die dict wordt als geheel
doorgegeven aan elke berekening en elke herbouw en als geheel opgeslagen, zodat
geen pad de keuze kan vergeten. De naam wordt letterlijk vergeleken. Staat het
gekozen blad later niet meer in het bestand, dan weigert de herbouw; er wordt
nooit stil een ander blad gelezen.

## Wat bij de instantie bewaard wordt

Een instantie heeft pas parameters nadat ze is doorgerekend. De planningsmaand,
het aantal actuals-maanden en de horizon die bij de upload zijn goedgekeurd
staan daarom in de metadata van de instantie, net als de samenvatting van de
forecast. Opent de pagina een instantie die nog niet is doorgerekend, dan vult
ze haar drie velden daaruit. Zo begint de eerste berekening in de goedgekeurde
maand, ook na een herlaad of een herstart. Wat de planner daarna zelf in de
velden typt blijft staan wanneer dezelfde instantie opnieuw wordt gekozen.

## Opslaan is alles of niets

Elke aanvaarde upload krijgt een eigen map in de uploadmap
(`upload_<datum-tijd>_<kenmerk>`). Een bestand komt dus nooit in de plaats van
een gelijknamig bestand dat een eerdere instantie leest: die rekent ook na een
herstart met haar eigen bestanden (BUGS.md N26). Dat geldt ook voor de upload
van één werkmap. Bij het verwijderen van een instantie blijven haar bestanden
staan: een gedupliceerde instantie leest dezelfde bestanden.

De instantie en het antwoord worden samengesteld voordat er een bestand
verplaatst wordt: na het opslaan kan niets meer mislukken. Mislukt het
registreren of het wegschrijven van de instantie nadat de bestanden zijn
geplaatst, dan wordt de instantie weer verwijderd, de actieve instantie
hersteld en worden de nieuwe bestanden met hun map weggehaald. Een nieuw
bestand dat niet meer te verwijderen is, wordt in de foutmelding genoemd;
geen instantie leest het.

Tussenmappen die een eerder verzoek heeft achtergelaten (een afgebroken proces)
worden bij een volgende upload opgeruimd wanneer ze ouder zijn dan een uur,
behalve een map die een oudere versie van de tool bewaarde omdat er de enige
kopie van een eerder bestand in stond. De map van een verzoek dat nog
loopt wordt nooit opgeruimd, hoe oud ze ook is: de server houdt bij welke
uploads hij op dat moment behandelt.

## Als het antwoord op Akkoord niet aankomt

Komt er geen bruikbaar antwoord op Akkoord (de verbinding valt weg, het
antwoord is onleesbaar, een serverfout), dan weet de pagina niet of de server
de upload heeft opgeslagen. "Niet opgeslagen" mag pas gezegd worden als het ook
zo blijft: het verzoek kan nog onderweg zijn, of de server kan nog bezig zijn
met het lezen van de bestanden.

Daarom verloopt een bevestiging in drie stappen:

1. **Kenmerk aanvragen.** Voor elke druk op Akkoord vraagt de pagina een
   kenmerk aan (`POST /api/upload/commit` antwoordt met `commit_id`). Krijgt ze
   er geen, dan verstuurt ze niets.
2. **Bevestigen.** De vier bestanden gaan de deur uit met dat kenmerk
   (`approved` en `commit_id`). Alleen een bevestiging onder een kenmerk dat bij
   de server openstaat kan iets opslaan; daarna is het kenmerk gebruikt.
3. **Navragen.** Is het antwoord iets anders dan "opgeslagen", dan laat de
   pagina de server definitief beslissen met
   `POST /api/upload/commit/<kenmerk>/settle`. Dat geldt ook na een weigering:
   een weigering antwoordt voor één verzoek, en een verzoek kan onderweg twee
   keer aankomen.

| Antwoord op de navraag | Betekenis | Wat de pagina doet |
|---|---|---|
| `stored: true`, `active: true` | De bevestiging heeft haar instantie aangemaakt en die is de actieve. Het antwoord van toen komt opnieuw mee (`upload`). | De pop-up sluit en de pagina toont de instantie zoals na een gewone upload, met de melding dat de bevestiging verloren ging. |
| `stored: true`, `active: false` | De instantie bestaat, maar intussen is een andere de actieve (een ander venster). | De pop-up sluit met een melding die de nieuwe instantie noemt; ze staat in de lijst. De pagina maakt haar niet zelf actief. |
| `stored: false` | Er is niets opgeslagen en dat blijft zo: het kenmerk is gesloten, en een verzoek dat het nog draagt wordt geweigerd zodra het wil opslaan. | De reden van de weigering als de server die gaf, anders "niet opgeslagen". De controle staat er nog; opnieuw Akkoord is een nieuwe bevestiging met een nieuw kenmerk. |
| geen antwoord | De uitkomst is onbekend. | Zo wordt het ook gemeld. De planningsmaand en het blad in de pop-up staan vast tot de server heeft geantwoord. |

De regels die dit sluitend maken:

- **Alleen een openstaand kenmerk slaat op.** Openstaand is: door deze server
  uitgegeven en sindsdien niet gebruikt en niet gesloten. Alles wat de server
  niet kent staat dus niet open: een verzonnen kenmerk, een kenmerk van vóór
  een herstart, een kenmerk dat door nieuwere is verdrongen (er staan er
  hoogstens 256 tegelijk open). Vergeten kan daardoor alleen weigeren, nooit
  per ongeluk doorlaten. Zo'n verzoek krijgt HTTP 409 (`commit_spent`).
- **Beslissen gebeurt onder dezelfde vergrendeling als opslaan.** Een
  bevestiging die halverwege is (haar instantie staat geregistreerd, het
  wegschrijven kan nog mislukken en teruggedraaid worden) wordt afgewacht en
  nooit gezien.
- **De navraag wijzigt verder niets.** Ze sluit het kenmerk en zegt wat er is;
  welke instantie actief is laat ze met rust.
- **Eerst navragen, dan pas verder.** Is van een eerdere bevestiging niet
  bekend wat ervan is geworden, dan vraagt Akkoord dat eerst na. Is ze
  opgeslagen, dan toont de pagina die instantie en verstuurt ze niets. Is het
  kenmerk gesloten, dan gaat de nieuwe bevestiging in dezelfde druk op de knop
  de deur uit.
- **Annuleren vraagt het ook na.** "Geannuleerd, er is niets opgeslagen"
  betekent daardoor dat er ook later niets wordt opgeslagen. Was de upload al
  opgeslagen, dan toont de pagina de instantie en zegt ze dat annuleren te laat
  kwam. Antwoordt de server niet, dan sluit de pop-up met de melding dat de
  uitkomst onbekend is.
- **Een gesloten pop-up laat niets hangen.** Is de pop-up gesloten terwijl de
  uitkomst onbekend was, dan onthoudt de pagina dat kenmerk. Vóór ze een
  volgende bevestiging verstuurt laat ze de server er eerst over beslissen: zo
  kan de eerdere upload niet alsnog naast de nieuwe worden opgeslagen. Blijkt
  hij toch opgeslagen, dan meldt de pagina dat en verstuurt ze niets tot de
  planner opnieuw Akkoord geeft. Dit geheugen leeft in de pagina: na het
  herladen of sluiten van het tabblad is het weg.
- **De pagina wacht niet eindeloos.** Op het antwoord op een upload wacht ze
  tien minuten, op een kenmerk of een navraag dertig seconden. Daarna geldt het
  als "geen antwoord". Stoppen met wachten zegt niets over wat de server met de
  bestanden deed; daarom volgt ook dan de navraag. Het teruglezen van een
  gekozen bestand (om te kunnen zeggen dat het gewijzigd of verplaatst is)
  wacht drie seconden per bestand.
- **Sneltoetsen bereiken de pagina niet zolang de controle bezig is**, ook niet
  in het moment waarin de pop-up al gesloten is en de pagina de nieuwe
  instantie overneemt.

De waarschuwingen uit het verloren antwoord neemt de pagina uit de controle die
de planner heeft goedgekeurd. De server stelt beide uit dezelfde lijst samen
(`upload_check.answer_warnings`), en een bevestiging slaat alleen op wanneer de
vingerafdruk, waar de waarschuwingen in zitten, overeenkomt.

Het kenmerk staat bij de instantie die ermee is aangemaakt (`upload_commit_id`
in de metadata); zo weet de navraag ook na een herstart nog wat een bevestiging
heeft opgeleverd. Welke kenmerken openstaan staat alleen in het geheugen.

## Niet gewijzigd

- Wat aanvaard wordt en hoe er gerekend wordt. Alle andere weigeringen van de
  forecastlezer blijven weigeringen (zie [forecast-inlezen.md](forecast-inlezen.md)).
- De upload van één werkboek: die heeft geen controle vooraf.
- Gelijknamige bestanden van een andere instantie worden nog steeds vervangen
  (BUGS.md N26). De controle maakt het zichtbaar, maar lost het niet op.

## Tests

- `tests/test_upload_check.py`: de onderdelen van de controle, de drie vormen
  van de upload, de bladkeuze tot en met herbouw, het terugdraaien, en het
  kenmerk van een bevestiging (eenmalig, en de definitieve beslissing).
- `tests/browser/test_pw_upload_check.py`: wat de pagina met de antwoorden doet,
  ook wanneer er geen antwoord komt.
- `tests/browser/test_pw_upload_check_e2e.py`: echte pagina en echte server
  samen, met een verloren antwoord en een verzoek dat te laat aankomt.
