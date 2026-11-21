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

## Fasering

1. Lezer en opslag: aanpassingen in `forecast_table`, de lader, de controle,
   de vingerafdruk, `extract_files`; tests inclusief live = herstart.
2. De controle: aanpassen op het blad (rij, kolom, cel), lijst met ongedaan maken.
3. Materiaalkoppelingen als masterdata, en koppelen vanuit de controle.
4. Eenheden: eigen factor, elke component, massabalans en intrekken in de controle.
5. Controle openen en toepassen op een bestaande instantie.
6. Vergelijking met de vorige upload.
7. Sites, documentatie, handleiding, testchecklist.
