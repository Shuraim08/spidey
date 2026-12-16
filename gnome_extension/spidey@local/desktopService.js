/**
 * SPIDEY GNOME Shell 46 Wayland Desktop Service & Non-Reactive Guidance Overlay.
 * Owns live Meta.Window / Meta.Workspace tracking and communicates with Python over
 * an authenticated, UID/PID/HMAC-bound Unix stream at $XDG_RUNTIME_DIR/spidey/desktop.sock.
 */

import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const MAX_FRAME_BYTES = 65536;
const PROTOCOL_VERSION = 1;

function _hasSignal(obj, signalName) {
    if (!obj)
        return false;
    try {
        const base = signalName.startsWith('notify::') ? 'notify' : signalName;
        return GObject.signal_lookup(base, obj.constructor.$gtype) !== 0;
    } catch (_e) {
        return false;
    }
}

function _isSpideyWindow(win, serverPid) {
    if (!win)
        return false;
    try {
        if (serverPid && typeof win.get_pid === 'function' && win.get_pid() === serverPid)
            return true;
        const wm = (win.get_wm_class?.() || '').toLowerCase();
        const inst = (win.get_wm_class_instance?.() || '').toLowerCase();
        const gtkId = (win.get_gtk_application_id?.() || '').toLowerCase();
        if (
            wm === 'spidey' || wm === 'ubuntu-sky' ||
            inst === 'spidey' || inst === 'ubuntu-sky' ||
            gtkId === 'spidey' || gtkId === 'ubuntu-sky'
        )
            return true;
    } catch (_e) {
        // Ignore transient destruction errors
    }
    return false;
}

function _isEligibleWindow(win, serverPid) {
    if (!win)
        return false;
    try {
        if (win.is_override_redirect?.())
            return false;
        if (win.is_skip_taskbar?.())
            return false;
        const wtype = win.get_window_type?.();
        if (
            wtype !== Meta.WindowType.NORMAL &&
            wtype !== Meta.WindowType.DIALOG &&
            wtype !== Meta.WindowType.MODAL_DIALOG
        )
            return false;
        if (_isSpideyWindow(win, serverPid))
            return false;
        return true;
    } catch (_e) {
        return false;
    }
}

export class GuidanceOverlayManager {
    /** Non-reactive, non-focusable GNOME Shell visual guidance layer. */

    constructor() {
        this._marks = new Map(); // shapeId -> spec
        this._timers = new Map(); // shapeId -> timeoutId
        this._container = null;
        this._canvas = null;
        this._labelsBox = null;
        this._labels = new Map(); // shapeId -> St.Label
        this._locked = false;
    }

    _ensureOverlay() {
        if (this._container)
            return;

        this._container = new St.Widget({
            name: 'spideyGuidanceOverlay',
            reactive: false,
            can_focus: false,
            clip_to_allocation: false,
        });
        this._container.set_size(
            Math.max(1, global.stage.width || 1920),
            Math.max(1, global.stage.height || 1080)
        );

        this._canvas = new St.DrawingArea({
            reactive: false,
            can_focus: false,
        });
        this._canvas.set_size(
            Math.max(1, global.stage.width || 1920),
            Math.max(1, global.stage.height || 1080)
        );
        this._canvas.connect('repaint', area => this._onRepaint(area));

        this._labelsBox = new St.Widget({
            reactive: false,
            can_focus: false,
        });

        this._container.add_child(this._canvas);
        this._container.add_child(this._labelsBox);
        Main.layoutManager.addTopChrome(this._container, {
            affectsInputRegion: false,
            trackFullscreen: false,
        });
    }

    setLocked(locked) {
        this._locked = Boolean(locked);
        if (this._locked)
            this.clearAll();
    }

    handleWorkspaceOrFocusChange(currentWsIdx, focusHandle) {
        let changed = false;
        for (const [id, mark] of this._marks.entries()) {
            if (mark.clearOnFocusChange && (
                (mark.boundWsIndex !== undefined && mark.boundWsIndex !== currentWsIdx) ||
                (mark.boundWindowHandle && mark.boundWindowHandle !== focusHandle)
            )) {
                this._removeMark(id);
                changed = true;
            }
        }
        if (changed)
            this._redraw();
    }

    applyCommand(cmd) {
        if (this._locked)
            return {status: 'denied', message: 'Screen is locked.'};

        const action = String(cmd.action || '').toLowerCase();
        if (action === 'clear_all') {
            this.clearAll();
            return {status: 'verified', action: 'clear_all', activeCount: 0};
        }
        if (action === 'clear_one') {
            const id = String(cmd.shapeId || '');
            const existed = this._removeMark(id);
            this._redraw();
            return {status: existed ? 'verified' : 'not_found', action: 'clear_one', shapeId: id, activeCount: this._marks.size};
        }

        if (!['point', 'circle', 'arrow', 'rectangle', 'draw', 'note'].includes(action))
            return {status: 'unsupported', message: `Unsupported guide action: ${action}`};

        this._ensureOverlay();
        const shapeId = String(cmd.shapeId || GLib.uuid_string_random().slice(0, 8));
        this._removeMark(shapeId);

        const g = cmd.geometry || {};
        const monIdx = Number.isInteger(cmd.monitorIndex) ? cmd.monitorIndex : global.display.get_primary_monitor();
        let monGeom = {x: 0, y: 0, width: global.stage.width || 1920, height: global.stage.height || 1080};
        try {
            if (monIdx >= 0 && monIdx < global.display.get_n_monitors()) {
                const r = global.display.get_monitor_geometry(monIdx);
                monGeom = {x: r.x, y: r.y, width: r.width, height: r.height};
            }
        } catch (_e) {
            // fallback to stage
        }

        const clampX = v => Math.max(monGeom.x, Math.min(monGeom.x + monGeom.width, Number(v) || 0));
        const clampY = v => Math.max(monGeom.y, Math.min(monGeom.y + monGeom.height, Number(v) || 0));

        const mark = {
            shapeId,
            action,
            x: clampX(g.x ?? (monGeom.x + monGeom.width / 2)),
            y: clampY(g.y ?? (monGeom.y + monGeom.height / 2)),
            x2: clampX(g.x2 ?? (g.x ?? (monGeom.x + monGeom.width / 2))),
            y2: clampY(g.y2 ?? (g.y ?? (monGeom.y + monGeom.height / 2))),
            width: Math.max(8, Math.min(monGeom.width, Number(g.width) || 48)),
            height: Math.max(8, Math.min(monGeom.height, Number(g.height) || 48)),
            radius: Math.max(6, Math.min(600, Number(g.radius) || 28)),
            points: Array.isArray(g.points)
                ? g.points.slice(0, 64).map(pt => [clampX(pt[0]), clampY(pt[1])])
                : [],
            text: String(cmd.text || '').slice(0, 180),
            fgColor: String(cmd.fgColor || '#F3ECE1'),
            bgColor: String(cmd.bgColor || 'rgba(37,35,31,0.90)'),
            strokeColor: String(cmd.strokeColor || '#D8C4A5'),
            clearOnFocusChange: cmd.clearOnFocusChange !== false,
            boundWsIndex: cmd.boundWsIndex,
            boundWindowHandle: cmd.boundWindowHandle || null,
        };

        // Keep at most 16 concurrent guidance marks
        while (this._marks.size >= 16) {
            const oldestKey = this._marks.keys().next().value;
            this._removeMark(oldestKey);
        }

        this._marks.set(shapeId, mark);
        if (mark.action === 'note' || mark.text)
            this._createOrUpdateNote(mark);

        const expiryMs = Math.max(500, Math.min(120000, Number(cmd.expiryMs) || 15000));
        const tid = GLib.timeout_add(GLib.PRIORITY_DEFAULT, expiryMs, () => {
            this._timers.delete(shapeId);
            if (this._removeMark(shapeId))
                this._redraw();
            return GLib.SOURCE_REMOVE;
        });
        this._timers.set(shapeId, tid);

        this._redraw();
        return {
            status: 'verified',
            action,
            shapeId,
            activeCount: this._marks.size,
            bounds: [mark.x, mark.y, mark.width, mark.height],
        };
    }

