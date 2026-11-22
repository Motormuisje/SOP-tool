# Aanpassen in de controle van de upload

Vraag van de klant (21-11-2026): in de controle van de maandupload (de
"wizard") moet de planner ook kunnen **aanpassen**, niet alleen kijken en
goedkeuren. Alle fouten rond additieven en kg/ton horen in de controle te
worden opgelost. En na de controle moet je terug kunnen om te kijken: een knop
**Controle openen** bij de instantie.

Besluiten van de klant bij deze vraag:

- volumes mogen per cel worden overschreven, met een reden;
- een koppeling van een onbekende forecastcode aan een bestaand materiaal wordt
  onthouden als masterdata van de site;
- de functie komt in de hoofdtool én in Winterswijk en Ankerkade.

## Uitgangspunten

1. **Het bestand blijft zoals het is.** Elk bestand staat ongewijzigd in de
   eigen map van de upload. Een aanpassing is een expliciete instructie
   bovenop het bestand, nooit een gewijzigde kopie.
2. **Eén lezing, altijd dezelfde.** Hetzelfde bestand met dezelfde aanpassingen
   wordt bij de controle, bij Akkoord, bij elke herberekening en na een
   herstart op precies dezelfde manier gelezen. De aanpassingen reizen daarom
   mee met de bestandspaden van de instantie (`extract_files`, zoals het
   gekozen blad), en zitten in de vingerafdruk van de controle.
3. **De tool kiest nog steeds nooit.** Waar de lezer twee lezingen ziet,
   weigert hij zoals nu. De planner kiest; zijn keuze is een aanpassing.
4. **Elke aanpassing heeft een naam, een tijd en (voor een getal) een reden.**
   Ze staat zichtbaar op het blad in de controle, in de lijst van aanpassingen,
   bij de instantie en in de export.
5. **Wat niet past, wordt geweigerd, niet genegeerd.** Een aanpassing die naar
   een rij, kolom of cel wijst die er niet is, of die met een andere botst,
   geeft een weigering die de aanpassing noemt.
6. **Ongedaan maken kan altijd** zolang er geen Akkoord is; daarna via
   *Controle openen*.

## De aanpassingen

Eén lijst van bewerkingen per forecastbestand, in volgorde toegepast. Een
latere bewerking op hetzelfde doel vervangt de eerdere.

| Soort | Doel | Waarde | Lost op |
|---|---|---|---|
| `header_row` | — | Excel-rij van de kopregel | geen of meer dan één kopregel, tabel boven de kopregel |
| `material_column` | — | kolom | geen, lege of meer dan één materiaalkolom |
| `last_row` | — | laatste Excel-rij van de tabel | tweede tabel of notities onder de tabel |
| `column_month` | kolom | `JJJJ-MM`, of leeg = kolom niet lezen | maandkop niet herkend, tikfout in een maand, dubbele maand |
| `ignore_row` | Excel-rij | — | regel van een andere plant, verborgen regel, dubbele regel, regel die niet meetelt |
| `read_row` | Excel-rij | materiaalnummer | regel zonder materiaal, totaalregel die een materiaal is, verkeerd afgesplitste code |
| `combine` | materiaalnummer | `som` | hetzelfde materiaal op meer regels (bijv. per klant) |
| `cell` | Excel-rij, kolom | getal of leeg, + reden | tekst of fout in een volumecel, formule zonder uitkomst, fout getal |

Elke bewerking draagt `by` (naam), `at` (tijd) en, verplicht bij `cell`, een
`reason`. De lijst draagt de sha256 van het bestand waarop ze slaat.

Koppelingen van codes zijn geen bewerking van het bestand maar masterdata: de
tabel **Materiaalkoppelingen** (`material_aliases`: forecastcode → materiaal,
met omschrijving, naam en tijd). De lader past ze toe na het lezen, vóór de
masterdata bepaalt wat gepland wordt.

## Faalmodi van de forecast en hun oplossing

### De lezer weigert of moet kiezen

