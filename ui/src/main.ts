import "./style.css";
import { mountCalendar } from "./calendar";
import { budgetApi } from "./budget/api";
import { assistantAccess, canOpenBudget } from "./budget/access";
import { mountBudget } from "./budget/budget";

import {
  ackAlarmEvent,
  ackAllAlarmEvents,
  addUser,
  changeOwnPassword,
  deleteRule,
  eventsUrl,
  fetchAlarmDevices,
  fetchAlarmEvents,
  fetchAlarmSettings,
  fetchAlarmStatus,
  fetchAssistantDevices,
  fetchAudit,
  fetchAutomations,
  fetchDbStats,
  fetchDiscovery,
  fetchInactive,
  fetchPresenceHistory,
  fetchRf433,
  fetchRoomIcons,
  fetchSettings,
  fetchUserGrants,
  fetchUsers,
  fetchWholeHome,
  leaveAlarmMemberOut,
  postControl,
  postIr,
  postName,
  postRule,
  postScene,
  resetUserPassword,
  saveAlarmSettings,
  saveRoomIcon as saveRoomIconOnServer,
  saveSettings as saveUserSettings,
  saveUserGrants,
  setAlarmMode,
  setAssistantDevice,
  setInactive,
  setPresenceHistoryConsent,
  setUserDisabled,
  setUserRole,
  setWholeHomeExclude,
  unenrollAlarmDevice,
  whoami,
} from "./api/client";
import type { DeviceInfo, Rule } from "./api/types";
import { canControlAlarmUi, canShowAlarmUi, mountAlarm, mountOwnAlarmDevices, type AlarmHandle } from "./alarm";
import { mountPresenceHistory } from "./presence-history";
import { renderAssistantDevices, type AssistantDevicesPanel } from "./assistant-devices";
import { renderAuditFeed } from "./audit";
import { type AutomationsList, renderAutomations } from "./automations";
import { ruleEditor } from "./rule-editor";
import { renderActions } from "./controls";
import { renderDbStats } from "./dbstats";
import { keepEventStream } from "./event-stream";
import { applyStaticI18n, initLocale, t } from "./i18n";
import { renderInactive, type InactivePanel } from "./inactive";
import { applyKlimaState, renderIrButtons, renderKlima } from "./klima";
import { LiveController } from "./live";
import { renderLogin, renderUser } from "./login";
import { mountConnectedAiApps, mountMcpPanel } from "./mcp-admin";
import { mountMcpConsent, takeMcpRequest } from "./mcp-consent";
import { channelLabel } from "./render/devices";
import { bindRow, bindSubRow } from "./registry";
import { renderRf433 } from "./rf433";
import { createRoomsView } from "./rooms";
import { renderRuleForm, type RuleFormHandle } from "./ruleform";
import { blindAverage, renderSceneControls, type SceneControls } from "./scenes";
import { reconcileServerSettings } from "./settings";
import { renderUsersPanel } from "./users";
import { renderViewSwitch, type ViewName } from "./view";
import { openWholeHomeConfig } from "./wholehome";

function el(id: string): HTMLElement {
  const node = document.getElementById(id);
  if (node === null) throw new Error(`Missing #${id}`);
  return node;
}

const irBox = el("ir-buttons");
const klimaBox = el("klima");
const ruleForm = el("rule-form");
const ruleJson = el("rule-json") as HTMLTextAreaElement;
// The guided-wizard handle, captured on first render; the Edit button drives loadRule (A3 round-trip).
let ruleFormHandle: RuleFormHandle | null = null;