    _createOrUpdateNote(mark) {
        if (!this._labelsBox || !mark.text)
            return;
        const lbl = new St.Label({
            text: mark.text,
            reactive: false,
            can_focus: false,
        });
        // Plain safe inline style (no markup/HTML parsing!)
        lbl.clutter_text.set_use_markup(false);
        lbl.set_style(
            `color: ${mark.fgColor}; background-color: ${mark.bgColor}; ` +
            `border: 1px solid ${mark.strokeColor}; border-radius: 10px; ` +
            `padding: 6px 10px; font-size: 13px; font-weight: 600;`
        );
        const lx = Math.max(8, Math.min((global.stage.width || 1920) - 240, mark.x));
        const ly = Math.max(8, Math.min((global.stage.height || 1080) - 48, mark.y + (mark.action === 'note' ? 0 : mark.radius + 8)));
        lbl.set_position(lx, ly);
        this._labelsBox.add_child(lbl);
        this._labels.set(mark.shapeId, lbl);
    }

    _removeMark(shapeId) {
        const tid = this._timers.get(shapeId);
        if (tid) {
            GLib.source_remove(tid);
            this._timers.delete(shapeId);
        }
        const lbl = this._labels.get(shapeId);
        if (lbl) {
            lbl.destroy();
            this._labels.delete(shapeId);
        }
        return this._marks.delete(shapeId);
    }

    _redraw() {
        if (this._container) {
            this._container.set_size(
                Math.max(1, global.stage.width || 1920),
                Math.max(1, global.stage.height || 1080)
            );
        }
        if (this._canvas) {
            this._canvas.set_size(
                Math.max(1, global.stage.width || 1920),
                Math.max(1, global.stage.height || 1080)
            );
            this._canvas.queue_repaint();
        }
        if (this._marks.size === 0)
            this._destroyOverlayActor();
    }

    _parseRgb(hexOrCss) {
        if (typeof hexOrCss === 'string' && /^#[0-9a-fA-F]{6}$/.test(hexOrCss)) {
            const n = parseInt(hexOrCss.slice(1), 16);
            return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, 0.94];
        }
        return [0.847, 0.769, 0.647, 0.94]; // Royal champagne highlight fallback
    }

    _onRepaint(area) {
        const cr = area.get_context();
        try {
            const [w, h] = area.get_surface_size();
            cr.setOperator(Cairo.Operator.CLEAR);
            cr.rectangle(0, 0, w, h);
            cr.fill();
            cr.setOperator(Cairo.Operator.OVER);

            for (const m of this._marks.values()) {
                const [r, g, b, a] = this._parseRgb(m.strokeColor);
                cr.setSourceRGBA(r, g, b, a);
                cr.setLineWidth(3.0);

                if (m.action === 'point') {
                    cr.arc(m.x, m.y, 12, 0, Math.PI * 2);
                    cr.stroke();
                    cr.arc(m.x, m.y, 4.5, 0, Math.PI * 2);
                    cr.fill();
                } else if (m.action === 'circle') {
                    cr.arc(m.x, m.y, m.radius, 0, Math.PI * 2);
                    cr.stroke();
                } else if (m.action === 'rectangle') {
                    cr.rectangle(m.x, m.y, m.width, m.height);
                    cr.stroke();
                } else if (m.action === 'arrow') {
                    cr.moveTo(m.x, m.y);
                    cr.lineTo(m.x2, m.y2);
                    cr.stroke();
                    const ang = Math.atan2(m.y2 - m.y, m.x2 - m.x);
                    const hl = 12;
                    cr.moveTo(m.x2, m.y2);
                    cr.lineTo(m.x2 - hl * Math.cos(ang - Math.PI / 6), m.y2 - hl * Math.sin(ang - Math.PI / 6));
                    cr.moveTo(m.x2, m.y2);
                    cr.lineTo(m.x2 - hl * Math.cos(ang + Math.PI / 6), m.y2 - hl * Math.sin(ang + Math.PI / 6));
                    cr.stroke();
                } else if (m.action === 'draw' && m.points.length >= 2) {
                    cr.moveTo(m.points[0][0], m.points[0][1]);
                    for (let i = 1; i < m.points.length; i++)
                        cr.lineTo(m.points[i][0], m.points[i][1]);
                    cr.stroke();
                }
            }
        } finally {
            cr.$dispose();
        }
    }

    clearAll() {
        for (const id of [...this._marks.keys()])
            this._removeMark(id);
        this._destroyOverlayActor();
    }

    _destroyOverlayActor() {
        if (this._container) {
            try {
                Main.layoutManager.removeChrome(this._container);
            } catch (_e) {
                // ignore
            }
            this._container.destroy();
            this._container = null;
            this._canvas = null;
            this._labelsBox = null;
        }
    }

    destroy() {
        this.clearAll();
    }
}


