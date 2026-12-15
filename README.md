# HOFOR for Home Assistant

Unofficial integration that reads daily water consumption from HOFOR (hofor-forbrug.dk, via Tastselv Service).

- Login: customer number + BS number + the one-time code HOFOR mails you.
- The session is kept alive every 5 minutes. If HOFOR ends it, Home Assistant asks you to log in again.
- Daily consumption (up to 3 years back) is imported as the long-term statistic `hofor:water_<meter>` for the Energy dashboard (Water). HOFOR publishes data with about a day's delay.
- Sensor: newest day's consumption.

District heating is not in HOFOR's portal unless HOFOR is your heat supplier.

## Fjernvarme via EnergyKey (fra 1.1.0)

Samme integration kan også hente fjernvarme fra forsyninger, der bruger EnergyKey Webtools
(fx Albertslund Forsyning, `albertslundforsyning.wt.energykey.dk`). Vælg "Fjernvarme via EnergyKey"
når du tilføjer integrationen, og log ind med kundenummer og målernummer. Daglige værdier fra
1. januar 2026 lægges i statistikken `hofor:ek_...`, som kan vælges i Energi-dashboardet.

## Økonomi (fra 1.2.0)

Vælg "Økonomi" når du tilføjer integrationen. Den læser de målere, Energi-dashboardet bruger
(el, vand og fjernvarme), og laver et årsoverblik på enheden **Økonomi**:

- `… forbrug i år`, `… udgift i år`, `… forventet udgift hele året`, `… aconto betalt i år` og
  `… forventet efterregning` for El, Vand, Varme og I alt (plus = du skal betale, minus = du får penge tilbage).
- Statistikkerne `hofor:cost_el`, `hofor:cost_vand` og `hofor:cost_varme` (kr), som kan vælges som
  omkostning i Energi-dashboardet.
- Indstillinger (talfelter på enheden): pris pr. m³, elselskabets tillæg pr. kWh, faste udgifter pr. år, aconto pr. år og antal rater.
- El følger timeprisen: spotpris (DK2) fra Energi Data Service + den nettarif, der gjaldt i den time
  (Radius "Nettarif C" fra Datahubs prisliste) + resten af tarifsummen fra `sensor.eloverblik_tariff_sum`
  (Energinet og elafgift) + tillæg, plus 25 % moms. Uden aconto regnes el som betalt måned for måned.
  Varme bruger Albertslund Forsynings MWh-takst pr. måned for 2026 og kW-takst × effekt + målertakst.

Fjernvarmen læses igen fra 1. januar ved hver opdatering, så dage portalen retter senere kommer med.
Portalens egne månedstal vises på sensoren som `portal_måneder` / `portal_i_år`.

Prognosen for resten af året bruger gennemsnittet af de seneste 28 dage med data.

### Vandregninger fra HOFOR (fra 1.3.0)
Én gang i døgnet læser integrationen listen over regninger på Tastselv Service og teksten i årets PDF-regninger
(den kalder aldrig log-ud-siden). Derfra kommer aconto for året (de "Aconto for ... i perioden"-linjer, der starter
i året), hvad der er betalt i året og abonnementet. Økonomi bruger de tal for vand i stedet for de manuelle felter.
