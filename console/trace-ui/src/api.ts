import type {
  Artifact,
  RunEvent,
  RunView,
  ReasoningEffort,
  SessionSummary,
  SessionView,
  ModelOption,
  TraceList,
  TraceView,
} from "./types";

export interface Account {
  tenantId: string;
  userId: string;
}

function identityHeaders(account: Account) {
  return { "X-Tenant-Id": account.tenantId, "X-User-Id": account.userId };
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request(path: string, account: Account, signal?: AbortSignal) {
  const response = await fetch(`/api/v1${path}`, {
    headers: identityHeaders(account),
    signal,
  });
  if (!response.ok) {
    const message =
      response.status === 404
        ? "未找到记录，或当前租户无权访问。"
        : response.status === 503
          ? "API 暂不可用。请检查服务状态及身份适配器配置。"
          : response.status === 422
            ? "查询参数无效，请检查时间范围或重置筛选。"
            : response.status === 409
              ? "当前模型不可用，请重新选择模型。"
            : `请求失败（HTTP ${response.status}），请检查 API 服务。`;
    throw new ApiError(response.status, message);
  }
  return response;
}

async function jsonRequest(
  path: string,
  account: Account,
  init: RequestInit = {},
  signal?: AbortSignal,
) {
  const response = await fetch(`/api/v1${path}`, {
    ...init,
    headers: {
      "content-type": "application/json",
      ...identityHeaders(account),
      ...(init.headers || {}),
    },
    signal,
  });
  if (!response.ok) {
    const message =
      response.status === 404
        ? "未找到记录，或当前租户无权访问。"
        : response.status === 422
          ? "请求参数无效，请检查输入。"
            : response.status === 409
              ? "当前模型不可用，请重新选择模型。"
          : `请求失败（HTTP ${response.status}），请检查 API 服务。`;
    throw new ApiError(response.status, message);
  }
  return response;
}

export interface CurrentIdentity {
  tenant_id: string;
  user_id: string;
  auth_source: string;
  is_authenticated: boolean;
  scopes: string[];
  data_query: { enabled: boolean; authorized_game_ids: string[] };
}

export async function getIdentity(account: Account, signal?: AbortSignal): Promise<CurrentIdentity> {
  return (await request("/me", account, signal)).json();
}

export async function getRuns(
  params: URLSearchParams,
  account: Account,
  signal: AbortSignal,
): Promise<{ items: RunView[] }> {
  const query = new URLSearchParams();
  for (const key of ["q", "status"]) {
    if (params.get(key)) query.set(key, params.get(key)!);
  }
  query.set("limit", "50");
  return (await request(`/runs?${query}`, account, signal)).json();
}

export async function getRun(
  runId: string,
  account: Account,
  signal?: AbortSignal,
): Promise<RunView> {
  return (
    await request(`/runs/${encodeURIComponent(runId)}`, account, signal)
  ).json();
}

export async function createRun(
  account: Account,
  body: {
    input: string;
    constraints?: Record<string, string>;
    requested_role?: string;
    idempotency_key?: string;
    session_id?: string;
    message?: string;
    model_profile?: string;
    reasoning_effort?: ReasoningEffort;
  },
): Promise<{
  run_id: string;
  session_id: string;
  status: string;
  model_profile: string | null;
  reasoning_effort: ReasoningEffort | null;
}> {
  return (
    await jsonRequest(`/runs`, account, {
      method: "POST",
      body: JSON.stringify(body),
    })
  ).json();
}

export async function getModels(
  account: Account,
  signal?: AbortSignal,
): Promise<{ items: ModelOption[]; offline_mode: boolean }> {
  return (await request("/models", account, signal)).json();
}

export async function getSessions(
  account: Account,
  signal?: AbortSignal,
): Promise<{ items: SessionSummary[] }> {
  return (await request("/sessions?limit=100", account, signal)).json();
}

export async function getSession(
  account: Account,
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionView> {
  return (
    await request(`/sessions/${encodeURIComponent(sessionId)}`, account, signal)
  ).json();
}

export async function cancelRun(account: Account, runId: string) {
  return (
    await jsonRequest(`/runs/${encodeURIComponent(runId)}/cancel`, account, {
      method: "POST",
    })
  ).json();
}

export async function resumeRun(account: Account, runId: string) {
  return (
    await jsonRequest(`/runs/${encodeURIComponent(runId)}/resume`, account, {
      method: "POST",
    })
  ).json();
}

export async function addRunInput(
  account: Account,
  runId: string,
  input: string,
) {
  return (
    await jsonRequest(`/runs/${encodeURIComponent(runId)}/input`, account, {
      method: "POST",
      body: JSON.stringify({ input }),
    })
  ).json();
}

export async function getArtifacts(
  account: Account,
  runId: string,
  signal?: AbortSignal,
): Promise<{ artifacts: Artifact[] }> {
  return (
    await request(`/runs/${encodeURIComponent(runId)}/artifacts`, account, signal)
  ).json();
}

export async function downloadArtifact(
  account: Account,
  runId: string,
  artifactId: string,
  name: string,
) {
  const response = await request(
    `/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}/download`,
    account,
  );
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = name;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function streamRunEvents(
  account: Account,
  runId: string,
  after: number,
  signal: AbortSignal,
  onEvent: (event: RunEvent) => void,
) {
  const response = await fetch(
    `/api/v1/runs/${encodeURIComponent(runId)}/events?after=${after}`,
    { headers: { Accept: "text/event-stream", ...identityHeaders(account) }, signal },
  );
  if (!response.ok || !response.body) {
    throw new ApiError(response.status || 500, "实时事件流暂时不可用。");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (!signal.aborted) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      const data = block
        .split("\n")
        .find((line) => line.startsWith("data: "))
        ?.slice(6);
      if (data) onEvent(JSON.parse(data) as RunEvent);
    }
  }
}

export async function getTraces(
  params: URLSearchParams,
  account: Account,
  signal: AbortSignal,
): Promise<TraceList> {
  const query = new URLSearchParams();
  for (const key of [
    "q",
    "status",
    "name",
    "tag",
    "has_error",
    "start_time",
    "end_time",
    "cursor",
  ]) {
    if (params.get(key)) query.set(key, params.get(key)!);
  }
  query.set("limit", "30");
  return (await request(`/traces?${query}`, account, signal)).json();
}
export async function getTrace(
  runId: string,
  account: Account,
  signal: AbortSignal,
): Promise<TraceView> {
  return (
    await request(`/runs/${encodeURIComponent(runId)}/trace`, account, signal)
  ).json();
}
export async function exportTrace(runId: string, account: Account) {
  const blob = await (
    await request(`/runs/${encodeURIComponent(runId)}/trace/export`, account)
  ).blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `trace-${runId}.json`;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