export class SpideyDesktopService {
    constructor() {
        this._epoch = GLib.uuid_string_random().replace(/-/g, '').slice(0, 8);
        this._topologyRevision = 1;
        this._titleRevision = 1;
        this._destroyed = false;

        this._wsIdMap = new WeakMap();
        this._nextWsSeq = 1;

        this._winBySeq = new Map(); // seq -> Meta.Window
        this._winSignals = new Map(); // Meta.Window -> [[obj, id], ...]
        this._globalSignals = []; // [[obj, id], ...]
        this._idleId = 0;
        this._pendingTopology = false;
        this._pendingTitle = false;

        this._mruHandles = []; // bounded up to 32 window handles
        this._lastWindowByApp = new Map(); // appId -> handle
        this._currentFocusHandle = null;
        this._previousFocusHandle = null;
        this._activeWsId = null;
        this._previousWsId = null;
        this._serviceActionDepth = 0;

        this._serverPid = 0;
        this._guidance = new GuidanceOverlayManager();

        // Unix stream client
        this._conn = null;
        this._outStream = null;
        this._inStream = null;
        this._ioCancellable = null;
        this._sessionCap = '';
        this._authenticated = false;
        this._reconnectTimerId = 0;
        this._backoffMs = 400;
        this._readSeq = 0;
        this._writeSeq = 0;
        this._activeWaitTimers = new Set();

        this._subscribeGlobal();
        this._rebuildSnapshot(false);
        this._scheduleConnect(150);
    }

    _runtimeDir() {
        const rt = GLib.get_user_runtime_dir();
        return rt && rt.length > 0 ? `${rt}/spidey` : `/tmp/spidey-runtime-${GLib.getenv('USER') || 'user'}/spidey`;
    }

    _desktopSockPath() {
        return `${this._runtimeDir()}/desktop.sock`;
    }

    _desktopSecretPath() {
        return `${this._runtimeDir()}/desktop.secret`;
    }

    _isLocked() {
        return Boolean(Main.screenShield?.locked || Main.sessionMode?.isLocked);
    }

    _connectSafe(obj, signalName, handler) {
        if (!obj || !_hasSignal(obj, signalName))
            return 0;
        try {
            const sid = obj.connect(signalName, handler);
            return sid;
        } catch (_e) {
            return 0;
        }
    }

    _subscribeGlobal() {
        const display = global.display;
        const wsMgr = global.workspace_manager;
        const tracker = Shell.WindowTracker.get_default();
        const appSys = Shell.AppSystem.get_default();

        const bindG = (obj, sig, fn) => {
            const sid = this._connectSafe(obj, sig, fn);
            if (sid)
                this._globalSignals.push([obj, sid]);
        };

        bindG(display, 'notify::focus-window', () => this._onFocusChanged());
        bindG(display, 'window-created', (_disp, win) => {
            this._watchWindow(win);
            this._queueRescan(true, false);
        });
        bindG(display, 'window-entered-monitor', () => this._queueRescan(true, false));
        bindG(display, 'window-left-monitor', () => this._queueRescan(true, false));

        bindG(wsMgr, 'active-workspace-changed', () => this._onWorkspaceChanged());
        bindG(wsMgr, 'workspace-added', () => this._queueRescan(true, false));
        bindG(wsMgr, 'workspace-removed', () => this._queueRescan(true, false));
        bindG(wsMgr, 'workspaces-reordered', () => this._queueRescan(true, false));

        bindG(tracker, 'tracked-windows-changed', () => this._queueRescan(true, false));
        bindG(appSys, 'app-state-changed', () => this._queueRescan(true, false));

        if (Main.screenShield) {
            bindG(Main.screenShield, 'active-changed', () => {
                this._guidance.setLocked(this._isLocked());
                this._queueRescan(true, false);
            });
        }
    }

    _watchWindow(win) {
        if (!win || this._winSignals.has(win))
            return;
        const conns = [];
        const addW = (sig, fn) => {
            const sid = this._connectSafe(win, sig, fn);
            if (sid)
                conns.push([win, sid]);
        };
        addW('unmanaged', () => {
            this._unwatchWindow(win);
            this._queueRescan(true, false);
        });
        addW('workspace-changed', () => this._queueRescan(true, false));
        addW('notify::title', () => this._queueRescan(false, true));
        addW('notify::minimized', () => this._queueRescan(true, false));
        addW('notify::wm-class', () => this._queueRescan(true, false));
        addW('notify::on-all-workspaces', () => this._queueRescan(true, false));
        addW('notify::maximized-horizontally', () => this._queueRescan(true, false));
        addW('notify::maximized-vertically', () => this._queueRescan(true, false));
        this._winSignals.set(win, conns);
    }

    _unwatchWindow(win) {
        const conns = this._winSignals.get(win);
        if (!conns)
            return;
        for (const [obj, sid] of conns) {
            try {
                obj.disconnect(sid);
            } catch (_e) {
                // ignore already-disposed
            }
        }
        this._winSignals.delete(win);
    }

    _wsId(ws) {
        if (!ws)
            return null;
        let id = this._wsIdMap.get(ws);
        if (!id) {
            id = `s${this._nextWsSeq++}`;
            this._wsIdMap.set(ws, id);
        }
        return id;
    }

    _handleForWindow(win) {
        if (!win)
            return null;
        const seq = win.get_stable_sequence?.();
        if (seq === undefined || seq === null)
            return null;
        this._winBySeq.set(seq, win);
        return `${this._epoch}:${seq}`;
    }

    _resolveWindowByHandle(handle) {
        if (typeof handle !== 'string')
            return {error: 'stale', win: null};
        const parts = handle.split(':');
        if (parts.length !== 2)
            return {error: 'not_found', win: null};
        const [ep, rawSeq] = parts;
        if (ep !== this._epoch)
            return {error: 'stale', win: null};
        const seq = Number(rawSeq);
        if (!Number.isInteger(seq))
            return {error: 'not_found', win: null};
        const win = this._winBySeq.get(seq) || null;
        if (!win)
            return {error: 'not_found', win: null};
        return {error: null, win};
    }

    _onFocusChanged() {
        if (this._serviceActionDepth > 0 || Main.overview?.visible || this._isLocked()) {
            this._queueRescan(true, false);
            return;
        }
        const fw = global.display.get_focus_window();
        if (fw && _isEligibleWindow(fw, this._serverPid)) {
            const h = this._handleForWindow(fw);
            if (h && h !== this._currentFocusHandle) {
                if (this._currentFocusHandle)
                    this._previousFocusHandle = this._currentFocusHandle;
                this._currentFocusHandle = h;
                this._mruHandles = [h, ...this._mruHandles.filter(x => x !== h)].slice(0, 32);
                const appId = this._resolveAppId(fw);
                if (appId)
                    this._lastWindowByApp.set(appId, h);
            }
        }
        const curWsIdx = global.workspace_manager.get_active_workspace_index();
        this._guidance.handleWorkspaceOrFocusChange(curWsIdx, this._currentFocusHandle);
        this._queueRescan(true, false);
    }