| Nr | Faalmodus | Nu | In de controle |
|---|---|---|---|
| FA-01 | Geen kopregel met maanden op enig blad | Weigering | De bladen staan er zonder lezing. Klik de kopregel (`header_row`) en geef per volumekolom de maand (`column_month`) en de materiaalkolom (`material_column`). |
| FA-02 | `Blad1` heeft inhoud maar geen maanden, een ander blad wel | Weigering met hint | *Lees dit blad als forecast* (bestaat), of FA-01 op `Blad1`. |
| FA-03 | Meer bladen met een tabel, geen heet `Blad1` | Keuze van het blad | Bestaat. |
| FA-04 | Meer dan één tabel op een blad | Weigering | Klik de kopregel van de juiste tabel; *Tabel stopt hier* zet `last_row`. |
| FA-05 | Onder de tabel een rij met andere maandkoppen | Blokkerend | *Tabel stopt hier* boven die rij (`last_row`). |
| FA-06 | Boven de gemarkeerde kopregel nog een tabel | Blokkerend | Bevestig de kopregel (`header_row`) of kies de andere. |
| FA-07 | Geen, een lege of meer dan één materiaalkolom | Weigering | Klik de materiaalkolom (`material_column`). |
| FA-08 | Code verkeerd afgesplitst (geen ` - `, spaties in de code, voorloopnullen weg) | Materiaal onbekend, niet gepland | Per regel de code geven (`read_row`), of een koppeling (FA-25). |
| FA-09 | Maandkop in een andere notatie (`okt-26`, `10/2026`, `202610`) | Waarschuwing: kolom met getallen niet als maand herkend | Kolom → maand (`column_month`). |
| FA-10 | Dezelfde maand twee keer als kolom | Laatste kolom met een getal telt, waarschuwing | De andere kolom *niet lezen* (`column_month` leeg). |
| FA-11 | Maanden niet oplopend of met een gat (tikfout in het jaar) | Waarschuwing | De kolom de juiste maand geven. |
| FA-12 | Totaalregel die een materiaal is | Overgeslagen, waarschuwing | *Lees als materiaal* (`read_row`). |
| FA-13 | Regel met volumes zonder materiaal | Niet gelezen, waarschuwing | *Lees als materiaal …* (`read_row`), of bewust laten. |
| FA-14 | Hetzelfde materiaal op meer regels met andere volumes | Blokkerend | *Optellen* (`combine`) of *Gebruik deze regel* (de andere `ignore_row`). |
| FA-15 | Hetzelfde materiaal met dezelfde volumes | Eén regel telt, waarschuwing | Zelfde keuze als FA-14; standaard één regel. |
| FA-16 | Regels van meer dan één plant | Alles ingelezen, waarschuwing | *Alleen plant …*: de regels van de andere plant(en) `ignore_row`. |
| FA-17 | Verborgen of weggefilterde regels of kolommen | Ingelezen, waarschuwing | *Verborgen regels niet meetellen* (`ignore_row`), per kolom *niet lezen*. |
| FA-18 | Notities of berekeningen onder de tabel | Wees- of totaalregels | *Tabel stopt hier* (`last_row`). |

### Cellen

| Nr | Faalmodus | Nu | In de controle |
|---|---|---|---|
| FA-19 | Tekst in een volumecel (`1.234,5`, `12 t`) | Als leeg gelezen, waarschuwing | *Waarde aanpassen* (`cell`); de controle stelt de gelezen waarde voor (`1234,5`). |
| FA-20 | Excel-fout (`#REF!`, `#N/A`) | Als leeg gelezen | *Waarde aanpassen*, of bewust leeg (`cell` leeg, met reden). |
| FA-21 | Formule zonder opgeslagen uitkomst | Als leeg gelezen | Opnieuw opslaan in Excel, of *Waarde aanpassen*. |
| FA-22 | Negatief volume | Ingelezen, waarschuwing | Laten of *Waarde aanpassen*. |
| FA-23 | Een fout getal (tikfout, factor 1.000, verschoven maand) | Niet te zien | **Vergelijking met de vorige upload** (grootste sprongen per materiaal en maand), en *Waarde aanpassen*. |
| FA-24 | Het hele bestand in een andere eenheid | Niet te zien | Vergelijking met de vorige upload toont het totaal ×1.000; herstel in de bron. |

