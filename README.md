# Hermes Cost Panel

A usage dashboard for [Hermes Agent](https://github.com/NousResearch/hermes-agent) — reads token/cost usage from the local `state.db` and exposes it as a dashboard panel (today / per-model / per-task / last-7-days / lifetime totals + optional DeepSeek balance).

> **⚠️ Hermes Agent only.**
> This is a plugin for the Hermes Agent gateway. It will not work with any other agent framework — it reads Hermes' own `state.db` schema and registers via Hermes' plugin API.

## How it works

- The gateway plugin (`dashboard/plugin_api.py`) reads `state.db`'s `session_model_usage` table (per-session cumulative rows) and keeps its own daily snapshot DB so cross-midnight sessions don't double-count.
- The desktop panel calls `ctx.rest('/summary')` to render today / per-model / per-task / 7-day / lifetime views.

## Install

1. Copy this folder into your Hermes plugins directory, e.g.:

   ```
   ~/.hermes/plugins/cost-panel/        # Linux/macOS
   %LOCALAPPDATA%\hermes\plugins\cost-panel\  # Windows
   ```

2. Enable it:

   ```
   hermes plugins enable cost-panel
   ```

3. Restart the gateway:

   ```
   hermes gateway restart
   ```

4. Open the Hermes Desktop panel — the usage panel appears on the right side.

## Notes

- Reads only the local `state.db`; no network calls, no telemetry, no credentials.
- Model `auto` rows are FreeLLMAPI Auto-routed usage (cron sessions).
- Data freshness depends on the gateway writing usage rows (see Hermes' `record_auxiliary_usage`).

## License

MIT