// Rooms view (wife-friendly): house-wide IR/klima panels live in their own persistent containers;
// the room list/detail rebuilds inside #room-list. The rooms view keeps its own latest snapshot
// (set via update() in onRender), so the switcher just asks it to show the landing.
const roomsIrBox = el("rooms-ir");
const roomsKlimaBox = el("rooms-klima");
// Notify the view-switch when the rooms view enters/leaves a room, so its tab can flip to "← Rooms"
// (a discoverable back). Assigned in startApp once the switch exists; nav events only fire after that.
let onRoomsNav: (inRoom: boolean) => void = () => undefined;
// Set in startApp once the view switcher exists; the settings-menu "edit icons" entry calls it.
let triggerIconEdit: () => void = () => undefined;
let roomIcons: Record<string, string> = {};
// Role and capability gates are resolved from /api/whoami and /api/me/capabilities BEFORE startApp. Default to the most
// restrictive until known; auth-off resolves both to true (loopback/dev = fully open). `canControl` =
// operator/admin (room controls + scenes + IR/klima panels); `isAdmin` = admin (the 🔧 Advanced view).
// The server is the real boundary (#73) — this gating is convenience, never the security check.
let canViewIoc = false;
let canControl = false;
let isAdmin = false;
let canManageUsers = false;
let canViewBudget = false;
let canViewAlarm = false;
let canControlAlarm = false;
let reportsPresence = false; // may see their own phones, also without alarm.view
let alarmHandle: AlarmHandle | null = null;
let inactivePanel: InactivePanel | null = null;
let assistantDevices: AssistantDevicesPanel | null = null;
let currentUsername: string | null = null; // the signed-in user (null when auth is off); the admin Users panel marks/guards this row

// Audit feed: the live discovery map feeds the display-time humanizers (Codex/Copilot: read-time,
// UI-side — no DB change, so renames + locale changes also fix old rows). targets resolve to
// "name · room"; 2-gang detail endpoints resolve to channel names.
let latestDevices: Record<string, DeviceInfo> = {};
// Rules and older log entries also name devices that are hidden now. So the page keeps every device it has seen,
// and no late or missing answer takes a name away.
const seenDevices: Record<string, DeviceInfo> = {};
const knownDevices = (): Record<string, DeviceInfo> => ({ ...seenDevices, ...latestDevices });
let automationsList: AutomationsList | null = null; // its rows name the devices, which can arrive after the rules
// The "Cały dom" whole-home panel, captured when it's opened, so live reports can re-sync its blind
// slider to the current average. `wholeHomeExcluded` = whole-node "all" opt-outs (admin-only to read;
// empty for a non-admin → the displayed average widens to all blinds, but the sweep still honours them).
let wholeHomeHandle: SceneControls | null = null;
let wholeHomeExcluded = new Set<number>();
const blindAvg = (): ReturnType<typeof blindAverage> => blindAverage(latestDevices, wholeHomeExcluded);
const roomsView = createRoomsView(el("room-list"), {
  postControl,
  canControl: () => canControl, // a viewer's room cards render read-only (no buttons, no scene tile)
  roomIcons: () => roomIcons,
  saveRoomIcon: async (room, icon) => {
    if (await saveRoomIconOnServer(room, icon)) {
      if (icon === "") {
        roomIcons = Object.fromEntries(Object.entries(roomIcons).filter(([key]) => key !== room));
      } else {
        roomIcons = { ...roomIcons, [room]: icon };
      }
    }
  },
  renderWholeHome: (c) => {
    // the "Cały dom" virtual room's detail body; the slider live-tracks the mean blind position
    wholeHomeHandle = renderSceneControls(c, postScene, blindAvg);
  },
  onNav: (inRoom) => {
    onRoomsNav(inRoom);
  },
});

