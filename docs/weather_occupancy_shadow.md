# Weather and occupancy household forecast

From App 0.8.19, scheduled verified-preferred household forecasts use `weather-occupancy-v1`. The dashboard shadow shows the previous `household-demand-hierarchy-v1-cohort-v1` profile. Older runs retain their original model and shadow. The existing coordinator uses the same forecast points for reserve slots within the issued horizon, advisory inputs and the EV planner. Initial partial slots before the forecast starts and times beyond its horizon retain the reserve estimator's original profile.

The App reads optional inputs through a separate bounded connection. Errors reading recent measurements leave the profile available for climate adjustments. Errors reading climate inputs preserve the recent correction. The forecast records degraded inputs. A missing comparison cannot cancel an issued forecast. The collector, battery permissions and EV guard settings remain unchanged.

## Inputs and timing

- The existing bulk states read provides optional aggregate home presence when context collection is configured. Only a boolean and its report time are retained. Unknown, restored, malformed, future or older than two hours means unknown presence. This signal cannot identify the number of people home.
- Join each context receipt to the same source capture, slot and post-commit witness. Require observations, context and receipts by issue. Read at most 121 slots. Use the referenced weather version only if already received and recorded. Cap cache age at three hours. Provider issue time may be unknown. Apply hourly temperature and humidity from their target for one hour. Gaps use recent outdoor conditions with a temperature weight falling to zero over seven hours.
- HVAC action takes precedence over selected mode. Where action is missing, cool mode is a proxy. Pair temperature and setpoint on the same climate entity. Cap the positive gap at four degrees. Use HA reports as freshness proxies with a 15 minute limit for HVAC and one hour for outdoor conditions.
- Compute recent errors against the original profile, including eligible direct charger subtraction. Use the established three-hour taper and drop response. During unmetered charging ignore delayed corrections. No charger estimate or gross site load is added to the household curve.

## Adjustment and comparison

From 08:00 to 22:00 Brisbane time for leads under ten hours, require cooling or tracked home presence. Tracked away suppresses extra cooling demand. Use the larger of outdoor heat above 26 °C and decaying observed heat. The latter sums degrees above 27 °C over completed five-minute slots between noon and 18:00, divides by four, caps at four and fades over ten hours. Humidity above 60% and setpoint gap increase the allowance. Saturday, Sunday and weekday weights are 1.00, 0.55 and 0.65. Unknown presence with cooling receives 75% weight. Cap the allowance at 1,000 W and credit any positive recent correction against it.

Point metadata stores `profile_w` and `combined_w` alongside issued watts. Run metadata records model identities and input diagnostics. A separate witnessed `household_shadow` capture pairs the issued and old profile points. Comparisons must use eligible household actuals, identical targets and the matching run and model. Calibration starts afresh for this model. Compare evening shortfall, excess and weekends separately. No new tables or external requests are required.

For rollback, restore the previous App backup with its settings. Historical data remains in the external database. Do not rewrite past forecasts or compare different model identities as one series.