### Masterdata

| Nr | Faalmodus | Nu | In de controle |
|---|---|---|---|
| FA-25 | Code onbekend in de masterdata (oude code, tikfout) | Niet gepland, in de lijst | *Koppel aan materiaal …* (onthouden als masterdata), of *+ masterdata* (bestaat). |
| FA-26 | Inactief materiaal met volume | Niet gepland | *Activeren* (masterdata), of laten. |
| FA-27 | Geen enkel materiaal bekend (bestand van een andere site?) | Weigering | Koppelingen, of een ander bestand. |
| FA-28 | Na een koppeling staat een materiaal twee keer | — | Zoals FA-14: optellen of kiezen. |

### Plan

| Nr | Faalmodus | Nu | In de controle |
|---|---|---|---|
| FA-29 | Planningsmaanden zonder kolom | Afvinken | Blijft afvinken; verwijzing naar *Forecast standaardvolumes*. |
| FA-30 | Planningsmaand van de instantie die open stond | Oorsprong getoond, aanpasbaar | Bestaat. |
| FA-31 | Bestand van een andere cyclus | Bereik getoond | Plus de vergelijking met de vorige upload. |

## Eenheden en additieven in de controle

Nu: de eenhedencontrole (`modules/uom_guard.py`) stelt per verdachte component
één factor voor (kg → ton, ×0,001). In de controle: *Omrekenen* of *Klopt zo*.
Recepten met een onwaarschijnlijke massabalans staan alleen in het overzicht na
de upload. Een factor geldt per component, voor de hele installatie.

| Nr | Faalmodus | Nu | In de controle |
|---|---|---|---|
| UE-01 | Additief in kg in een recept in ton, duidelijk te groot | Verdacht; ×0,001 of laten | Keuze van de eenheid: kg → ton (÷1.000), g → ton (÷1.000.000), liter water → ton (÷1.000), **eigen deler** (÷ n), of laten. |
| UE-02 | Verpakte component, bijv. Omnivaat in IBC van 1.200 kg | Alleen ÷1.000 mogelijk | Eigen deler ÷1.200, met omschrijving ("IBC van 1.200 kg"). |
| UE-03 | Proceswater in liter | ÷1.000 als kg → ton | Eigen keuze *liter water → ton*, zelfde factor, juiste omschrijving. |
| UE-04 | Additief in kg, te klein om de massabalans te verstoren | Niet gevonden | Op de BOM-tab bij elke component *Eenheid aanpassen …*. |
| UE-05 | Recept met een onwaarschijnlijke massabalans (1,5–2×) zonder aanwijsbare component | Alleen na de upload, in het overzicht | In de controle, met de receptregels en per component *Eenheid aanpassen …*. |
| UE-06 | Eenheidskolom zegt KG én er is een factor | Gemarkeerd `dubbel omgerekend?` | Waarschuwing met *Beslissing intrekken*. |
| UE-07 | Een eerdere beslissing was fout | Alleen in het overzicht | In de controle zichtbaar (factor, naam, datum) en in te trekken. |
| UE-08 | Antwoord op een beslissing kwijt | Onzeker gemeld (N49) | Bestaat. |
| UE-09 | Ongeldige factor (0, negatief, NaN, 1) | Stil overgeslagen terwijl de server "bewaard" zegt | Geweigerd met een melding. |
| UE-10 | Dezelfde component in kg in het ene recept en in ton in het andere | Eén factor voor beide: één recept fout | Waarschuwing met de recepten; herstel in SAP aanbevolen. |
| UE-11 | Na de upload staat er nog een balk *Eenheidsverdenking* | Eigen dialoog | De balk opent de controle van de instantie. |

