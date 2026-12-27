import { afterEach, describe, expect, it, vi } from "vitest";

import { AlarmAccessError } from "../alarm";
import {
  ackAlarmEvent,
  addUser,
  apiBase,
  changeOwnPassword,
  deleteRule,
  eventsUrl,
  fetchAlarmDevices,
  fetchAlarmEvents,
  fetchAlarmSettings,
  fetchAlarmStatus,
  fetchAudit,
  fetchAutomations,
  fetchDbStats,
  fetchDiscovery,
  fetchRoomIcons,
  fetchSettings,
  fetchUserGrants,
  fetchUsers,
  leaveAlarmMemberOut,
  login,
  logout,
  postIr,
  postName,
  postRule,
  postScene,
  resetUserPassword,
  saveAlarmSettings,
  saveRoomIcon,
  saveSettings,
  saveUserGrants,
  setAlarmMode,
  setUserDisabled,
  setUserRole,
  unenrollAlarmDevice,
  whoami,
} from "./client";

describe("apiBase", () => {
  it("resolves the API root from a bare host root", () => {
    expect(apiBase("http://host:8927/").href).toBe("http://host:8927/api/");
  });
  it("resolves the API root from a dedicated subdomain root", () => {
    expect(apiBase("http://hestia.klatt.ie/").href).toBe("http://hestia.klatt.ie/api/");
  });
  it("preserves a reverse-proxy subpath at the root", () => {
    expect(apiBase("https://host/hestia/").href).toBe("https://host/hestia/api/");
  });
  it("resolves one level above the legacy /ui/ mount", () => {
    expect(apiBase("http://host:8927/ui/").href).toBe("http://host:8927/api/");
  });
  it("preserves a reverse-proxy subpath at the legacy /ui/ mount", () => {
    expect(apiBase("https://host/hestia/ui/").href).toBe("https://host/hestia/api/");
  });
  it("ignores a trailing index.html filename", () => {
    expect(apiBase("https://host/hestia/index.html").href).toBe("https://host/hestia/api/");
  });
});

describe("fetchDiscovery", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns the parsed payload on a 2xx response and sends the 0.137.0 contract header", async () => {
    const calls: (RequestInit | undefined)[] = [];
    vi.stubGlobal("fetch", (_url: URL, init?: RequestInit) => {
      calls.push(init);
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ devices: {} }) });
    });
    expect(await fetchDiscovery()).toEqual({ devices: {} });
    expect(new Headers(calls[0]?.headers).get("X-Hestia-Contract-Version")).toBe("0.137.0");
  });

  it("retries once without the contract header when an older server rejects it with 400", async () => {
    const calls: (RequestInit | undefined)[] = [];
    vi.stubGlobal("fetch", (_url: URL, init?: RequestInit) => {
      calls.push(init);
      if (calls.length === 1) {
        return Promise.resolve({
          ok: false,
          status: 400,
          json: () => Promise.resolve({ ok: false, error: "contract_version_invalid" }),
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ devices: {} }),
      });
    });
    expect(await fetchDiscovery()).toEqual({ devices: {} });
    expect(calls).toHaveLength(2);
    expect(new Headers(calls[0]?.headers).get("X-Hestia-Contract-Version")).toBe("0.137.0");
    expect(calls[1]).toBeUndefined();
  });

  it("does not retry on a 400 with a different error", async () => {
    const calls: (RequestInit | undefined)[] = [];
    vi.stubGlobal("fetch", (_url: URL, init?: RequestInit) => {
      calls.push(init);
      return Promise.resolve({
        ok: false,
        status: 400,
        json: () => Promise.resolve({ ok: false, error: "other" }),
      });
    });
    expect(await fetchDiscovery()).toBeNull();
    expect(calls).toHaveLength(1);
  });

  it("appends contract_version=0.90.0 on eventsUrl()", () => {
    const target = eventsUrl();
    expect(target.pathname.endsWith("/api/events")).toBe(true);
    expect(target.searchParams.get("contract_version")).toBe("0.90.0");
  });

  it("returns null on a non-2xx response", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: false, json: () => Promise.resolve({}) }),
    );
    expect(await fetchDiscovery()).toBeNull();
  });

  it("returns null when fetch rejects (offline / network error)", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchDiscovery()).toBeNull();
  });

  it("returns null when the response body is not valid JSON", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.reject(new Error("bad json")) }),
    );
    expect(await fetchDiscovery()).toBeNull();
  });
});

