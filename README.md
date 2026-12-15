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
