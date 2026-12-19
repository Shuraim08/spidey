"""Single-effect, focus-independent URL navigation. No clipboard or fake typing."""

from __future__ import annotations

import re
import shutil
import subprocess
from urllib.parse import quote_plus, urlsplit

ENGINES = {
    "youtube": "https://www.youtube.com/results?search_query=",
    "google": "https://www.google.com/search?q=",
    "bing": "https://www.bing.com/search?q=",
    "duckduckgo": "https://duckduckgo.com/?q=",
}
NAV_TOOLS = frozenset({"open_browser_tab", "open_url", "search_web"})


def web_url(url: str) -> str:
    url = url.strip()
    if len(url) > 4096 or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise ValueError("Invalid web address.")
    u = urlsplit(url)
    if u.scheme not in ("https", "http") or not u.hostname or u.username is not None:
        raise ValueError("Expected an HTTP(S) address without embedded credentials.")
    _ = u.port  # also reject invalid numeric ports
    return url


def search_url(engine: str, query: str) -> str:
    query = query.strip()
    if not query or engine not in ENGINES:
        raise ValueError("Specify a search engine and a nonempty query.")
    return web_url(ENGINES[engine] + quote_plus(query))


def direct_navigation(text: str, sites: dict[str, str]) -> str | None:
    """Recognize a single instruction only. None delegates to the normal router."""
    clean = re.sub(r"^(?:(?:can|could|would) you )?(?:please )?", "", text.strip(), flags=re.I)
    if re.search(r"\b(?:don't|do not|without|never|existing|instead|switch|actually|cancel|stop|"
                 r"current tab|this tab|incognito|private window|profile|new window|show me how)\b", clean, re.I):
        return None
    if re.search(r"\b(?:then|and (?:open|click|play|send|download|watch|select|paste|type|show|switch))\b", clean, re.I):
        return None
    clean = re.sub(r"\s+(?:in|on) (?:a |another )?(?:new |background )tab[.!?]*$", "", clean, flags=re.I)
    clean = re.sub(r"^open (?:a )?new tab(?:,? and| to) ", "", clean, flags=re.I)
    clean = re.sub(r"^open (?:a )?(?:new |background )tab (?:for|with) ", "open ", clean, flags=re.I)
    if re.fullmatch(r"(?:open|create) (?:a )?(?:new |background )tab[.!?]*", clean, re.I):
        return ""
    # Preserve the user's query case, multilingual text and literal plus signs.
    query_text = clean.rstrip(".!?").strip()
    video = re.fullmatch(
        r"(?:search for|find|look up) (?:a |an |some )?youtube videos? (?:on|about|for) (.+)",
        query_text, re.I)
    if video:
        return search_url("youtube", video[1])
    web = re.fullmatch(r"search (?:the )?(?:web|internet) for (.+)", query_text, re.I)
    if web:
        return search_url("google", web[1])
    engines = "|".join(ENGINES)
    match = re.fullmatch(
        rf"(?:open )?({engines})(?:,? and|,)? (?:search|look up|find)(?: for)? (.+)", query_text, re.I)
    if not match:
        match = re.fullmatch(rf"(?:search|find|look up)(?: on)? ({engines})(?: for| for:|:)? (.+)", query_text, re.I)
    if match:
        return search_url(match[1].lower(), match[2])
    match = re.fullmatch(rf"(?:search|find|look up)(?: for)? (.+?) (?:on|in) ({engines})", query_text, re.I)
    if match:
        return search_url(match[2].lower(), match[1])
    match = re.fullmatch(r"(?:open|visit|navigate to|go to) (?:the (?:website|url) )?(\S+)", clean, re.I)
    if not match:
        return None
    target = match[1]
    name = target.lower().rstrip(".!?")
    if name in sites:
        return "https://" + ("www.youtube.com" if name == "youtube" else sites[name]) + "/"
    if re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[A-Za-z]{2,}(?:/[^\s]*)?", target.rstrip(".")):
        return web_url("https://" + target.rstrip("."))
    if target.lower().startswith(("https://", "http://")):
        return web_url(target)
    return None


def open_target(bridge, allow_bridge: bool, url: str, token, ensure_ready) -> dict:
    """Create once. Fallback is legal only BEFORE a possible Chrome side effect."""
    if url:
        url = web_url(url)
    choice = bridge.browser.navigation_target() if allow_bridge and bridge.browser_connected else None
    if choice == "ambiguous":
        return {"status": "ambiguous", "message": "Which Chrome window should receive the new tab?"}
    if choice:
        profile, window, epoch = choice
        ensure_ready()
        if token.is_cancelled():
            return {"status": "interrupted"}
        try:
            result = bridge.request_browser(
                profile, "open_background", {"url": url, "windowId": window, "epoch": epoch},
                timeout_sec=10.0, cancel_token=token,
            )
        except (OSError, TimeoutError):
            result = {"status": "outcome_unknown"}
        if not isinstance(result, dict):
            result = {"status": "outcome_unknown"}
        if token.is_cancelled() or result.get("status") == "interrupted":
            return {"status": "interrupted", "message": "Stopped. A tab may already exist. Do not repeat."}
        if result.get("status") == "verified" and result.get("windowId") == window and (
            type(result.get("tabId")) is int and result["tabId"] >= 0
        ) and result.get("effect") == ("url_loaded" if url else "tab_created"):
            return {"status": "verified", "method": "chrome_background", "effect": result["effect"],
                    "message": "Requested URL loaded in its own background tab. Page contents were not checked."
                    if url else "Created a background tab."}
        if result.get("status") in ("denied", "stale", "ambiguous"):
            return {"status": result["status"], "message": "Chrome target changed or is unavailable. No retry."}
        # A worker timeout, failed write, or lost reply may follow a successful create.
        return {"status": "outcome_unknown", "method": "chrome_background",
                "message": "I could not verify the new tab or page. Do not claim completion or retry."}

    # Native fallback opens the address atomically, without typing into the active tab.
    # The system handler may bring a window forward. It cannot prove page readiness.
    if url:
        command = ["xdg-open", url]
    else:
        browser = next((p for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
                        if (p := shutil.which(name))), None)
        if not browser:
            return {"status": "unavailable", "message": "No Chrome launcher for a blank tab."}
        command = [browser, "--new-tab", "chrome://newtab/"]
    ensure_ready()
    if token.is_cancelled():
        return {"status": "interrupted"}
    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return {"status": "failed", "message": "The local browser launcher could not start."}
    return {"status": "dispatched", "method": "native_launcher",
            "message": "Browser request sent. Tab creation and page load are unconfirmed. Do not repeat or claim success."}
