import type { AdHocExecutionStatus, AdHocExecutorResult, DeploymentQueueItem, DeploymentWorkerHealth, Device, PolicyLookupResult, PolicySetting, ReachabilityFilter, RemediationTemplate, TemplateRequest, Ticket, TicketStatus } from "./types";

const realApiBase = import.meta.env.VITE_HCC_REAL_API_BASE || "/api/HCCFix";

function endpoint(path: string) {
  return `${realApiBase.replace(/\/$/, "")}/${path.replace(/^\//, "")}`;
}

export function resolveRealApiUrl(path: string) {
  if (!path || /^https?:\/\//i.test(path) || !path.startsWith("/api/")) return path;
  const baseOrigin = realApiBase.match(/^(https?:\/\/[^/]+)/i)?.[1];
  return baseOrigin ? `${baseOrigin}${path}` : path;
}

export function normalizeConfigSnapshotPath(path: string) {
  return path
    .replace(/^\/api\/hcc\/scan\/config-snapshots\//i, "/api/HCCFix/scan/config-snapshots/")
    .replace(/^\/api\/netcomply\/scan\/config-snapshots\//i, "/api/HCCFix/scan/config-snapshots/");
}

async function requestJson<T>(url: string, options: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, {
      ...options,
      credentials: options.credentials ?? "include",
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...options.headers,
      },
    });
  } catch (error) {
    const reason = error instanceof Error ? error.message : "Network request failed";
    throw new Error(`Could not reach the backend at ${url}. ${reason}`);
  }

  const responseText = await response.text();
  let payload: unknown = null;
  if (responseText) {
    try {
      payload = JSON.parse(responseText);
    } catch {
      if (!response.ok) throw new Error(`Backend returned HTTP ${response.status} with a non-JSON response.`);
      throw new Error(`Backend returned HTTP ${response.status}, but its response was not valid JSON.`);
    }
  }

  if (!response.ok) {
    const apiError = (payload as { error?: { message?: string; code?: string; errorId?: string; details?: { reason?: string; fields?: Record<string, string> } }; detail?: string } | null);
    const message = apiError?.error?.message || apiError?.detail || `Backend returned HTTP ${response.status}.`;
    const reference = apiError?.error?.errorId ? ` Reference: ${apiError.error.errorId}.` : "";
    const code = apiError?.error?.code ? ` (${apiError.error.code})` : "";
    const fieldDetails = apiError?.error?.details?.fields
      ? ` ${Object.values(apiError.error.details.fields).join(" ")}`
      : "";
    const reason = apiError?.error?.details?.reason ? ` Reason: ${apiError.error.details.reason}.` : "";
    throw new Error(`${message}${fieldDetails}${reason}${code}${reference}`);
  }
  if (payload === null) throw new Error(`Backend returned HTTP ${response.status} with an empty response.`);
  return payload as T;
}

async function requestFormJson<T>(url: string, body: FormData): Promise<T> {
  const response = await fetch(url, {
    method: "POST",
    headers: { Accept: "application/json" },
    body,
  });
  if (!response.ok) throw new Error(`Real API returned ${response.status} for ${url}`);
  return response.json() as Promise<T>;
}

export async function loadRealDevices(reachability?: ReachabilityFilter): Promise<Device[]> {
  const query = reachability ? `?reachability=${encodeURIComponent(reachability)}` : "";
  const payload = await requestJson<Device[] | { devices?: Device[] }>(`${endpoint("scan/devices/")}${query}`);
  if (Array.isArray(payload)) return payload as Device[];
  if (Array.isArray(payload.devices)) return payload.devices as Device[];
  return [];
}

export async function runRealScanImport(): Promise<{ scan?: unknown }> {
  return requestJson<{ scan?: unknown }>(endpoint("scan/import/"), { method: "POST" });
}

export async function executeRealAdHocCommands(device: string, crNumber: string, commands: string[]): Promise<AdHocExecutorResult> {
  return requestJson<AdHocExecutorResult>(endpoint("ad-hoc-executor/"), {
    method: "POST",
    body: JSON.stringify({ device, crNumber, commands }),
  });
}

export async function loadRealAdHocExecutionStatus(ticketId: string): Promise<AdHocExecutionStatus> {
  return requestJson<AdHocExecutionStatus>(`${endpoint("ad-hoc-executor/")}?ticketId=${encodeURIComponent(ticketId)}`);
}

export async function loadRealPolicySettings(): Promise<PolicySetting[]> {
  const payload = await requestJson<PolicySetting[] | { policySettings?: PolicySetting[] }>(endpoint("policy-settings/"));
  if (Array.isArray(payload)) return payload;
  return payload.policySettings ?? [];
}

export async function lookupRealPolicySetting(settingNumber: string): Promise<PolicyLookupResult> {
  const payload = await requestJson<{ lookup: PolicyLookupResult }>(`${endpoint("policy-settings/")}?lookup=${encodeURIComponent(settingNumber)}`);
  return payload.lookup;
}

export async function saveRealPolicySettings(policySettings: PolicySetting[]): Promise<PolicySetting[]> {
  const payload = await requestJson<{ policySettings?: PolicySetting[] }>(endpoint("policy-settings/"), {
    method: "PUT",
    body: JSON.stringify({ policySettings }),
  });
  return payload.policySettings ?? policySettings;
}

export async function onboardRealPolicySettings(policySettings: PolicySetting[]): Promise<PolicySetting[]> {
  const payload = await requestJson<{ policySettings?: PolicySetting[] }>(endpoint("policy-settings/"), {
    method: "POST",
    body: JSON.stringify({ policySettings }),
  });
  return payload.policySettings ?? policySettings;
}

