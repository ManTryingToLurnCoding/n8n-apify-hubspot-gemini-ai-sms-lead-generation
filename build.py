"""Builds the 3 n8n workflows, saves them to workflows/*.json and deploys them to local n8n.

Usage:  python build.py            (build + deploy + activate)
        python build.py --no-deploy (only write the JSON files)
Reads N8N_API from .env. Credential IDs below are n8n IDs, not secrets.
"""
import json, re, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
N8N = "http://localhost:5678"
SHEET_ID = "1ixwYWvhY-jy7fep8CpQ-9h1B34JVn8R-XQQfA9-E-z8"
CRED = {
    "sheets": {"googleApi": {"id": "CS7GSyH9Ut1hnIkH", "name": "Google Sheets (service account n8n-sheets)"}},
    "apify": {"httpHeaderAuth": {"id": "n26dwgkb0FqB8ytD", "name": "Apify token (header)"}},
    "numverify": {"httpQueryAuth": {"id": "IXKFULJcMMNTzHue", "name": "Numverify key (query)"}},
    "gemini": {"httpHeaderAuth": {"id": "ITkPIqJ4n0XJOuz0", "name": "Gemini key (header)"}},
    "hubspot": {"httpHeaderAuth": {"id": "8qsYpYfniUwkVH6s", "name": "HubSpot token (header)"}},
}
APPROVE_URL = N8N + "/webhook/leadgen-approve"
APIFY_URL = ("https://api.apify.com/v2/acts/compass~crawler-google-places/run-sync-get-dataset-items"
             "?timeout=280&maxTotalChargeUsd=0.5")  # spend cap per run
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent"  # 2.5 is closed to new keys; "latest" alias was overloaded
HUBSPOT_URL = "https://api.hubapi.com/crm/v3/objects/contacts/batch/upsert"


def env(name):
    for line in (ROOT / ".env").read_text().splitlines():
        k, _, v = line.partition("=")
        if k.strip() == name:
            return v.strip().strip("'\"")
    raise SystemExit(f"{name} missing in .env")


# ---------- node helpers ----------
def node(name, type_, pos, params, version=1, **extra):
    n = {"id": re.sub(r"\W", "-", name.lower()), "name": name, "type": type_, "typeVersion": version,
         "position": pos, "parameters": params}
    n.update(extra)
    return n


def code(name, pos, js, **extra):
    return node(name, "n8n-nodes-base.code", pos, {"jsCode": js.strip()}, 2, **extra)


def sheet(name, pos, tab, op="read", match=None, **extra):
    p = {"authentication": "serviceAccount",
         "documentId": {"__rl": True, "mode": "id", "value": SHEET_ID},
         "sheetName": {"__rl": True, "mode": "name", "value": tab}, "options": {}}
    if op != "read":
        p["operation"] = op
        p["columns"] = {"mappingMode": "autoMapInputData", "value": {}, "matchingColumns": match or [], "schema": []}
        p["options"] = {"cellFormat": "RAW"}  # keeps "+1..." as text
    return node(name, "n8n-nodes-base.googleSheets", pos, p, 4.5, credentials=CRED["sheets"], **extra)


def http(name, pos, cred, url, method="GET", body=None, query=None, batch_ms=None, timeout_ms=300000, **extra):
    auth_type = list(CRED[cred])[0]
    p = {"method": method, "url": url, "authentication": "genericCredentialType",
         "genericAuthType": auth_type, "options": {"timeout": timeout_ms}}
    if body:
        p.update(sendBody=True, specifyBody="json", jsonBody=body)
    if query:
        p.update(sendQuery=True, specifyQuery="keypair",
                 queryParameters={"parameters": [{"name": k, "value": v} for k, v in query.items()]})
    if batch_ms:
        p["options"]["batching"] = {"batch": {"batchSize": 1, "batchInterval": batch_ms}}
    extra.setdefault("retryOnFail", True)
    extra.setdefault("maxTries", 3)
    extra.setdefault("waitBetweenTries", 5000)
    return node(name, "n8n-nodes-base.httpRequest", pos, p, 4.2, credentials=CRED[cred], **extra)


def is_empty_if(name, pos, field):
    return node(name, "n8n-nodes-base.if", pos, {
        "conditions": {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
                       "conditions": [{"id": "c1", "leftValue": "={{ $json." + field + " }}", "rightValue": "",
                                       "operator": {"type": "string", "operation": "empty", "singleValue": True}}],
                       "combinator": "and"}, "looseTypeValidation": True, "options": {}}, 2.2)


