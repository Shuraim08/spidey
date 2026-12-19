/**
 * SPIDEY Private Chrome MV3 Service Worker Bridge.
 * Communicates strictly over Native Messaging (com.spidey.browser_host) to SPIDEY's local runtime socket.
 * No incognito access, no content scripts, no cookies/history/downloads, no debugger API.
 */

const HOST_NAME = 'com.spidey.browser_host';
const PROTOCOL_VERSION = 1;

const browserEpoch = crypto.randomUUID().slice(0, 12);
const profileId = `${chrome.runtime.id.slice(0, 8)}-${browserEpoch.slice(0, 6)}`;
let nativePort = null;
let backoffMs = 500;
let reconnectTimer = null;
let lastResnapshotTimer = null;

// Track last non-minimized window state per windowId to restore maximized windows accurately
const lastNonMinimizedState = new Map();
const tabRecencyTs = new Map();

function sanitizeTab(tab, win) {
    if (!tab || tab.incognito || (win && win.incognito))
        return null;

    let hostname = '';
    if (typeof tab.url === 'string' && tab.url.length > 0) {
        try {
            const u = new URL(tab.url);
            if (u.protocol === 'http:' || u.protocol === 'https:')
                hostname = u.hostname.toLowerCase();
        } catch (_e) {
            hostname = '';
        }
    }

    return {
        id: tab.id,
        windowId: tab.windowId,
        active: Boolean(tab.active),
        windowFocused: Boolean(win && win.focused),
        windowState: String((win && win.state) || 'normal'),
        hostname,
        title: typeof tab.title === 'string' ? tab.title.slice(0, 180) : '',
        discarded: Boolean(tab.discarded),
        incognito: false,
        lastActiveTs: tabRecencyTs.get(tab.id) || (Date.now() / 1000),
    };
}

async function sendTabsSnapshot() {
    if (!nativePort)
        return;
    try {
        const wins = await chrome.windows.getAll({populate: true});
        const tabsOut = [];
        for (const w of wins) {
            if (w.incognito || w.type !== 'normal')
                continue;
            if (w.state && w.state !== 'minimized')
                lastNonMinimizedState.set(w.id, w.state);
            for (const t of (w.tabs || [])) {
                const clean = sanitizeTab(t, w);
                if (clean)
                    tabsOut.push(clean);
            }
        }
        nativePort.postMessage({
            v: PROTOCOL_VERSION,
            op: 'tabs_snapshot',
            profileId,
            profileAlias: 'chrome',
            epoch: browserEpoch,
            extensionId: chrome.runtime.id,
            backgroundNavigation: true,
            tabs: tabsOut,
        });
    } catch (_err) {
        // Ignore transient window close races
    }
}

function scheduleSnapshot() {
    if (lastResnapshotTimer)
        clearTimeout(lastResnapshotTimer);
    lastResnapshotTimer = setTimeout(() => {
        lastResnapshotTimer = null;
        sendTabsSnapshot();
    }, 100);
}

