const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(require('node:path').join(__dirname, '../app.js'), 'utf8');
const update = source.slice(source.indexOf('  async function checkUpdate('), source.indexOf('  function movePeriod('));

const release = {success: true, hasUpdate: true, canApply: true, latestVersion: '2.3.2', releaseDigest: 'sha256:' + 'a'.repeat(64)};

function scenario(overrides = {}) {
  const elements = new Map(['updateStatus', 'updateBanner', 'quickInput'].map(id => [id, {id, textContent: '', value: '', hidden: true}]));
  const calls = [];
  const context = {
    availableRelease: null, checkingUpdate: false, working: false, writing: false, savingEvent: false, readOnly: false, draft: null,
    information: {version: '2.3.1'}, writeQueue: Promise.resolve(), view: 'weekly', selected: '2026-11-25',
    $: id => elements.get(id) || null,
    document: {querySelector: () => null},
    setWorking: value => { context.working = value; },
    updateControls() {}, toast: () => {}, check: result => { if (!result.success) throw new Error(result.message); return result; },
    confirmAction: async () => true,
    api: {check_update: async () => release,
      apply_update: async (...args) => { calls.push(JSON.stringify(args)); return {success: true}; }}
  };
  Object.assign(context, overrides);
  vm.createContext(context);
  vm.runInContext(update, context);
  return {context, elements, calls};
}

(async () => {
  const main = scenario();
  await main.context.checkUpdate(true);
  await main.context.checkUpdate();
  assert.equal(main.calls.length, 0);
  assert.equal(main.elements.get('updateBanner').hidden, false);
  await Promise.all([main.context.applyUpdate(), main.context.applyUpdate()]);
  assert.deepEqual(main.calls.map(JSON.parse), [['2.3.2', release.releaseDigest, {view: 'weekly', date: '2026-11-25'}]]);

  for (const flags of [{draft: {title: 'Unsaved edit'}}, {working: true}, {writing: true}, {savingEvent: true}, {readOnly: true},
    {document: {querySelector: () => ({open: true})}}, {confirmAction: async () => false}]) {
    const blocked = scenario();
    await blocked.context.checkUpdate(true);
    Object.assign(blocked.context, flags);
    await blocked.context.applyUpdate();
    assert.equal(blocked.calls.length, 0);
  }
  const pending = scenario();
  await pending.context.checkUpdate(true);
  pending.elements.get('quickInput').value = '아직 입력 중';
  await pending.context.applyUpdate();
  assert.equal(pending.calls.length, 0);
  pending.elements.get('quickInput').value = '';
  pending.context.confirmAction = async () => { pending.context.writing = true; return true; };
  await pending.context.applyUpdate();
  assert.equal(pending.calls.length, 0);

  for (const result of [{success: false, message: 'offline'}, {...release, canApply: false}, {...release, hasUpdate: false}]) {
    const unavailable = scenario();
    unavailable.context.api.check_update = async () => result;
    await unavailable.context.checkUpdate();
    await unavailable.context.applyUpdate();
    assert.equal(unavailable.elements.get('updateBanner').hidden, true);
    assert.equal(unavailable.calls.length, 0);
  }
  const failed = scenario();
  await failed.context.checkUpdate();
  const apply = failed.context.api.apply_update;
  failed.context.api.apply_update = async () => ({success: false, message: 'hash mismatch'});
  await failed.context.applyUpdate();
  assert.equal(failed.context.working, false);
  assert.match(failed.elements.get('updateStatus').textContent, /hash mismatch/);
  failed.context.api.apply_update = apply;
  await failed.context.applyUpdate();
  assert.equal(failed.calls.length, 1);

  const changed = scenario();
  await changed.context.checkUpdate();
  const next = {...release, latestVersion: '2.3.3'};
  let attempts = 0;
  changed.context.api.apply_update = async () => { attempts++; return {refreshRequired: true}; };
  changed.context.api.check_update = async () => next;
  await changed.context.applyUpdate();
  assert.equal(attempts, 1);
  assert.match(changed.elements.get('updateStatus').textContent, /2\.3\.3/);
  const snapshot = (title, revision) => ({events: [{title}], deletedEvents: [], settings: {}, revision});
  const undoContext = {state: snapshot('C', 3), history: [snapshot('A', 1), snapshot('B', 2)],
    working: false, writing: false, readOnly: false, writeQueue: Promise.resolve(), structuredClone,
    updateControls() {}, render() {}, savedStatus() {}, toast() {}, $: () => ({}), check: r => r,
    api: {save_persistent_data: async (json, revision) => ({snapshot: {...JSON.parse(json), revision: revision + 1}})}};
  vm.createContext(undoContext);
  vm.runInContext(source.slice(source.indexOf('  function commit('), source.indexOf('  async function confirmAction(')), undoContext);
  await Promise.all([undoContext.undo(), undoContext.undo(), undoContext.undo()]);
  assert.equal(undoContext.state.events[0].title, 'A');
  assert.equal(undoContext.history.length, 0);
  console.log('Update checks, explicit consent, busy and unsaved work, stale release, failure and retry passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