def webhook(name, pos, path, response_mode):
    return node(name, "n8n-nodes-base.webhook", pos,
                {"path": path, "responseMode": response_mode, "options": {}}, 2, webhookId=path)


def connect(*pairs):
    """pairs: (from, to) or (from, to, out_index, in_index)."""
    c = {}
    for p in pairs:
        src, dst, out_i, in_i = (*p, 0, 0)[:4]
        outs = c.setdefault(src, {"main": []})["main"]
        while len(outs) <= out_i:
            outs.append([])
        outs[out_i].append({"node": dst, "type": "main", "index": in_i})
    return c


LOG_ROW_JS = """
return [{ json: {
  timestamp: $now.toISO(), workflow: $workflow.name, level: 'INFO', message: $json.message,
  execution_url: 'http://localhost:5678/workflow/' + $workflow.id + '/executions/' + $execution.id } }];
"""

# ---------- Workflow 3: error handler ----------
wf3 = {
    "name": "[LeadGen] 3 - Error Handler",
    "nodes": [
        node("When a workflow fails", "n8n-nodes-base.errorTrigger", [0, 0], {}),
        code("Format error", [220, 0], """
const e = $json.execution || {}, w = $json.workflow || {};
return [{ json: {
  timestamp: $now.toISO(), workflow: w.name || 'unknown', level: 'ERROR',
  message: `Failed at node "${e.lastNodeExecuted || '?'}": ${e.error?.message || 'unknown error'}`,
  execution_url: e.url || '' } }];
"""),
        sheet("Write to Log tab", [440, 0], "Log", op="append"),
    ],
    "connections": connect(("When a workflow fails", "Format error"), ("Format error", "Write to Log tab")),
}

# ---------- Workflow 1: source & prepare ----------
NORMALIZE_JS = r"""
// Turns Apify places into lead rows, drops repeats, marks basic rejects.
const today = $now.setZone('America/Chicago').toFormat('yyyy-MM-dd');
const seen = new Set();
for (const n of ['Read existing Leads', 'Read existing Rejected'])
  for (const r of $(n).all()) {
    if (r.json.place_id) seen.add(String(r.json.place_id));
    if (r.json.phone) seen.add(String(r.json.phone).replace(/\D/g, ''));
  }
const settings = $('Build Apify input').all().map(i => i.json);
const out = [];
for (const { json: p } of $input.all()) {
  if (!p.placeId) continue;                        // empty Apify response
  const s = settings.find(x => x.niche.toLowerCase() === String(p.searchString || '').toLowerCase()) || settings[0];
  const d = String(p.phoneUnformatted || p.phone || '').replace(/\D/g, '');
  const phone = d.length === 11 && d[0] === '1' ? '+' + d : d.length === 10 ? '+1' + d : '';
  if (seen.has(p.placeId) || (phone && seen.has(phone.slice(1)))) continue;   // duplicate: skipped, counted in summary
  seen.add(p.placeId); if (phone) seen.add(phone.slice(1));
  out.push({ json: {
    batch_date: today, place_id: p.placeId, business_name: p.title || '', category: p.categoryName || '',
    phone, website: p.website || '', address: p.address || '', city: p.city || s.city, rating: p.totalScore ?? '',
    reviews: p.reviewsCount ?? 0, sender_name: s.sender_name, agency_name: s.agency_name, offer: s.offer,
    reject_reason: p.permanentlyClosed || p.temporarilyClosed ? 'closed' : !phone ? 'no US phone' : '' } });
}
return out;
"""

LINE_TYPE_JS = r"""
// Adds Numverify's line type. Only mobiles can receive SMS.
const leads = $('Passed basic checks?').all(0);
return $input.all().map((r, i) => {
  const v = r.json, lead = { ...leads[i].json };
  if (v.success === false || v.error) throw new Error('Numverify: ' + (v.error?.info || JSON.stringify(v.error)));
  lead.line_type = v.line_type || 'unknown';
  lead.reject_reason = !v.valid ? 'invalid number' : v.line_type === 'mobile' ? '' : `not mobile (${lead.line_type})`;
  lead.prompt = `Write one cold SMS from ${lead.sender_name} at ${lead.agency_name} to the owner of "${lead.business_name}", ` +
    `a ${lead.category || 'local business'} in ${lead.city}` +
    (lead.rating ? ` rated ${lead.rating} stars from ${lead.reviews} Google reviews` : '') + `. ` +
    `Offer: ${lead.offer}. Mention one specific detail about them. Friendly, plain, no emojis, no links, no hashtags. ` +
    `Ask one short yes/no question. Under 260 characters. Return only the SMS text.`;
  return { json: lead };
});
"""

