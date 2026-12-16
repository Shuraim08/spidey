# SPIDEY Private Chrome MV3 Tab Bridge

This optional unpacked Manifest V3 extension gives SPIDEY private, read-scoped tab switching across Chrome windows (e.g. `"Spidey, switch back to ChatGPT"`) without remote debugging ports, incognito access, cookies, history, downloads, or page content scripts.

## Permissions Design
- Baseline: `nativeMessaging` only (`incognito: "not_allowed"`).
- Site-scoped opt-in: `https://chatgpt.com/*` (`optional_host_permissions`).
- General tabs opt-in: `tabs` (`optional_permissions`), requested from the popup only with explicit user confirmation.

## Local Installation & Pairing
1. Open `chrome://extensions`, enable **Developer mode**, and click **Load unpacked** -> select this `chrome_extension/` directory.
2. Copy the 32-character Extension ID shown on `chrome://extensions`.
3. Register the per-user Native Messaging Host manifest (no wildcards):
   ```bash
   python3 -m ubuntu_sky.browser_host --install <EXTENSION_ID>
   ```
   To inspect or uninstall cleanly:
   ```bash
   python3 -m ubuntu_sky.browser_host --status
   python3 -m ubuntu_sky.browser_host --uninstall
   ```
4. Click the extension toolbar icon to grant either `chatgpt.com` access or general `tabs` metadata access.
