// Reads the budget from the Actual server and writes it out as JSON.
// Read-only: it downloads the budget file and never calls anything that writes.
//
// Settings arrive as JSON on stdin (so passwords never show up in `ps` or the
// environment): { serverURL, password, syncId, budgetPassword, dataDir, outFile, test }
// The result goes to outFile. Exit code 0 = ok; otherwise the last stderr line
// starting with "ERROR:" says what went wrong.

// Actual logs freely to stdout; keep everything on stderr so the output stays clean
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

let serverVersion = null;
try {
  const v = await api.getServerVersion();
  serverVersion = v?.version ?? null;
} catch { /* older servers: not essential */ }

try {
  await api.downloadBudget(cfg.syncId, cfg.budgetPassword ? { password: cfg.budgetPassword } : undefined);
} catch (e) {
  fail(`could not open the budget: ${e?.message || e}`);
}

const out = { serverVersion, apiVersion: null, accounts: [], categoryGroups: [], categories: [], payees: [], transactions: [] };
try {
  const pkg = await import('@actual-app/api/package.json', { with: { type: 'json' } });
  out.apiVersion = pkg.default.version;
} catch { /* not essential */ }

try {
  const accounts = await api.getAccounts();
  for (const a of accounts) {
    const balance = await api.getAccountBalance(a.id);
    out.accounts.push({ id: a.id, name: a.name, offbudget: !!a.offbudget, closed: !!a.closed, balance });
  }
  if (!cfg.test) {
    out.categoryGroups = await api.getCategoryGroups();
    out.categories = await api.getCategories();
    out.payees = await api.getPayees();
    for (const a of accounts) {
      const txns = await api.getTransactions(a.id, '1970-01-01', '2999-12-31');
      for (const t of txns) out.transactions.push(t);
    }
  }
} catch (e) {
  fail(`reading the budget failed: ${e?.message || e}`);
} finally {
  try { await api.shutdown(); } catch { /* ignore */ }
}

// Write then rename, so a half-written file is never read
const tmp = `${cfg.outFile}.part`;
writeFileSync(tmp, JSON.stringify(out), { mode: 0o600 });
renameSync(tmp, cfg.outFile);
process.exit(0);
