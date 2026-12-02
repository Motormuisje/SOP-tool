# Omsteltijden per overgang

Een machine heeft één omsteltijd: zoveel uur per wissel, welke producten er ook
wisselen. Waar dat te grof is, legt de planner per machine een eigen tijd vast
van het ene product naar het andere.

Gebouwd op 24 november 2026 voor de hoofduitgave (Maastricht). Sinds
1 december 2026 hebben de site-uitgaven (Winterswijk, Ankerkade) hetzelfde
programma, dus ook machine-inzet en dit venster.

## Waar het staat

- **Config → Masterdata-tabellen → Omsteltijden**: de knop *Geavanceerd: per
  overgang…* boven de tabel.
- **Machine-inzet**: de knop *per overgang…* naast de naam van de machine op
  het bord. Die opent hetzelfde venster op die machine.

Elke machine is te kiezen: het venster heeft een keuzelijst met alle machines
uit de masterdata en uit de open instantie, en het bord toont onderaan de
lijst ook de machines zonder draaiuren en zonder omsteltijd (*Zonder
draaiuren*), zodat ook hun omsteltijd op het bord in te vullen is.

## Het venster

Eén machine tegelijk. De tabel heeft een rij en een kolom per product: de rij
is het product dat van de machine af gaat, de kolom het product dat erop komt.

| In een vak | Betekenis |
|---|---|
| leeg (de machinetijd staat er grijs in) | deze overgang rekent met de omsteltijd van de machine |
| een getal | deze overgang kost zoveel uur |
| 0 | deze overgang kost geen omsteltijd |

De richting telt: van A naar B is een ander vak dan van B naar A.

De producten in de tabel zijn de producten die in de open instantie op de
machine kunnen draaien (routing en draaiuren), plus wat al was ingevuld. Met
*Product toevoegen* komt er een product bij dat daar niet tussen staat; zonder
open instantie is dat de enige weg. *Alles leegmaken* wist de tabel van deze
machine. Niets is bewaard voor *Opslaan*.

## Hoe het bord ermee rekent

Elke maand draaien de producten van die maand in een volgorde; tussen twee
opeenvolgende producten zit één wissel. Die volgorde is de basisvolgorde van
de machine, tenzij de maand een eigen volgorde heeft (zie *Volgorde per maand*).

| Situatie | Omsteluren van de maand |
|---|---|
| Geen wissel met een eigen tijd | aantal wissels × omsteltijd van de machine, zoals voorheen |
| Minstens één wissel met een eigen tijd | de som over de wissels: eigen tijd waar die er is, anders de machinetijd |
| De planner heeft het aantal wissels met de hand gezet | dat aantal × de gemiddelde tijd van de wissels van die maand |
| De machine heeft geen omsteltijd | geen uren, ook niet voor overgangen met een eigen tijd |

Kosten blijven omsteluren × tarief. Het aantal wissels verandert niet door de
volgorde; de uren en de kosten wel, zodra een overgang een eigen tijd heeft.
Op het bord heeft een wissel met een eigen tijd een lichte rand, en de breedte
van elke wissel volgt haar eigen tijd. Met een handmatig aantal krijgt elke
overgang haar aandeel (aantal gedeeld door het aantal overgangen), zodat de
stroken samen het getal rechts geven.

De planning zelf (capaciteit, voorraad) rekent niet met omsteltijden. Dat was
al zo en is niet gewijzigd.

## Volgorde per maand

Een blok slepen binnen zijn maandregel wijzigt de volgorde van die ene maand.
De andere maanden blijven zoals ze waren.

| Op het bord | Betekenis |
|---|---|
| merkje *eigen* onder de maand | deze maand heeft een eigen volgorde |
| ↺ naast het merkje | de maand volgt weer de basisvolgorde van de machine |
| ⇉ naast het merkje | de volgorde van deze maand wordt de vaste volgorde van de machine, voor alle maanden; de eigen volgordes van de andere maanden vervallen |
| *Terug naar standaard* naast de machine | de vaste volgorde en alle eigen maandvolgordes van de machine vervallen |

De standaard is: grootste run over de horizon eerst. Een product dat nieuw is
in een maand met een eigen volgorde, komt achteraan in die maand. Kleur en
nummer van een product volgen de standaardvolgorde en schuiven dus niet mee
met slepen.

De volgorde is een wat-als van de sessie. Ze gaat mee in een scenario en in een
duplicaat van de instantie; Reset en een nieuwe berekening wissen haar. Ze
rekent niet door in capaciteit, voorraad of kosten van het plan.

## Het verschil met de ideale volgorde

Zodra de volgorde de uren verandert, zoekt de tool per machine en **per maand**
de volgorde met de minste omsteluren. Maanden staan op zichzelf (de wissel van
de laatste run van een maand naar de eerste van de volgende telt niet mee),
dus het ideaal van de machine is de som van het beste van elke maand. Het bord
toont dan:

