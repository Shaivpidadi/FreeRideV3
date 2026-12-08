# The promo lane: limited-time free models

Providers launch models with a free week more and more often. The promo lane lets
FreeRide offer those models to everyone for exactly as long as they are free, with
no release to add them and no release to take them away.

## How it works

- A promo is a row in the live catalog (`api.free-ride.xyz/v1/catalog`) under
  `providers.<name>.promos`: the provider's model id, `free_until` in UTC, a note and
  a source link. `freeride audit-models --publish --promos docs/providers/promos.json`
  ships the rows from this repo's `promos.json`; expired rows never leave the publisher.
- Every gateway pulls the catalog shortly after start and every six hours. While a
  promo's window is open it appears in `/v1/models` (flagged `promo`), in
  `freeride list`, in `freeride catalog status`, and in routing: `auto` gives it a
  bonus worth one extra provider, and `freeride/promo` picks only promo models
  (falling back to the normal ranking if none is open, never a 503).
- Routing stops **12 hours before** `free_until`. Announcements rarely say which
  timezone a date is in; the margin covers all of them. After that the model is
  simply absent, on every gateway, with nothing to update.
- The user still brings the provider's key. A promo on a provider FreeRide does not
  know yet needs a `PROVIDER_SPECS` row first (one row plus the conformance tests).

## Adding one

1. Check the terms: a free window without a card on file, an OpenAI-compatible chat
   endpoint, streaming, tool calling, and permission for third-party routers.
2. Add a row to `docs/providers/promos.json`:

   ```json
   {
     "openrouter": [
       {
         "model": "vendor/new-model:free",
         "free_until": "2026-12-15T00:00:00Z",
         "note": "free launch week",
         "source": "https://vendor.example/blog/launch",
         "tools": true,
         "context_length": 131072
       }
     ]
   }
   ```

   `tools` defaults to true and `context_length` to 0 (unknown); set them when the
   announcement says.
3. Probe it like any model and publish:

   ```bash
   PYTHONPATH=. python3 -m freeride.cli.main audit-models --quiet --provider openrouter \
     --promos docs/providers/promos.json --publish
   ```

   The publisher refuses a row without a model id or a parseable date, and so does
   the catalog service.
4. Nothing to do when it ends. Delete the row whenever convenient.

## What it does not cover

A provider that bills the moment the promo ends still needs the user's card to be
absent for "free" to be true outside FreeRide. The gateway itself never routes to a
promo model past its date, so nothing it sends can be billed, but say so in the note
if the provider requires a card.