describe("postName", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns ok + status + body on a 2xx response", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("") }),
    );
    expect(await postName({ node: 7, name: "x" })).toEqual({ ok: true, status: 200, body: "" });
  });

  it("returns the error body verbatim on a non-2xx response", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: false, status: 400, text: () => Promise.resolve("invalid name") }),
    );
    expect(await postName({ node: 7 })).toEqual({ ok: false, status: 400, body: "invalid name" });
  });

  it("maps a rejected fetch to {ok:false, status:0} without throwing", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    await expect(postName({ node: 7 })).resolves.toEqual({ ok: false, status: 0, body: "error" });
  });
});

describe("postIr", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns ok on a 2xx {ok:true}", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true }) }),
    );
    expect(await postIr("/ext/infrared/klima.ir", "off")).toEqual({ ok: true });
  });

  it("returns the error on a failed transmit", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({
        ok: false,
        status: 503,
        json: () => Promise.resolve({ ok: false, error: "flipper IR is disabled" }),
      }),
    );
    expect(await postIr("/x.ir", "off")).toEqual({ ok: false, error: "flipper IR is disabled" });
  });

  it("maps a rejected fetch to {ok:false} without throwing (never-rejects contract)", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    await expect(postIr("/x.ir", "off")).resolves.toEqual({ ok: false, error: "error" });
  });

  it("maps a non-JSON body to an error-<status> result", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: false, status: 503, json: () => Promise.reject(new Error("bad json")) }),
    );
    await expect(postIr("/x.ir", "off")).resolves.toEqual({ ok: false, error: "error 503" });
  });
});

describe("fetchAutomations", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns the rule list on 2xx", async () => {
    const fetched = vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({ automations: [{ id: "r1" }] }) });
    vi.stubGlobal("fetch", fetched);
    expect(await fetchAutomations()).toEqual([{ id: "r1" }]);
    expect(fetched).toHaveBeenCalledWith(expect.anything(), { headers: { "X-Hestia-Contract-Version": "0.123.0" } });
  });

  it("returns [] when the list key is absent", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }));
    expect(await fetchAutomations()).toEqual([]);
  });

  it("returns null on a non-2xx or a rejected fetch", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await fetchAutomations()).toBeNull();
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchAutomations()).toBeNull();
  });
});

describe("fetchAudit", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns the event list on 2xx", async () => {
    const event = {
      id: 1,
      ts: 1_800_000_000,
      actor: "system",
      action: "boot",
      target: null,
      detail: null,
      result: "ok",
    };
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(new Response(JSON.stringify({ events: [event] }))));
    vi.stubGlobal("fetch", fetchMock);
    expect(await fetchAudit()).toEqual([event]);
    expect(fetchMock.mock.calls[0]?.[1]?.headers).toEqual({ "X-Hestia-Contract-Version": "0.107.0" });
  });

  it("returns [] when the events key is absent", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }));
    expect(await fetchAudit()).toEqual([]);
  });

  it("returns null on a non-2xx response", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await fetchAudit()).toBeNull();
  });

  it("returns null when fetch rejects", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchAudit()).toBeNull();
  });
});

describe("fetchDbStats", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns the parsed stats on 2xx", async () => {
    const stats = { file_bytes: 1536, tables: { nodes: 22, automations: 2 } };
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve(stats) }));
    expect(await fetchDbStats()).toEqual(stats);
  });

  it("returns null on a non-2xx response", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await fetchDbStats()).toBeNull();
  });

  it("returns null when fetch rejects or JSON parsing fails", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchDbStats()).toBeNull();

    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.reject(new Error("bad json")) }),
    );
    expect(await fetchDbStats()).toBeNull();
  });
});

describe("fetchSettings / saveSettings", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("fetchSettings returns the parsed settings on 2xx", async () => {
    const settings = { locale: "pl", temp_scale: "F", theme: null };
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve(settings) }));
    expect(await fetchSettings()).toEqual(settings);
  });

  it("fetchSettings returns null on non-2xx, rejected fetch, or bad JSON", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await fetchSettings()).toBeNull();

    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchSettings()).toBeNull();

    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.reject(new Error("bad json")) }),
    );
    expect(await fetchSettings()).toBeNull();
  });

  it("saveSettings POSTs JSON and returns response.ok", async () => {
    const seen: { url: string; init: RequestInit }[] = [];
    vi.stubGlobal("fetch", (url: URL, init: RequestInit) => {
      seen.push({ url: url.href, init });
      return Promise.resolve({ ok: true });
    });

    expect(await saveSettings({ locale: "pl" })).toBe(true);
    expect(seen[0]?.url).toContain("/api/settings");
    expect(seen[0]?.init.method).toBe("POST");
    expect(seen[0]?.init.headers).toEqual({ "Content-Type": "application/json" });
    expect(seen[0]?.init.body).toBe(JSON.stringify({ locale: "pl" }));
  });

  it("saveSettings returns false on non-2xx or rejected fetch", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false }));
    expect(await saveSettings({ temp_scale: "K" })).toBe(false);

    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await saveSettings({ temp_scale: "K" })).toBe(false);
  });
});

