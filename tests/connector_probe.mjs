// Used by windows/smoke_test.ps1: node probe.mjs <empty folder>
// Makes a throwaway budget there, splits a purchase and reads it back.
import * as api from '@actual-app/api';

await api.init({ dataDir: process.argv[2] });
await api.runImport('probe', async () => {
  const group = (await api.getCategoryGroups())[0];
  const account = await api.createAccount({ name: 'Probe' }, 0);
  const a = await api.createCategory({ name: 'Probe A', group_id: group.id });
  const b = await api.createCategory({ name: 'Probe B', group_id: group.id });
  await api.addTransactions(account, [{ date: '2026-12-01', amount: -1500, payee_name: 'SHOP' }], {});
  const t = (await api.getTransactions(account, '2026-01-01', '2026-12-31'))[0];
  await api.updateTransaction(t.id, {
    category: null, subtransactions: [{ amount: -1000, category: a }, { amount: -500, category: b }],
  });
  const after = (await api.getTransactions(account, '2026-01-01', '2026-12-31'))[0];
  console.log('SPLIT', after.is_parent, after.subtransactions.map((s) => s.amount).join(','));
});
await api.shutdown();
