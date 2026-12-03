# Octopus Kraken (custom Home Assistant integration)

Standalone integration (domain `octopus_kraken`) - independent of BottleCapDave and Predbat.

## Install
1. Copy `custom_components/octopus_kraken` into your HA `config/custom_components/`.
2. Restart Home Assistant (needs 2024.11 or newer).
3. Settings > Devices & services > Add integration > "Octopus Kraken".
4. Enter your account number (A-XXXXXXXX) and API key.

## Entities (device "Octopus Kraken")
| Entity | State | Notes |
|---|---|---|
| sensor.octopus_kraken_rates_yesterday / _today / _tomorrow | time-weighted average p/kWh inc VAT | attributes: min, max, avg ex VAT, `rates` list (start, end, inc/ex VAT); yesterday/today/day-before-yesterday also `standing_charge_inc_vat` / `standing_charge_exc_vat` (p/day) |
| sensor.octopus_kraken_rate_current | p/kWh now | extra: next_change, next_rate_inc_vat |
| sensor.octopus_kraken_consumption_yesterday / _today | kWh | attribute `intervals` (half-hourly) |
| sensor.octopus_kraken_power_up_window / power_down_window | start of current-or-next window | attributes: end, joined, upcoming list, next_joined_* |
| binary_sensor.octopus_kraken_power_up_active / power_down_active | on during a window you have joined | attr in_window |
| sensor.octopus_kraken_octoplus_status | e.g. ENROLLED | loyalty flags as attributes |
| sensor.octopus_kraken_api_points_remaining | GraphQL points left this hour | limit, used, resets_at, own REST/GraphQL call counts, last error |
| binary_sensor.octopus_kraken_api_blocked | problem if blocked | |

## Polling
Rates: one REST call covering yesterday-tomorrow, cached; refetched on a new day, every 6h,
and every 30 min after 16:00 until tomorrow's prices appear.
Consumption: every 30 min. GraphQL (windows, Octoplus, API budget): every 15 min.
Entities flip exactly on rate-period / window boundaries via timers (no extra API calls).

## Known limits
* Economy 7 style (two-register, E-2R) tariffs are not supported yet.
* Power Up uses campaign slug `free_electricity`, Power Down `octoplus-saving-sessions` (const.py).
* Untested against the live API (needs your key); tested against a mocked API inside Home Assistant.