const live = new LiveController(
  {
    hdrText: el("hdr-text"),
    mode: el("mode"),
    crib: el("g-crib"),
    cribHumidity: el("g-crib-humidity"),
    cribMeta: el("g-crib-meta"),
    outdoor: el("g-outdoor"),
    outdoorHumidity: el("g-outdoor-humidity"),
    outdoorMeta: el("g-outdoor-meta"),
    rows: el("rows"),
    conn: el("conn"),
    status: el("status"),
  },
  fetchDiscovery,
  (tr, node, info) => {
    const ep = tr.dataset.ep;
    if (ep !== undefined) {
      const endpointState = info.endpoints?.[ep];
      const cell = tr.querySelector<HTMLElement>(".actions");
      if (cell !== null && endpointState !== undefined) {
        renderActions(cell, node, { ...info, endpoints: { [ep]: endpointState } }, postControl,
          channelLabel(String(node), info, ep));
      }
      bindSubRow(tr, node, Number(ep), postName); // multi-gang channel label
      return;
    }
    const cell = tr.querySelector<HTMLElement>(".actions");
    if (cell !== null) {
      // A multi-gang node's per-channel on/off lives in the sub-rows below, so the node row must NOT
      // also render every channel's buttons (that duplicated them). Single-endpoint / non-endpoint
      // devices have no sub-rows, so they keep their node-level controls. (The rooms view has no
      // sub-rows either, so it still renders all channels on the card via its own renderActions call.)
      const eps = info.endpoints;
      if (eps !== null && Object.keys(eps).length > 1) cell.replaceChildren();
      else renderActions(cell, node, info, postControl);
    }
    bindRow(tr, node, info, postName); // confirm + name/room save
  },
  (data) => {
    // Role-gated panels: the 🔧 Advanced IR/klima/rule-form (only an admin opens that view) and the
    // rooms-view IR/klima (only a controller may transmit — a viewer's rooms screen is read-only).
    if (isAdmin) {
      renderIrButtons(irBox, data.ir_buttons, postIr);
      renderKlima(klimaBox, data.klima, postIr);
      // guided form → fills #rule-json (node combo over device names); handle drives the Edit round-trip
      ruleFormHandle = renderRuleForm(ruleForm, ruleJson, data.rule_vocab, data.klima, data.devices);
    }
    roomsIrBox.hidden = !canControl;
    roomsKlimaBox.hidden = !canControl;
    if (canControl) {
      renderIrButtons(roomsIrBox, data.ir_buttons, postIr);
      renderKlima(roomsKlimaBox, data.klima, postIr);
    }
    latestDevices = data.devices; // feed the audit-target resolver with current names/rooms
    Object.assign(seenDevices, latestDevices);
    alarmHandle?.setDevices(data.devices);
    inactivePanel?.setDevices(data.devices, data.klima.file !== undefined);
    automationsList?.refreshNames();
    assistantDevices?.setDevices(data.devices);
    roomsView.update(data);
    wholeHomeHandle?.syncBlindAverage(); // keep the "Cały dom" slider on the live mean blind position
  },
  (node, info) => {
    roomsView.patchState(node, info); // live state delta → patch the visible room card's state text
    wholeHomeHandle?.syncBlindAverage(); // a blind report shifts the whole-home average
  },
  (klimaState) => {
    applyKlimaState([klimaBox, roomsKlimaBox], klimaState); // A/C status pictogram on both panels
  },
);

