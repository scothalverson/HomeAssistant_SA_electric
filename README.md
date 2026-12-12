# Sensus Analytics Utilities for Home Assistant

One integration for **electricity, natural gas, and water** from Sensus Analytics portals. Based on [marlinofdoom's electric integration](https://github.com/marlinofdoom/HomeAssistant_SA_electric), its gas sibling, and [Zestysoft's water integration](https://github.com/zestysoft/sensus_analytics_integration).

Requires Home Assistant **2026.12.1 or newer**. The folder/domain remains `sensus_analytics_electric` to preserve existing electric entries and sensor statistics. Each meter is a separate config entry under the same integration, with its own session and polling coordinator. One utility failing does not disable the others.

## Installation

Copy `custom_components/sensus_analytics_electric` to the Home Assistant `custom_components` directory, replacing the old electric folder, then restart Home Assistant. Existing electric entries load automatically. Under **Settings → Devices & services → Add integration → Sensus Analytics Utilities**, choose a utility or migrate an installed integration.

For managed updates, open **Settings → Marketplace → Custom repositories** and add the URL of the published fork as an Integration repository. The fork uses `hacs.json` for Marketplace compatibility. Keep a backup of the previous component folder and use the fork’s releases for updates once it is installed.

## Replace the three original integrations

1. Back up Home Assistant and the installed integration files. Keep the old gas/water component folders installed for rollback.
2. Install this component over the electric component and restart. Electric entity IDs and unique IDs stay unchanged.
3. Add this integration again, choose **Replace an installed gas or water integration**, and select the old gas entry. Review its imported credentials, meter, units, and tariffs, then submit.
4. Repeat for water. Options override the old config data during import.
5. Verify readings, dashboards, automations, and Energy statistics before removing any old software.

Migration tests the portal and meter before unloading the old entry. It transfers existing sensors and devices using Home Assistant registry APIs, preserving entity IDs, unique IDs, names, areas, and customizations. Existing sensor statistics and Energy dashboard references remain attached to the same IDs. The original config entry is disabled, retained for rollback. Registry snapshots make interrupted transfers resumable. Unsupported/ambiguous sensor identities stop migration.

Use `sensus_analytics_electric.restore_legacy` with the replacement entry's ID to return gas or water sensors to their original integration. This unloads/disables the replacement, restores registry ownership, and enables the original entry. Do not delete original entries or component files before the migration is accepted.

## Sensors

Each meter provides daily usage, native usage unit, meter address, last read, coordinates, meter ID, cumulative meter odometer, billing usage, estimated billing cost, estimated daily consumption cost, delayed hourly usage, temperature, and timestamp. Water also provides rainfall. Each meter shows its latest meter reading timestamp and the date covered by the hourly data. The original Last Read sensor retains the portal summary timestamp. Missing readings stay unknown; zero readings stay zero.

Electricity supports kWh/MWh. Water supports US gallons, CCF, cubic feet, and cubic meters. Gas additionally supports therms using the configured **therms per CCF** heat-content factor. Conversions retain fractional precision and never label an unsupported source unit as a supported one. For a new meter, choose units before entering tariffs. Changing a configured meter's identity or unit requires a separate entry to protect its recorded history.

Electric charges use commodity price, export credit for negative net usage, and billing-period service fee. Gas charges combine fixed and variable commodity rates plus a billing-period service fee. Water uses three marginal tiers; the second tier size is an additional allowance, matching the original water integration. A zero first tier size means a flat first-tier rate; a zero second tier size makes the second tier unlimited. All prices and tier sizes are in the selected display unit. **These are estimates, not utility bills**: taxes, demand charges, time-of-use rates, and separate import/export registers are not modeled. The daily fee excludes the billing service fee.

## Delayed readings and Energy

Electricity and gas can appear in Energy on the same day. The integration imports completed hours when Sensus has reported usage, skips the current hour and unpublished zero placeholders, and applies corrections when Sensus updates the previous day's data. Those same-day readings are provisional. Water continues to use readings published after the day ends. The legacy “last hour” sensors still report the current local hour **yesterday**. Use the imported hourly statistics to chart usage at the time it occurred.

After a successful refresh, a background importer writes actual hourly usage with original UTC timestamps. The initial import backfills 30 days before the newest published day. Later imports fill gaps and rewrite the newest published day, merging corrections with previously recorded hours so omissions from the portal do not reset the running sum. Repeated local hours on DST transitions stay distinct. Requests are throttled, runs are serialized, and a failed history fetch writes no partial range. Unchanged hourly data is skipped after a successful import.

New statistic IDs are `sensus_analytics_electric:<account>_<meter>_<utility>_<unit>`. Migrated water continues its existing `sensus_analytics:<account>_<meter>_water_<unit>` series. Existing Energy dashboard selections are preserved; select the external hourly statistic manually if you want to switch from daily sensors. Historical database records are never deleted by migration or rollback.

Actions under `sensus_analytics_electric`:

- `reload_data`: refresh all meters, or one `config_entry_id`.
- `import_history`: import from `start_date` (within three years), optionally for one `config_entry_id`. Runs in the background and reports completion/failure in a persistent notification.
- `retry_missing_hours`: check the recorder and request only dates with missing hours. It fills missing hours, preserves readings already recorded, and reports what is still missing. Provide `start_date`, `end_date`, and optionally `config_entry_id` to check historical gaps. The default range is the most recent seven days whose reporting windows have closed.
- `restore_legacy`: roll back a migrated gas/water entry by `config_entry_id`.

Each meter has a **Data Health** sensor showing complete dates and how many hours are missing from each incomplete date in the last seven days. The integration creates a Home Assistant notification when a meter reading is more than 48 hours old or hourly data is incomplete after 6 p.m. local time on the following day. It updates the existing notice when the affected dates change and clears it once the data recovers. You can change the two thresholds or disable notifications in the meter settings. The sensor still shows coverage when notifications are disabled.

Credentials stay in Home Assistant config entries and are never logged. Each entry reuses its own asynchronous cookie session and renews it when the portal expires it. Summary polling defaults to five minutes and is configurable. Today's hourly electricity and gas readings are checked every 15 minutes. Yesterday’s hourly data is checked every 15 minutes until a full day is available, then hourly to pick up corrections.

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
