// Bookmark for wegmans.com -> My Orders & Receipts. Reads the in-store receipts
// the page shows (in this browser, signed in as you), opens each one in a hidden
// frame to read its departments and items, and saves them as a JSON file for
// Family Finance -> Review -> Import Wegmans receipts. Nothing is sent anywhere.
// Full-line comments are removed when the bookmark link is made; don't put
// comments at the end of a code line.
(async () => {
const sleep = ms => new Promise(r => setTimeout(r, ms));
const money = s => parseFloat(String(s || '').replace(/[^0-9.\-]/g, ''));
const iso = d => d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
if (!/(^|\.)wegmans\.com$/.test(location.hostname)) { alert('Open wegmans.com, sign in, and go to My Orders & Receipts first.'); return; }
if (!location.pathname.startsWith('/account/order-history') || location.pathname.includes('/purchase-details/')) {
alert('Opening My Orders & Receipts. When it has loaded, click the bookmark again.');
location.href = '/account/order-history';
return;
}
const answer = prompt('Save Wegmans in-store receipts from the last how many days? Or type a start date, like 10/15/2026, to get only receipts from that day on.', '60');
if (answer === null) return;
let cutoff = new Date(); cutoff.setHours(0, 0, 0, 0);
// A date (10/15/2026 or 2026-10-15) or a number of days
const asDate = /[\/-]/.test(answer) ? new Date(/^\d{4}-\d{1,2}-\d{1,2}$/.test(answer.trim()) ? answer.trim() + 'T00:00:00' : answer) : null;
if (asDate && isNaN(asDate)) { alert("That date wasn't understood. Try 10/15/2026, or a number of days."); return; }
if (asDate && asDate > cutoff) { alert('That date is in the future.'); return; }
const days = asDate ? Math.max(1, Math.round((cutoff - asDate) / 86400000)) : Math.max(1, Math.min(1100, parseInt(answer, 10) || 60));
if (asDate) cutoff = asDate; else cutoff.setDate(cutoff.getDate() - days);
const box = document.createElement('div');
box.style.cssText = 'position:fixed;z-index:2147483647;top:16px;right:16px;max-width:320px;padding:14px 16px;background:#fff;color:#222;border:2px solid #ce3e30;border-radius:10px;font:14px/1.4 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.25)';
const text = document.createElement('div');
const stop = document.createElement('button');
stop.textContent = 'Stop';
stop.style.cssText = 'margin-top:8px;padding:4px 14px;border:1px solid #ce3e30;border-radius:6px;background:#fff;color:#ce3e30;font:inherit;cursor:pointer';
let stopped = false;
stop.onclick = () => { stopped = true; stop.disabled = true; stop.textContent = 'Stopping…'; };
box.append(text, stop);
document.body.appendChild(box);
const say = t => { text.textContent = 'Family Finance: ' + t; };
const links = () => [...document.querySelectorAll('a[href*="/purchase-details/"]')];
// No word boundaries: a table row's cells run together ("SpringfieldOct 28, 2026In store")
const MONTH_DAY_YEAR = /(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}/;
// A receipt's date from its row: the link itself (narrow card layout) or the
// table row it sits in (wide layout, where the link is just the View button)
const dateOf = a => {
let row = a.closest('tr, li') || a;
while (!MONTH_DAY_YEAR.test(row.textContent) && row.parentElement && row.parentElement.querySelectorAll('a[href*="/purchase-details/"]').length === 1) row = row.parentElement;
const m = row.textContent.match(MONTH_DAY_YEAR);
return m ? new Date(m[0].replace(/\s+/g, ' ')) : null;
};
const waitFor = async (test, ms) => { for (let t = 0; t < ms; t += 250) { const v = test(); if (v) return v; await sleep(250); } return test() || null; };
try {
const sel = document.querySelector('select#sort-by-input, select[aria-label="Filter Orders"]');
if (sel && sel.value !== 'In-Store Orders') {
say('switching to in-store receipts…');
Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, 'In-Store Orders');
sel.dispatchEvent(new Event('change', { bubbles: true }));
await sleep(1500);
}
if (!await waitFor(() => links().length, 15000)) { say('no receipts found on this page. Are you signed in, with In-Store Orders picked?'); return; }
// Start from the newest receipts (page 1)
for (let back = 0; back < 60; back++) {
const prev = document.querySelector('button[aria-label="Previous page"]');
if (!prev || prev.getAttribute('aria-disabled') === 'true' || prev.disabled) break;
say('going to the newest receipts…');
const top = links()[0] && links()[0].getAttribute('href');
prev.click();
if (!await waitFor(() => links()[0] && links()[0].getAttribute('href') !== top, 15000)) break;
}
// A receipt opened straight from its address only loads if it's on the first
// page of the list, so each receipt is opened by clicking it in the list (the
// site then has it in hand), read, and the list brought back with Back.
const read = (doc, id) => {
const head = doc.querySelector('header time[datetime]').closest('header');
const when = new Date(head.querySelector('time').getAttribute('datetime'));
const where = (head.querySelector('span:last-child') || {}).textContent || '';
const totalDt = [...doc.querySelectorAll('aside dt')].find(dt => /^total:?$/i.test(dt.textContent.trim()));
const items = [];
const done = new Set();
for (const el of doc.querySelectorAll('data[aria-description$="total price"]')) {
const li = el.closest('li');
if (!li || done.has(li)) continue;
done.add(li);
const nameEl = li.querySelector('p[id^="shopping-list-"]');
const qtyEl = li.querySelector('data[aria-live]');
const list = li.closest('ul');
const heading = list && list.previousElementSibling;
items.push({
name: nameEl ? nameEl.textContent.trim() : (el.getAttribute('aria-description') || '').replace(/ total price$/, ''),
price: money(el.getAttribute('value')),
quantity: qtyEl ? (parseInt(qtyEl.getAttribute('value'), 10) || 1) : 1,
department: heading && /^H[1-6]$/.test(heading.tagName) ? heading.textContent.trim() : ''
});
}
return { id: id, date: isNaN(when) ? null : iso(when), store: where.split('・')[0].trim(),
total: totalDt && totalDt.nextElementSibling ? money(totalDt.nextElementSibling.textContent) : null, items: items };
};
const receipts = [];
const seen = new Set();
let failed = 0;
let undated = false;
let pages = 0;
let why = 'stopped';
for (let page = 1; page <= 60 && !stopped; page++) {
pages = page;
say('finding receipts… page ' + page);
let older = false;
const here = [];
for (const a of links()) {
const id = a.getAttribute('href').split('/').pop();
const when = dateOf(a);
// Without a date there's no telling where the range ends: stop looking
if (!when || isNaN(when)) { undated = true; break; }
if (when < cutoff) { older = true; continue; }
if (!seen.has(id)) { seen.add(id); here.push(id); }
}
const pageFirst = links()[0] && links()[0].getAttribute('href');
let lost = false;
for (const id of here) {
if (stopped) break;
say('reading receipt ' + (receipts.length + failed + 1) + ' (page ' + page + ')…');
const a = links().find(l => l.getAttribute('href').split('/').pop() === id);
if (!a) { failed++; continue; }
a.click();
const ok = await waitFor(() => location.pathname.includes(id) && document.querySelector('aside dl') && document.querySelector('header time[datetime]'), 20000);
if (ok) { await sleep(400); receipts.push(read(document, id)); } else failed++;
if (location.pathname.includes('/purchase-details/')) history.back();
if (!await waitFor(() => links().length && links()[0].getAttribute('href') === pageFirst, 15000)) { lost = true; break; }
await sleep(300);
}
if (lost) { why = "the list didn't come back after opening a receipt"; break; }
if (stopped) break;
if (older) { why = asDate ? 'reached ' + asDate.toLocaleDateString() : 'reached ' + days + ' days back'; break; }
if (undated) { why = "a receipt date couldn't be read"; break; }
// The Next button can lag behind the list for a moment: give it a few seconds
const next = await waitFor(() => { const b = document.querySelector('button[aria-label="Next page"]'); return b && b.getAttribute('aria-disabled') !== 'true' && !b.disabled ? b : null; }, links().length >= 10 ? 5000 : 0);
if (!next) { why = 'that was the last page'; break; }
let moved = false;
for (let attempt = 0; attempt < 2 && !moved; attempt++) {
next.click();
moved = !!await waitFor(() => links()[0] && links()[0].getAttribute('href') !== pageFirst, 15000);
}
if (!moved) { why = "the Next page button didn't respond"; break; }
}
if (!receipts.length) {
stop.remove();
say(stopped ? 'stopped; nothing saved.' : undated ? "couldn't read the receipt dates on this page, so nothing was saved. Wegmans may have changed the page." : failed ? "couldn't open any receipts. Try again in a few minutes." : 'no receipts in the last ' + days + ' days.');
return;
}
stop.remove();
if (stopped) why = 'you clicked Stop';
const out = { source: 'wegmans', version: 1, bookmark: 5, saved: new Date().toISOString(), days: days, pages: pages, ended: why, receipts: receipts };
save(out);
say(receipts.length + ' receipt' + (receipts.length === 1 ? '' : 's') + ' saved to your downloads, from ' + pages + ' page' + (pages === 1 ? '' : 's') + ' of the list (it stopped looking because ' + why + ')' + (failed ? '; ' + failed + ' could not be read, try again later' : '') + '. Upload the file on Review → Import Wegmans receipts.');
setTimeout(() => box.remove(), 30000);
} catch (e) {
say('stopped: ' + e.message);
}
function save(data) {
const blob = new Blob([JSON.stringify(data, null, 1)], { type: 'application/json' });
const a = document.createElement('a');
a.href = URL.createObjectURL(blob);
a.download = 'wegmans-receipts-' + iso(new Date()) + '.json';
document.body.appendChild(a);
a.click();
setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 5000);
}
})();