    _onWorkspaceChanged() {
        if (this._serviceActionDepth > 0 || this._isLocked()) {
            this._queueRescan(true, false);
            return;
        }
        const activeWs = global.workspace_manager.get_active_workspace();
        const newId = this._wsId(activeWs);
        if (newId && newId !== this._activeWsId) {
            if (this._activeWsId)
                this._previousWsId = this._activeWsId;
            this._activeWsId = newId;
        }
        const curWsIdx = global.workspace_manager.get_active_workspace_index();
        this._guidance.handleWorkspaceOrFocusChange(curWsIdx, this._currentFocusHandle);
        this._queueRescan(true, false);
    }

    _queueRescan(topologyChanged, titleChanged) {
        if (this._destroyed)
            return;
        if (topologyChanged)
            this._pendingTopology = true;
        if (titleChanged)
            this._pendingTitle = true;
        if (this._idleId)
            return;
        this._idleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._idleId = 0;
            if (this._destroyed)
                return GLib.SOURCE_REMOVE;
            const topo = this._pendingTopology;
            const tit = this._pendingTitle;
            this._pendingTopology = false;
            this._pendingTitle = false;
            this._rebuildSnapshot(topo, tit);
            if (topo && this._authenticated)
                this._sendPushEvent('snapshot', this.buildSnapshot());
            return GLib.SOURCE_REMOVE;
        });
    }

    _resolveAppId(win) {
        try {
            const tracker = Shell.WindowTracker.get_default();
            const app = tracker.get_window_app(win);
            if (app) {
                const aid = app.get_id();
                if (aid)
                    return aid;
            }
            const appSys = Shell.AppSystem.get_default();
            for (const ra of appSys.get_running()) {
                for (const rw of ra.get_windows()) {
                    if (rw === win && ra.get_id())
                        return ra.get_id();
                }
            }
        } catch (_e) {
            // provisional window
        }
        return null;
    }

    _rebuildSnapshot(bumpTopo = true, bumpTitle = false) {
        if (bumpTopo)
            this._topologyRevision++;
        if (bumpTitle)
            this._titleRevision++;

        const wsMgr = global.workspace_manager;
        const activeWs = wsMgr.get_active_workspace();
        if (!this._activeWsId && activeWs)
            this._activeWsId = this._wsId(activeWs);

        const seenWindows = new Set();
        const nWs = wsMgr.get_n_workspaces();
        for (let i = 0; i < nWs; i++) {
            const ws = wsMgr.get_workspace_by_index(i);
            if (!ws)
                continue;
            this._wsId(ws);
            for (const w of ws.list_windows()) {
                seenWindows.add(w);
                this._watchWindow(w);
                this._handleForWindow(w);
            }
        }

        // Cross-check with Meta.Display.get_tab_list(NORMAL_ALL, null)
        try {
            for (const w of global.display.get_tab_list(Meta.TabList.NORMAL_ALL, null)) {
                seenWindows.add(w);
                this._watchWindow(w);
                this._handleForWindow(w);
            }
        } catch (_e) {
            // fallback strictly uses Workspace.list_windows
        }

        // Prune vanished windows cleanly
        const liveSeqs = new Set();
        for (const w of seenWindows) {
            const seq = w.get_stable_sequence?.();
            if (seq !== undefined && seq !== null)
                liveSeqs.add(seq);
        }
        for (const seq of [...this._winBySeq.keys()]) {
            if (!liveSeqs.has(seq))
                this._winBySeq.delete(seq);
        }
        for (const w of [...this._winSignals.keys()]) {
            if (!seenWindows.has(w))
                this._unwatchWindow(w);
        }
    }

    buildSnapshot() {
        if (this._isLocked()) {
            return {
                v: PROTOCOL_VERSION,
                epoch: this._epoch,
                topologyRevision: this._topologyRevision,
                titleRevision: this._titleRevision,
                observedMonoMs: Math.floor(GLib.get_monotonic_time() / 1000),
                locked: true,
                workspaces: [],
                windows: [],
                runningApps: [],
            };
        }

        const wsMgr = global.workspace_manager;
        const activeWsIdx = wsMgr.get_active_workspace_index();
        const nWs = wsMgr.get_n_workspaces();
        const workspaces = [];
        const wsWindowDedupe = new Set();
        const rawEligible = [];

        for (let i = 0; i < nWs; i++) {
            const ws = wsMgr.get_workspace_by_index(i);
            if (!ws)
                continue;
            const wsId = this._wsId(ws);
            const wsWindows = ws.list_windows().filter(w => _isEligibleWindow(w, this._serverPid));
            workspaces.push({
                id: wsId,
                number: i + 1,
                active: i === activeWsIdx,
                windowCount: wsWindows.length,
            });
            for (const w of wsWindows) {
                if (!wsWindowDedupe.has(w)) {
                    wsWindowDedupe.add(w);
                    rawEligible.push(w);
                }
            }
        }

        try {
            for (const w of global.display.get_tab_list(Meta.TabList.NORMAL_ALL, null)) {
                if (_isEligibleWindow(w, this._serverPid) && !wsWindowDedupe.has(w)) {
                    wsWindowDedupe.add(w);
                    rawEligible.push(w);
                }
            }
        } catch (_e) {
            // ignore
        }

        const modalParents = new Set();
        for (const w of rawEligible) {
            if (w.get_window_type?.() === Meta.WindowType.MODAL_DIALOG) {
                const parent = w.get_transient_for?.();
                if (parent)
                    modalParents.add(this._handleForWindow(parent));
            }
        }

        const focusWin = global.display.get_focus_window();
        const focusHandle = (focusWin && _isEligibleWindow(focusWin, this._serverPid))
            ? this._handleForWindow(focusWin)
            : null;
        if (focusHandle && !this._currentFocusHandle)
            this._currentFocusHandle = focusHandle;

        const windows = rawEligible.map(w => {
            const handle = this._handleForWindow(w);
            const appId = this._resolveAppId(w);
            const ws = w.get_workspace?.();
            const wsId = ws ? this._wsId(ws) : null;
            const wsNum = ws ? ws.index() + 1 : 0;
            const parent = w.get_transient_for?.();
            const mruIdx = this._mruHandles.indexOf(handle);
            let maximized = false;
            try {
                maximized = Boolean(w.get_maximized?.() !== 0);
            } catch (_e) {
                maximized = Boolean(w.maximized_horizontally || w.maximized_vertically);
            }
            return {
                id: handle,
                appId,
                provisional: appId === null,
                wmClass: w.get_wm_class?.() || '',
                title: w.get_title?.() || '',
                ws: wsId,
                wsNumber: wsNum,
                monitor: w.get_monitor?.() ?? 0,
                minimized: Boolean(w.minimized),
                maximized,
                sticky: Boolean(w.is_on_all_workspaces?.()),
                focused: handle === focusHandle,
                hasModal: modalParents.has(handle),
                isModal: w.get_window_type?.() === Meta.WindowType.MODAL_DIALOG,
                transientParent: parent && _isEligibleWindow(parent, this._serverPid)
                    ? this._handleForWindow(parent)
                    : null,
                recentRank: mruIdx >= 0 ? mruIdx : 999,
            };
        });

        const runningApps = [];
        try {
            const appSys = Shell.AppSystem.get_default();
            for (const app of appSys.get_running()) {
                const aid = app.get_id();
                if (!aid)
                    continue;
                const appWins = app.get_windows().filter(w => _isEligibleWindow(w, this._serverPid));
                const state = app.get_state?.();
                runningApps.push({
                    appId: aid,
                    name: app.get_name?.() || aid,
                    state: state === Shell.AppState.STARTING ? 'starting' : 'running',
                    windowCount: appWins.length,
                    backgroundOnly: appWins.length === 0,
                    canOpenNewWindow: Boolean(app.can_open_new_window?.()),
                });
            }
        } catch (_e) {
            // ignore
        }

        const monitors = [];
        try {
            const nMon = global.display.get_n_monitors();
            const primary = global.display.get_primary_monitor();
            for (let m = 0; m < nMon; m++) {
                const g = global.display.get_monitor_geometry(m);
                const scale = global.display.get_monitor_scale?.(m) ?? 1.0;
                monitors.push({index: m, x: g.x, y: g.y, width: g.width, height: g.height, scale, primary: m === primary});
            }
        } catch (_e) {
            // ignore
        }

        const mutterSettings = new Gio.Settings({schema_id: 'org.gnome.mutter'});
        return {
            v: PROTOCOL_VERSION,
            epoch: this._epoch,
            topologyRevision: this._topologyRevision,
            titleRevision: this._titleRevision,
            observedMonoMs: Math.floor(GLib.get_monotonic_time() / 1000),
            locked: false,
            activeWs: this._wsId(wsMgr.get_active_workspace()),
            activeWsNumber: activeWsIdx + 1,
            previousWs: this._previousWsId,
            focus: focusHandle,
            previousWindow: this._previousFocusHandle,
            dynamicWorkspaces: Boolean(Meta.prefs_get_dynamic_workspaces?.()),
            workspacesOnlyOnPrimary: Boolean(mutterSettings.get_boolean('workspaces-only-on-primary')),
            monitors,
            workspaces,
            windows,
            runningApps,
            lastWindowByApp: Object.fromEntries(this._lastWindowByApp.entries()),
        };
    }

    _getTimestamp() {
        let ts = 0;
        try {
            ts = global.get_current_time();
        } catch (_e) {
            ts = 0;
        }
        if (!ts || ts <= 0) {
            try {
                ts = global.display.get_current_time_roundtrip?.() || 0;
            } catch (_e) {
                ts = 0;
            }
        }
        if (!ts || ts <= 0) {
            try {
                ts = global.display.get_current_time?.() || 0;
            } catch (_e) {
                ts = 0;
            }
        }
        if (!ts || ts <= 0) {
            try {
                ts = global.display.get_last_user_time?.() || 0;
            } catch (_e) {
                ts = 0;
            }
        }
        return ts || 0;
    }

    async _handleActivateWindow(req) {
        const handle = String(req.handle || '');
        const resolved = this._resolveWindowByHandle(handle);
        if (resolved.error)
            return {status: resolved.error, handle, createdWindows: 0};

        const win = resolved.win;
        const appId = this._resolveAppId(win);
        if (req.expectedAppId && appId && req.expectedAppId !== appId)
            return {status: 'stale', message: 'Target window identity changed.', createdWindows: 0};

        const wsMgr = global.workspace_manager;
        const winWs = win.get_workspace?.();
        const targetWsIdx = winWs ? winWs.index() : wsMgr.get_active_workspace_index();
        const sticky = Boolean(win.is_on_all_workspaces?.());

        // Modal dialog blocking check
        for (const w of this._winBySeq.values()) {
            if (w.get_window_type?.() === Meta.WindowType.MODAL_DIALOG && w.get_transient_for?.() === win)
                return {status: 'blocked', message: 'Window has an active blocking modal dialog.', handle, workspace: targetWsIdx + 1, createdWindows: 0};
        }

        const currentFocus = global.display.get_focus_window();
        if (
            currentFocus === win &&
            !win.minimized &&
            (sticky || wsMgr.get_active_workspace_index() === targetWsIdx)
        ) {
            return {
                status: 'already_active',
                operation: 'switch',
                handle,
                workspace: wsMgr.get_active_workspace_index() + 1,
                createdWindows: 0,
            };
        }

        // Preserve return target before dispatching activation
        const prevWin = (currentFocus && _isEligibleWindow(currentFocus, this._serverPid)) ? this._handleForWindow(currentFocus) : null;
        const prevWs = this._wsId(wsMgr.get_active_workspace());
        if (prevWin && prevWin !== handle)
            this._previousFocusHandle = prevWin;
        if (prevWs && winWs && this._wsId(winWs) !== prevWs)
            this._previousWsId = prevWs;

        const ts = this._getTimestamp();
        if (!ts)
            return {status: 'unavailable', message: 'Failed to obtain valid compositor event timestamp.', createdWindows: 0};

        const dispatchActivation = () => {
            const actTs = this._getTimestamp() || ts;
            if (win.minimized)
                win.unminimize();
            const activeIdx = wsMgr.get_active_workspace_index();
            if (!sticky && targetWsIdx !== activeIdx && winWs)
                winWs.activate_with_focus(win, actTs);
            else
                win.activate(actTs);
        };

        let overviewHiddenSid = 0;
        let verified = null;
        this._serviceActionDepth++;
        try {
            if (Main.overview?.visible) {
                Main.overview.hide();
                overviewHiddenSid = Main.overview.connect('hidden', () => {
                    if (overviewHiddenSid) {
                        try {
                            Main.overview.disconnect(overviewHiddenSid);
                        } catch (_e) {}
                        overviewHiddenSid = 0;
                    }
                    if (!this._destroyed)
                        dispatchActivation();
                });
            }
            Main.panel?.closeCalendar?.();
            dispatchActivation();

            const timeoutMs = Math.max(200, Math.min(1800, (Number(req.deadlineMs) || 1800) - 250));
            verified = await this._waitUntil(() => {
                const fw = global.display.get_focus_window();
                const aIdx = wsMgr.get_active_workspace_index();
                if (fw && fw.get_window_type?.() === Meta.WindowType.MODAL_DIALOG && fw.get_transient_for?.() === win)
                    return {done: true, status: 'blocked'};
                const ok = fw === win && !win.minimized && (sticky || aIdx === targetWsIdx);
                return ok ? {done: true, status: 'verified'} : {done: false};
            }, timeoutMs);
        } finally {
            if (overviewHiddenSid && Main.overview) {
                try {
                    Main.overview.disconnect(overviewHiddenSid);
                } catch (_e) {}
            }
            this._serviceActionDepth--;
        }

        const finalStatus = verified?.status || 'timeout';
        if (finalStatus === 'verified') {
            this._currentFocusHandle = handle;
            this._mruHandles = [handle, ...this._mruHandles.filter(x => x !== handle)].slice(0, 32);
            if (appId)
                this._lastWindowByApp.set(appId, handle);
            this._activeWsId = this._wsId(wsMgr.get_active_workspace());
            this._rebuildSnapshot(true, false);
        }

        return {
            status: finalStatus,
            operation: 'switch',
            handle,
            appId,
            workspace: wsMgr.get_active_workspace_index() + 1,
            createdWindows: 0,
        };
    }

    async _handleSwitchWorkspace(req) {
        const wsMgr = global.workspace_manager;
        const count = wsMgr.get_n_workspaces();
        const num = Number(req.number);
        if (!Number.isInteger(num) || num < 1 || num > count) {
            return {
                status: 'not_found',
                message: `Workspace ${req.number} does not exist. Available workspaces: 1 to ${count}.`,
                availableRange: [1, count],
                createdWindows: 0,
            };
        }
        const idx = num - 1;
        if (wsMgr.get_active_workspace_index() === idx)
            return {status: 'already_active', operation: 'switch_workspace', workspace: num, createdWindows: 0};

        const prevWs = this._wsId(wsMgr.get_active_workspace());
        if (prevWs)
            this._previousWsId = prevWs;

        const ts = this._getTimestamp();
        if (!ts)
            return {status: 'unavailable', message: 'No compositor timestamp available.', createdWindows: 0};

        let res = null;
        this._serviceActionDepth++;
        try {
            const ws = wsMgr.get_workspace_by_index(idx);
            ws.activate(ts);
            Main.overview?.hide?.();
            res = await this._waitUntil(() => (
                wsMgr.get_active_workspace_index() === idx ? {done: true, status: 'verified'} : {done: false}
            ), 1000);
        } finally {
            this._serviceActionDepth--;
        }
        if (res?.status === 'verified')
            this._activeWsId = this._wsId(wsMgr.get_active_workspace());
        this._rebuildSnapshot(true, false);
        return {
            status: res?.status || 'timeout',
            operation: 'switch_workspace',
            workspace: wsMgr.get_active_workspace_index() + 1,
            createdWindows: 0,
        };
    }

    async _handleCreateWorkspace(_req) {
        const wsMgr = global.workspace_manager;
        const ts = this._getTimestamp();
        if (!ts)
            return {status: 'unavailable', message: 'No compositor timestamp available.'};

        const dynamic = Boolean(Meta.prefs_get_dynamic_workspaces?.());
        const n = wsMgr.get_n_workspaces();
        const lastWs = wsMgr.get_workspace_by_index(n - 1);
        const lastWindows = lastWs ? lastWs.list_windows().filter(w => _isEligibleWindow(w, this._serverPid)) : [];

        this._serviceActionDepth++;
        try {
            if (dynamic && lastWs && lastWindows.length === 0 && wsMgr.get_active_workspace_index() !== n - 1) {
                lastWs.activate(ts);
            } else {
                const created = wsMgr.append_new_workspace(true, ts);
                Main.wm?.keepWorkspaceAlive?.(created, 5000);
            }
        } finally {
            this._serviceActionDepth--;
        }

        this._rebuildSnapshot(true, false);
        const newNum = wsMgr.get_active_workspace_index() + 1;
        return {
            status: 'verified',
            operation: 'create_workspace',
            workspace: newNum,
            wsId: this._wsId(wsMgr.get_active_workspace()),
            dynamic,
            emptyTransient: true,
        };
    }

    async _handleMoveWindow(req) {
        const handle = String(req.handle || '');
        const resolved = this._resolveWindowByHandle(handle);
        if (resolved.error)
            return {status: resolved.error, handle};

        const win = resolved.win;
        if (win.is_on_all_workspaces?.())
            return {status: 'unsupported', message: 'Sticky window is already on all workspaces; move rejected.'};

        const wsMgr = global.workspace_manager;
        const count = wsMgr.get_n_workspaces();
        const num = Number(req.number);
        if (!Number.isInteger(num) || num < 1 || num > count) {
            return {
                status: 'not_found',
                message: `Workspace ${req.number} does not exist. Available workspaces: 1 to ${count}.`,
                availableRange: [1, count],
            };
        }

        const mutterSettings = new Gio.Settings({schema_id: 'org.gnome.mutter'});
        if (mutterSettings.get_boolean('workspaces-only-on-primary') && win.get_monitor?.() !== global.display.get_primary_monitor()) {
            return {
                status: 'unsupported',
                message: 'Window is on a secondary monitor while workspaces-only-on-primary is enabled.',
            };
        }

        const idx = num - 1;
        const targetWs = wsMgr.get_workspace_by_index(idx);
        const follow = Boolean(req.follow);
        const originFocus = global.display.get_focus_window();
        const originWsIdx = wsMgr.get_active_workspace_index();
        const ts = this._getTimestamp();

        let check = null;
        this._serviceActionDepth++;
        try {
            win.change_workspace(targetWs);
            if (follow && ts) {
                if (win.minimized)
                    win.unminimize();
                targetWs.activate_with_focus(win, ts);
            } else if (!follow && originFocus && originFocus !== win && ts && originFocus.get_workspace?.()?.index() === originWsIdx) {
                originFocus.activate(ts);
            }
            check = await this._waitUntil(() => {
                const curIdx = win.get_workspace?.()?.index();
                if (curIdx !== idx)
                    return {done: false};
                if (follow && wsMgr.get_active_workspace_index() !== idx)
                    return {done: false};
                return {done: true, status: 'verified'};
            }, 1200);
        } finally {
            this._serviceActionDepth--;
        }

        this._rebuildSnapshot(true, false);
        return {
            status: check?.status || 'timeout',
            operation: 'move_window',
            handle,
            workspace: (win.get_workspace?.()?.index() ?? -1) + 1,
            follow,
        };
    }

    async _handleOpenNewWindow(req) {
        const appId = String(req.appId || '');
        const appSys = Shell.AppSystem.get_default();
        const app = appSys.lookup_app(appId);
        if (!app)
            return {status: 'not_found', appId, createdWindows: 0};
        if (typeof app.can_open_new_window !== 'function' || !app.can_open_new_window())
            return {status: 'unsupported', message: `${appId} does not support opening another window.`, createdWindows: 0};

        const before = new Set(app.get_windows().filter(w => _isEligibleWindow(w, this._serverPid)));
        const wsIdx = Number.isInteger(req.workspace) ? (req.workspace - 1) : -1;
        app.open_new_window(wsIdx);

        const res = await this._waitUntil(() => {
            const now = app.get_windows().filter(w => _isEligibleWindow(w, this._serverPid));
            const created = now.filter(w => !before.has(w));
            if (created.length === 1)
                return {done: true, status: 'verified', win: created[0]};
            if (created.length > 1)
                return {done: true, status: 'outcome_unknown', count: created.length};
            return {done: false};
        }, 3000);

        this._rebuildSnapshot(true, false);
        if (res?.status === 'verified' && res.win) {
            return {
                status: 'verified',
                operation: 'open_new_window',
                appId,
                handle: this._handleForWindow(res.win),
                workspace: (res.win.get_workspace?.()?.index() ?? 0) + 1,
                createdWindows: 1,
            };
        }
        return {
            status: res?.status || 'outcome_unknown',
            operation: 'open_new_window',
            appId,
            createdWindows: res?.count || 0,
        };
    }

    _waitUntil(predicateFn, timeoutMs) {
        return new Promise(resolve => {
            const first = predicateFn();
            if (first?.done) {
                resolve(first);
                return;
            }
            const deadline = GLib.get_monotonic_time() + timeoutMs * 1000;
            const tid = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 25, () => {
                if (this._destroyed) {
                    this._activeWaitTimers.delete(tid);
                    resolve({done: true, status: 'interrupted'});
                    return GLib.SOURCE_REMOVE;
                }
                const out = predicateFn();
                if (out?.done) {
                    this._activeWaitTimers.delete(tid);
                    resolve(out);
                    return GLib.SOURCE_REMOVE;
                }
                if (GLib.get_monotonic_time() >= deadline) {
                    this._activeWaitTimers.delete(tid);
                    resolve(null);
                    return GLib.SOURCE_REMOVE;
                }
                return GLib.SOURCE_CONTINUE;
            });
            this._activeWaitTimers.add(tid);
        });
    }

    async _dispatchRequest(msg) {
        const op = String(msg.op || '');
        if (msg.v !== PROTOCOL_VERSION)
            return {status: 'unavailable', message: `Protocol mismatch: ${msg.v}`};
        if (this._isLocked()) {
            this._guidance.clearAll();
            return {status: 'denied', message: 'GNOME session is locked.'};
        }
        if (msg.epoch && msg.epoch !== this._epoch && op !== 'snapshot' && op !== 'guide')
            return {status: 'stale', message: 'Extension epoch mismatch.', epoch: this._epoch};

        if (op === 'snapshot')
            return {status: 'verified', snapshot: this.buildSnapshot()};
        if (op === 'activate_window')
            return await this._handleActivateWindow(msg);
        if (op === 'switch_workspace')
            return await this._handleSwitchWorkspace(msg);
        if (op === 'create_workspace')
            return await this._handleCreateWorkspace(msg);
        if (op === 'move_window')
            return await this._handleMoveWindow(msg);
        if (op === 'open_new_window')
            return await this._handleOpenNewWindow(msg);
        if (op === 'guide')
            return this._guidance.applyCommand(msg);

        return {status: 'unsupported', message: `Unknown operation: ${op}`};
    }

    _scheduleConnect(delayMs) {
        if (this._destroyed || this._reconnectTimerId)
            return;
        this._reconnectTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._reconnectTimerId = 0;
            if (!this._destroyed)
                this._connectSocket();
            return GLib.SOURCE_REMOVE;
        });
    }

    _loadPairingSecret() {
        const path = this._desktopSecretPath();
        const file = Gio.File.new_for_path(path);
        try {
            const info = file.query_info('unix::mode,standard::is-symlink', Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, null);
            if (info.get_is_symlink())
                return null;
            const [ok, bytes] = file.load_contents(null);
            if (!ok)
                return null;
            return new TextDecoder().decode(bytes).trim();
        } catch (_e) {
            return null;
        }
    }

    _connectSocket() {
        if (this._destroyed || this._conn)
            return;
        const sockPath = this._desktopSockPath();
        if (!GLib.file_test(sockPath, GLib.FileTest.EXISTS)) {
            this._backoffMs = Math.min(4000, Math.floor(this._backoffMs * 1.5));
            this._scheduleConnect(this._backoffMs);
            return;
        }
        const secret = this._loadPairingSecret();
        if (!secret) {
            this._scheduleConnect(Math.min(4000, this._backoffMs));
            return;
        }

        const client = new Gio.SocketClient();
        const addr = Gio.UnixSocketAddress.new(sockPath);
        const cancellable = new Gio.Cancellable();
        this._ioCancellable = cancellable;
        client.connect_async(addr, cancellable, (_src, res) => {
            if (this._destroyed || cancellable.is_cancelled())
                return;
            try {
                const conn = client.connect_finish(res);
                const sock = conn.get_socket();
                const creds = sock.get_credentials();
                const peerUid = creds.get_unix_user();
                const peerPid = creds.get_unix_pid();
                const myUid = new Gio.Credentials().get_unix_user();
                if (peerUid < 0 || myUid < 0 || peerUid !== myUid)
                    throw new Error(`Rejected socket server UID ${peerUid} (expected ${myUid})`);

                this._conn = conn;
                this._inStream = new Gio.DataInputStream({base_stream: conn.get_input_stream()});
                this._outStream = conn.get_output_stream();
                this._serverPid = peerPid;
                this._authenticated = false;
                this._backoffMs = 400;
                this._readSeq = 0;
                this._writeSeq = 0;
                this._readLoop(secret);
            } catch (_err) {
                this._closeConnection();
                if (!this._destroyed) {
                    this._backoffMs = Math.min(4000, Math.floor(this._backoffMs * 1.5));
                    this._scheduleConnect(this._backoffMs);
                }
            }
        });
    }

    _readExactBytes(stream, count) {
        const cancellable = this._ioCancellable;
        return new Promise((resolve, reject) => {
            stream.read_bytes_async(count, GLib.PRIORITY_DEFAULT, cancellable, (_s, res) => {
                try {
                    const gbytes = stream.read_bytes_finish(res);
                    const arr = gbytes.get_data();
                    if (!arr || arr.length === 0) {
                        resolve(null);
                        return;
                    }
                    if (arr.length < count) {
                        // Accumulate remainder iteratively
                        const chunks = [arr];
                        let total = arr.length;
                        const pump = () => {
                            stream.read_bytes_async(count - total, GLib.PRIORITY_DEFAULT, cancellable, (_s2, res2) => {
                                try {
                                    const gb2 = stream.read_bytes_finish(res2);
                                    const a2 = gb2.get_data();
                                    if (!a2 || a2.length === 0) {
                                        resolve(null);
                                        return;
                                    }
                                    chunks.push(a2);
                                    total += a2.length;
                                    if (total >= count) {
                                        const merged = new Uint8Array(total);
                                        let off = 0;
                                        for (const c of chunks) {
                                            merged.set(c, off);
                                            off += c.length;
                                        }
                                        resolve(merged);
                                    } else {
                                        pump();
                                    }
                                } catch (e2) {
                                    reject(e2);
                                }
                            });
                        };
                        pump();
                    } else {
                        resolve(arr);
                    }
                } catch (e) {
                    reject(e);
                }
            });
        });
    }

    async _readFrame() {
        if (!this._inStream)
            return null;
        const hdr = await this._readExactBytes(this._inStream, 4);
        if (!hdr || hdr.length < 4)
            return null;
        const dv = new DataView(hdr.buffer, hdr.byteOffset, 4);
        const len = dv.getUint32(0, false);
        if (len === 0 || len > MAX_FRAME_BYTES)
            throw new Error(`Invalid frame length: ${len}`);
        const body = await this._readExactBytes(this._inStream, len);
        if (!body || body.length < len)
            return null;
        return JSON.parse(new TextDecoder().decode(body));
    }

    _sendFrame(obj) {
        if (!this._outStream || this._destroyed)
            return;
        try {
            const payload = new TextEncoder().encode(JSON.stringify(obj));
            if (payload.length > MAX_FRAME_BYTES)
                return;
            const frame = new Uint8Array(4 + payload.length);
            const dv = new DataView(frame.buffer);
            dv.setUint32(0, payload.length, false);
            frame.set(payload, 4);
            this._outStream.write_all(frame, null);
        } catch (_e) {
            this._closeConnection();
        }
    }

    _sendPushEvent(eventKind, data) {
        this._writeSeq++;
        this._sendFrame({
            v: PROTOCOL_VERSION,
            type: 'event',
            event: eventKind,
            seq: this._writeSeq,
            cap: this._sessionCap,
            data,
        });
    }

    async _readLoop(secret) {
        try {
            // Expect initial hello challenge
            const hello = await this._readFrame();
            if (!hello || hello.op !== 'hello' || !hello.serverNonce)
                throw new Error('Bad hello');

            const creds = this._conn.get_socket().get_credentials();
            if (hello.serverPid && creds.get_unix_pid() !== hello.serverPid)
                throw new Error('Server PID mismatch');

            const clientNonce = GLib.uuid_string_random().replace(/-/g, '');
            const keyBytes = new TextEncoder().encode(secret);
            const proofMsg = `${hello.serverNonce}:${this._epoch}:${clientNonce}`;
            const proof = GLib.compute_hmac_for_string(GLib.ChecksumType.SHA256, keyBytes, proofMsg, -1);

            this._sendFrame({
                v: PROTOCOL_VERSION,
                op: 'auth',
                epoch: this._epoch,
                clientNonce,
                proof,
            });

            const authOk = await this._readFrame();
            if (!authOk || authOk.op !== 'auth_ok')
                throw new Error('Authentication rejected');
            const expectedServerProof = GLib.compute_hmac_for_string(
                GLib.ChecksumType.SHA256,
                keyBytes,
                `${clientNonce}:${hello.serverNonce}`,
                -1
            );
            if (authOk.serverProof !== expectedServerProof)
                throw new Error('Invalid server proof');

            this._sessionCap = GLib.compute_hmac_for_string(
                GLib.ChecksumType.SHA256,
                keyBytes,
                `${hello.serverNonce}:${clientNonce}:cap`,
                -1
            );
            this._authenticated = true;
            this._rebuildSnapshot(false);
            this._sendPushEvent('snapshot', this.buildSnapshot());

            while (!this._destroyed && this._conn) {
                const msg = await this._readFrame();
                if (!msg)
                    break;
                const reqSeq = Number(msg.seq || 0);
                if (reqSeq <= this._readSeq || msg.cap !== this._sessionCap) {
                    this._sendFrame({
                        v: PROTOCOL_VERSION,
                        type: 'reply',
                        requestId: msg.requestId || '',
                        result: {status: 'denied', message: 'Invalid sequence or capability'},
                    });
                    continue;
                }
                this._readSeq = reqSeq;
                const result = await this._dispatchRequest(msg);
                result.requestId = msg.requestId || '';
                this._sendFrame({
                    v: PROTOCOL_VERSION,
                    type: 'reply',
                    requestId: msg.requestId || '',
                    result,
                });
            }
        } catch (_err) {
            // Disconnect and reconnect with backoff
        } finally {
            this._closeConnection();
            if (!this._destroyed)
                this._scheduleConnect(this._backoffMs);
        }
    }

    _closeConnection() {
        this._authenticated = false;
        this._sessionCap = '';
        if (this._ioCancellable) {
            try {
                this._ioCancellable.cancel();
            } catch (_e) {
                // ignore
            }
            this._ioCancellable = null;
        }
        if (this._conn) {
            try {
                this._conn.get_socket()?.shutdown?.(true, true);
            } catch (_e) {
                // ignore
            }
            try {
                this._conn.close(null);
            } catch (_e) {
                // ignore
            }
            this._conn = null;
            this._inStream = null;
            this._outStream = null;
        }
    }

    destroy() {
        this._destroyed = true;
        if (this._reconnectTimerId) {
            GLib.source_remove(this._reconnectTimerId);
            this._reconnectTimerId = 0;
        }
        if (this._idleId) {
            GLib.source_remove(this._idleId);
            this._idleId = 0;
        }
        for (const tid of this._activeWaitTimers)
            GLib.source_remove(tid);
        this._activeWaitTimers.clear();

        this._closeConnection();

        for (const [obj, sid] of this._globalSignals) {
            try {
                obj.disconnect(sid);
            } catch (_e) {
                // ignore
            }
        }
        this._globalSignals = [];

        for (const win of [...this._winSignals.keys()])
            this._unwatchWindow(win);
        this._winBySeq.clear();
        this._lastWindowByApp.clear();
        this._mruHandles = [];

        this._guidance.destroy();
    }
}
