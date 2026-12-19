// Run with node --test tests/navigation_worker.test.cjs. No browser or network.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const code = fs.readFileSync(path.join(__dirname, '../chrome_extension/background.js'), 'utf8');
const url = 'https://www.youtube.com/results?search_query=C%2B%2B+robotics';

async function worker(options = {}) {
    const created = [], read = [], outbound = [];
    const event = {addListener() {}};
    let receive;
    const port = {
        postMessage: msg => outbound.push(msg),
        onMessage: {addListener: fn => { receive = fn; }},
        onDisconnect: event,
    };
    const win = {id: 9, type: 'normal', focused: true,
        tabs: [{id: 4, active: true, windowId: 9}], ...options.window};
    const chrome = {
        runtime: {id: 'testextension', connectNative: () => port, onStartup: event,
            onInstalled: event, onMessage: event},
        windows: {onFocusChanged: event, onRemoved: event, get: async () => win, getAll: async () => [win]},
        tabs: {
            onActivated: event, onUpdated: event, onRemoved: event, onReplaced: event,
            onMoved: event, onDetached: event, onAttached: event,
            create: async props => {
                created.push(props);
                // User independently opens/focuses tab 7 during the request.
                win.tabs = [{id: 7, active: true, windowId: 9}];
                return {id: 22, windowId: 9};
            },
            get: async id => {
                read.push(id);
                if (options.closed) throw Error('tab closed');
                return {id, windowId: 9, url, status: 'complete', ...options.seen};
            },
        },
    };
    vm.runInNewContext(code, {chrome, URL, crypto: {randomUUID: () => 'epoch'},
        setTimeout: fn => fn(), clearTimeout() {}});
    await new Promise(resolve => setImmediate(resolve));
    const request = async (changes = {}) => {
        const msg = {op: 'open_background', epoch: 'epoch', requestId: 'r1', windowId: 9, url, ...changes};
        await receive(msg);
        return outbound.filter(x => x.op === 'reply' && x.requestId === msg.requestId).at(-1).result;
    };
    return {created, read, outbound, request, win};
}

test('real worker advertises support and only observes its own inactive tab', async () => {
    const w = await worker();
    assert.equal(w.outbound.find(x => x.op === 'tabs_snapshot').backgroundNavigation, true);
    const [a, b] = await Promise.all([w.request(), w.request()]);
    assert.equal(a.status, 'verified');
    assert.equal(a.effect, 'url_loaded');
    assert.equal(b.tabId, 22);
    assert.equal(w.created.length, 1);
    assert.deepEqual({...w.created[0]}, {active: false, windowId: 9, url});
    assert.deepEqual(w.read, [22]);
    assert.equal(w.win.tabs[0].id, 7);
});

test('blank new tab creates once without a URL permission', async () => {
    const w = await worker();
    assert.equal((await w.request({url: ''})).effect, 'tab_created');
    assert.deepEqual({...w.created[0]}, {windowId: 9, active: false});
    assert.deepEqual(w.read, []);
});

test('query encoding may differ while exact YouTube query is preserved', async () => {
    const w = await worker({seen: {url: url.replace('+robotics', '%20robotics') + '&extra=1'}});
    assert.equal((await w.request()).status, 'verified');
});

for (const [label, opts] of [
    ['consent page', {seen: {url: 'https://consent.youtube.com/'}}],
    ['unrelated search', {seen: {url: url + 'else'}}],
    ['missing tab metadata', {seen: {url: undefined}}],
    ['different tab ID', {seen: {id: 7}}],
    ['different window', {seen: {windowId: 8}}],
    ['pending navigation', {seen: {pendingUrl: 'https://example.com'}}],
    ['still loading', {seen: {status: 'loading'}}],
    ['closed tab', {closed: true}],
]) {
    test(label + ' leaves an unverified outcome with no duplicate', async () => {
        const w = await worker(opts);
        assert.equal((await w.request()).status, 'outcome_unknown');
        assert.equal((await w.request()).status, 'outcome_unknown');
        assert.equal(w.created.length, 1);
        assert.ok(w.read.length <= 32 && w.read.every(id => id === 22));
    });
}

test('stale worker, incognito, unsafe addresses and missing ID are rejected before dispatch', async () => {
    for (const [opts, params] of [
        [{window: {incognito: true}}, {}], [{window: {type: 'popup'}}, {}],
        [{}, {epoch: 'stale'}], [{}, {requestId: ''}], [{}, {url: 'file:///etc/hosts'}],
        [{}, {url: 'https://user:pwd@example.org/'}],
    ]) {
        const w = await worker(opts);
        assert.ok(['stale', 'denied'].includes((await w.request(params)).status));
        assert.equal(w.created.length, 0);
    }
});