describe("fetchRoomIcons / saveRoomIcon", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("fetchRoomIcons returns the parsed map on 2xx", async () => {
    const icons = { Salon: "🛋️", "": "🚪" };
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve(icons) }));
    expect(await fetchRoomIcons()).toEqual(icons);
  });

  it("fetchRoomIcons returns null on non-2xx, rejected fetch, or bad JSON", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await fetchRoomIcons()).toBeNull();

    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchRoomIcons()).toBeNull();

    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.reject(new Error("bad json")) }),
    );
    expect(await fetchRoomIcons()).toBeNull();
  });

  it("saveRoomIcon POSTs JSON and returns response.ok", async () => {
    const seen: { url: string; init: RequestInit }[] = [];
    vi.stubGlobal("fetch", (url: URL, init: RequestInit) => {
      seen.push({ url: url.href, init });
      return Promise.resolve({ ok: true });
    });

    expect(await saveRoomIcon("Salon", "🛋️")).toBe(true);
    expect(seen[0]?.url).toContain("/api/rooms/icons");
    expect(seen[0]?.init.method).toBe("POST");
    expect(seen[0]?.init.headers).toEqual({ "Content-Type": "application/json" });
    expect(seen[0]?.init.body).toBe(JSON.stringify({ room: "Salon", icon: "🛋️" }));
  });

  it("saveRoomIcon returns false on non-2xx or rejected fetch", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false }));
    expect(await saveRoomIcon("", "")).toBe(false);

    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await saveRoomIcon("", "")).toBe(false);
  });
});

describe("postScene", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("POSTs the scene op and returns the parsed result on 2xx", async () => {
    const seen: { url: string; init: RequestInit }[] = [];
    const result = { ok: true, sent: 3, total: 4 };
    vi.stubGlobal("fetch", (url: URL, init: RequestInit) => {
      seen.push({ url: url.href, init });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(result) });
    });

    expect(await postScene("lights_off")).toEqual(result);
    expect(seen[0]?.url).toContain("/api/scene");
    expect(seen[0]?.init.method).toBe("POST");
    expect(seen[0]?.init.headers).toEqual({ "Content-Type": "application/json" });
    expect(seen[0]?.init.body).toBe(JSON.stringify({ op: "lights_off" }));
  });

  it("returns null on a non-2xx response, rejected fetch, or bad JSON", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await postScene("lights_on")).toBeNull();

    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await postScene("blinds_up")).toBeNull();

    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.reject(new Error("bad json")) }),
    );
    expect(await postScene("blinds_down")).toBeNull();
  });
});

describe("postRule / deleteRule", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("postRule returns ok + the parsed body on success", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, id: "r1" }) }),
    );
    expect(await postRule({ id: "r1" })).toEqual({ ok: true, status: 200, body: { ok: true, id: "r1" } });
  });

  it("postRule surfaces the parsed error body on failure", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({ ok: false, error: "bad" }) }),
    );
    expect(await postRule({})).toEqual({ ok: false, status: 400, body: { ok: false, error: "bad" } });
  });

  it("postRule tolerates an empty / non-JSON body (body: null)", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: false, status: 503, json: () => Promise.reject(new Error("empty")) }),
    );
    expect(await postRule({})).toEqual({ ok: false, status: 503, body: null });
  });

  it("deleteRule POSTs the id, and the version if it is known", async () => {
    const seen: { body: unknown; headers: unknown }[] = [];
    vi.stubGlobal("fetch", (_url: unknown, init: { body?: unknown; headers?: unknown } = {}) => {
      seen.push({ body: init.body, headers: init.headers });
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true }) });
    });
    const res = await deleteRule("r1");
    expect(res.ok).toBe(true);
    expect(seen[0]?.body).toBe(JSON.stringify({ id: "r1" }));
    await deleteRule("r1", "v1");
    expect(seen[1]?.body).toBe(JSON.stringify({ id: "r1", expected_version: "v1" }));
    expect(seen[1]?.headers).toEqual({ "Content-Type": "application/json", "X-Hestia-Contract-Version": "0.123.0" });
  });
});

