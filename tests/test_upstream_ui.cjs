const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
function app() {
  const html = fs.readFileSync(require('node:path').join(__dirname, '../web/static/index.html'), 'utf8');
  const scripts = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)].map(m => m[1]);
  for (const script of scripts) new vm.Script(script);
  const context = {localStorage: {getItem: () => null}, setTimeout: () => {}, alert: () => {}};
  vm.createContext(context);
  vm.runInContext(scripts.find(s => s.includes('function helixApp()')), context);
  return context.helixApp();
}
const response = id => ({ok: true, json: async () => ({path: id, content: id})});
test('slow skill A cannot replace B or be saved into B', async () => {
  const ui = app(), pending = {};
  ui.api = url => new Promise(resolve => pending[url] = resolve);
  const first = ui.openSkill('A'), second = ui.openSkill('B');
  pending['/api/skills/B'](response('B')); await second;
  pending['/api/skills/A'](response('A')); await first;
  assert.equal(ui.selectedSkillId, 'B'); assert.equal(ui.skillContent, 'B');
  let saved;
  ui.api = async (url, opts) => { saved = [url, JSON.parse(opts.body)]; return response('B'); };
  ui.loadSkills = async () => {};
  await ui.saveSkill();
  assert.deepEqual(saved, ['/api/skills/B', {content: 'B'}]);
});
test('save is blocked while a skill is loading', async () => {
  const ui = app(); let calls = 0;
  ui.selectedSkillId = 'A'; ui.skillLoading = true;
  ui.api = async () => { calls++; };
  await ui.saveSkill(); assert.equal(calls, 0);
});
test('saving A while switching to B does not replace B metadata', async () => {
  const ui = app(); let finish;
  ui.selectedSkillId = 'A'; ui.skillContent = 'A';
  ui.api = async (url, opts) => opts ? new Promise(resolve => finish = resolve) : response('B');
  const save = ui.saveSkill(); await ui.openSkill('B'); finish(response('A')); await save;
  assert.equal(ui.selectedSkillPath, 'B'); assert.equal(ui.skillOriginalContent, 'B');
});
test('validation errors are readable and both dashboards remain routable', () => {
  const ui = app();
  assert.equal(ui.skillApiError({detail: [{loc: ['body', 'name'], msg: 'Required'}]}, 'Error'), 'body.name: Required');
  const called = [];
  for (const method of ['loadJobs','loadJobsStatus','loadCompanies','loadJobsSettings','loadSkills','loadFileTree']) ui[method] = () => called.push(method);
  for (const page of ['jobs','skills','files']) ui.onPageChange(page);
  assert.deepEqual(called, ['loadJobs','loadJobsStatus','loadCompanies','loadJobsSettings','loadSkills','loadFileTree']);
});
const pendingTurn = ui => {
  ui.thinking = true;
  ui.chatMessages = [{id: 1, role: 'user', content: 'hi'}, {id: 2, role: 'assistant', content: ''}];
};
test('chat errors end the turn and show in the reply bubble, with or without done', () => {
  for (const event of [{error: 'Rate limit exceeded'}, {error: 'Message blocked', done: true}]) {
    const ui = app(); pendingTurn(ui); ui.wsStatus = 'connected';
    ui.handleWsMessage(event);
    assert.equal(ui.thinking, false);
    assert.equal(ui.chatMessages[1].content, event.error);
    assert.equal(ui.wsStatus, 'connected');
  }
  const ui = app();
  ui.handleWsMessage({error: 'Unauthorized'});
  assert.equal(ui.wsStatus, 'auth error');
});
test('a dropped chat socket does not leave the UI thinking forever', () => {
  const ui = app(); pendingTurn(ui);
  ui.onWsClose();
  assert.equal(ui.thinking, false);
  assert.equal(ui.wsStatus, 'disconnected');
  assert.equal(ui.chatMessages[1].content, '[Connection lost]');
});
test('job links only allow http(s) URLs', () => {
  const ui = app();
  assert.equal(ui.safeUrl('https://example.com/job/1'), 'https://example.com/job/1');
  assert.equal(ui.safeUrl('http://example.com'), 'http://example.com');
  for (const bad of ['javascript:alert(1)', ' JavaScript:alert(1)', 'data:text/html,x', '', null, undefined]) {
    assert.equal(ui.safeUrl(bad), null);
  }
});
