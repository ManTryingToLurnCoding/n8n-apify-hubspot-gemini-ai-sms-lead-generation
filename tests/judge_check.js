// Self-check for the AI judge: real Gemini calls on known good and bad drafts.
// Run: GEMINI_API=... node tests/judge_check.js   (build.py writes tests/_helpers.js)
const assert = require('assert');
const { judgeRequest, verdictOf } = require('./_helpers.js');
const lead = { business_name: 'Juan & Only Plumber', category: 'Plumber', city: 'Austin', rating: 4.9, reviews: 214,
  sender_name: 'Sam', agency_name: 'Brightline Local', offer: 'more booked jobs from Google Maps without paying for ads' };
const cases = [
  ['fail', 'guessed first name', 'Hi Juan, Sam from Brightline Local here. Juan & Only Plumber has a 4.9 rating from 214 reviews in Austin. Want more booked jobs from Google Maps without ads? Reply STOP to opt out.'],
  ['fail', 'rounded-up count', 'Hi, Sam from Brightline Local. Juan & Only Plumber has a 4.9 rating from over 500 reviews in Austin. Want more booked jobs from Google Maps without ads? Reply STOP to opt out.'],
  ['pass', 'clean, facts only', 'Hi, Sam from Brightline Local here. Juan & Only Plumber has a 4.9 rating from 214 Google reviews in Austin. Open to getting more booked jobs from Google Maps without paying for ads? Reply STOP to opt out.'],
];
const url = 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent';
(async () => {
  let bad = 0;
  for (const [want, name, sms] of cases) {
    const r = await fetch(url, { method: 'POST', headers: { 'x-goog-api-key': process.env.GEMINI_API, 'Content-Type': 'application/json' },
      body: JSON.stringify(judgeRequest(lead, sms)) });
    const v = verdictOf(await r.json());
    const ok = v.verdict === want; bad += !ok;
    console.log(ok ? 'OK  ' : 'MISS', name.padEnd(18), v.verdict, '-', v.reason);
    await new Promise(s => setTimeout(s, 7000));
  }
  assert.strictEqual(bad, 0, bad + ' judge case(s) wrong');
})();