# Shared by the draft / AI check / rewrite code nodes.
SMS_HELPERS = r"""
const OPT_OUT = ' Reply STOP to opt out.';
const textOf = j => { const c = j.candidates?.[0] || {};
  return { t: (c.content?.parts || []).map(p => p.text).join('').trim().replace(/^"|"$/g, ''), done: c.finishReason === 'STOP' }; };
const usable = d => !!d.t && d.done && d.t.length <= 280 && !/https?:|\[|\{/.test(d.t);
const fallback = l => `Hi, ${l.sender_name} from ${l.agency_name} here. We help ${l.category || 'local'} businesses in ${l.city} get ${l.offer}. Open to a quick chat?`;
const facts = l => `business name: ${l.business_name}; category: ${l.category}; city: ${l.city}; rating: ${l.rating || 'unknown'}; ` +
  `Google reviews: ${l.reviews}; sender: ${l.sender_name} at ${l.agency_name}; offer: ${l.offer}`;
const JUDGE_RULES = 'You fact-check cold SMS drafts before a human approves them. Answer fail if the SMS does any of these: ' +
  '(1) greets or names any person other than the sender. FACTS never contain the owner\'s name, so a first name is invented ' +
  'even when it appears inside the business name (e.g. "Hi Juan" for "Juan & Only Plumber"). ' +
  '(2) states a number, rating, review count, place or claim that is not in FACTS, or rounds one up (e.g. "over 500" when FACTS say 214). ' +
  '(3) is unfinished, garbled or has placeholders. (4) is pushy, misleading or has links. ' +
  'Using the business name itself is fine. Otherwise answer pass. Reply only JSON: {"verdict":"pass"|"fail","reason":"one short sentence"}';
const judgeRequest = (l, sms) => ({ systemInstruction: { parts: [{ text: JUDGE_RULES }] },
  contents: [{ parts: [{ text: 'FACTS: ' + facts(l) + '\nSMS: ' + sms }] }],
  generationConfig: { responseMimeType: 'application/json', temperature: 0, maxOutputTokens: 1024, thinkingConfig: { thinkingLevel: 'low' } } });
const verdictOf = j => {
  if (j.error) return { verdict: 'error', reason: String(j.error.message || j.error).slice(0, 150) };
  try { const v = JSON.parse(textOf(j).t); return { verdict: v.verdict === 'pass' ? 'pass' : 'fail', reason: v.reason || '' }; }
  catch (e) { return { verdict: 'error', reason: 'unreadable answer' }; }
};
"""

CHECK_DRAFT_JS = SMS_HELPERS + r"""
// Basic checks on the AI text (complete, short, no links). Unusable -> safe standard message.
const leads = $('Mobile?').all(0);
return $input.all().map((r, i) => {
  const l = { ...leads[i].json }, d = textOf(r.json);
  l.ai_ok = usable(d);
  l.sms_body = l.ai_ok ? d.t : fallback(l);
  l.check_note = l.ai_ok ? '' : 'AI draft unusable (cut off, too long or had a link); standard message used';
  l.judge_request = judgeRequest(l, l.sms_body + OPT_OUT);
  return { json: l };
});
"""

READ_VERDICT_JS = SMS_HELPERS + r"""
// First AI check. Fail -> one rewrite with the reason. Check down -> keep the draft, flag it for the human.
const drafts = $('Check draft').all();
return $input.all().map((r, i) => {
  const l = { ...drafts[i].json }, v = verdictOf(r.json);
  l.rewrite_reason = '';
  if (v.verdict === 'fail' && l.ai_ok) {
    l.rewrite_reason = v.reason;
    l.rewrite_request = { contents: [{ parts: [{ text: l.prompt +
      `\n\nA fact-checker rejected your previous draft: "${l.sms_body}". Reason: ${v.reason} ` +
      'Write a corrected SMS that uses only the facts given. Do not greet anyone by a first name. Return only the SMS text.' }] }],
      generationConfig: { temperature: 0.7, maxOutputTokens: 1024, thinkingConfig: { thinkingLevel: 'minimal' } } };
  } else {
    l.check_note = l.check_note || (v.verdict === 'pass' ? 'AI check passed'
      : v.verdict === 'error' ? `AI check could not run (${v.reason}); review manually` : `AI check: ${v.reason}; review manually`);
  }
  return { json: l };
});
"""