/** Wire up the live app (events, intervals, initial fetch). Called only once authenticated. */
function startApp(canEditCalendar: boolean, onLogout: () => void): void {
  const calendar = mountCalendar(el("calendar-root"), canEditCalendar);
  // Budget visibility follows live own or delegated ledger capability, not the legacy role projection.
  const budget = canViewBudget ? mountBudget(el("budget-root"), currentUsername, onLogout) : null;
  const audit = renderAuditFeed(el("audit-feed"), fetchAudit, knownDevices);
  const rf433 = renderRf433(el("rf433"), fetchRf433);
  const dbStats = renderDbStats(el("dbstats"), fetchDbStats);
  inactivePanel = isAdmin
    ? renderInactive(el("inactive"), {
        fetchInactive: async () => {
          const list = await fetchInactive();
          if (list !== null) { // the panel also waits for the rules, the names don't
            Object.assign(seenDevices, list.devices);
            automationsList?.refreshNames();
          }
          return list;
        },
        setInactive,
        fetchRules: fetchAutomations,
        confirm: (message) => window.confirm(message),
        onChanged: () => {
          void live.refresh();
          void assistantDevices?.refresh();
        },
      })
    : null;
  assistantDevices = isAdmin
    ? renderAssistantDevices(el("assistant-devices"), {
        fetchAllowed: fetchAssistantDevices, setAllowed: setAssistantDevice,
      })
    : null;
  // The Users panel follows live account-management capability, independently of the legacy role projection.
  const users = canManageUsers
    ? renderUsersPanel(el("users"), {
        fetchUsers, fetchUserGrants, saveUserGrants, addUser, setUserRole, setUserDisabled, resetUserPassword,
        currentUser: () => currentUsername,
      })
    : null;
  const mcp = canManageUsers && currentUsername !== null
    ? mountMcpPanel(el("mcp-admin"), { admin: true })
    : null;
  alarmHandle = canViewAlarm
    ? mountAlarm(
      { banner: el("alarm-banner"), home: el("alarm-home"), panel: el("alarm-panel") },
      {
        fetchStatus: fetchAlarmStatus,
        setMode: setAlarmMode,
        fetchSettings: fetchAlarmSettings,
        saveSettings: saveAlarmSettings,
        fetchDevices: fetchAlarmDevices,
        unenrollDevice: unenrollAlarmDevice,
        leaveMemberOut: leaveAlarmMemberOut,
        fetchEvents: fetchAlarmEvents,
        ackEvent: ackAlarmEvent,
        ackAllEvents: ackAllAlarmEvents,
      },
      {
        canControl: canControlAlarm,
        canManage: canControlAlarm && canManageUsers,
        canViewSettings: canManageUsers,
        canViewOwnDevices: !(canControlAlarm && canManageUsers),
      },
    )
    : null;

  const ownPhones = !canViewAlarm && reportsPresence
    ? mountOwnAlarmDevices(el("alarm-panel"), fetchAlarmDevices)
    : null;

  const presenceHistory = canViewAlarm
    ? mountPresenceHistory(el("alarm-history"), {
      fetchHistory: fetchPresenceHistory, setConsent: setPresenceHistoryConsent,
    })
    : null;

  if (canViewIoc) {
    el("refresh").addEventListener("click", () => { void live.refresh(); });
  } else {
    el("admin-tools").remove();
    roomsIrBox.hidden = true;
    roomsKlimaBox.hidden = true;
  }

  // View switcher: 🏠 Rooms (default) · 📜 Activity (the event log) · 🔧 Advanced. Applies the persisted
  // choice immediately; switching into the rooms view returns to the room list.
  let currentView: ViewName = "rooms";
  const switcher = renderViewSwitch(
    {
      switchBox: el("view-switch"),
      roomsEl: el("rooms-view"),
      eventsEl: el("events-view"),
      adminEl: el("admin-view"),
      calendarEl: el("calendar-view"),
      ...(budget === null ? {} : { budgetEl: el("budget-view") }),
      ...(alarmHandle === null && ownPhones === null ? {} : { alarmEl: el("alarm-view") }),
    },
    (view) => {
      currentView = view;
      calendar.setActive(view === "calendar");
      budget?.setActive(view === "budget");
      if (alarmHandle !== null) el(view === "alarm" ? "alarm-view" : "rooms-view").prepend(el("alarm-home"));
      if (view === "rooms") {
        if (canViewIoc) roomsView.goToLanding(); // tapping the rooms tab always returns to the list
      } else if (view === "events") {
        void audit.refresh(); // 📜 the event log is its own top-level view now
      } else if (view === "alarm") {
        void alarmHandle?.refresh();
        void ownPhones?.refresh();
        void presenceHistory?.refresh();
      } else if (view === "admin") {
        if (isAdmin) {
          void rf433.refresh();
          void dbStats.refresh();
          void inactivePanel?.refresh();
          void assistantDevices?.refresh();
        }
        void users?.refresh();
        void mcp?.refresh();
      }
    },
    { showAdmin: isAdmin || canManageUsers },
  );
  if (budget !== null) {
    switcher.setBudgetAvailable(true);
  }
  // The "← Rooms" back label only reflects nav while the rooms view is the active one — a background
  // refresh re-rendering the hidden room detail must not flip the tab while Advanced is showing.
  onRoomsNav = (inRoom) => {
    if (currentView === "rooms") switcher.setRoomsInRoom(inRoom);
  };
  // Settings → "Edit icons": make sure the rooms view is showing, then enter icon-edit mode.
  triggerIconEdit = () => {
    switcher.apply("rooms");
    roomsView.enterIconEdit();
  };

  // ---- Automations editor -------------------------------------------------
  const autoRows = el("auto-rows");
  const editor = ruleEditor({
    json: ruleJson,
    status: el("rule-status"),
    form: () => ruleFormHandle,
    postRule,
    reload: loadAutomations,
  });

  async function loadAutomations(): Promise<Rule[] | null> {
    if (!isAdmin) return null; // the automations editor lives only in the admin-only Advanced view
    const rules = await fetchAutomations();
    if (rules === null) {
      autoRows.replaceChildren();
      editor.setStatus(t("auto.unavailable"), true);
      return null;
    }
    automationsList = renderAutomations(autoRows, rules, {
      reload: () => {
        void loadAutomations();
      },
      onEdit: editor.edit,
      postRule,
      deleteRule,
      confirm: (message) => window.confirm(message),
      devices: knownDevices,
    });
    return rules;
  }

  el("rule-template").addEventListener("click", editor.template);

  el("save-rule").addEventListener("click", () => {
    // admin-only surface (the button lives in the hidden Advanced view; backend also rejects)
    if (isAdmin) void editor.save();
  });

  // Server-Sent Events: live state / globals patches + discovery deltas. The stream comes back by itself
  // after a drop or a server restart; `onOpen` re-syncs the full snapshot.
  if (canViewIoc || canViewAlarm) {
    keepEventStream(eventsUrl, {
      onOpen: () => {
        live.setConnected(true);
        if (canViewIoc) void live.refresh();
        void loadAutomations(); // re-sync the rule list on (re)connect
        alarmHandle?.onReconnect();
      },
      onLost: () => {
        live.setConnected(false);
      },
      onMessage: (raw) => {
        if (canViewIoc) live.handleMessage(raw);
        alarmHandle?.handleMessage(raw);
      },
    });
  }

  if (canViewIoc) {
    // Once a second, refresh the relative "last seen" times + the lingering glow.
    setInterval(() => {
      live.tick();
    }, 1000);

    // Re-fetch the snapshot every 45 s so time-based UI (the thermostat "not responding ⚠" badge, which
    // keys off last_seen vs the last command) re-evaluates with fresh data even when no SSE delta arrives.
    // refresh() is coalesced + skips while the operator is interacting, so it's cheap and non-disruptive.
    setInterval(() => {
      void live.refresh();
    }, 45_000);

    void live.refresh();
  }
  void loadAutomations();
  // Prime the whole-home exclusion set so the "Cały dom" blind average is accurate when first opened.
  // Admin-only to read; a non-admin keeps the empty set (the average widens to all blinds, the sweep
  // still honours the opt-outs server-side).
  if (isAdmin) {
    void fetchWholeHome().then((state) => {
      if (state !== null) {
        wholeHomeExcluded = state.excludedNodes;
        wholeHomeHandle?.syncBlindAverage();
      }
    });
  }
}

