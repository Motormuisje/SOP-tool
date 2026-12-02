# Productie naar een andere maand

Op het tabblad Machine-inzet kan de planner een blok (de productie van één
product in één maand) naar een andere maand slepen. Typisch gebruik: twee
producten van maand wisselen, bijvoorbeeld deze maand zo veel van product A
maken dat zijn silo vol is en product B naar de volgende maand schuiven.

Gebouwd op 1 december 2026. Ook in de site-uitgaven: die staan sinds dezelfde
dag op het volledige programma.

## Wat het doet

Slepen naar een andere maandregel opent een venster met de hoeveelheid in ton.
Het veld staat op het hele blok; de planner kan er elk getal in zetten. Na
*Verplaatsen*:

- de productie van de bronmaand daalt met de hoeveelheid en die van de
  doelmaand stijgt ermee;
- beide maanden liggen vast, zoals na een bewerking van lijn 06 in Planning;
- de rest van het plan rekent opnieuw door: voorraad, grondstoffen, capaciteit,
  FTE en de financiële cijfers, op elke machine waar het product langs komt;
- het is één stap voor *Ongedaan maken* (ook met de knop in de melding op het
  bord).

Het is dus een wijziging van het plan en geen wat-als van het bord: ze staat in
Planning als twee bewerkte cellen en gaat mee in scenario's en in de export.

## Wat de planner moet weten

| Onderwerp | Gedrag |
|---|---|
| Afronding | Een vaste hoeveelheid wordt naar boven afgerond op de batch, zoals elke bewerking van lijn 06. Een deel verplaatsen kan daardoor in beide maanden iets meer geven; de melding zegt het. Minder dan één batch verplaatsen wordt geweigerd. |
| Maanden die niet vastliggen | De motor rekent ze opnieuw uit. Ligt er een maand tussen bron en doel, dan vult die het tekort aan dat de lege bronmaand achterlaat; wat er daardoor te veel ligt, haalt de motor weg uit de eerste vrije maand na de doelmaand. Aan het einde van de horizon kan de totale productie stijgen. |
| Voorraad | Er wordt niets geweigerd om de voorraad. Later leggen kan de voorraad onder de doelvoorraad of onder nul brengen. |
| Bezetting | Er wordt niets geweigerd om de bezetting van een machine. |
| Silo | Het programma kent geen silo-inhoud. "De silo is vol" is de hoeveelheid die de planner intikt. |
| Andere machine | Slepen naar een andere machine kan niet: dat zou de routing wijzigen. |

## De vlag bij een voorraadtekort

Het bord leest de voorraad (lijn 04) en de doelvoorraad (lijn 05) uit het plan:

- een **rode** streep onder een blok: de voorraad van dat product eindigt die
  maand onder nul;
- een **amber** streep: onder de doelvoorraad;
- een vlag naast de maand: een product van deze machine komt die maand tekort,
  ook als het er die maand niet (meer) draait. Wie productie naar later
  schuift, ziet het tekort in de maand waar het blok stond.

De vlaggen gelden voor elk tekort in het plan, niet alleen na een verplaatsing.
Het zijn dezelfde twee grenzen als de tellers bij scenario's.

Na een verplaatsing staat boven het bord een melding: wat er verschoven is, wat
het plan daarna in beide maanden zegt, en in welke maanden de voorraad van dat
product tekortschiet.

## Hoe het werkt

`POST /api/move_production` met `material`, `from_period`, `to_period` en
`quantity` (zonder `quantity`: alles wat er in de bronmaand staat). Het zijn
twee gewone bewerkingen van lijn 06 via dezelfde logica als elke bewerking.

De latere maand wordt eerst bewerkt, dan de eerdere. Een bewerking ligt vast
doordat ze afwijkt van de waarde vóór de bewerking. De eerdere maand eerst
bewerken laat de motor de latere al bijsturen; die tweede bewerking zou dan
"niets veranderen" en niet vastliggen. Een latere maand bewerken verandert een
eerdere niet.

Mislukt een van de twee bewerkingen, dan wordt de eerste teruggezet: er blijft
niets van de verplaatsing staan.

| Onderdeel | Plaats |
|---|---|
| De actie | `ui/routes/edits.py` (`/api/move_production`) |
| Voorraadvlaggen | `ui/serializers.py` (`stock_flags`), in het bord via `ui/routes/machine_inzet.py` |
| Scherm | `ui/templates/index.html` (`openInzetMoveDialog`, `_inzetMoveBanner`) |
| Testen | `tests/test_move_production.py` |

## Opnieuw doen

Bij het bouwen bleek dat *Opnieuw doen* de cellen van een groep in omgekeerde
volgorde toepaste. Voor cellen die niet van elkaar afhangen maakte dat niets
uit; voor twee maanden van het productieplan van één product gaf het een ander
plan dan de oorspronkelijke bewerking. Dat is hersteld: opnieuw doen past de
cellen toe in de volgorde waarin ze de eerste keer zijn toegepast.