CHECK_REWRITE_JS = SMS_HELPERS + r"""
// Basic checks on the rewrite, then prepare the second AI check.
const prev = $('Passed AI check?').all(1);
return $input.all().map((r, i) => {
  const l = { ...prev[i].json }, d = textOf(r.json);
  l.ai_ok = usable(d);
  l.sms_body = l.ai_ok ? d.t : fallback(l);
  l.judge_request = judgeRequest(l, l.sms_body + OPT_OUT);
  return { json: l };
});
"""

READ_SECOND_VERDICT_JS = SMS_HELPERS + r"""
// Second and last AI check. Still failing -> safe standard message. No more retries.
const drafts = $('Check rewrite').all();
return $input.all().map((r, i) => {
  const l = { ...drafts[i].json }, v = verdictOf(r.json);
  if (!l.ai_ok) l.check_note = `First draft failed AI check (${l.rewrite_reason}); rewrite unusable; standard message used`;
  else if (v.verdict === 'pass') l.check_note = `Rewritten after AI check (${l.rewrite_reason})`;
  else if (v.verdict === 'error') l.check_note = `Rewritten after AI check (${l.rewrite_reason}); second check could not run; review manually`;
  else { l.sms_body = fallback(l); l.check_note = `AI drafts failed the check twice (${v.reason}); standard message used`; }
  return { json: l };
});
"""

LEADS_ROW_JS = SMS_HELPERS + r"""
// Exactly the Leads tab columns.
return $input.all().map(({ json: l }) => ({ json: {
  batch_date: l.batch_date, status: 'PENDING', approve: true, place_id: l.place_id, business_name: l.business_name,
  category: l.category, phone: l.phone, line_type: l.line_type, website: l.website, address: l.address,
  city: l.city, rating: l.rating, sms_draft: l.sms_body + OPT_OUT, hubspot_id: '', check_note: l.check_note } }));
"""

JUDGE_BODY = "={{ JSON.stringify($json.judge_request) }}"

SUMMARY_JS = r"""
// Runs last (after the "All done" merge). Counts what happened and writes the approval link.
const count = (n, f = i => i.json.place_id) => { try { return $(n).all().filter(f).length } catch (e) { return 0 } };
const rows = n => { try { return $(n).all().map(i => i.json).filter(j => j.place_id) } catch (e) { return [] } };
const scraped = count('Apify: scrape Google Maps', i => i.json.placeId);
const kept = count('Normalize & screen');
const rejected = rows('Format rejected');
const ready = count('Build Leads row');
const notes = rows('Build Leads row').map(r => r.check_note);
const rewritten = notes.filter(n => n.startsWith('Rewritten')).length;
const standard = notes.filter(n => n.includes('standard message')).length;
const manual = notes.filter(n => n.includes('review manually')).length;
const reasons = {};
for (const r of rejected) reasons[r.reason] = (reasons[r.reason] || 0) + 1;
const batch = $now.setZone('America/Chicago').toFormat('yyyy-MM-dd');
const why = Object.entries(reasons).map(([k, v]) => `${v} ${k}`).join(', ') || 'none';
return [{ json: { message:
  `Batch ${batch}: scraped ${scraped}, skipped ${scraped - kept} duplicates, rejected ${rejected.length} (${why}), ` +
  `${ready} ready for approval (AI check: ${rewritten} rewritten, ${standard} standard message, ${manual} to review by hand). Review the Leads tab, untick any you don't want, then approve: ${'""" + APPROVE_URL + r"""'}?batch=${batch}` } }];
"""

