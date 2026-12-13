// Writes approved category changes into Actual. The only code in this app that
// changes anything in Actual; it runs only when someone clicks Approve.
//
// Input (JSON on stdin): { serverURL, password, syncId, budgetPassword, dataDir,
//   outFile, changes: [{ id, account, date, expectAmount, expectCategory,
//                        category?, subtransactions?: [{amount, category, notes}] }] }
// Each change is skipped, not forced, if the transaction no longer looks the
// way it did when it was approved (amount, category, already split).
// Output (outFile): { results: [{ id, ok, message }] }

for (const level of ['log', 'info', 'debug', 'warn']) {
  console[level] = (...args) => process.stderr.write(args.map(String).join(' ') + '\n');
}

import { writeFileSync, mkdirSync, renameSync } from 'node:fs';

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

function fail(message) {
  process.stderr.write(`ERROR: ${message}\n`);
  process.exit(1);
}

const cfg = await readStdin();
const api = await import('@actual-app/api');
mkdirSync(cfg.dataDir, { recursive: true, mode: 0o700 });

try {
  await api.init({ dataDir: cfg.dataDir, serverURL: cfg.serverURL, password: cfg.password });
} catch (e) {
  fail(`could not sign in to the Actual server: ${e?.message || e}`);
}
try {
  await api.downloadBudget(cfg.syncId, cfg.budgetPassword ? { password: cfg.budgetPassword } : undefined);
} catch (e) {
  fail(`could not open the budget: ${e?.message || e}`);
}

const results = [];
for (const change of cfg.changes || []) {
  try {
    const txns = await api.getTransactions(change.account, change.date, change.date);
    const t = txns.find((x) => x.id === change.id);
    if (!t) {
      results.push({ id: change.id, ok: false, message: 'not found in Actual (deleted or moved?)' });
      continue;
    }
    if (t.amount !== change.expectAmount) {
      results.push({ id: change.id, ok: false, message: 'the amount changed in Actual since; left alone' });
      continue;
    }
    if (t.is_parent || (t.subtransactions && t.subtransactions.length)) {
      results.push({ id: change.id, ok: false, message: 'already split in Actual; left alone' });
      continue;
    }
    if ((t.category || null) !== (change.expectCategory || null)) {
      results.push({ id: change.id, ok: false, message: 'the category was changed in Actual since; left alone' });
      continue;
    }
    if (change.subtransactions && change.subtransactions.length > 1) {
      const total = change.subtransactions.reduce((s, x) => s + x.amount, 0);
      if (total !== t.amount) {
        results.push({ id: change.id, ok: false, message: 'split parts do not add up to the charge' });
        continue;
      }
      await api.updateTransaction(change.id, {
        category: null,
        subtransactions: change.subtransactions.map((s) => ({
          amount: s.amount, category: s.category || null, notes: (s.notes || '').slice(0, 200),
        })),
      });
    } else {
      await api.updateTransaction(change.id, { category: change.category || null });
    }
    results.push({ id: change.id, ok: true, message: 'updated' });
  } catch (e) {
    results.push({ id: change.id, ok: false, message: `Actual refused the change: ${e?.message || e}` });
  }
}

try {
  await api.sync();
} catch (e) {
  fail(`changes were made but could not be sent to the Actual server: ${e?.message || e}`);
} finally {
  try { await api.shutdown(); } catch { /* ignore */ }
}

const tmp = `${cfg.outFile}.part`;
writeFileSync(tmp, JSON.stringify({ results }), { mode: 0o600 });
renameSync(tmp, cfg.outFile);
process.exit(0);
