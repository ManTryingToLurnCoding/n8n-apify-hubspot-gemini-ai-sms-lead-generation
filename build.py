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

CHECK_SMS_JS = r"""
// Validates the AI text; falls back to a safe template so no lead is lost.
const leads = $('Mobile?').all(0);
const OPT_OUT = ' Reply STOP to opt out.';
return $input.all().map((r, i) => {
  const l = leads[i].json;
  const c = r.json.candidates?.[0] || {};
  let sms = (c.content?.parts || []).map(p => p.text).join('').trim().replace(/^"|"$/g, '');
  const ok = sms && c.finishReason === 'STOP' && sms.length <= 280 && !/https?:|\[|\{/.test(sms);
  if (!ok) sms = `Hi, ${l.sender_name} from ${l.agency_name} here. We help ${l.category || 'local'} businesses in ${l.city} get ${l.offer}. Open to a quick chat?`;
  return { json: {
    batch_date: l.batch_date, status: 'PENDING', approve: true, place_id: l.place_id, business_name: l.business_name,
    category: l.category, phone: l.phone, line_type: l.line_type, website: l.website, address: l.address,
    city: l.city, rating: l.rating, sms_draft: sms + OPT_OUT, hubspot_id: '' } };
});
"""

SUMMARY_JS = r"""
// Runs last (after the "All done" merge). Counts what happened and writes the approval link.
const count = (n, f = i => i.json.place_id) => { try { return $(n).all().filter(f).length } catch (e) { return 0 } };
const rows = n => { try { return $(n).all().map(i => i.json).filter(j => j.place_id) } catch (e) { return [] } };
const scraped = count('Apify: scrape Google Maps', i => i.json.placeId);
const kept = count('Normalize & screen');
const rejected = rows('Format rejected');
const ready = count('Check SMS');
const reasons = {};
for (const r of rejected) reasons[r.reason] = (reasons[r.reason] || 0) + 1;
const batch = $now.setZone('America/Chicago').toFormat('yyyy-MM-dd');
const why = Object.entries(reasons).map(([k, v]) => `${v} ${k}`).join(', ') || 'none';
return [{ json: { message:
  `Batch ${batch}: scraped ${scraped}, skipped ${scraped - kept} duplicates, rejected ${rejected.length} (${why}), ` +
  `${ready} ready for approval. Review the Leads tab, untick any you don't want, then approve: ${'""" + APPROVE_URL + r"""'}?batch=${batch}` } }];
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
        code("Check SMS", [2660, -200], CHECK_SMS_JS),
        sheet("Append to Leads", [2880, -200], "Leads", op="append"),
        node("Collect rejected", "n8n-nodes-base.merge", [2440, 100], {}, 3),
        code("Format rejected", [2660, 100], """
return $input.all().filter(i => i.json.place_id).map(({ json: l }) => ({ json: {
  batch_date: l.batch_date, reason: l.reject_reason, place_id: l.place_id,
  business_name: l.business_name, phone: l.phone, city: l.city } }));
"""),
        sheet("Append to Rejected", [2880, 100], "Rejected", op="append"),
        node("All done", "n8n-nodes-base.merge", [3100, 400], {"numberInputs": 3}, 3),
        code("Summary", [3320, 400], SUMMARY_JS, executeOnce=True),
        code("Log row", [3540, 400], LOG_ROW_JS),
        sheet("Write summary to Log", [3760, 400], "Log", op="append"),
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
        ("Gemini: write SMS", "Check SMS"), ("Check SMS", "Append to Leads"),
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
    if "--no-deploy" in args:
        sys.exit()
    base = {"executionOrder": "v1", "timezone": "America/Chicago", "saveExecutionProgress": True}
    err_id = deploy(wf3, base)
    deploy(wf1, {**base, "errorWorkflow": err_id})
    if CRED["hubspot"]["httpHeaderAuth"]["id"]:
        deploy(wf2, {**base, "errorWorkflow": err_id})
    else:
        print("skipped workflow 2: pass --hubspot-cred <n8n credential id>")