wf1 = {
    "name": "[LeadGen] 1 - Source & Prepare",
    "nodes": [
        node("Every day 02:00", "n8n-nodes-base.scheduleTrigger", [0, 0],
             {"rule": {"interval": [{"triggerAtHour": 2}]}}, 1.2),
        webhook("Run now (webhook)", [0, 200], "leadgen-run", "onReceived"),
        sheet("Read Settings", [240, 100], "Settings", executeOnce=True),
        sheet("Read existing Leads", [460, 100], "Leads", executeOnce=True, alwaysOutputData=True),
        sheet("Read existing Rejected", [680, 100], "Rejected", executeOnce=True, alwaysOutputData=True),
        code("Build Apify input", [900, 0], """
// One Apify run per active Settings row.
return $('Read Settings').all().map(i => i.json)
  .filter(s => String(s.active).toUpperCase() === 'TRUE' && s.niche && s.city)
  .map(s => ({ json: { ...s, apify_input: {
    searchStringsArray: [s.niche], locationQuery: `${s.city}, ${s.state}, USA`,
    maxCrawledPlacesPerSearch: Number(s.max_leads) || 10, language: 'en' } } }));
"""),
        http("Apify: scrape Google Maps", [1120, 0], "apify", APIFY_URL, "POST",
             body="={{ JSON.stringify($json.apify_input) }}", maxTries=2, waitBetweenTries=10000,
             alwaysOutputData=True),
        code("Normalize & screen", [1340, 0], NORMALIZE_JS),
        is_empty_if("Passed basic checks?", [1560, 0], "reject_reason"),
        http("Numverify: line type", [1780, -100], "numverify", "http://apilayer.net/api/validate",
             query={"number": "={{ $json.phone.replace('+', '') }}"}, batch_ms=3000, waitBetweenTries=10000),  # free plan rate limit
        code("Apply line type", [2000, -100], LINE_TYPE_JS),
        is_empty_if("Mobile?", [2220, -100], "reject_reason"),
        http("Gemini: write SMS", [2440, -200], "gemini", GEMINI_URL, "POST",
             body="={{ JSON.stringify({ contents: [{ parts: [{ text: $json.prompt }] }], generationConfig: "
                  "{ temperature: 0.8, maxOutputTokens: 1024, thinkingConfig: { thinkingLevel: 'minimal' } } }) }}",
             batch_ms=7000, waitBetweenTries=15000, timeout_ms=60000),  # free tier: about 10 requests per minute
        code("Check draft", [2660, -200], CHECK_DRAFT_JS),
        # AI judge: fact-checks the draft against the scraped data. onError keeps the lead if Gemini is down.
        http("Gemini: AI check", [2880, -200], "gemini", GEMINI_URL, "POST", body=JUDGE_BODY,
             batch_ms=7000, waitBetweenTries=15000, timeout_ms=60000, onError="continueRegularOutput"),
        code("Read AI verdict", [3100, -200], READ_VERDICT_JS),
        is_empty_if("Passed AI check?", [3320, -200], "rewrite_reason"),
        http("Gemini: rewrite SMS", [3540, -100], "gemini", GEMINI_URL, "POST",
             body="={{ JSON.stringify($json.rewrite_request) }}",
             batch_ms=7000, waitBetweenTries=15000, timeout_ms=60000),
        code("Check rewrite", [3760, -100], CHECK_REWRITE_JS),
        http("Gemini: AI check again", [3980, -100], "gemini", GEMINI_URL, "POST", body=JUDGE_BODY,
             batch_ms=7000, waitBetweenTries=15000, timeout_ms=60000, onError="continueRegularOutput"),
        code("Read second verdict", [4200, -100], READ_SECOND_VERDICT_JS),
        node("Drafts ready", "n8n-nodes-base.merge", [4420, -200], {}, 3),
        code("Build Leads row", [4640, -200], LEADS_ROW_JS),
        sheet("Append to Leads", [4860, -200], "Leads", op="append"),
        node("Collect rejected", "n8n-nodes-base.merge", [2440, 220], {}, 3),
        code("Format rejected", [2660, 220], """
return $input.all().filter(i => i.json.place_id).map(({ json: l }) => ({ json: {
  batch_date: l.batch_date, reason: l.reject_reason, place_id: l.place_id,
  business_name: l.business_name, phone: l.phone, city: l.city } }));
"""),
        sheet("Append to Rejected", [2880, 220], "Rejected", op="append"),
        node("All done", "n8n-nodes-base.merge", [3100, 540], {"numberInputs": 3}, 3),
        code("Summary", [3320, 540], SUMMARY_JS, executeOnce=True),
        code("Log row", [3540, 540], LOG_ROW_JS),
        sheet("Write summary to Log", [3760, 540], "Log", op="append"),
    ],
    "connections": connect(
        ("Every day 02:00", "Read Settings"), ("Run now (webhook)", "Read Settings"),
        ("Read Settings", "Read existing Leads"), ("Read existing Leads", "Read existing Rejected"),
        ("Read existing Rejected", "Build Apify input"),
        # A Merge waits until every other branch is done, so the summary always runs last.
        ("Read existing Rejected", "All done", 0, 2), ("Append to Leads", "All done", 0, 0),
        ("Append to Rejected", "All done", 0, 1), ("All done", "Summary"),
        ("Build Apify input", "Apify: scrape Google Maps"), ("Apify: scrape Google Maps", "Normalize & screen"),
        ("Normalize & screen", "Passed basic checks?"),
        ("Passed basic checks?", "Numverify: line type", 0, 0), ("Passed basic checks?", "Collect rejected", 1, 1),
        ("Numverify: line type", "Apply line type"), ("Apply line type", "Mobile?"),
        ("Mobile?", "Gemini: write SMS", 0, 0), ("Mobile?", "Collect rejected", 1, 0),
        ("Gemini: write SMS", "Check draft"), ("Check draft", "Gemini: AI check"),
        ("Gemini: AI check", "Read AI verdict"), ("Read AI verdict", "Passed AI check?"),
        ("Passed AI check?", "Drafts ready", 0, 0), ("Passed AI check?", "Gemini: rewrite SMS", 1, 0),
        ("Gemini: rewrite SMS", "Check rewrite"), ("Check rewrite", "Gemini: AI check again"),
        ("Gemini: AI check again", "Read second verdict"), ("Read second verdict", "Drafts ready", 0, 1),
        ("Drafts ready", "Build Leads row"), ("Build Leads row", "Append to Leads"),
        ("Collect rejected", "Format rejected"), ("Format rejected", "Append to Rejected"),
        ("Summary", "Log row"), ("Log row", "Write summary to Log"),
    ),
}

