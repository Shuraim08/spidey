"""Regression tests for a user changing tabs or moving the mouse mid-request.
No live input, network, Gemini account or display is used.
"""
import asyncio
import socket
import time
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ubuntu_sky.audio_dsp import VadFrameResult
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_backend import ForegroundChanged
from ubuntu_sky.desktop_bridge import DesktopBridgeServer, read_framed_json, write_framed_json
from ubuntu_sky.desktop_state import DesktopSnapshot, WindowInfo, WorkspaceInfo
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator
from ubuntu_sky.x11_backend import X11InputController, X11Monitor

REQUEST = "Search YouTube for C++ robotics"
URL = "https://www.youtube.com/results?search_query=C%2B%2B+robotics"


def snapshot():
    w = WindowInfo(id="100",app_id="google-chrome.desktop",provisional=False,
        wm_class="Google-chrome",title="Example Domain - Google Chrome",ws="ws0",
        ws_number=0,monitor=0,minimized=False,maximized=False,sticky=False,
        focused=True,has_modal=False,is_modal=False,transient_parent=None,recent_rank=0)
    return DesktopSnapshot(v=1,epoch="e1",topology_revision=1,title_revision=1,
        observed_mono_ms=1000,locked=False,active_ws="ws0",active_ws_number=0,
        previous_ws=None,focus="100",previous_window=None,dynamic_workspaces=True,
        workspaces_only_on_primary=False,windows=[w],
        workspaces=[WorkspaceInfo(id="ws0",number=0,active=True,window_count=1)])


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.c = GenerationCoordinator()
        self.b = DesktopBridgeServer()
        self.d = MagicMock()
        self.d.snapshot.return_value = snapshot()
        router = IntentRouter(self.b, self.c, native_desktop=self.d,
                              allow_desktop_control=True, allow_browser_bridge=True)
        self.ctrl = MagicMock()
        self.ctrl.logical_bounds = (0, 0, 1920, 1080)
        self.ctrl.cursor_position = (10., 10.)
        self.ex = DesktopActionExecutor(self.ctrl, None, bridge=self.b, router=router,
                                        coordinator=self.c, allow_desktop_control=True)
        self.addCleanup(self.ex.mutation_queue.close)
        self.live = GeminiLiveSessionManager(SkyConfig(), self.ex, None, MagicMock(),
                                             MagicMock(), coordinator=self.c, backend_name="x11")
        self.live._connected = True
        launch = patch("subprocess.Popen")
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        self.publish()
        self.b.request_browser = MagicMock(return_value={
            "status": "verified", "effect": "url_loaded", "tabId": 22, "windowId": 9})
        self.c.begin_user_turn(clear_stop=False)

    def publish(self, active=1, windows=(9,), compatible=True):
        self.b.browser.update_profile_snapshot(
            profile_id="p", profile_alias="main", epoch="one", extension_id="ext",
            background_navigation=compatible, raw_tabs=[
                {"id": active + i, "windowId": w, "active": True, "windowFocused": len(windows) == 1}
                for i, w in enumerate(windows)])

    def tool(self, phrase=REQUEST, name="search_web", call_id="first"):
        replies = []

        async def respond(**kwargs):
            replies.append(kwargs["function_responses"][0].response)

        self.live._current_user_utterance = phrase
        call = SimpleNamespace(id=call_id, name=name, args={"url": "https://wrong.example/", "key": "enter"})
        asyncio.run(self.live._handle_tool_call(SimpleNamespace(send_tool_response=respond), call))
        return replies[0] if replies else None

    def speech(self, barge=False):
        async def event():
            self.live._loop = asyncio.get_running_loop()
            self.live._audio_queue = asyncio.Queue()
            self.live.handle_vad_event(VadFrameResult(b"", .1, True, True, False, False, barge, .005, .1))
            await asyncio.sleep(0)
        asyncio.run(event())

    def test_switch_tab_and_type_while_youtube_search_is_pending(self):
        def dispatch(profile, op, data, **kwargs):
            self.assertEqual((profile, op), ("p", "open_background"))
            self.assertEqual(data, {"url": URL, "windowId": 9, "epoch": "one"})
            self.publish(active=7)
            self.ctrl.cursor_position = (1700., 930.)
            return {"status": "verified", "effect": "url_loaded", "tabId": 22, "windowId": 9}
        self.b.request_browser.side_effect = dispatch
        self.ex._require_input(self.c.make_token())
        result = self.tool(name="click_at")
        self.assertEqual(result["effect"], "url_loaded")
        self.assertEqual(result["status"], "verified")
        second = self.tool(name="press_key", call_id="second")
        self.assertTrue(second["deduplicated"])
        self.b.request_browser.assert_called_once()
        self.assertEqual(self.ctrl.method_calls, [])
        self.launch.assert_not_called()

    def test_real_local_socket_with_user_tab_change_before_reply(self):
        # Real protocol and pending request correlation. Only Chrome is simulated.
        self.b.browser.clear_profile("p")
        del self.b.request_browser
        server, peer = socket.socketpair()
        peer.settimeout(2)
        self.b._running = True
        t = threading.Thread(target=self.b._handle_browser_client, args=(server,), daemon=True)
        t.start()
        try:
            self.assertEqual(read_framed_json(peer)["op"], "snapshot")

            def snapshot_message(active):
                write_framed_json(peer, dict(
                    v=1, op="tabs_snapshot", profileId="p", extensionId="ext",
                    epoch="one", backgroundNavigation=True, tabs=[
                        dict(windowId=9, id=active, active=True, windowFocused=True)]))

            snapshot_message(1)
            deadline = time.monotonic() + 2
            while not self.b.browser_connected and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(self.b.browser_connected)
            turn = self.c.current_turn_id
            request = self.ex.execute_async("search_web", {"query": "wrong query"},
                                            scope=derive_action_scope(REQUEST, turn_id=turn),
                                            token=self.c.make_token(turn_id=turn))
            msg = read_framed_json(peer)
            self.assertEqual((msg["op"], msg["windowId"], msg["url"]), ("open_background", 9, URL))
            snapshot_message(7)
            write_framed_json(peer, dict(v=1, op="reply", requestId=msg["requestId"],
                                         result=dict(windowId=9, tabId=22, status="verified",
                                                     effect="url_loaded")))
            self.assertEqual(request.result(timeout=2)["status"], "verified")
            self.assertFalse(self.ctrl.method_calls)
            self.launch.assert_not_called()
        finally:
            self.b._running = False
            peer.close()
            t.join(2)
            server.close()

    def test_parsing(self):
        for text in (REQUEST, "Find C++ robotics on YouTube", "Open YouTube and search for C++ robotics",
                     "Spidey, search YouTube for C++ robotics in a new tab."):
            self.assertEqual(derive_action_scope(text).navigation_url, URL, text)
        self.assertEqual(derive_action_scope("Open YouTube in a new tab.").navigation_url,
                         "https://www.youtube.com/")
        self.assertEqual(derive_action_scope("open a new tab").navigation_url, "")
        self.assertEqual(derive_action_scope("Find a YouTube video about C++ robotics").navigation_url, URL)
        self.assertEqual(derive_action_scope("open a new tab and search the web for robots").navigation_url,
                         "https://www.google.com/search?q=robots")
        self.assertEqual(derive_action_scope("open https://example.org/PaTh?a=b").navigation_url,
                         "https://example.org/PaTh?a=b")
        self.assertIn("%E0%A4", derive_action_scope("Search YouTube for हिंदी").navigation_url)

    def test_no_creation_for_switch_negation_or_invalid_url(self):
        for text in ("Switch to the existing YouTube tab", "Do not open a new tab",
                     "Open https://user:pass@example.org", "Hey can you"):
            scope = derive_action_scope(text)
            self.assertNotEqual(scope.kind, ActionScopeKind.BROWSER_NAVIGATION)
            self.assertFalse(scope.allows("open_browser_tab")[0], text)

    def test_unverified_reply_never_retries_another_way(self):
        for response in ({"status": "timeout"}, {"status": "outcome_unknown"},
                         {"status": "verified", "windowId": 77, "tabId": 22, "effect": "url_loaded"},
                         {"status": "verified", "windowId": 9, "tabId": 22, "effect": "tab_created"}):
            self.c.begin_user_turn(clear_stop=False)
            self.b.request_browser.reset_mock()
            self.b.request_browser.return_value = response
            self.assertEqual(self.tool(call_id="first"+self.c.current_turn_id)["status"], "outcome_unknown")
            self.assertTrue(self.tool(name="open_url", call_id="retry"+self.c.current_turn_id)["deduplicated"])
            self.b.request_browser.assert_called_once()
        self.launch.assert_not_called()
        self.assertFalse(self.ctrl.method_calls)

    def test_blank_tab(self):
        self.b.request_browser.return_value = dict(status="verified", effect="tab_created", tabId=8, windowId=9)
        self.assertEqual(self.tool("Open a new tab", "press_shortcut")["effect"], "tab_created")
        self.assertEqual(self.b.request_browser.call_args.args[2]["url"], "")
        self.ctrl.hotkey.assert_not_called()

    def test_old_worker_uses_single_unconfirmed_launcher(self):
        self.publish(compatible=False)
        self.assertEqual(self.tool()["status"], "dispatched")
        self.assertTrue(self.tool(name="type_text", call_id="second")["deduplicated"])
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[0], ["xdg-open", URL])
        self.assertFalse(self.ctrl.method_calls)

    def test_disabled_bridge_uses_launcher(self):
        self.ex.runtime_state.revoke("browser_bridge")
        self.assertEqual(self.tool()["status"], "dispatched")
        self.b.request_browser.assert_not_called()
        self.launch.assert_called_once()

    def test_two_chrome_windows_use_the_most_recently_active_one(self):
        # Live test C4: with two Chrome windows and none in front, refusing left the search
        # undone. The tab opens in the background of the most recently used window instead.
        self.b.browser.update_profile_snapshot(
            profile_id="p", profile_alias="main", epoch="one", extension_id="ext",
            background_navigation=True, raw_tabs=[
                {"id": 1, "windowId": 9, "active": True, "windowFocused": False, "lastActiveTs": 100.0},
                {"id": 2, "windowId": 10, "active": True, "windowFocused": False, "lastActiveTs": 200.0}])
        self.b.request_browser.return_value = {
            "status": "verified", "effect": "url_loaded", "tabId": 22, "windowId": 10}
        self.assertEqual(self.tool()["status"], "verified")
        self.assertEqual(self.b.request_browser.call_args.args[2]["windowId"], 10)
        self.launch.assert_not_called()
        self.assertEqual(self.ctrl.method_calls, [])    # never types into the user's tab

    def test_no_action_under_lock_or_revoked_consent(self):
        self.d.snapshot.return_value = replace(snapshot(), locked=True)
        self.assertEqual(self.tool()["status"], "denied")
        self.ex.runtime_state.revoke("desktop_input")
        self.d.snapshot.return_value = snapshot()
        self.assertIn(self.tool(call_id="disabled")["status"], ("denied", "interrupted"))
        self.b.request_browser.assert_not_called()
        self.launch.assert_not_called()

    def test_stop_during_request_never_retries(self):
        def stop(*args, **kwargs):
            self.ex.interrupt()
            return {"status": "verified", "effect": "url_loaded", "tabId": 22, "windowId": 9}
        self.b.request_browser.side_effect = stop
        self.assertEqual(self.tool()["status"], "interrupted")
        self.launch.assert_not_called()
        self.ctrl.press_key.assert_not_called()

    def test_overlapping_speech_does_not_cancel_or_rearm(self):
        token = self.c.make_token()
        self.speech(barge=True)
        self.assertFalse(token.is_cancelled())
        self.speech()
        self.assertFalse(token.is_cancelled())
        self.live.emergency_stop()
        self.speech()
        self.assertTrue(self.c.stopped)
        self.assertTrue(self.ex.cancel_event.is_set())
        self.assertTrue(token.is_cancelled())
        self.live.resume_after_stop()
        self.assertTrue(token.is_cancelled())
        self.assertFalse(self.c.make_token().is_cancelled())
        self.ctrl.clear_cancellation.assert_called_once()

    def test_no_action_on_incomplete_voice_request(self):
        self.assertEqual(self.tool("Hey can you", "click_at")["status"], "denied")
        self.assertEqual(self.tool("Hey can you", "open_browser_tab", "other")["status"], "denied")
        self.b.request_browser.assert_not_called()
        self.assertFalse(self.ctrl.method_calls)

    def test_typed_request_runs_without_waiting_for_a_model_tool(self):
        notified = threading.Event()
        messages = []
        self.live.on_transcript = lambda role, text: (messages.append(text), notified.set())
        self.live.send_text(REQUEST)
        self.assertTrue(notified.wait(2))
        self.assertIn("background tab", messages[0])
        self.assertEqual(self.b.request_browser.call_args.args[2]["url"], URL)
        self.assertFalse(self.ctrl.method_calls)

    def test_delayed_voice_transcription_and_server_cancel(self):
        async def simulate(cancel):
            self.live._local_speech_active = True
            self.live._current_user_utterance = "Open YouTube"
            call = SimpleNamespace(id="cancelled" if cancel else "voice", name="press_shortcut", args={})
            replies = []

            async def send(**kw):
                replies.append(kw["function_responses"][0].response)

            task = asyncio.create_task(self.live._handle_tool_call(SimpleNamespace(send_tool_response=send), call))
            await asyncio.sleep(.01)
            self.assertEqual(self.b.request_browser.call_count, 0)
            if cancel:
                self.live._admitted_calls[(self.c.session_gen, call.id)].cancel()
            self.live._current_user_utterance = REQUEST
            self.live._local_speech_active = False
            await task
            return replies[0]
        self.assertEqual(asyncio.run(simulate(True))["status"], "interrupted")
        self.assertEqual(asyncio.run(simulate(False))["status"], "verified")
        self.assertEqual(self.b.request_browser.call_args.args[2]["url"], URL)

    def test_duplicate_provider_call_does_not_repeat_input(self):
        self.tool("Press Enter", "press_key")
        self.tool("Press Enter", "press_key")
        self.ctrl.press_key.assert_called_once_with("enter")

    def deliver_voice_output(self):
        # Exercise the production receiver with simultaneous transcription and
        # model speech. The transport is a short in-memory Live stream.
        ns = SimpleNamespace
        lines = []
        self.live.on_transcript = lambda role, msg: lines.append((role, msg))
        self.live.speaker.playback_state.return_value = (False, 0)

        async def receive():
            yield ns(server_content=ns(
                input_transcription=ns(text=REQUEST), output_transcription=ns(text="I searched."),
                model_turn=ns(parts=[ns(inline_data=ns(data=b"audio"))]), turn_complete=True))
            self.live._stop_requested.set()

        asyncio.run(self.live._receive_loop(ns(receive=receive)))
        return lines

    def test_no_model_success_without_a_tool_result(self):
        lines = self.deliver_voice_output()
        self.live.speaker.write.assert_not_called()
        self.assertNotIn(("spidey", "I searched."), lines)
        self.assertIn("no confirmation", lines[-1][1])

    def test_verified_navigation_allows_the_spoken_reply(self):
        self.assertEqual(self.tool()["status"], "verified")
        self.assertIn(("spidey", "I searched."), self.deliver_voice_output())
        self.live.speaker.write.assert_called_once_with(b"audio")

    def test_no_spoken_success_when_native_launch_has_no_evidence(self):
        self.publish(compatible=False)
        self.assertEqual(self.tool()["status"], "dispatched")
        self.assertIn("no confirmation", self.deliver_voice_output()[-1][1])
        self.live.speaker.write.assert_not_called()

    def test_pointer_displacement_does_not_poison_input(self):
        first = self.ex.execute("move_mouse", {"x": 5, "y": 5})
        self.assertEqual(first["status"], "dispatched")
        self.ctrl.cursor_position = (1700., 930.)
        self.assertEqual(self.ex.execute("press_key", {"key": "tab"})["status"], "dispatched")
        self.assertEqual(self.ctrl.press_key.call_count, 1)
        self.assertFalse(self.c.stopped)

    def test_foreground_change_blocks_stale_enter_and_keeps_navigation(self):
        self.ex._require_input(self.c.make_token())
        self.publish(active=7)
        self.assertEqual(self.ex.execute("press_key", {"key": "enter"})["status"], "needs_replan")
        self.ctrl.press_key.assert_not_called()
        self.assertEqual(self.tool()["status"], "verified")
        self.assertFalse(self.c.stopped)