export async function deleteRealPolicySettings(policySettingIds: string[]): Promise<PolicySetting[]> {
  const payload = await requestJson<{ policySettings?: PolicySetting[] }>(endpoint("policy-settings/"), {
    method: "DELETE",
    body: JSON.stringify({ ids: policySettingIds }),
  });
  return payload.policySettings ?? [];
}

export async function extractRealPolicySettingsFromDocument(document: File): Promise<PolicySetting[]> {
  const body = new FormData();
  body.append("document", document);
  const payload = await requestFormJson<{ policySettings?: PolicySetting[] }>(endpoint("policy-settings/extract-document/"), body);
  return payload.policySettings ?? [];
}

export async function loadRealTemplates(): Promise<RemediationTemplate[]> {
  const payload = await requestJson<RemediationTemplate[] | { templates?: RemediationTemplate[] }>(endpoint("templates/"));
  if (Array.isArray(payload)) return payload;
  return payload.templates ?? [];
}

export async function saveRealTemplates(templates: RemediationTemplate[]): Promise<RemediationTemplate[]> {
  const payload = await requestJson<{ templates?: RemediationTemplate[] }>(endpoint("templates/"), {
    method: "PUT",
    body: JSON.stringify({ templates }),
  });
  return payload.templates ?? templates;
}

export async function loadRealTemplateRequests(): Promise<TemplateRequest[]> {
  const payload = await requestJson<TemplateRequest[] | { templateRequests?: TemplateRequest[] }>(endpoint("template-requests/"));
  if (Array.isArray(payload)) return payload;
  return payload.templateRequests ?? [];
}

export async function saveRealTemplateRequests(templateRequests: TemplateRequest[]): Promise<TemplateRequest[]> {
  const payload = await requestJson<{ templateRequests?: TemplateRequest[] }>(endpoint("template-requests/"), {
    method: "PUT",
    body: JSON.stringify({ templateRequests }),
  });
  return payload.templateRequests ?? templateRequests;
}

export async function loadRealTickets(): Promise<Ticket[]> {
  const payload = await requestJson<Ticket[] | { tickets?: Ticket[] }>(endpoint("tickets/"));
  if (Array.isArray(payload)) return payload;
  return payload.tickets ?? [];
}

export async function saveRealTickets(tickets: Ticket[]): Promise<Ticket[]> {
  const payload = await requestJson<{ tickets?: Ticket[] }>(endpoint("tickets/"), {
    method: "PUT",
    body: JSON.stringify({ tickets }),
  });
  return payload.tickets ?? tickets;
}

export async function saveRealTicket(ticket: Ticket): Promise<Ticket> {
  const payload = await requestJson<{ success?: boolean; ticket?: Ticket }>(endpoint("tickets/"), {
    method: "POST",
    body: JSON.stringify(ticket),
  });
  if (!payload.ticket?.id) throw new Error("Backend did not return the created ticket or its generated ID.");
  return payload.ticket;
}

export async function updateRealTicketStatus(ticketId: string, status: TicketStatus): Promise<Ticket> {
  const payload = await requestJson<{ ticket?: Ticket }>(endpoint("tickets/"), {
    method: "PATCH",
    body: JSON.stringify({ ticketId, status }),
  });
  if (!payload.ticket) throw new Error("Backend did not return an updated request.");
  return payload.ticket;
}

export async function loadRealDeploymentQueue(): Promise<DeploymentQueueItem[]> {
  const payload = await requestJson<DeploymentQueueItem[] | { queue?: DeploymentQueueItem[] }>(endpoint("deployment-queue/"));
  if (Array.isArray(payload)) return payload;
  return payload.queue ?? [];
}

export async function loadRealDeploymentQueueState(): Promise<{ queue: DeploymentQueueItem[]; workerHealth: DeploymentWorkerHealth[] }> {
  const payload = await requestJson<DeploymentQueueItem[] | { queue?: DeploymentQueueItem[]; workerHealth?: DeploymentWorkerHealth[] }>(endpoint("deployment-queue/"));
  if (Array.isArray(payload)) return { queue: payload, workerHealth: [] };
  return { queue: payload.queue ?? [], workerHealth: payload.workerHealth ?? [] };
}

export async function enqueueRealDeployment(ticketId: string, crTicket: string): Promise<DeploymentQueueItem> {
  const payload = await requestJson<{ queueItem?: DeploymentQueueItem }>(endpoint("deployment-queue/"), {
    method: "POST",
    body: JSON.stringify({ ticketId, crTicket }),
  });
  if (!payload.queueItem) throw new Error("Backend did not return a queued deployment item.");
  return payload.queueItem;
}

export async function enqueueRealRollback(ticketId: string, crTicket: string, target?: { deviceId: string; hostname: string; policyId: string }): Promise<DeploymentQueueItem> {
  const payload = await requestJson<{ queueItem?: DeploymentQueueItem }>(endpoint("deployment-queue/rollback/"), {
    method: "POST",
    body: JSON.stringify({ ticketId, crTicket, ...target }),
  });
  if (!payload.queueItem) throw new Error("Backend did not return a queued rollback item.");
  return payload.queueItem;
}

export async function abortRealDeployment(ticketId: string): Promise<DeploymentQueueItem | undefined> {
  const payload = await requestJson<{ queueItem?: DeploymentQueueItem }>(endpoint("deployment-queue/"), {
    method: "PATCH",
    body: JSON.stringify({ ticketId }),
  });
  return payload.queueItem;
}