- onder de naam van de machine: hoeveel uur en euro de getoonde volgordes
  samen boven de ideale liggen, wat de ideale kost, en de knop *Ideale
  volgorde toepassen*. Die zet elke maand in haar beste volgorde; de vaste
  volgorde van de machine blijft staan. Staat elke maand al goed, dan staat
  dat er in het groen;
- per maand, rechts van de rekening: het verschil met de beste volgorde van
  die maand. Het is nooit negatief. Het gele getal is een knop: ze past de
  beste volgorde van alleen die maand toe;
- na elke verschuiving een melding: het verschil met daarvoor, en hoe ver de
  volgordes nu boven de ideale liggen;
- in de tegel *Omsteluren*: het totaal van alle machines boven hun ideaal.

De ideale volgorde hangt niet af van wat er op het bord staat: slepen verschuift
de lat niet. Toepassen zet de volgorde als wat-als van de sessie, net als
slepen.

Het zoeken is per maand een handelsreizigersprobleem over de producten van die
maand. De tool verbetert eerst een paar startvolgordes (ze verplaatst ook hele
blokken producten, zodat een familie bij elkaar blijft) en bewijst daarna dat
er niets beters bestaat. Het bewijs steunt op een ondergrens: de goedkoopste
boom die alle producten van de maand verbindt. Voor een tabel die per
productfamilie is ingevuld, is die grens scherp en heet de volgorde *ideaal*.
Lukt het bewijs in een maand niet binnen het rekenbudget (veel producten met
veel uiteenlopende tijden), dan heet de volgorde op het bord *beste gevonden
volgorde*: er kan dan een betere bestaan. Het antwoord per maand wordt
onthouden tot de tijden of de producten van die maand veranderen; maanden met
dezelfde producten delen één antwoord.

Een maand waarin de planner het aantal wissels met de hand heeft gezet, rekent
met de gemiddelde tijd van haar wissels: haar beste volgorde blijft dezelfde,
haar uren schalen mee. Staat een maand op 0 wissels, dan telt ze niet mee.

De beste volgorde die voor alle maanden tegelijk geldt (één vaste volgorde door
het jaar), rekent de tool niet meer uit. Een vaste volgorde instellen kan wel,
met ⇉.

## Productie naar een andere maand

Een blok op een **andere** maandregel laten vallen is geen wijziging van de
volgorde maar van het productieplan: zie `docs/productie-verplaatsen.md`.

## Waar de gegevens staan

In de masterdata van de app, dataset `changeover_transitions`:

```json
{"PBA07": {"600004714": {"600010802": 0.25}}}
```

Machine, dan het product "van", dan het product "naar", dan de uren (0 tot
744). Omdat het masterdata is:

- een nieuwe maandupload en een import van het masterbestand van de klant laten
  de tabel staan;
- het masterwerkboek van de app heeft een blad **Omsteltijden per overgang**
  met de kolommen machine, van, naar, uren. Ontbreekt het blad bij een import,
  dan blijft de tabel van de app staan. Staat het erin, dan geldt het blad. Een
  regel zonder uren wordt geweigerd.

Een machine of product dat niet in de masterdata staat, geeft een waarschuwing
en geen weigering. Dat geldt ook in het venster voor een werkplek die in de
open instantie draait maar niet in de machinetabel staat. Alleen een
machinecode die nergens voorkomt, weigert het venster.

## Code

| Onderdeel | Plaats |
|---|---|
| Controle en vorm van de gegevens | `modules/changeover_matrix.py` |
| De volgorde met de minste omsteltijd | `modules/changeover_order.py` |
| Rekenen op het bord, venster, opslaan | `ui/routes/machine_inzet.py` (`build_machine_inzet`, `build_transition_view`, `/api/machine_inzet/transitions`) |
| Volgorde per maand: vorm, opslaan | `ui/changeover_sequences.py`, `/api/machine_inzet/sequences`, sessieveld `changeover_month_sequences` |
| Opslag, import, werkboek | `modules/master_data.py`, `modules/master_workbook.py`, `ui/routes/master_data.py` |
| Scherm | `ui/templates/index.html` (`openChangeoverMatrix`) |
| Testen | `tests/test_changeover_matrix.py`, `tests/test_changeover_order.py` |

## Open vragen voor de klant

1. Telt de wissel van de laatste run van een maand naar de eerste van de
   volgende maand mee? Nu niet: elke maand staat op zichzelf. Tellen ze mee,
   dan hangen de maanden weer van elkaar af en is het ideaal niet langer de
   som van de maanden.
2. Is een tijd per productpaar het juiste niveau, of volstaat een tijd per
   productfamilie (bijvoorbeeld per korrelgrootte of verpakking)? Een tabel van
   17 producten heeft 272 vakken.
3. Moeten omsteluren de beschikbare capaciteit van de machine verlagen? Nu
   tonen ze alleen uren en kosten op het bord.