## Terugkijken: Controle openen

Bij elke instantie die met een controle is aangemaakt staat de knop **Controle
openen**. Die toont de controle opnieuw, gelezen uit de bestanden van de
instantie (haar eigen uploadmap), met haar aanpassingen en planningsmaand.

- Er wordt niets opgeslagen door te kijken.
- Aanpassen kan ook hier. **Toepassen op deze instantie** schrijft de nieuwe
  aanpassingen bij de instantie en rekent haar opnieuw door; de
  planbewerkingen worden opnieuw toegepast, en een bewerking die niet meer
  past wordt gemeld.
- Een instantie uit een volledig werkboek (Single File) heeft geen controle; de
  knop zegt dat.
- Ontbreekt een bestand van de instantie, dan zegt de controle welk.

## Faalmodi van de aanpassingen zelf

| Nr | Faalmodus | Oplossing |
|---|---|---|
| FP-01 | Aanpassing wijst naar een rij, kolom of cel die er niet is | Weigering die de aanpassing noemt. |
| FP-02 | Aanpassingen van een ander bestand (sha256 anders) | Niet toegepast; weigering. |
| FP-03 | Tegenstrijdige aanpassingen (cel in een genegeerde regel, kopregel genegeerd) | Weigering per aanpassing; de pagina biedt ze niet aan. |
| FP-04 | Herstart of herbouw | Aanpassingen in `extract_files`; test: live = herstart. |
| FP-05 | Gedupliceerde instantie, scenario | `extract_files` gaat als geheel mee. |
| FP-06 | Akkoord terwijl een ander venster iets wijzigde | Aanpassingen in de vingerafdruk: 409 met de nieuwe controle. |
| FP-07 | Ongeldige of te grote aanpassingen in het verzoek | Server valideert soort, doel, waarde, aantal; weigert. |
| FP-08 | Wie en waarom | Naam, tijd en reden per aanpassing; zichtbaar in controle, instantie en export. |
| FP-09 | Ongedaan maken | Per aanpassing, vóór Akkoord; daarna via Controle openen. |
| FP-10 | Volgende maand | Celcorrecties gaan niet mee (ze horen bij dat bestand); koppelingen wel (masterdata). |
| FP-11 | Toepassen op een instantie met planbewerkingen | Herbouw met herhaling van de bewerkingen; niet-passende gemeld. |
| FP-12 | Bestand van de instantie ontbreekt | Controle openen zegt welk; niets gewijzigd. |

## Hoe het werkt

### In de controle

- Een klik op een **rijnummer** opent: *Dit is de kopregel*, *De tabel stopt na
  deze rij*, *Telt niet mee* / *Telt weer mee*, *Lees als materiaal …*, en bij
  een materiaal dat op meer regels staat *Optellen* of *Alleen deze regel telt*.
- Een klik op een **kolomletter** opent: *Dit is de materiaalkolom*, *Deze kolom
  is de maand …*, *Deze kolom niet lezen*.
- Een klik op een **volumecel** van een materiaalregel opent: waarde (Nederlandse
  notatie, `1.234,5`) en een verplichte reden; *Opslaan*, *Leeg laten*,
  *Ongedaan*.
- Boven het blad staat de lijst **Aanpassingen** met naam, tijd en reden, met
  *Ongedaan* per regel en *Alle aanpassingen ongedaan*. Op het blad staat een
  aangepaste cel paars omrand met `waarde in het bestand → aangepaste waarde`.
- Elke aanpassing doet de controle opnieuw (de server leest het bestand met de
  aanpassingen); Akkoord bewaart wat de controle toont.
- De naam wordt één keer gevraagd en onthouden, zoals bij opmerkingen. De app
  heeft geen login: de naam is wat de planner invult.

### Eenheden

- Per verdachte component: *Omrekenen (kg naar ton)*, *Andere eenheid…* en
  *Klopt zo*. *Andere eenheid…* biedt kg → ton, gram → ton, liter water → ton
  en een eigen deler (een IBC van 1.200 kg: ÷ 1.200), met een omschrijving.
