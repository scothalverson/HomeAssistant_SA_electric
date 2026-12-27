# Sensus Analytics Utilities for Home Assistant

One integration for **electricity, natural gas, and water** from Sensus Analytics portals. Based on [marlinofdoom's electric integration](https://github.com/marlinofdoom/HomeAssistant_SA_electric), its gas sibling, and [Zestysoft's water integration](https://github.com/zestysoft/sensus_analytics_integration).

Requires Home Assistant **2026.12.1 or newer**. The folder/domain remains `sensus_analytics_electric` to preserve existing electric entries and sensor statistics. Each meter is a separate config entry under the same integration, with its own session and polling coordinator. One utility failing does not disable the others.

## Installation

Copy `custom_components/sensus_analytics_electric` to the Home Assistant `custom_components` directory, replacing the old electric folder, then restart Home Assistant. Existing electric entries load automatically. Under **Settings → Devices & services → Add integration → Sensus Analytics Utilities**, choose a utility or migrate an installed integration.

For managed updates, open **Settings → Marketplace → Custom repositories** and add the URL of the published fork as an Integration repository. The fork uses `hacs.json` for Marketplace compatibility. Keep a backup of the previous component folder and use the fork’s releases for updates once it is installed.

## Replace the three original integrations

1. Back up Home Assistant and the installed integration files. Keep the old gas/water component folders installed for rollback.
2. Install this component over the electric component and restart. Electric entity IDs and unique IDs stay unchanged.
3. Add this integration again, choose **Replace a gas or water integration**, and select the old gas entry. Review its imported credentials, meter, units, and tariffs, then submit.
4. Repeat for water. Options override the old config data during import.
5. Verify readings, dashboards, automations, and Energy statistics before removing any old software.

Migration tests the portal and meter before unloading the old entry. It transfers existing sensors and devices using Home Assistant registry APIs, preserving entity IDs, unique IDs, names, areas, and customizations. Existing sensor statistics and Energy dashboard references remain attached to the same IDs. The original config entry is disabled, retained for rollback. Registry snapshots make interrupted transfers resumable. Unsupported/ambiguous sensor identities stop migration.

Use `sensus_analytics_electric.restore_legacy` with the replacement entry's ID to return gas or water sensors to their original integration. This unloads/disables the replacement, restores registry ownership, and enables the original entry. Do not delete original entries or component files before the migration is accepted.

## Sensors

Each meter provides daily usage, native usage unit, meter address, last read, coordinates, meter ID, cumulative meter odometer, billing usage, estimated billing cost, estimated daily consumption cost, delayed hourly usage, temperature, and timestamp. Water also provides rainfall. Each meter shows its latest meter reading timestamp and the date covered by the hourly data. The original Last Read sensor retains the portal summary timestamp. Missing readings stay unknown; zero readings stay zero.

Electricity supports kWh/MWh. Water supports US gallons, CCF, cubic feet, and cubic meters. Gas additionally supports therms using the configured **therms per CCF** heat-content factor. Conversions retain fractional precision and never label an unsupported source unit as a supported one. For a new meter, choose units before entering tariffs. Changing a configured meter's identity or unit requires a separate entry to protect its recorded history.

In Simple mode, electric charges use commodity price, export credit for negative net usage, and billing-period service fee. Gas charges combine fixed and variable commodity rates plus a billing-period service fee. Water uses three marginal tiers; the second tier size is an additional allowance, matching the original water integration. A zero first tier size means a flat first-tier rate; a zero second tier size makes the second tier unlimited. All prices and tier sizes are in the selected display unit. **Simple estimates** exclude taxes, demand charges, time-of-use rates, and separate import/export registers. The daily fee excludes the billing service fee.

## Delayed readings and Energy

If Sensus reports no meter summary for a recognized account, existing meters can still import hourly readings. The integration checks the meter ID in the hourly response and retries the summary on each normal poll. **Data Health** shows `hourly_only` when this fallback is active and all expected historical hours are present. If there are gaps, the sensor reports them and keeps the `hourly_only` attribute set to true.

During a summary outage, hourly usage, demand and scheduled cost estimates can keep updating. Daily usage comes from consecutive reported hours starting at local midnight. Water can show this daily estimate while its Energy statistics still wait until the following day. The odometer, meter read timestamps, portal billing usage and Simple mode billing estimate stay unknown until Sensus restores the summary. Setup of a new meter still requires a working summary.

Electricity and gas can appear in Energy on the same day. The integration imports completed hours when Sensus has reported usage, skips the current hour and unpublished zero placeholders, and applies corrections when Sensus updates the previous day's data. Those same-day readings are provisional. Water continues to use readings published after the day ends. The legacy “last hour” sensors still report the current local hour **yesterday**. Use the imported hourly statistics to chart usage at the time it occurred.

After a successful refresh, a background importer writes actual hourly usage with original UTC timestamps. The initial import backfills 30 days before the newest published day. Later imports fill gaps and rewrite the newest published day, merging corrections with previously recorded hours so omissions from the portal do not reset the running sum. Repeated local hours on DST transitions stay distinct. Requests are throttled, runs are serialized, and a failed history fetch writes no partial range. Unchanged hourly data is skipped after a successful import.

New statistic IDs are `sensus_analytics_electric:<account>_<meter>_<utility>_<unit>`. Migrated water continues its existing `sensus_analytics:<account>_<meter>_water_<unit>` series. Existing Energy dashboard selections are preserved; select the external hourly statistic manually if you want to switch from daily sensors. Historical database records are never deleted by migration or rollback.

Actions under `sensus_analytics_electric`:

- `reload_data`: refresh all meters, or one `config_entry_id`.
- `import_history`: import from `start_date` (within three years), optionally for one `config_entry_id`. Runs in the background and reports completion/failure in a persistent notification.
- `retry_missing_hours`: check the recorder and request only dates with missing hours. It fills missing hours, preserves readings already recorded, and reports what is still missing. Provide `start_date`, `end_date`, and optionally `config_entry_id` to check historical gaps. The default range is the most recent seven days whose reporting windows have closed.
- `restore_legacy`: roll back a migrated gas/water entry by `config_entry_id`.

### Data health and automatic repairs

Every 30 minutes, **Data Health** checks up to 90 days of imported history. The latest seven days past their reporting deadline appear in `complete_dates` and `missing_hours_by_date`. Older gaps appear in `historical_missing_hours_by_date` and can set the state to `historical_gaps`. Reports distinguish recorded zeros from missing readings and account for daylight saving time.

Each check retries up to three incomplete dates. Recent gaps are eligible again after six hours and older ones after 24 hours. A reload resets these delays. Only missing hours from a matching meter are added. Use **Retry missing hourly readings** with explicit dates to check sooner or search further back. If the portal has no readings, the dates remain flagged while in the history window.

Advanced and DPU pricing also compare recorded hourly costs and cumulative totals with a fresh calculation from stored usage. This catches missed corrections even if the next poll returns unchanged readings. Billing totals, demand and projections are recalculated with the same schedule.

By default, Home Assistant warns when a meter reading is over 48 hours old or yesterday’s hourly data is incomplete after 6 PM local time. One notification per meter also covers historical gaps, billing date mismatches and expiring gas rates. **Data updates and alerts** controls the thresholds and notifications. Checks and repairs continue when alerts are off.

Credentials stay in Home Assistant config entries and are never logged. Each entry reuses its own asynchronous cookie session and renews it when the portal expires it. Summary polling defaults to five minutes and is configurable. Today's hourly electricity and gas readings are checked every 15 minutes. Yesterday’s hourly data is checked every 15 minutes until a full day is available, then hourly to pick up corrections.

## Set prices in Home Assistant

Open **Settings → Devices & services → Sensus Analytics Utilities** and select **Configure** on the meter you want to edit. The first screen shows the utility, unit and current pricing plan. Choose one of the following options and tap **Next**.

- **Rates and billing** lets you choose a pricing plan, edit prices and check the billing calendar. New meters also offer a pricing plan during setup.
- **Data updates and alerts** sets the summary refresh interval, daily deadline and reading age limit.
- **Meter and sign-in** shows the portal and the last four characters of the account and meter numbers. Leave the password blank to keep the saved one.

| Mode | Where prices apply | Available settings |
| --- | --- | --- |
| Simple | One meter | Basic unit prices, service fees, electricity export credit, gas conversion and water tiers |
| Advanced | One meter, using Home Assistant’s currency and time zone | Effective dates, taxes, service fees, hourly electricity pricing, demand, gas prices and seasonal water tiers |
| Los Alamos DPU | Shared residential profile in USD and Mountain time | County rate presets, billing dates and the monthly gas schedule |

For Advanced or DPU, select an existing date to correct a price or **Add a new effective date** to keep previous prices intact. Review the calendar, enter the prices, then check the summary and submit. Enter tax as a percentage such as `7.6875`. Corrections to older prices and read dates recalculate historical costs. Use the same billing calendar and pricing mode across the three meters for a combined estimate.

- Electricity uses prices per kWh. Peak hours support a daily window, weekdays and a range of months. Earlier end times wrap past midnight. Each hour uses its own local weekday and month. Enter equal prices for a flat rate. Export credit applies to negative hourly readings only.
- Water tiers use the first allowance and the additional second allowance. A zero width makes that tier unlimited. Select January through December for year-round tier pricing. Advanced water prices are per configured unit. DPU prices are per thousand gallons with tier sizes in gallons.
- Advanced gas prices combine fixed and variable amounts per configured unit. DPU gas uses dated prices per therm, heat content and an elevation factor.
- Usage rates apply from local midnight on the effective date. Service and demand fees, including their tax rate, use the schedule in effect when the billing cycle began. Start the pricing history on a known read date for complete estimates.
- Advanced and DPU write separate hourly cost statistics. If you switch modes, update the selected cost source in Energy. Simple mode uses the meter summary and stops new hourly cost imports.

## Los Alamos DPU cost estimates

The **Los Alamos DPU** option reads the existing `sensus_dpu_rates.json` profile in the Home Assistant configuration directory or creates one on first save. Review the initial residential defaults against your bill. The editor reloads affected DPU meters after saving. Manual file edits require a meter reload. Choose the USD cost statistic for each meter in Energy. The profile expects electricity in kWh or MWh, gas in CCF, and water in US gallons.

Electric Schedule 6-B uses the local 5–11 p.m. window and the highest one-hour demand in each DPU billing period. Gas is priced using the effective rate and heat content for each portion of the billing period. Water follows the seasonal residential tiers. Billing estimates include service fees and tax. Daily consumption estimates include commodity and tax. When one DPU account has electricity, gas, and water estimates for the same billing period, the **Sensus Analytics Total Billing Cost** sensor shows their sum. Missing Sensus readings leave costs incomplete. Import data alone cannot price separately metered solar exports, and the estimates cover electricity, gas, and water charges.

The combined sensor also exposes a projection for the full billing cycle and per-utility costs for yesterday and the last seven completed days. The standard projection extrapolates usage costs from reported hours and includes service charges and recorded demand once.

For each utility, `recent_costs` has `yesterday` and `last_week` entries. The `cost` field shows consumption charges with applicable tax, including any export credits. Monthly `service_fee` and incremental `demand_charge` amounts appear separately when posted. The `total` field includes all three amounts before display rounding. A week spanning a reset can include demand increases from both cycles. Use `hours_reported` and `hours_expected` to distinguish partial readings from zero usage. Recorded hourly cost statistics and monthly bills still include all charges. To show both tables, add the [Recent costs card](dashboard/recent-costs.yaml) as a manual dashboard card and adjust the combined sensor ID if needed.

The DPU electric meter exposes four demand sensors. **Peak Demand** gives the highest hourly average in kW since the last meter read. **Peak Demand Time** marks the start of the first hour that reached that peak. **Demand Charge** shows the amount before tax, with the tax-inclusive amount in `charge_with_tax`. The billing estimate already includes this charge. **Demand Headroom** subtracts the latest reported hourly average from the peak. Check `latest_hour_start`, `latest_hour_end`, and `latest_hour_kw` for the interval used. Sensus reports completed hours with a delay, so this margin describes past usage only. All four sensors wait for the first reading of each cycle and recalculate when readings are corrected.

For users who maintain the file directly, the profile contains `start_date`, the first date to price, and `meter_read_day` (1 through 31). Set `start_date` to the start of a known billing period. Short months use their last day if necessary. Add exceptions to the nominal read day in `actual_read_dates` as ISO dates. The rate sections are:

- `electric`: `on_peak` and `off_peak` in dollars per kWh, `demand` in dollars per kW, `service_fee` in dollars per cycle, and `tax` as a fraction. The editor stores these fields in the dated `rates` list after the first edit. Legacy single-rate profiles are still supported.
- `gas`: `service_fee`, `elevation_factor`, `tax`, and `rates`, a list of `start` dates with `price` in dollars per therm and `heat_content` from DPU. `rates_end` is the exclusive end of the published schedule.
- `water`: `tax` and `rates`, a list of `start` dates with `service_fee`, the October–April `flat` price, and three May–September `peak` prices, all commodity prices in dollars per thousand gallons.

See [DPU rates and fees](https://www.losalamosnm.gov/Services/Public-Utilities/Rates-and-Fees) for the tariff schedules.

**Billing calendar checks** compare Sensus billing usage minus today’s usage with consecutive complete days of hourly readings. Data Health shows `configured_cycle_start`, `estimated_portal_cycle_start` and `billing_date_mismatch`. Two consecutive checks must point to the same different date before a warning is issued. Ambiguous readings, gaps and hourly-only reporting can prevent a match. Calendar changes always require your input.

**Gas coverage** is shown in the gas Data Health attributes `gas_rates_end` (the first uncovered date) and `gas_rate_status`. Normal scheduled updates start looking for the next published rate three days before coverage ends. If coverage still ends within two days, Home Assistant warns you and updates the notice on expiry. The warning clears on the next health check after coverage is extended. Manual mode still requires you to update the schedule.

Only gas prices and heat content are retrieved from the county. Choose **Check daily at 8:15 AM** for built-in updates in Home Assistant local time, **Use an existing Home Assistant automation** to keep calling `sensus_analytics_electric.update_dpu_gas_rates` on your own schedule, or **Manual rates only** to skip scheduled downloads. Existing profiles default to the existing automation option. The lookup checkbox previews a published rate without saving. Electricity, water, taxes and service fees are maintained locally.

The action downloads the official schedule when the rate window starting on the 8th is missing. Later runs retry if DPU publishes late. The action adds verified rates and heat content to the local profile and recalculates gas costs without restarting Home Assistant. Set `force: true` to check the published schedule even when the current window is already covered.

## Weather-based bill forecasts

Under **Settings → Devices & services → Sensus Analytics Utilities → Configure → Weather and bill forecast**, enable each meter you want to compare. Forecasts default to **Off**. Select **Shadow** to compare estimates without changing the projection. Select **Primary** to use this meter’s weather estimate in the Advanced or DPU combined projection. Missing or out-of-cycle estimates fall back to the usual calculation per meter. The original remains available as `standard_projected_billing_cost`. Switching modes preserves the model and comparison history. Recorded meter statistics and Energy cost series stay unchanged.

* **Home Assistant** uses a weather entity with daily highs and the historical temperatures supplied by your Sensus portal. Coverage depends on the provider. Select Open-Meteo if the portal has no temperature history.
* **[Open-Meteo](https://open-meteo.com/)** provides [up to 16 days including today](https://open-meteo.com/en/docs) and [historical weather](https://open-meteo.com/en/docs/historical-weather-api). The map starts at your Home Assistant location. Move the pin to use an approximate location. Saving this option sends coordinates, time zone and weather query parameters to Open-Meteo. Meter readings and account credentials stay local. See [provider terms and attribution](https://open-meteo.com/en/terms).

The model uses complete local days from recorded hourly statistics, including 23- and 25-hour days. It needs 28 days matched to weather. Use the integration’s history import for earlier readings. Each meter learns a separate baseline, weekend effect and response to daily high temperatures. Both electric and gas meters can respond to cold and heat, including homes with mixed heating. Water can respond to hot days and precipitation. Associations cannot identify equipment with certainty.

By default the model checks for a new fit weekly over a rolling year and adjusts for the last three weeks of use. Set the training window, retraining interval, equipment change date, excluded dates and temperature responses per meter. Thresholds refer to the outdoor daily high. Changing the source or model settings starts a new comparison. **Developer tools → Actions → Sensus Analytics Utilities → Manage weather forecast** lets an administrator refresh estimates, retrain immediately, swap to the previous compatible fit or reset the saved model and comparison history. Turning forecasting off retains private local storage. Removing the meter removes that storage.

### Reading the estimates

* **Sensus Analytics Electric / Gas / Water Weather Forecast** shows the current cycle estimate. **Sensus Analytics Total Weather Forecast** requires exactly one of each utility on the same portal, account, pricing mode and billing period. Simple pricing uses calendar months. Only the three metered utilities are included.
* Estimates refresh hourly. Weather updates every six hours, with cached forecasts during outages. After daily forecasts end, the model uses weather around the same time of year or recent weather when history is short. Open-Meteo supplies three years of history. The low and high scenarios vary modeled consumption by the median absolute training residual. They are illustrative, with no guaranteed coverage.
* Reported hours take priority. The model allocates the rest by learned weekday and weekend hourly patterns. Advanced and DPU pricing apply configured time-of-use rates, tiers, tax, service fees and demand. Unusual peaks, exports and sudden usage changes can be poorly represented. If a published gas schedule ends mid-forecast, only the weather estimate carries the current price forward. Check `gas_rate_assumed_from`.
* Sensor attributes include training days, cold and hot responses, modeled hours, estimated remaining temperature-related charges, and validation error in usage units. Validation holds out up to 28 recent days using known weather. This is a historical check.
* **Live accuracy** freezes the first prediction each day for tomorrow and the day seven days ahead. After complete readings arrive, it compares both with a trailing seven-day usage average over up to 90 days. Error is total absolute error divided by total absolute usage. Lower is better. Blank scores indicate insufficient data or zero usage. After complete billing cycles, `shadow_bill_mae` and `standard_bill_mae` compare paired daily estimates against completed cycles repriced from actual meter readings. These comparisons cover up to a year and can reflect corrected readings. They do not compare against a utility statement.

### Optional Energy Costs graph

Copy [sensus-forecast-card.js](dashboard/sensus-forecast-card.js) into `/config/www/` and add `/local/sensus-forecast-card.js` under **Dashboards → Resources** as a JavaScript module. Reload the browser, then add a manual card with the following configuration. Adjust IDs if you renamed your sensors.

```yaml
type: custom:sensus-forecast-card
electric: sensor.sensus_analytics_electric_weather_forecast
gas: sensor.sensus_analytics_gas_weather_forecast
water: sensor.sensus_analytics_water_weather_forecast
```

The card reads each sensor’s `daily_forecast` attribute. Bars show daily usage charges with applicable tax, excluding cycle service and demand fees. The line shows forecast highs from the electric meter’s weather source. Tap a day or use the arrow keys for prices and precipitation. Use the same location for all three meters. Future dates may cross a cycle boundary. No other graph library is required.

## Development

```sh
uv venv --python 3.14
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/ruff check custom_components tests
.venv/bin/ruff format --check custom_components tests
.venv/bin/pytest -q
```

Do not commit portal responses, account details, tokens, Home Assistant storage files, or live test fixtures. Tests use synthetic data. Upstream remains the initial Git remote; publish a fork and add an SSH remote under your own GitHub account when ready.

## License

Apache-2.0; see [LICENSE](LICENSE).