async function handleActivateTab(msg) {
    const windowId = Number(msg.windowId);
    const tabId = Number(msg.tabId);
    if (msg.epoch && msg.epoch !== browserEpoch)
        return {status: 'stale', message: 'Chrome worker restarted; resnapshot required.'};

    let tab;
    let win;
    try {
        tab = await chrome.tabs.get(tabId);
        win = await chrome.windows.get(windowId);
    } catch (_e) {
        await sendTabsSnapshot();
        return {status: 'not_found', message: 'Target Chrome tab or window no longer exists.'};
    }

    if (tab.incognito || win.incognito)
        return {status: 'denied', message: 'Incognito windows/tabs are excluded.'};
    if (tab.windowId !== windowId)
        return {status: 'stale', message: 'Tab moved to another Chrome window.'};

    if (win.state && win.state !== 'minimized')
        lastNonMinimizedState.set(windowId, win.state);

    // Step 1: Restore window if minimized while preserving previous maximized state
    if (win.state === 'minimized') {
        const restoreState = lastNonMinimizedState.get(windowId) || 'normal';
        try {
            await chrome.windows.update(windowId, {state: restoreState === 'minimized' ? 'normal' : restoreState});
        } catch (_e) {
            // Continue toward tab & window activation
        }
    }

    // Step 2: Activate target tab without reloading discarded content unnecessarily
    await chrome.tabs.update(tabId, {active: true});
    const verifiedTab = await chrome.tabs.get(tabId);
    if (!verifiedTab.active)
        return {status: 'failed', message: 'Chrome did not mark tab active.'};

    // Step 3: Request Chrome window focus and verify result (Wayland may deny programmatic focus)
    let focusGranted = false;
    try {
        await chrome.windows.update(windowId, {focused: true});
        const verifiedWin = await chrome.windows.get(windowId);
        focusGranted = Boolean(verifiedWin.focused) && verifiedWin.state !== 'minimized';
    } catch (_e) {
        focusGranted = false;
    }

    tabRecencyTs.set(tabId, Date.now() / 1000);
    await sendTabsSnapshot();

    if (focusGranted) {
        return {
            status: 'verified',
            windowId,
            tabId,
            createdWindows: 0,
            createdTabs: 0,
        };
    }
    return {
        status: 'partial_focus_denied',
        windowId,
        tabId,
        activeVerified: true,
        createdWindows: 0,
        createdTabs: 0,
        message: 'Tab activated in Chrome; native GNOME window focus required.',
    };
}

// The request owns one new inactive tab, never whichever tab the user selected.
// Do not send URLs, result titles or query strings back in verification replies.
const backgroundRequests = new Map();

function destinationMatches(observed, expected) {
    if (!observed)
        return false;
    const actual = new URL(observed);
    if (actual.href === expected.href)
        return true;
    if (expected.origin === 'https://www.youtube.com' && expected.pathname === '/results'
            && expected.searchParams.size === 1 && expected.searchParams.has('search_query')) {
        return actual.origin === expected.origin && actual.pathname === expected.pathname
            && actual.searchParams.get('search_query') === expected.searchParams.get('search_query');
    }
    return false;
}

async function createBackgroundTab(msg, port) {
    if (msg.epoch !== browserEpoch || !Number.isSafeInteger(msg.windowId) || msg.windowId < 0)
        return {status: 'stale'};
    let expected = null;
    if (typeof msg.url !== 'string' || msg.url.length > 4096)
        return {status: 'denied'};
    if (msg.url) {
        try {
            expected = new URL(msg.url);
        } catch {
            return {status: 'denied'};
        }
        if (!['https:', 'http:'].includes(expected.protocol) || expected.username || expected.password)
            return {status: 'denied'};
    }
    const win = await chrome.windows.get(msg.windowId);
    if (win.incognito || win.type !== 'normal' || win.id !== msg.windowId)
        return {status: 'denied'};
    if (port !== nativePort)
        return {status: 'stale'};
    const props = {active: false, windowId: win.id};
    if (expected)
        props.url = expected.href;
    const tab = await chrome.tabs.create(props);
    const identity = {windowId: win.id, tabId: tab.id};
    if (tab.incognito || tab.windowId !== win.id || !Number.isSafeInteger(tab.id))
        return {status: 'outcome_unknown'};
    if (!expected)
        return {...identity, status: 'verified', effect: 'tab_created'};
    // Read only this tab. No extra permissions requested if metadata is absent.
    const deadline = Date.now() + 7500;
    for (let i = 0; i < 32 && Date.now() < deadline && port === nativePort; i++) {
        const seen = await chrome.tabs.get(tab.id);
        if (seen.id !== tab.id || seen.incognito || seen.windowId !== win.id)
            break;
        if (seen.status === 'complete' && !seen.pendingUrl) {
            if (destinationMatches(seen.url, expected))
                return {...identity, status: 'verified', effect: 'url_loaded'};
            if (seen.url !== 'about:blank' && seen.url !== '')
                break;
        }
        await new Promise(done => setTimeout(done, 250));
    }
    return {...identity, status: 'outcome_unknown'};
}