// Auth gate: probe /api/whoami. 401 (null) → show the login form (auth is on, not logged in). Otherwise
// boot the app; when a username is present (auth on), show the logged-in indicator + a logout button.
// `whoami` returns {user: null} when auth is OFF, so loopback/dev boots straight through with no login UI.
void (async () => {
  if (location.pathname.endsWith("/oauth/authorize")) {
    const request = takeMcpRequest();
    el("app").hidden = true;
    await initLocale(navigator.languages);
    mountMcpConsent(el("mcp-consent"), el("login"), request);
    return;
  }
  if (import.meta.env.DEV && new URLSearchParams(location.search).has("mock")) {
    (await import("./dev/mock")).installMock(); // frontend-only dev: render the app from fixtures, no backend
  }
  await initLocale(navigator.languages); // pick + apply the browser locale (sets <html lang>/dir) before any render
  applyStaticI18n(); // localise the static index.html headers / buttons (Advanced view) once
  const me = await whoami();
  if (me === null) {
    el("app").hidden = true;
    const box = el("login");
    box.hidden = false;
    renderLogin(box, () => {
      location.reload();
    });
    return;
  }
  if (me.user !== null && reconcileServerSettings(await fetchSettings())) {
    location.reload();
    return;
  }
  // Resolve capabilities before the first render. Auth-off (me.user === null) = loopback/dev
  // → full access. The server enforces these for real (#73); this only shapes what the UI offers.
  const authOff = me.user === null;
  currentUsername = me.user;
  isAdmin = authOff || me.role === "admin";
  canControl = authOff || me.role === "operator" || me.role === "admin";
  const discovered = await budgetApi.capabilities();
  canViewIoc = authOff || (discovered.ok
    ? discovered.data.installation_permissions.includes("ioc.view")
    : discovered.status === 404);
  if (!canViewIoc && !discovered.ok) {
    const message = document.createElement("p");
    message.className = "status err";
    message.setAttribute("role", "alert");
    message.textContent = t("rooms.accessLoadError");
    el("room-list").before(message);
  }
  roomIcons = canViewIoc ? ((await fetchRoomIcons()) ?? {}) : {};
  const canEditCalendar = authOff || (discovered.ok
    ? discovered.data.installation_permissions.includes("calendar.edit")
    : discovered.status === 404 && canControl);
  canManageUsers = authOff || (discovered.ok
    && discovered.data.installation_permissions.includes("system.manage_users"));
  // The alarm requires an authenticated account with alarm permissions.
  canViewAlarm = !authOff && discovered.ok && canShowAlarmUi(discovered.data.installation_permissions);
  canControlAlarm = !authOff && discovered.ok && canControlAlarmUi(discovered.data.installation_permissions);
  reportsPresence = !authOff && discovered.ok && discovered.data.installation_permissions.includes("presence.report");
  // Own ledger or a delegated one, read-only or editable (#413, #432); a server without delegated_budget keeps today's gate.
  canViewBudget = discovered.ok ? canOpenBudget(discovered.data) : discovered.status === 404;
  // Always render the user/settings chip; auth-off (me.user === null) shows a settings-only menu
  // (language + temperature scale, no logout — see renderUser).
  const onLogout = (): void => {
    location.reload();
  };
  const userOpts = {
    onLogout,
    // Editing shared room icons + whole-home "all" membership is admin-only (both write the shared
    // registry: POST /api/rooms/icons and POST /api/name) — the entries only show for admins.
    ...(isAdmin
      ? {
          onEditIcons: (): void => { triggerIconEdit(); },
          onConfigureWholeHome: (): void => {
            // Membership lives on its own endpoint (NOT on DeviceInfo — keeps the device snapshot
            // wire-stable for native clients), so fetch the current opt-outs before opening the panel.
            void (async () => {
              const state = await fetchWholeHome();
              wholeHomeExcluded = state?.excludedNodes ?? new Set(); // refresh the average's exclusion set
              wholeHomeHandle?.syncBlindAverage();
              openWholeHomeConfig({
                devices: latestDevices,
                excluded: state?.excludedNodes ?? new Set(),
                excludedEndpoints: state?.excludedEndpoints ?? new Map(),
                setExcluded: async (node, exclude, ep) => {
                  const ok = await setWholeHomeExclude(node, exclude, ep);
                  if (ok && ep === undefined) { // a whole-NODE opt-out toggle shifts the blind average
                    if (exclude) wholeHomeExcluded.add(node);
                    else wholeHomeExcluded.delete(node);
                    wholeHomeHandle?.syncBlindAverage();
                  }
                  return ok;
                },
              });
            })();
          },
        }
      : {}),
  };
  const authedUserOpts = {
    ...userOpts,
    saveSettings: async (settings: Parameters<typeof saveUserSettings>[0]): Promise<void> => {
      await saveUserSettings(settings);
    },
    changePassword: changeOwnPassword, // 🔑 in the ⚙ menu — verifies the current password server-side
    ...(me.user !== null && !canManageUsers ? {
      connectedAiApps: mountConnectedAiApps(el("mcp-own-apps") as HTMLDialogElement, me.user,
        discovered.ok ? assistantAccess(discovered.data) : null),
    } : {}),
  };
  renderUser(el("auth"), me.user, me.user !== null ? authedUserOpts : userOpts);
  startApp(canEditCalendar, onLogout);
})();