describe("whoami", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns the {user, role} payload on 200 (auth on)", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.resolve({ user: "tata", role: "admin" }) }),
    );
    expect(await whoami()).toEqual({ user: "tata", role: "admin" });
  });

  it("returns {user:null, role:null} on 200 when auth is off", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: true, json: () => Promise.resolve({ user: null, role: null }) }),
    );
    expect(await whoami()).toEqual({ user: null, role: null });
  });

  it("returns null on 401 (not logged in)", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await whoami()).toBeNull();
  });

  it("returns null when fetch rejects", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await whoami()).toBeNull();
  });
});

describe("login", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns true on a 2xx response and sends the credentials", async () => {
    const seen: { url: string; body: unknown }[] = [];
    vi.stubGlobal("fetch", (url: URL, init: RequestInit) => {
      seen.push({ url: url.href, body: init.body });
      return Promise.resolve({ ok: true });
    });
    expect(await login("tata", "s3cret")).toBe(true);
    expect(seen[0]?.url).toContain("/api/login");
    expect(seen[0]?.body).toBe(JSON.stringify({ user: "tata", password: "s3cret" }));
  });

  it("returns false on a non-2xx response", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false }));
    expect(await login("tata", "nope")).toBe(false);
  });

  it("returns false when fetch rejects", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await login("tata", "x")).toBe(false);
  });
});

describe("logout", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("POSTs /api/logout", async () => {
    const seen: string[] = [];
    vi.stubGlobal("fetch", (url: URL) => {
      seen.push(url.href);
      return Promise.resolve({ ok: true });
    });
    await expect(logout()).resolves.toBe(true);
    expect(seen[0]).toContain("/api/logout");
  });

  it("reports a 503 logout_unavailable as not logged out", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve(new Response(
      JSON.stringify({ ok: false, error: "logout_unavailable" }), { status: 503 },
    )));
    await expect(logout()).resolves.toBe(false);
  });

  it("reports a rejected fetch as not logged out (never rejects)", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    await expect(logout()).resolves.toBe(false);
  });
});

