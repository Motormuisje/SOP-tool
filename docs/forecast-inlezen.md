# Forecast inlezen

Het forecastbestand van de maandupload (vier extracts) wordt met de hand
samengesteld. De indeling verschuift daardoor: een blad krijgt een andere naam,
de kopregel zakt een rij, een kolom krijgt een andere titel. De tool zoekt de
tabel daarom op aan de hand van de inhoud (`modules/forecast_table.py`).

Drie regels gelden altijd:

- Wat leesbaar is wordt gelezen, en alles wat daarbij opvalt wordt gemeld.
- De tool kiest nooit tussen twee mogelijke lezingen. Is er meer dan één
  kandidaat voor het blad, de tabel of de materiaalkolom, dan weigert hij het
  bestand met een melding die zegt wat er gevonden is.
- Hetzelfde bestand wordt altijd op dezelfde manier gelezen, wat er ook in de
  masterdata staat. De masterdata bepaalt pas daarna wat gepland wordt.

## Wat het bestand moet bevatten

| Onderdeel | Regel |
|---|---|
| Blad | Het blad `Blad1` is de forecast wanneer er een tabel op staat. Ontbreekt `Blad1` of is het leeg, dan wordt het enige andere blad met een forecasttabel gelezen. Zijn er meer, dan kiest de planner het blad in de controle van de upload ([upload-controle.md](upload-controle.md)). |
| Kopregel | Een rij met maanden. Hij mag op elke rij staan. Een `@`-anker boven de kopregel blijft werken: de rij eronder is dan de kopregel en de kolommen links van het anker tellen niet mee. |
| Maanden | `2025/M10` (ook `2025/M2`, `2025/10`, `2025-10`) of een echte datumcel. |
| Materiaalkolom | De kolom `Product Number Name`. Zonder die kop: een kolom met een bekende andere titel (`Material name`, `Material`, `Materiaal`, `Product`, `Artikel` en varianten). Heeft geen enkele kolom zo'n titel, dan de kolom waarvan de cellen `<materiaalnummer> - <naam>` bevatten. Twee materiaalkolommen naast elkaar mogen, zolang ze per regel hetzelfde materiaal noemen; de kolom die elke regel benoemt wordt gelezen. |
| Materiaalnummer | Alles vóór het eerste streepje met een spatie aan beide kanten. `SKR#SKR_TSG06300-0025PS_0202 - ATH SG63` geeft `SKR#SKR_TSG06300-0025PS_0202`. |
| Volumes | Getallen. Een lege cel is geen forecast; een 0 is een forecast van nul. |

Totaalregels worden overgeslagen: een regel met `Totaal`, `Eindtotaal` of een
vergelijkbaar woord, en een regel met volumes maar zonder enige tekst onder de
laatste materiaalregel.

## Wat de tool weigert

Altijd, ook bij herberekenen en na een herstart:

- geen kopregel met maanden op enig blad;
- maanden gevonden, maar geen materiaalkolom, een lege materiaalkolom of geen enkel volume;
- `Blad1` heeft inhoud maar geen maanden (een ander blad wordt dan niet stilzwijgend gelezen);
- meer dan één tabel of materiaalkolom komt in aanmerking;
- meer dan één blad komt in aanmerking en de planner heeft er geen gekozen.

Alleen bij een nieuwe upload (een instantie die al bestaat blijft werken zoals
ze deed, met een waarschuwing):

- hetzelfde materiaal staat op meer dan één regel met verschillende volumes (BUGS.md M7);
- onder de tabel staat opnieuw een rij met maandkoppen die geen herhaling van de kopregel is;
  ook een rij met de titel van de materiaalkolom (`Product Number Name`, `Material name`, ...)
  telt als kopregel, met hoeveel maanden ook;
- boven de kopregel die de vorige lezer koos (`Plant Name`, `Product Number Name`) staat nog
  een tabel met materialen en volumes;
- geen enkel materiaal uit het bestand is bekend en actief in de masterdata met een volume.

De oplossing staat telkens in de melding. Twee vaste uitwegen: geef het juiste
blad de naam `Blad1` en de juiste kolom de kop `Product Number Name`.

Een geweigerde upload laat niets achter: de vier bestanden worden pas in een
eigen map in de uploadmap gezet als de set is aanvaard, en dan alle vier of geen enkel.

## Wat de tool meldt

Vóór de upload wordt opgeslagen toont de controle wat er gelezen is ([upload-controle.md](upload-controle.md)). Na de upload staat in de bestandsbalk en in het log wat er gelezen is:
aantal materialen, aantal maanden met begin en einde, de som van alle volumes,
het blad en de kolom, en hoeveel materialen niet gepland worden (niet in de
masterdata of inactief) met hun volume. De som is bedoeld om naast het eigen
totaal in Excel te leggen.

Waarschuwingen (bij de upload en daarna in de balk 'Bij het inlezen'):

- cellen die geen getal bevatten (tekst zoals `1.234,5`, een Excel-fout zoals `#REF!` of `#N/A`, een formule zonder opgeslagen uitkomst): als leeg gelezen;
- negatieve volumes;
- een maand die twee keer als kolom voorkomt, maanden die niet oplopen, ontbrekende maanden;
- een kolom met getallen naast de maanden die niet als maand herkend is;
- een regel met volumes maar zonder materiaalnummer die geen totaalregel is;
- hetzelfde materiaal op meer dan één regel;
- een regel die als totaalregel is overgeslagen terwijl haar naam ook een materiaalnummer in de masterdata is;
- materiaalregels in verborgen of weggefilterde rijen, verborgen maandkolommen, een verborgen blad;
- regels van meer dan één plant;
- bij het berekenen: planningsmaanden waarvoor het bestand geen kolom heeft (die maanden rekenen met forecast 0).

Tekst zoals `n/a` of `NA` in een volumecel geldt als leeg, zonder melding.

## Niet gewijzigd

- De cijfers van een bestand in de oude indeling. De vorige lezer staat als
  referentie in `tests/test_forecast_table.py`; de klantbestanden van februari
  en april 2026 geven exact hetzelfde resultaat.
- Bewust anders dan de vorige lezer: `inf` en WAAR/ONWAAR zijn geen getallen
  meer, en een regel met alleen een totaalwoord als naam wordt overgeslagen.
- Het inlezen van de forecast uit één werkboek (blad `Forecast sheet`, kolom
  `Material number`). Die lezer meldt nu wel waarom hij niets las (BUGS.md N27).