# ---------- Workflow 2: approve & import ----------
PICK_JS = r"""
// Today's (or ?batch=) PENDING leads, split into approved / not approved.
const batch = $('Approve link').first().json.query?.batch || $now.setZone('America/Chicago').toFormat('yyyy-MM-dd');
const rows = $input.all().map(i => i.json).filter(r => r.status === 'PENDING' && String(r.batch_date) === batch);
const approved = rows.filter(r => r.approve === true || String(r.approve).toUpperCase() === 'TRUE');
return [{ json: { batch, rows, approved, count: approved.length } }];
"""

HUBSPOT_BODY = ("={{ JSON.stringify({ inputs: $json.approved.map(r => ({ idProperty: 'google_place_id', id: r.place_id, "
                "properties: { firstname: r.business_name, company: r.business_name, phone: '+' + String(r.phone).replace(/\\D/g, ''), website: r.website, "
                "address: r.address, city: r.city, sms_draft: r.sms_draft, hs_lead_status: 'NEW', "
                "lifecyclestage: 'lead' } })) }) }}")

STATUS_JS = r"""
// Matches HubSpot's answer back to each Sheet row.
const { rows } = $('Pick batch').first().json;
let resp = null;
try { resp = $('HubSpot: upsert contacts').first().json } catch (e) {}
const ids = {};
for (const r of resp?.results || []) ids[r.properties?.google_place_id || r.id] = r.id;
const err = resp?.error ? (resp.error.message || JSON.stringify(resp.error)).slice(0, 200) : '';
const out = rows.map(r => {
  const approved = r.approve === true || String(r.approve).toUpperCase() === 'TRUE';
  const id = ids[r.place_id];
  return { json: { place_id: r.place_id, status: !approved ? 'SKIPPED' : id ? 'IMPORTED' : 'FAILED',
                   hubspot_id: id || (approved ? ('error: ' + (err || 'not returned by HubSpot')) : '') } };
});
return out;
"""