- Een component die ook in recepten staat waar hij klopt, krijgt die recepten
  erbij genoemd (UE-10).
- Onder *Eenheden in de BOM*: de beslissingen voor de componenten van deze BOM
  (factor, omschrijving, wie, wanneer) met *Intrekken*; de recepten met een
  onwaarschijnlijke massabalans met hun componenten en per component
  *Eenheid…*; en een veld om de eenheid van elke andere component te zetten.
  Een klik op een regel van de BOM-tab opent de eenheid van haar component.
- De route weigert een reeks beslissingen met een fout als geheel
  (`saved: false`) en noemt elke fout.

### Controle openen

- De knop **Controle openen** staat in de balk van de instantie (en in de balk
  *Eenheidsverdenking*). `POST /api/upload/review` leest de controle opnieuw uit
  de eigen bestanden van de instantie; `POST /api/upload/review/sheet` geeft de
  cellen van haar BOM, routing of stock voor de tabs.
- In deze controle staan planningsmaand en blad vast. **Toepassen op deze
  instantie** (`POST /api/upload/review/apply`) kan pas als er iets gewijzigd
  is; het antwoord noemt de planbewerkingen die niet meer pasten.
- 409 wanneer de instantie intussen gewijzigd is (ander venster) of de controle
  niet meer de goedgekeurde is; bij een fout na het bouwen van de nieuwe engine
  is de instantie weer zoals ze was.

## Stand

| Fase | Wat | Stand |
|---|---|---|
| 1 | Lezer en opslag: aanpassingen in `forecast_table`, de lader, de controle, de vingerafdruk, `extract_files` | Gebouwd, getest (ook live = herstart) |
| 2 | De controle: aanpassen op het blad, lijst met ongedaan maken | Gebouwd |
| 3 | Materiaalkoppelingen als masterdata | Nog niet: per upload kan *Lees als materiaal* een code geven |
| 4 | Eenheden: eigen factor, elke component, massabalans, intrekken | Gebouwd |
| 5 | Controle openen en toepassen op een bestaande instantie | Gebouwd |
| 6 | Vergelijking met de vorige upload (FA-23, FA-24, FA-31) | Nog niet |
| 7 | Sites, handleiding, testchecklist | Volgt |

## Tests

- `tests/test_forecast_adjustments.py`: validatie, elke faalmodus van de lezer,
  weigeringen, van de controle tot de herbouw na een herstart.
- `tests/test_uom_in_check.py` en `tests/test_routes_config.py`: eigen factor,
  notities, weigeren wat niet kan, wat de controle toont.
- `tests/test_upload_review.py`: controle openen, toepassen, alles of niets,
  ander venster, ontbrekend bestand, gedupliceerde instantie.
- `tests/browser/test_pw_wizard_aanpassen.py`: de knoppen van de pagina met een
  echte server.
- `tests/test_wizard_randgevallen.py`: elke tak die de dekking niet haalde en
  elk mutatiegat in de nieuwe code.
- `tests/test_wizard_fuzz.py`: een onafhankelijk orakel (volumes, aantal
  gelezen regels per materiaal, blokkades) op 400 willekeurige tabellen,
  crashfuzz (alles eindig en binnen 10^15) en verminkte verzoeken.
- `tests/test_wizard_metamorfisch.py`, `tests/test_wizard_stress.py`,
  `tests/test_wizard_toestanden.py`: invarianten bij verschuiven en
  herschikken, gelijktijdige verzoeken, willekeurige reeksen van stappen van
  een planner tegen een model.
- `tests/test_wizard_excel_corpus.py`: echte xlsx-bestanden (samengevoegde,
  verborgen en formulecellen, datums, 3.000 regels).
- `tests/test_wizard_testgaten.py` en `tests/test_wizard_integratie.py`: de
  scenario's van de testgatenreview (vierde ronde hieronder).
- `tests/test_eenheden_randgevallen.py`: de grenzen van de eenhedencontrole en
  de opslag.
