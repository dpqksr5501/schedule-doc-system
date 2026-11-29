const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(require('node:path').join(__dirname, '../app.js'), 'utf8');
const update = source.slice(source.indexOf('  async function checkUpdate('), source.indexOf('  function movePeriod('));

async function scenario(overrides = {}, automatic = true, quickText = '') {
  const elements = new Map(['updateStatus', 'updateBanner', 'quickInput'].map(id => [id, {textContent: '', value: '', hidden: true}]));
  let calls = 0;
  elements.get('quickInput').value = quickText;
  const context = {
    availableNotes: null, checkingUpdate: false, working: false, writing: false, readOnly: false, draft: null,
    information: {version: '2.1.5'}, writeQueue: Promise.resolve(),
    $: id => elements.get(id) || null,
    document: {querySelector: () => null},
    setWorking: value => { context.working = value; },
    toast: () => {}, check: result => { if (!result.success) throw new Error(result.message); return result; },
    confirmAction: async () => true,
    api: {check_update: async () => ({success: true, hasUpdate: true, canApply: true, latestVersion: '2.1.6'}),
      apply_update: async () => { calls++; return {success: true}; }}
  };
  Object.assign(context, overrides);
  vm.createContext(context);
  vm.runInContext(update, context);
  await context.checkUpdate(automatic);
  return {context, elements, calls};
}

(async () => {
  const idle = await scenario();
  assert.equal(idle.calls, 0); // Startup offers the release without interrupting work.
  assert.equal(idle.elements.get('updateBanner').hidden, false);
  const manual = await scenario({}, false);
  assert.equal(manual.calls, 1);
  assert.equal((await scenario({}, false, '아직 입력 중')).calls, 0);
  assert.equal((await scenario({confirmAction: async () => false}, false)).calls, 0);
  const editing = await scenario({draft: {title: 'Unsaved edit'}});
  assert.equal(editing.calls, 0);
  assert.equal(editing.elements.get('updateBanner').hidden, false);
  const dialog = await scenario({document: {querySelector: () => ({open: true})}});
  assert.equal(dialog.calls, 0);
  const offline = await scenario({api: {check_update: async () => ({success: false, message: 'offline'})}});
  assert.equal(offline.context.working, false);
  assert.equal(offline.elements.get('updateBanner').hidden, true);
  const failed = await scenario({api: {
    check_update: async () => ({success: true, hasUpdate: true, canApply: true, latestVersion: '2.1.6'}),
    apply_update: async () => ({success: false, message: 'hash mismatch'})}}, false).catch(error => ({error}));
  assert.ok(failed.error);
  assert.match(failed.error.message, /hash mismatch/);
  const unverified = await scenario({api: {check_update: async () => ({success: true, hasUpdate: true, canApply: false})}});
  assert.equal(unverified.calls, 0);
  assert.equal(unverified.context.working, false);
  const readonly = await scenario({readOnly: true});
  assert.equal(readonly.calls, 0);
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
  console.log('Startup update: idle, editing, dialog, offline, failed download, unverified and read-only cases passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