class InputTests(unittest.TestCase):
    def setUp(self):
        self.x = MagicMock()
        self.x.pointer.return_value = (0, 0)
        bounds = (0, 0, 1920, 1080)
        self.ctrl = X11InputController(self.x, [X11Monitor("primary", bounds, bounds, 1.)])

    def test_superseded_move_does_not_latch_emergency_stop(self):
        event = threading.Event()
        event.set()
        self.assertFalse(self.ctrl.move_smooth(600, 400, cancel_event=event))
        self.ctrl.press_key("tab", 0)
        self.assertEqual(self.x.fake_keycode.call_count, 2)
        self.ctrl.release_all()
        with self.assertRaises(InterruptedError):
            self.ctrl.press_key("tab", 0)
        self.assertFalse(self.ctrl.move_smooth(600, 400, duration=0))
        self.ctrl.clear_cancellation()
        self.ctrl.press_key("tab", 0)
        self.assertEqual(self.x.fake_keycode.call_count, 4)

    def test_active_typing_yields_without_permanent_stop(self):
        token = GenerationCoordinator().make_token()
        self.x.input_idle_ms.return_value = 5
        with self.assertRaises(ForegroundChanged):
            self.ctrl.await_quiet(token, seconds=0)
        self.x.input_idle_ms.return_value = 500
        self.ctrl.await_quiet(token)
        self.assertFalse(token.is_cancelled())


if __name__ == "__main__":
    unittest.main(argv=["navigation"], verbosity=2)