- `tests/test_rekenkern_invarianten.py`: voorraadbalans en totale vraag =
  forecast + afgeleide vraag in elke cel, ook na willekeurige bewerkingen.
- `tests/browser/test_pw_wizard_js.py` en
  `tests/browser/test_pw_wizard_transport.py`: de hulpfuncties van de pagina,
  en de pagina als het netwerk niet meewerkt.

## Review van 21-11-2026 (tweede model, hoogste denkniveau)

Hersteld, elk met een test die op de oude code faalt:

| Bevinding | Herstel |
|---|---|
| Een regel met `read_row` onder de kopregel van een tweede tabel kreeg de maanden van de eerste | Zo'n regel telt als regel van die tweede tabel: blokkerend |
| *Telt niet mee* op de kopregel van een tweede tabel wiste haar grens | Een genegeerde kopregel blijft het einde van de tabel aangeven |
| Een gekozen kopregel onder een `@`-anker verbreedde de tabel naar kolom A | De linkergrens van het anker blijft |
| Een cel links van een latere kolom met dezelfde maand werd als aangepast getoond maar telde niet | Geweigerd, met de kolom die wel telt |
| `last_row` voorbij het blad, `combine` zonder dubbele regels, een maand of materiaalkolom op een lege kolom | Geweigerd |
| `read_row` op een lege regel verdween stil | Geweigerd |
| Een ontbrekende `month` of `value` gold als 'leeg' | Verplicht veld |
| De versie van de leesregels zat niet in de vingerafdruk | `READER_VERSION` in de vingerafdruk |
| De server aanvaardde een bevestiging met een open eenheidsvraag (alleen de pagina hield ze tegen) | De controle weigert tot over elke component beslist is |
| Een recept met alleen regels in ton werd niet op massabalans gecontroleerd | Elk recept wordt beoordeeld |

Open, als besluit voor de klant en Apex:

- **Vastgepinde afhankelijkheden per instantie.** Eenheidsbeslissingen (en straks
  koppelingen) gelden nu voor de hele installatie: een nieuwe beslissing
  verandert bij de volgende herberekening ook de cijfers van oudere instanties.
  Alternatief: elke instantie bewaart de stand waarmee ze is goedgekeurd en
  neemt een nieuwere pas over na *Toepassen*.
- **Eenheden met dimensie.** ÷1.200 voor een IBC geeft een aantal IBC's, geen
  ton; de massabalans en voorraad- of prijseenheid moeten daarop passen. En een
  uitzondering per recept wanneer dezelfde component in het ene recept in kg en
  in het andere in ton staat (nu: waarschuwing).
- **Volledige auditgeschiedenis.** Nu wordt de geldende stand bewaard met wie,
  wanneer en waarom; een overschreven aanpassing verdwijnt. Alternatief: elke
  bewerking blijft bewaard.
- **Strenger bij dubbelzinnigheid.** Identieke dubbele regels (twee klanten met
  hetzelfde volume), dubbele maandkolommen, cellen zonder getal en tekst als
  `1.234` blokkeren een nieuwe upload in plaats van een waarschuwing te geven.
  De echte bestanden van september 2026 hebben geen van deze gevallen. (Wat de
  planner zelf typt in de controle: zie de vierde ronde, de pagina vraagt
  bevestiging.)
- **Duurzame commit en herstel na een crash** bij *Toepassen*, en een
  bewerking die een gewijzigde forecast overschrijft melden (planbewerkingen
  zijn absolute waarden).

### Tweede ronde: review van de implementatie