REPORT_JS = r"""
// Runs after the "All done" merge, so after the updates. Builds the page the approver sees.
let rows = [];
try { rows = $('Set statuses').all().map(i => i.json) } catch (e) {}
const { batch } = $('Pick batch').first().json;
const n = s => rows.filter(r => r.status === s).length;
const message = `Batch ${batch}: ${n('IMPORTED')} imported to HubSpot, ${n('SKIPPED')} skipped, ${n('FAILED')} failed` +
  (rows.length ? '' : ' (no pending leads for this batch)');
const html = `<!doctype html><meta name=viewport content="width=device-width"><title>Batch approved</title>
<body style="font-family:system-ui;max-width:560px;margin:60px auto;padding:0 20px;line-height:1.5">
<h1 style="font-size:22px">Batch ${batch}</h1><p>${message}.</p>
<p style="color:#666">Statuses are written back to the Leads tab. Failures are listed there with the reason.</p></body>`;
return [{ json: { message, html } }];
"""

wf2 = {
    "name": "[LeadGen] 2 - Approve & Import",
    "nodes": [
        webhook("Approve link", [0, 100], "leadgen-approve", "responseNode"),
        sheet("Read Leads", [220, 100], "Leads", alwaysOutputData=True),
        code("Pick batch", [440, 100], PICK_JS),
        node("Anything approved?", "n8n-nodes-base.if", [660, 0], {
            "conditions": {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
                           "conditions": [{"id": "c1", "leftValue": "={{ $json.count }}", "rightValue": 0,
                                           "operator": {"type": "number", "operation": "gt"}}],
                           "combinator": "and"}, "looseTypeValidation": True, "options": {}}, 2.2),
        http("HubSpot: upsert contacts", [880, -100], "hubspot", HUBSPOT_URL, "POST", body=HUBSPOT_BODY,
             onError="continueRegularOutput"),
        node("Wait for both paths", "n8n-nodes-base.merge", [1100, 0], {}, 3),
        code("Set statuses", [1320, 0], STATUS_JS, executeOnce=True),
        sheet("Update Leads tab", [1540, 0], "Leads", op="update", match=["place_id"]),
        node("All done", "n8n-nodes-base.merge", [1760, 300], {}, 3),
        code("Report", [1980, 300], REPORT_JS, executeOnce=True),
        code("Log row", [2200, 300], LOG_ROW_JS),
        sheet("Write to Log", [2420, 300], "Log", op="append"),
        node("Show result page", "n8n-nodes-base.respondToWebhook", [2640, 300], {
            "respondWith": "text", "responseBody": "={{ $('Report').first().json.html }}",
            "options": {"responseHeaders": {"entries": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}]}}},
            1.1),
    ],
    "connections": connect(
        ("Approve link", "Read Leads"), ("Read Leads", "Pick batch"),
        ("Pick batch", "Anything approved?"), ("Pick batch", "All done", 0, 1), ("Update Leads tab", "All done", 0, 0),  # Merge waits: report runs last
        ("All done", "Report"),
        ("Anything approved?", "HubSpot: upsert contacts", 0, 0), ("Anything approved?", "Wait for both paths", 1, 1),
        ("HubSpot: upsert contacts", "Wait for both paths", 0, 0),
        ("Wait for both paths", "Set statuses"), ("Set statuses", "Update Leads tab"),
        ("Report", "Log row"), ("Log row", "Write to Log"), ("Write to Log", "Show result page"),
    ),
}


# ---------- sticky notes (plain-language labels on the canvas) ----------
def sticky(name, x, y, w, h, text, color=1):
    return node(name, "n8n-nodes-base.stickyNote", [x, y], {"content": text, "width": w, "height": h, "color": color})


