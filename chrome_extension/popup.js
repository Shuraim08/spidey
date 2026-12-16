const statusEl = document.getElementById('status');

function refresh() {
    chrome.runtime.sendMessage({op: 'status'}, resp => {
        if (!resp) {
            statusEl.textContent = 'Worker inactive';
            return;
        }
        const hasTabs = (resp.permissions?.permissions || []).includes('tabs');
        const hasChatgpt = (resp.permissions?.origins || []).includes('https://chatgpt.com/*');
        statusEl.innerHTML =
            `Native Host: <b>${resp.connected ? 'Connected' : 'Waiting for SPIDEY'}</b><br>` +
            `Ext ID: <code>${resp.extensionId}</code><br>` +
            `Site (chatgpt.com): ${hasChatgpt ? 'Granted' : 'Not requested'}<br>` +
            `General tabs metadata: ${hasTabs ? 'Granted' : 'Not requested'}`;
    });
}

document.getElementById('btnChatgpt').addEventListener('click', () => {
    chrome.permissions.request({origins: ['https://chatgpt.com/*']}, () => refresh());
});

document.getElementById('btnTabs').addEventListener('click', () => {
    chrome.permissions.request({permissions: ['tabs']}, () => refresh());
});

document.getElementById('btnReconnect').addEventListener('click', () => {
    chrome.runtime.sendMessage({op: 'reconnect'}, () => setTimeout(refresh, 200));
});

refresh();