| Bevinding | Herstel |
|---|---|
| De kopregel van een tweede tabel kon zelf als materiaal worden aangewezen, en dan verdween haar grens | Een kopregel kan geen materiaal zijn: geweigerd |
| Twee keer *Toepassen* vanuit één geopende controle kon allebei slagen | Statuscontrole, controle, vingerafdruk en opslag in één kritieke sectie; de status omvat ook parameters, planbewerkingen en overrides; een eenheidsbeslissing tijdens het toepassen geeft 409 |
| Het herstel na een fout was ondiep: een bewerking die tijdens het herhalen werd gewijzigd, bleef gewijzigd | Diepe kopie van de instantie vóór er iets gebouwd wordt; de nieuwe engine wordt uit kopieën gebouwd |
| *Alleen deze regel telt* gooide het materiaal weg dat de planner die regel had gegeven | De gekozen regel houdt al haar aanpassingen; de andere regels verliezen de hunne |
| In de controle van een instantie kon via een ander blad het blad wisselen | Pagina en server weigeren aanpassingen op een ander blad dan dat van de instantie |
| *Niet lezen* op een kolom buiten het bestand, of een kolom die alleen door een eigen cel gevuld leek | Geweigerd; kolommen worden beoordeeld op het bestand zoals het is |
| Een bestand zonder materiaalnummers kon niet vanuit de pagina worden hersteld | *Lees als materiaal* en celcorrectie ook zonder lezing; een kolom met de titel van de materiaalkolom wordt die kolom zodra de planner de regels een materiaal geeft |
| Recepten waar de component een eigen massa-eenheid heeft, ontbraken bij 'staat ook in' | Meegenomen; ook de componenten van een recept met alleen tonnen |
| Een aanpassing zonder naam of tijd werd aanvaard | Naam en tijd verplicht |
| Een verzoek van de controle van een instantie kon eindeloos wachten | 30 seconden voor een vraag, 10 minuten voor openen, controleren en toepassen |

### Derde ronde: controle van de herstellingen

| Bevinding | Herstel |
|---|---|
| D1: celcorrecties konden de maandkoppen van een kopregel in getallen veranderen, waarna de rij toch als materiaal kon worden aangewezen | Of een rij een kopregel is, wordt beoordeeld op het bestand zelf, niet op de gecorrigeerde cellen |
| D2: een eenheidsbeslissing kon halverwege een *Toepassen* worden bewaard | Beslissingen worden bewaard onder hetzelfde slot als *Toepassen*; ze wachten tot het toepassen klaar is |
| D3: als het blad van de instantie niet vast te stellen was, viel de bladbeperking weg | Dan zijn aanpassingen in die controle niet mogelijk; de controle zegt waarom |
| D4: aanpassingen zonder tijd uit een eerdere versie zouden niet meer laden | Niet van toepassing: de functie heeft deze tak nooit verlaten en geen enkele datamap bevat opgeslagen aanpassingen (nagegaan op 21-11-2026) |
| D5: een antwoord waarvan de kop wel maar de inhoud niet op tijd kwam, gold als geslaagd | Geldt als geen antwoord; *Toepassen* meldt dan dat de uitkomst onzeker is |

### Vierde ronde: testgatenreview en testcampagne (21-11-2026, avond)

Een tweede model las alle tests en noemde wat ze níet bewijzen; daarnaast
mutatietests, een onafhankelijk orakel en integratietests die de getallen
nagaan in plaats van de opgeslagen gegevens. Gevonden en hersteld, elk met een
test die op de oude code faalt:

