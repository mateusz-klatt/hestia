import { apiUrl } from "./client";
import type { components } from "./openapi";

type Schemas = components["schemas"];
export type McpClient = Schemas["McpClient"];
export type McpClientCreateRequest = Schemas["McpClientCreateRequest"];
export type McpClientCreated = Schemas["McpClientCreated"];
export type McpGrant = Schemas["McpGrant"];

export type McpResult<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; error?: string };

async function request<T>(path: string, init?: RequestInit): Promise<McpResult<T>> {
  try {
    const response = await fetch(apiUrl(`mcp-oauth/${path}`), init);
    if (!response.ok) {
      const body = await response.json().catch(() => null) as { error?: string } | null;
      return { ok: false, status: response.status, ...(body?.error ? { error: body.error } : {}) };
    }
    return { ok: true, data: (await response.json()) as T };
  } catch {
    return { ok: false, status: 0 };
  }
}

function post<T>(path: string, body: object, headers: Record<string, string> = {}): Promise<McpResult<T>> {
  return request(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
}

export const mcpApi = {
  consent: (id: string) => request<Schemas["McpConsentRequestView"]>("consent", {
    headers: { "X-Hestia-MCP-Request": id },
  }),
  decide: (id: string, decision: "approve" | "deny") => post<Schemas["McpConsentDecision"]>(
    `consent/${decision}`, { request: id } satisfies Schemas["McpConsentDecisionRequest"],
  ),
  clients: () => request<Schemas["McpClients"]>("clients", {
    headers: { "X-Hestia-Contract-Version": "0.117.0" }, // for the owner of a client
  }),
  createClient: (body: McpClientCreateRequest) => post<McpClientCreated>("clients", body, {
    // 0.134.0 for allow_devices_with_budget; allow_devices 0.125.0, allow_automations 0.112.0, allow_receipts 0.97.0
    "X-Hestia-Contract-Version": "0.134.0",
  }),
  revokeClient: (id: string) => post<Schemas["OkResult"]>(
    "clients/revoke", { client_id: id } satisfies Schemas["McpClientRevokeRequest"],
  ),
  grants: () => request<Schemas["McpGrants"]>("grants"),
  revokeGrant: (id: string) => post<Schemas["OkResult"]>(
    "grants/revoke", { grant_id: id } satisfies Schemas["McpGrantRevokeRequest"],
  ),
};
