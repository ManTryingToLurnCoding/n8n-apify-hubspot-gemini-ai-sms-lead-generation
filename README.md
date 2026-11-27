# n8n + Apify + HubSpot + Gemini — AI SMS lead generation (demo)

Portfolio demo of an automated lead generation and SMS outreach system. Every night it finds local
businesses on Google Maps, keeps only real, new, textable leads, writes a personal SMS for each,
and waits for **one approval in the morning** before importing them into the CRM.

Built with free tiers. HubSpot stands in for GoHighLevel and Gemini for Claude. Each is one node to swap.

## How it works

```
Settings tab (niche, city, state, how many)
  └─ Workflow 1 "Source & Prepare"  (02:00 nightly, or /webhook/leadgen-run)
       Apify Google Maps scraper → normalise → drop duplicates
       → reject closed / no US phone → Numverify line type → reject landlines
       → Gemini writes the SMS → check it (complete, short, no links; else safe template)
       → AI check: a second Gemini call fact-checks the SMS against the scraped data
         (no invented names, no rounded-up numbers, not broken or pushy)
         fail → one rewrite with the reason → checked again → still failing: safe template
         every lead gets a check_note the morning reviewer can read
       → Leads tab (PENDING, approve = TRUE)  +  Rejected tab (with reason)
       → summary + approval link in the Log tab
  └─ Human: untick any lead in the Leads tab, then open the approval link
  └─ Workflow 2 "Approve & Import"  (/webhook/leadgen-approve?batch=YYYY-MM-DD)
       HubSpot batch upsert by unique Google place ID (never creates the same business twice)
       → Leads tab: IMPORTED + HubSpot ID / SKIPPED / FAILED + reason → result page + Log
  └─ Workflow 3 "Error Handler"  (n8n error workflow for 1 and 2) → Log tab
```

"Rejected" is normal business (landline, closed, duplicate) and is logged with a reason.
"Error" means a service failed: each call retries first, then the error handler logs it.

## Tested (2026-11-26, real data)

| Run | Result |
|---|---|
| Austin plumbers, 5 | 4 landlines rejected, 1 SMS drafted |
| Same search, 8 | 5 duplicates skipped, 3 landlines rejected |
| + Phoenix house cleaning, 5 | 2 SMS drafted |
| Approve with 1 unticked | 1 imported to HubSpot, 1 skipped |
| AI check, normal run (Phoenix) | 2 drafts passed first time |
| AI check, writer forced to guess names | "Hi Luxe…" rejected, rewritten without the name, passed |
| `tests/judge_check.js` | judge fails a guessed first name and a rounded-up review count, passes a clean draft |
| Forced failures | Numverify rate limit and a retired Gemini model both logged by the error handler |

## Files

- `build.py`: defines all three workflows in code, writes `workflows/*.json` and deploys them to n8n.
- `workflows/`: n8n exports (import with *Import from file*). They hold credential **names/IDs only**, no keys.

## Run it

1. n8n running on `localhost:5678`, with credentials: Google service account (Sheets), Apify, Numverify, Gemini, HubSpot.
2. `.env` with `N8N_API` (n8n API key). Service keys live only inside n8n.
3. `python build.py` (re-run after any change).
4. Optional judge test: `GEMINI_API=... node tests/judge_check.js` (3 real Gemini calls).

## Known limits (demo)

- Numverify free plan: about 100 checks a month, plain HTTP, and its mobile/landline answers are not always consistent.
  For a client, use Twilio Lookup or similar.
- SMS is drafted and stored, not sent. In the real job, the CRM (GoHighLevel) sends it.
- The approval link only works where n8n runs. For a client, host n8n (n8n Cloud or a small server).