| Bevinding | Herstel |
|---|---|
| Alleen celcorrecties (zonder *Lees als materiaal*) in de kopregel van een tweede tabel maakten van die kopregel een materiaalregel; de tabel eronder werd met de maanden van de eerste gelezen (april werd januari) en de blokkade verdween | Of een rij een kopregel is, wordt bij elke rij op het bestand beoordeeld; een cel in een kopregel wordt geweigerd |
| Een materiaalkolom links van een `@`-anker las codes die bij geen regel van de tabel horen | Geweigerd |
| Een maand in andere cijfers (`２０２６-０１`) werd als maand aanvaard en bewaard zoals getypt: een maand die het plan niet kent | Alleen de cijfers 0–9, in de aanpassing en in de kop van het bestand |
| Twee eindige volumes konden samen oneindig worden; een geheel getal van 400 cijfers of duizenden geneste haken gaf een crash in plaats van een weigering | Een volume boven 10^15 (ook als som) blokkeert; een aangepaste waarde moet ertussen liggen; geneste haken en grote getallen geven een weigering, ook op de controle- en eenhedenroutes (4xx in plaats van een serverfout) |
| Een herstelde cel telde niet mee bij het zoeken van een kopregel zonder markering: het herstel werkte daar niet | De kopregel wordt beoordeeld met de antwoorden over de rijen en cellen eronder |
| Een planbewerking die binnenkwam terwijl *Berekenen* of *Toepassen* een nieuwe engine bouwde, stond alleen in de oude engine; mislukte de herbouw, dan ging ze verloren terwijl het antwoord 200 was | Elke bewerking (cel, waarde, ongedaan maken, bulk, import, reset, machineparameters) wacht op een lopende herbouw en past toe op de engine die geldt |
| *Alleen deze regel telt* na *Optellen* liet het optellen staan; met één regel over weigerde de lezer dat | Het optellen van dat materiaal vervalt mee |
| Een opgetelde regel stond als lege regel in de controle | Eigen rol: *opgeteld bij rij N*, met het materiaal; cellen erin blijven aanpasbaar |
| Een cel die ongewijzigd werd opgeslagen, werd afgerond op zes decimalen | Houdt het exacte getal |
| `1.234` is in het Nederlands 1234 en in het Engels 1,234 (`1,234` andersom): een factor 1.000, ook als deler van een eenheid | De pagina zegt eerst hoe ze het getal leest; nogmaals opslaan bevestigt |

Buiten de wizard, gevonden door de voorraadbalans-invariant op het
Winterswijk-werkboek (22-11): na een planbewerking werd een component met twee
ouders één keer herberekend, op het eerste pad. Zijn voorraad en inkoopplan
hoorden dan bij de vraag van de eerste ouder alleen (mangaanerts 150000535:
19,8 t verschil). De cascade herberekent zo'n component nu na elke ouder
(`ui/cascade.cascade_descendants`, `tests/test_cascade_volgorde.py`). Het
Maastricht-werkboek heeft zo'n component niet onder één forecastmateriaal.

Nagegaan zonder fout, met test: een eenheidsfactor komt precies één keer in de
afgeleide vraag (berekenen, opnieuw, herstart, toepassen) en verdwijnt weer na
intrekken; *Toepassen* herhaalt de echte planbewerkingen en noemt precies de
bewerking die niet meer past; de controle en het toepassen lezen de eigen
bestanden van de instantie, ook als een andere instantie met dezelfde
bestandsnamen actief is; mislukte opslag herstelt de hele instantie; een crash
tussen het schrijven en het vervangen van de opslag laat één volledige versie;
een nieuwe upload erft geen aanpassingen; een duplicaat via de echte route
houdt de zijne; het bestand is byte-gelijk na elke stap; teksten van de
planner blijven tekst; een antwoord dat na een geslaagde toepassing verloren
gaat, wordt als onzeker gemeld en opnieuw proberen overschrijft niets; zolang
een antwoord uitstaat, kan de controle niet gesloten of gewijzigd worden.

Mutatietests (eigen motor, één fout per keer): de overlevers in de lezer, de
aanpassingen, de routes, de eenhedencontrole en de opslag zijn gedekt of
equivalent (een `return None` die al `None` gaf, opvulling van een melding,
een onbereikbare verdedigende weigering, de volgorde van een woordenboek).

Erbij als besluit voor de klant en Apex:

- **Standaardforecast en een expres ingevulde 0.** *Forecast standaardvolumes*
  in de stand *aanvullen* vult elke maand met 0 of minder, ook een 0 die de
  planner in de controle typte (en een 0 in het bestand). Vastgelegd in een
  test; een andere regel is een keuze.
- **Planbewerkingen boven een gecorrigeerde cel.** Een bewerking is een absolute
  waarde en blijft staan als de bron eronder verandert; vastgelegd in een
  test. Melden is een keuze (al open).