function handleBackgroundTab(msg, port) {
    if (typeof msg.requestId !== 'string' || !msg.requestId)
        return Promise.resolve({status: 'denied'});
    if (backgroundRequests.has(msg.requestId))
        return backgroundRequests.get(msg.requestId);
    const task = createBackgroundTab(msg, port).catch(() => ({status: 'outcome_unknown'}));
    backgroundRequests.set(msg.requestId, task);
    if (backgroundRequests.size > 128)
        backgroundRequests.delete(backgroundRequests.keys().next().value);
    return task;
}

function connectNativeHost() {
    if (nativePort)
        return;
    try {
        const port = chrome.runtime.connectNative(HOST_NAME);
        nativePort = port;
        backoffMs = 500;

        port.postMessage({
            v: PROTOCOL_VERSION,
            op: 'hello',
            profileId,
            profileAlias: 'chrome',
            epoch: browserEpoch,
            extensionId: chrome.runtime.id,
        });
        sendTabsSnapshot();

        port.onMessage.addListener(async msg => {
            if (!msg || typeof msg !== 'object')
                return;
            if (msg.op === 'open_background') {
                const result = await handleBackgroundTab(msg, port);
                if (port === nativePort)
                    port.postMessage({v: PROTOCOL_VERSION, op: 'reply', requestId: msg.requestId, result});
            } else if (msg.op === 'activate_tab') {
                const res = await handleActivateTab(msg);
                port.postMessage({v: PROTOCOL_VERSION, op: 'reply', requestId: msg.requestId || '', result: res});
            } else if (msg.op === 'snapshot') {
                await sendTabsSnapshot();
                port.postMessage({v: PROTOCOL_VERSION, op: 'reply', requestId: msg.requestId || '', result: {status: 'verified'}});
            }
        });

        port.onDisconnect.addListener(() => {
            nativePort = null;
            if (!reconnectTimer) {
                const wait = backoffMs;
                backoffMs = Math.min(15000, Math.floor(backoffMs * 1.8));
                reconnectTimer = setTimeout(() => {
                    reconnectTimer = null;
                    connectNativeHost();
                }, wait);
            }
        });
    } catch (_err) {
        nativePort = null;
    }
}

chrome.runtime.onStartup.addListener(() => connectNativeHost());
chrome.runtime.onInstalled.addListener(() => connectNativeHost());

chrome.tabs.onActivated.addListener(info => {
    tabRecencyTs.set(info.tabId, Date.now() / 1000);
    scheduleSnapshot();
});
chrome.tabs.onUpdated.addListener((_id, changeInfo) => {
    if (changeInfo.status === 'complete' || changeInfo.title || changeInfo.url)
        scheduleSnapshot();
});
chrome.tabs.onRemoved.addListener(tabId => {
    tabRecencyTs.delete(tabId);
    scheduleSnapshot();
});
chrome.tabs.onReplaced.addListener((addedId, removedId) => {
    tabRecencyTs.delete(removedId);
    tabRecencyTs.set(addedId, Date.now() / 1000);
    scheduleSnapshot();
});
chrome.tabs.onMoved.addListener(() => scheduleSnapshot());
chrome.tabs.onDetached.addListener(() => scheduleSnapshot());
chrome.tabs.onAttached.addListener(() => scheduleSnapshot());
chrome.windows.onFocusChanged.addListener(() => scheduleSnapshot());
chrome.windows.onRemoved.addListener(wid => {
    lastNonMinimizedState.delete(wid);
    scheduleSnapshot();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.op === 'status') {
        chrome.permissions.getAll(perms => {
            sendResponse({
                connected: Boolean(nativePort),
                extensionId: chrome.runtime.id,
                profileId,
                browserEpoch,
                permissions: perms,
            });
        });
        return true;
    }
    if (msg && msg.op === 'reconnect') {
        connectNativeHost();
        sendResponse({ok: true});
    }
    return false;
});

connectNativeHost();