describe("user management (#PR-D)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("changeOwnPassword POSTs {current,new} and maps the outcome", async () => {
    const seen: { url: string; init: RequestInit }[] = [];
    vi.stubGlobal("fetch", (url: URL, init: RequestInit) => {
      seen.push({ url: url.href, init });
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
    expect(await changeOwnPassword("old", "new12345")).toEqual({ ok: true, error: null });
    expect(seen[0]?.url).toContain("/api/me/password");
    expect(seen[0]?.init.method).toBe("POST");
    expect(seen[0]?.init.body).toBe(JSON.stringify({ current: "old", new: "new12345" }));
  });

  it("surfaces the server error string on a non-2xx mutation", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve({ ok: false, json: () => Promise.resolve({ error: "current password is incorrect" }) }));
    expect(await changeOwnPassword("bad", "new12345")).toEqual({ ok: false, error: "current password is incorrect" });
  });

  it("returns a null error when the failure body is not JSON, and on a rejected fetch", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.reject(new Error("non-json")) }));
    expect(await addUser("kid", "kidpassword", "viewer")).toEqual({ ok: false, error: null });
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await addUser("kid", "kidpassword", "viewer")).toEqual({ ok: false, error: null });
  });

  it("fetchUsers returns the array, or null on non-2xx / non-array / reject", async () => {
    const list = [{ username: "a", role: "admin", disabled: false }];
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve({ users: list }) }));
    expect(await fetchUsers()).toEqual(list);
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: true, json: () => Promise.resolve({ users: "nope" }) }));
    expect(await fetchUsers()).toBeNull();
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) }));
    expect(await fetchUsers()).toBeNull();
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchUsers()).toBeNull();
  });

  it("fetchUserGrants returns the catalog or null on HTTP/network failure", async () => {
    const grants = { username: "kid", catalog: [], direct: [], effective: [] };
    vi.stubGlobal("fetch", (url: URL) => {
      expect(url.href).toContain("/api/users/grants?username=kid%20%C5%81");
      return Promise.resolve({ ok: true, json: () => Promise.resolve(grants) });
    });
    expect(await fetchUserGrants("kid Ł")).toEqual(grants);
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false }));
    expect(await fetchUserGrants("kid")).toBeNull();
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await fetchUserGrants("kid")).toBeNull();
  });

  it("the admin mutations hit the right path with the right body", async () => {
    const calls: { url: string; body: unknown }[] = [];
    vi.stubGlobal("fetch", (url: URL, init: RequestInit) => {
      calls.push({ url: url.href, body: init.body });
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
    await addUser("kid", "kidpassword", "operator");
    await setUserRole("kid", "admin");
    await setUserDisabled("kid", true);
    await resetUserPassword("kid", "new12345");
    await saveUserGrants("kid", [{ permission_id: "ioc.view", target_owner: null }]);
    expect(calls.map((c) => c.url.replace(/^.*\/api\//, "api/"))).toEqual([
      "api/users", "api/users/role", "api/users/disabled", "api/users/reset-password", "api/users/grants",
    ]);
    expect(calls[0]?.body).toBe(JSON.stringify({ username: "kid", password: "kidpassword", role: "operator" }));
    expect(calls[1]?.body).toBe(JSON.stringify({ username: "kid", role: "admin" }));
    expect(calls[2]?.body).toBe(JSON.stringify({ username: "kid", disabled: true }));
    expect(calls[3]?.body).toBe(JSON.stringify({ username: "kid", new: "new12345" }));
    expect(calls[4]?.body).toBe(JSON.stringify({
      username: "kid", grants: [{ permission_id: "ioc.view", target_owner: null }],
    }));
  });
});

describe("alarm API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("negotiates the contract version for each alarm endpoint", async () => {
    const calls: { url: string; method: string | undefined; version: string | null; body: unknown }[] = [];
    vi.stubGlobal("fetch", (url: URL, init?: RequestInit) => {
      calls.push({
        url: url.href,
        method: init?.method,
        version: new Headers(init?.headers).get("X-Hestia-Contract-Version"),
        body: init?.body,
      });
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          ok: true, mode: "auto", effective_armed: false, household: "occupied",
          mode_set_by: null, mode_set_at: 0, members: [], last_event: null,
          events: [], next_cursor: null,
          entry_delay_s: 30, quiet_hours: { start: "23:00", end: "06:00" },
          presence_stale_s: 86400, enabled_sensors: [],
          event: { id: "e1", node: 1, kind: "door", occurred_at: 1, state: "fired", acked_by: "owner", acked_at: 1 },
        }),
      });
    });
    expect(await fetchAlarmStatus()).not.toBeNull();
    expect(await setAlarmMode("armed")).not.toBeNull();
    expect(await fetchAlarmSettings()).not.toBeNull();
    expect(await saveAlarmSettings({ entry_delay_s: 15 })).not.toBeNull();
    expect(await fetchAlarmEvents(2, "1.5:abc")).not.toBeNull();
    expect(await ackAlarmEvent("e1")).not.toBeNull();
    expect(await fetchAlarmDevices()).not.toBeNull();
    expect(await unenrollAlarmDevice("test-phone")).not.toBeNull();
    expect(await leaveAlarmMemberOut("partner", true)).not.toBeNull();
    expect(calls.map((call) => call.version)).toEqual([
      "0.104.0", "0.90.0", "0.94.0", "0.94.0", "0.103.0", "0.90.0", "0.128.0", "0.94.0", "0.104.0",
    ]);
    expect(calls[4]?.url).toContain("limit=2");
    expect(calls[4]?.url).toContain("cursor=1.5");
    expect(calls[1]?.method).toBe("PUT");
    expect(calls[5]?.body).toBe(JSON.stringify({ id: "e1" }));
    expect(calls[6]?.url).toMatch(/\/alarm\/devices$/);
    expect(calls[7]).toMatchObject({ method: "POST", body: JSON.stringify({ device_id: "test-phone" }) });
    expect(calls[7]?.url).toMatch(/\/alarm\/devices\/unenroll$/);
    expect(calls[8]).toMatchObject({ method: "POST", body: JSON.stringify({ username: "partner", left_out: true }) });
    expect(calls[8]?.url).toMatch(/\/alarm\/members\/leave-out$/);
  });

  it("returns null when an alarm request fails", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, status: 500 }));
    expect(await fetchAlarmStatus()).toBeNull();
    vi.stubGlobal("fetch", () => Promise.reject(new Error("offline")));
    expect(await ackAlarmEvent("e1")).toBeNull();
  });

  it("throws AlarmAccessError on read denial and returns null for a rejected write", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, status: 401 }));
    await expect(fetchAlarmStatus()).rejects.toBeInstanceOf(AlarmAccessError);
    vi.stubGlobal("fetch", () => Promise.resolve({ ok: false, status: 403 }));
    await expect(fetchAlarmStatus()).rejects.toBeInstanceOf(AlarmAccessError);
    await expect(ackAlarmEvent("e1")).resolves.toBeNull();
  });
});
