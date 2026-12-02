# Botenplanning per grondstof

Een grondstof die per schip komt, wordt niet besteld wanneer de voorraad erom
vraagt. De boot is maanden vooruit afgesproken, met een vaste hoeveelheid. Het
tabblad **Botenplanning** legt die afspraken vast, per grondstof en per maand.

Besproken met de klant op 19 november 2026; gebouwd op 24 november 2026.
Orders intrekken is toegevoegd op 2 december 2026.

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

Een maand kent drie standen:

| Veld | Betekenis |
|---|---|
| leeg | Geen afspraak: de planning rekent de maand zelf. |
| een hoeveelheid | Een boot: de ontvangst van die maand is die hoeveelheid. |
| 0 | **Ingetrokken order**: er komt die maand niets binnen. |

Onder een ontvangst zonder boot staat **intrekken**; dat zet het veld op 0. De
maand toont dan *ingetrokken* met **terugzetten** ernaast, dat het veld weer
leegmaakt. 0 intikken of het veld leegmaken doet hetzelfde.

**Opslaan en herberekenen** schrijft de boten, de ingetrokken orders en de
levertijden weg en rekent de open instantie opnieuw. Andere instanties nemen de boten over bij hun volgende
berekening; het tabblad meldt het wanneer de open instantie nog met een eerdere
stand rekent.

## Hoe een boot doorrekent

| Situatie | Wat de planning doet |
|---|---|
| Maand met een boot | De inkoopontvangst is de boot. Geen afronding op de MOQ, geen bijbestelling in die maand. |
| Maand zonder boot | Zoals altijd: binnen de levertijd de PO-hoeveelheid uit het Purchase sheet (of 0), daarna de behoefte afgerond op de MOQ. |
| Maand met een ingetrokken order (0) | De inkoopontvangst is 0 en ligt vast, ook als het Purchase sheet voor die maand een PO-hoeveelheid kent. De planning bestelt het tekort in de eerstvolgende maand waarin ze nog mag bestellen (na de levertijd, en niet zelf ingetrokken of vastgelegd). Tot dan kan de voorraad onder de doelvoorraad of onder nul komen; het scherm kleurt die voorraad rood. Er wordt niets geweigerd. |
| Boot binnen de levertijd | Telt gewoon mee: de boot is al onderweg. |
| Boot en een PO-hoeveelheid in dezelfde maand | De boot gaat voor; de twee worden niet opgeteld. |
| De planner bewerkt lijn 06 van een bootmaand of een ingetrokken maand in een instantie | De bewerking gaat voor, in die instantie. Zoals elke bewerking van lijn 06 wordt ze naar boven afgerond op de MOQ; een boot niet. |
| Boot in een maand buiten de horizon | Blijft bewaard en telt mee zodra de planning die maand bereikt. |
| Materiaal dat alleen geproduceerd wordt | Een boot doet niets: er is geen inkoopontvangst. |

Het inkoopplan (lijn 07) is de ontvangst, de levertijd eerder. Een boot staat
daar dus als bestelling, zoveel maanden voor aankomst als de levertijd zegt.

In Planning is de cel van een boot oranje. Een ingetrokken order staat er als
nul met een oranje rand; de tooltip zegt waarom.

Zonder boten en zonder ingetrokken orders rekent de planning exact zoals
voorheen.

## Waar de gegevens staan

In de masterdata van de app, dataset `boat_plan`:

```json
{"150000276": {"2027-01": 4321.0, "2027-02": 0.0}}
```

Per materiaal en maand één hoeveelheid; komen er twee schepen in dezelfde
maand, dan vult de planner de som in. Een hoeveelheid 0 is een ingetrokken
order; een maand die niet genoemd is, rekent de planning zelf. "Leeg" en "0"
zijn dus niet hetzelfde. De levertijd staat waar ze altijd stond
(`purchase.lead_times`).

Omdat het masterdata is:

- een nieuwe maandupload laat de boten staan;
- een import van het masterbestand van de klant laat ze staan (dat bestand kent
  geen boten);
- het masterwerkboek van de app heeft een blad **Botenplanning** met één regel
  per boot. Ontbreekt het blad bij een import, dan blijven de boten van de app
  staan. Staat het erin, dan geldt het blad; alleen de kopregel betekent "geen
  boten". Een regel zonder hoeveelheid wordt geweigerd; een regel met
  hoeveelheid 0 is een ingetrokken order (vóór 2 december 2026 viel zo'n regel
  weg).

## Code

| Onderdeel | Plaats |
|---|---|
| Controle en vorm van de gegevens | `modules/boat_plan.py` |
| Doorrekenen | `modules/inventory_engine.py`, `calculate_for_material` |
| Opslag, import, werkboek | `modules/master_data.py`, `modules/master_workbook.py`, `ui/routes/master_data.py` |
| Scherm | `ui/routes/boat_plan.py` (`/api/boat_plan`), tabblad in `ui/templates/index.html` |
| Testen | `tests/test_boat_plan.py`, `tests/browser/test_pw_botenplanning.py` |

## Open vragen voor de klant

1. Vervangt een boot alle ontvangsten van die maand, ook een losse levering
   over de weg? Nu: ja.
2. Moet de planning voor een grondstof die per schip komt in de andere maanden
   nog gewone bestellingen voorstellen? Nu: ja; ze tonen waar aanvoer ontbreekt.
3. Is één hoeveelheid per maand genoeg, of wil de planner per schip een naam en
   een aankomstdatum vastleggen?
4. Materiaal dat deels ingekocht en deels geproduceerd wordt: moet een boot de
   productie van die maand verlagen? Nu rekent de productie zonder de boot.
5. Een ingetrokken order: moet de planning het tekort in de volgende vrije
   maand opnieuw bestellen? Nu: ja; de planner trekt ook die order in als ze
   niet mag komen.

## Niet in deze versie

- Een markering van bootmaanden in de planningstabel zelf.