wf1["nodes"] += [
    sticky("Note: start", -60, -160, 880, 500,
           "## 1. Start and read the Sheet\nRuns every night at 02:00, or right away from the **Run now** link.\n"
           "Reads the Settings tab (niche, city, how many leads) and the leads and rejects already saved, "
           "so the same business is never processed twice.", 7),
    sticky("Note: find", 860, -160, 840, 300,
           "## 2. Find businesses\nSearches Google Maps through Apify for each active Settings row (spend capped at $0.50 a run). "
           "Cleans the data, skips businesses seen before, and sets aside closed ones and ones with no US phone.", 5),
    sticky("Note: mobile", 1740, -260, 620, 300,
           "## 3. Can it receive a text?\nNumverify checks each number. Only mobiles continue. "
           "Landlines go to the Rejected tab with the reason.", 5),
    sticky("Note: write", 2400, -360, 400, 300,
           "## 4. AI writes the SMS\nGemini writes a short, personal text from the business's own details. "
           "Broken or too-long text gets a safe standard message.", 6),
    sticky("Note: check", 2840, -360, 1500, 400,
           "## 5. AI fact-check\nA second Gemini call checks the text against the real data: no invented names, "
           "no wrong or rounded-up numbers, not pushy, no links.\n"
           "**Fails?** One rewrite using the reason, then checked again. Still failing: safe standard message. "
           "If the check can't run, the text is kept and flagged for the human.", 6),
    sticky("Note: save", 4380, -360, 620, 300,
           "## 6. Save for morning approval\nEach lead goes to the Leads tab as PENDING, ticked, "
           "with a check_note explaining what the AI check did.", 4),
    sticky("Note: rejected", 2400, 60, 620, 300,
           "## Rejected leads\nClosed, no US phone, invalid or landline numbers are written to the Rejected tab "
           "with the reason. This is normal, not an error.", 3),
    sticky("Note: report", 3060, 380, 840, 300,
           "## 7. Nightly report\nWaits until everything above is finished, counts what happened, "
           "and writes the summary plus the approval link to the Log tab.", 4),
]

wf2["nodes"] += [
    sticky("Note: link", -40, -60, 620, 300,
           "## 1. Approval link clicked\nReads the Leads tab and picks this batch's PENDING leads. "
           "Ticked ones get imported; unticked ones get skipped.", 7),
    sticky("Note: import", 620, -260, 1060, 400,
           "## 2. Import into HubSpot\nOne call adds or updates all approved leads, keyed on the Google place ID, "
           "so a business never becomes two contacts. Each Sheet row is then marked IMPORTED (with the HubSpot ID), "
           "SKIPPED or FAILED (with the reason).", 5),
    sticky("Note: result", 1720, 140, 1060, 300,
           "## 3. Result page\nWaits for the import to finish, then shows the approver a short page "
           "(imported / skipped / failed) and writes the same line to the Log tab.", 4),
]

wf3["nodes"] += [
    sticky("Note: errors", -40, -160, 620, 300,
           "## Error handler\nRuns whenever workflow 1 or 2 crashes (for example a service is down or a key stopped working). "
           "Writes which workflow, which step and the error message to the Log tab.", 3),
]


# ---------- deploy ----------
def api(method, path, body=None):
    req = urllib.request.Request(N8N + "/api/v1" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-N8N-API-KEY": env("N8N_API"), "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read() or b"{}")


def deploy(wf, settings):
    existing = {w["name"]: w["id"] for w in api("GET", "/workflows?limit=250")["data"]}
    body = {"name": wf["name"], "nodes": wf["nodes"], "connections": wf["connections"], "settings": settings}
    if wf["name"] in existing:
        wid = existing[wf["name"]]
        api("POST", f"/workflows/{wid}/deactivate")
        api("PUT", f"/workflows/{wid}", body)
    else:
        wid = api("POST", "/workflows", body)["id"]
    api("POST", f"/workflows/{wid}/activate")
    print("deployed", wf["name"], wid)
    return wid


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--hubspot-cred" in args:
        CRED["hubspot"]["httpHeaderAuth"]["id"] = args[args.index("--hubspot-cred") + 1]
    out = ROOT / "workflows"
    out.mkdir(exist_ok=True)
    files = [("3-error-handler", wf3), ("1-source-and-prepare", wf1), ("2-approve-and-import", wf2)]
    for fname, wf in files:
        (out / f"{fname}.json").write_text(json.dumps(wf, indent=2), encoding="utf-8")
    # same helpers the workflow runs, for tests/judge_check.js
    (ROOT / "tests" / "_helpers.js").write_text(
        SMS_HELPERS + "\nmodule.exports = { judgeRequest, verdictOf, usable, textOf, fallback, OPT_OUT };", encoding="utf-8")
    if "--no-deploy" in args:
        sys.exit()
    base = {"executionOrder": "v1", "timezone": "America/Chicago", "saveExecutionProgress": True}
    err_id = deploy(wf3, base)
    deploy(wf1, {**base, "errorWorkflow": err_id})
    if CRED["hubspot"]["httpHeaderAuth"]["id"]:
        deploy(wf2, {**base, "errorWorkflow": err_id})
    else:
        print("skipped workflow 2: pass --hubspot-cred <n8n credential id>")
