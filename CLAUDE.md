# SMS lead gen demo — notes for Claude sessions

Portfolio demo copying an Upwork job: scrape US businesses → validate phones → AI-written SMS → one human
approval each morning → import into the CRM. The README has the full flow and test results; this file has
the working details.

**Honesty rule for any pitch or doc:** HubSpot stands in for GoHighLevel, and Gemini for Claude. SMS is drafted, never sent.

## Where things live
- **n8n:** local at `localhost:5678` (v2.35, npm global). It must be running for anything to work.
- **Workflows:** defined in code in `build.py`. Never edit them in the n8n UI and keep those edits, because
  `python build.py` overwrites them. Edit `build.py`, run it, and it writes `workflows/*.json` and deploys + activates all 3.
  - `[LeadGen] 1 - Source & Prepare`: 02:00 nightly, or GET `/webhook/leadgen-run`
  - `[LeadGen] 2 - Approve & Import`: GET `/webhook/leadgen-approve?batch=YYYY-MM-DD`
  - `[LeadGen] 3 - Error Handler`: n8n error workflow for 1 and 2
- **Control Sheet:** "SMS Lead Gen Demo — Control Sheet" (ID in `build.py`), tabs Settings / Leads / Rejected / Log.
  It's shared with the service account `n8n-sheets@n8n-leadgen-516001.iam.gserviceaccount.com`. A new Sheet must be shared with it too.
- **`.env`** (gitignored): `N8N_API`, `APIFY_API`, `GEMINI_API`, `NUMVERIFY_API`, `HUBSPOT_TOKEN`. Service keys are also
  stored as n8n credentials, whose IDs are in `build.py`. Never print or commit key values.
- **HubSpot:** a service key "n8n leadgen" with 4 contact scopes. It uses the contact properties `google_place_id` (unique,
  used as the upsert key) and `sms_draft`. This is the same HubSpot account as the Fil Rouge project.

## Checking a run
- The n8n public API has no "run" endpoint. Trigger runs with the webhooks above, then read
  `GET /api/v1/executions?workflowId=…` and `/executions/{id}?includeData=true` with the `X-N8N-API-KEY` header.
- AI judge self-check: `GEMINI_API=… node tests/judge_check.js` (`build.py` writes `tests/_helpers.js`).

## Gotchas learned the hard way
- **Run order (n8n v1):** a node hanging off a lower branch does not run last. Anything that must run after both
  branches (summaries, result page) is fed through a **Merge**, which waits even when one side is empty.
- **Google Sheets** turns `+1…` into a number unless writes use `cellFormat: RAW`, which they now do. Compare phones by digits.
- **Gemini:** 2.5 models are closed to new keys. Use `gemini-3-flash-preview` with `thinkingLevel: 'minimal'`,
  otherwise thinking eats the output and texts get cut off. `gemini-flash-latest` was often overloaded.
  `gemini-decision-1` is listed but can't be called (404, 1-token output).
- **Numverify free plan:** about 100 checks a month, plain HTTP, about 1 request every 3 seconds. Its mobile/landline answers vary
  between runs. Keep test runs small (Settings → max_leads).
- **Apify:** the official `compass~crawler-google-places` actor, about $0.004 per place, capped by `maxTotalChargeUsd=0.5` per run.

## Status (2026-11-27)
Done and tested on real data: all 3 workflows, the AI fact-check with one rewrite and a `check_note` column, and plain-language
sticky notes on the canvas. The test contacts Juan & Only Plumber and Clean Lemon are in HubSpot.
Not done: real SMS sending (Twilio trial / Virtual Phone), inbound AI call line (Vapi), Telegram/email alerts,
client-style docs, walkthrough video, test report, and hosting n8n so the approval link works off this PC.
