# Botenplanning per grondstof

Een grondstof die per schip komt, wordt niet besteld wanneer de voorraad erom
vraagt. De boot is maanden vooruit afgesproken, met een vaste hoeveelheid. Het
tabblad **Botenplanning** legt die afspraken vast, per grondstof en per maand.

Besproken met de klant op 19 november 2026; gebouwd op 24 november 2026.

## Wat de planner ziet

Een tabel met per inkoopmateriaal een regel en per maand een invulveld. De
maanden lopen van de planningsmaand van de open instantie tot zes maanden
voorbij de horizon. Links staan de levertijd (aan te passen) en de
bestelhoeveelheid (MOQ, ter informatie).

Onder elk invulveld binnen de horizon staat wat de open instantie nu rekent:

- **ontv.**: de inkoopontvangst van die maand (lijn 06). Amber: de planning
  rekent daar een ontvangst waarvoor geen boot is ingevuld.
- **vrd**: de voorraad aan het eind van de maand. Rood: onder de minimale
  doelvoorraad, of negatief.

**Opslaan en herberekenen** schrijft de boten en levertijden weg en rekent de
open instantie opnieuw. Andere instanties nemen de boten over bij hun volgende
berekening; het tabblad meldt het wanneer de open instantie nog met een eerdere
stand rekent.

## Hoe een boot doorrekent

| Situatie | Wat de planning doet |
|---|---|
| Maand met een boot | De inkoopontvangst is de boot. Geen afronding op de MOQ, geen bijbestelling in die maand. |
| Maand zonder boot | Zoals altijd: binnen de levertijd de PO-hoeveelheid uit het Purchase sheet (of 0), daarna de behoefte afgerond op de MOQ. |
| Boot binnen de levertijd | Telt gewoon mee: de boot is al onderweg. |
| Boot en een PO-hoeveelheid in dezelfde maand | De boot gaat voor; de twee worden niet opgeteld. |
| De planner bewerkt lijn 06 van een bootmaand in een instantie | De bewerking gaat voor, in die instantie. Zoals elke bewerking van lijn 06 wordt ze naar boven afgerond op de MOQ; een boot niet. |
| Boot in een maand buiten de horizon | Blijft bewaard en telt mee zodra de planning die maand bereikt. |
| Materiaal dat alleen geproduceerd wordt | Een boot doet niets: er is geen inkoopontvangst. |

Het inkoopplan (lijn 07) is de ontvangst, de levertijd eerder. Een boot staat
daar dus als bestelling, zoveel maanden voor aankomst als de levertijd zegt.

Zonder boten rekent de planning exact zoals voorheen.

## Waar de gegevens staan

In de masterdata van de app, dataset `boat_plan`:

```json
{"150000276": {"2027-01": 4321.0}}
```

Per materiaal en maand één hoeveelheid; komen er twee schepen in dezelfde
maand, dan vult de planner de som in. De levertijd staat waar ze altijd stond
(`purchase.lead_times`).

Omdat het masterdata is:

- een nieuwe maandupload laat de boten staan;
- een import van het masterbestand van de klant laat ze staan (dat bestand kent
  geen boten);
- het masterwerkboek van de app heeft een blad **Botenplanning** met één regel
  per boot. Ontbreekt het blad bij een import, dan blijven de boten van de app
  staan. Staat het erin, dan geldt het blad; alleen de kopregel betekent "geen
  boten". Een regel zonder hoeveelheid wordt geweigerd.

## Code

| Onderdeel | Plaats |
|---|---|
| Controle en vorm van de gegevens | `modules/boat_plan.py` |
| Doorrekenen | `modules/inventory_engine.py`, `calculate_for_material` |
| Opslag, import, werkboek | `modules/master_data.py`, `modules/master_workbook.py`, `ui/routes/master_data.py` |
| Scherm | `ui/routes/boat_plan.py` (`/api/boat_plan`), tabblad in `ui/templates/index.html` |
| Testen | `tests/test_boat_plan.py` |

## Open vragen voor de klant

1. Vervangt een boot alle ontvangsten van die maand, ook een losse levering
   over de weg? Nu: ja.
2. Moet de planning voor een grondstof die per schip komt in de andere maanden
   nog gewone bestellingen voorstellen? Nu: ja; ze tonen waar aanvoer ontbreekt.
3. Is één hoeveelheid per maand genoeg, of wil de planner per schip een naam en
   een aankomstdatum vastleggen?
4. Materiaal dat deels ingekocht en deels geproduceerd wordt: moet een boot de
   productie van die maand verlagen? Nu rekent de productie zonder de boot.

## Niet in deze versie

- De site-uitgaven (Winterswijk, Ankerkade): die zijn verkocht op een eerdere
  stand en krijgen dit tabblad niet vanzelf.
- Een markering van bootmaanden in de planningstabel zelf.
