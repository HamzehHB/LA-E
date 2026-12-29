/**
 * Live launcher transport client (Increment 1).
 * Token stays in memory: never localStorage/sessionStorage/URL/log.
 * Same-origin fetch with X-LAE-Token; SSE via fetch reader.
 * Without a bootstrap token (vite dev), reports unavailable and the
 * UI keeps fixture/demo behavior.
 */
import type {
  AcceptProposalRequest,
  AcceptProposalResponse,
  ApproveRequest,
  ApproveResponse,
  CancelRequest,
  CancelResponse,
  ConsentRequest,
  ConsentResponse,
  EditProposalRequest,
  EditProposalResponse,
  FolderPickResponse,
  FolderPurpose,
  HealthResponse,
  JournalsResponse,
  RevealFolderResponse,
  RunEvent,
  RunRequest,
  RunResponse,
  StateResponse,
  TranslateRequest,
  TranslateResponse,
  TransportErrorEvent,
  VaultIndexResponse,
  VaultSyncDecideRequest,
  VaultSyncDecideResponse,
  VaultSyncStatusResponse,
} from "../contracts/transport";

export const TOKEN_HEADER = "X-LAE-Token";

interface Bootstrap {
  token?: string;
  instanceId?: string;
  version?: string;
}

function bootstrap(): Bootstrap | null {
  try {
    const w = window as unknown as { __LAE_BOOTSTRAP__?: Bootstrap };
    const b = w.__LAE_BOOTSTRAP__;
    if (b && typeof b.token === "string" && b.token.length > 0) return b;
  } catch {
    /* ignore */
  }
  return null;
}

export type ParsedSseFrame =
  | { type: "ignore" }
  | { type: "event"; event: RunEvent; replayed: boolean }
  | { type: "transport_error"; error: TransportErrorEvent };

function isPlainRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === "object" && val !== null && !Array.isArray(val);
}

export interface SseFrameSplitter {
  push(chunk: string): string[];
  hasPendingData(): boolean;
}

/**
 * Stateful WHATWG-compliant SSE frame splitter supporting LF, CR, and CRLF line
 * endings across arbitrary network chunk boundaries without dispatching incomplete
 * trailing frames at EOF.
 */
export function createSseFrameSplitter(): SseFrameSplitter {
  let pendingCr = false;
  let currentLine = "";
  let frameLines: string[] = [];

  const flushLine = (frames: string[]) => {
    if (currentLine.length === 0) {
      if (frameLines.length > 0) {
        frames.push(frameLines.join("\n"));
        frameLines = [];
      }
    } else {
      frameLines.push(currentLine);
      currentLine = "";
    }
  };

  return {
    push(chunk: string): string[] {
      const frames: string[] = [];
      for (let i = 0; i < chunk.length; i++) {
        const ch = chunk[i];
        if (pendingCr) {
          pendingCr = false;
          if (ch === "\n") {
            continue;
          }
        }
        if (ch === "\r") {
          flushLine(frames);
          pendingCr = true;
        } else if (ch === "\n") {
          flushLine(frames);
        } else {
          currentLine += ch;
        }
      }
      return frames;
    },
    hasPendingData(): boolean {
      return currentLine.length > 0 || frameLines.length > 0;
    },
  };
}

/**
 * Parse a single SSE frame cleanly, separating `event: error` transport errors
 * and `event: replay` frames from live `event: message` frames.
 * Strips any payload-supplied `replayed` field on live frames so live events can
 * never be falsely promoted to `replayed_stream`.
 */
export function parseSseFrame(rawFrame: string): ParsedSseFrame {
  const normalized = rawFrame.replace(/\r\n|\r/g, "\n");
  const lines = normalized.split("\n");
  let eventName = "message";
  const dataLines: string[] = [];

  for (const line of lines) {
    if (!line || line.startsWith(":")) continue;
    const colonIdx = line.indexOf(":");
    const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
    let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "event") {
      eventName = value.trim() || "message";
    } else if (field === "data") {
      dataLines.push(value);
    }
  }

  if (dataLines.length === 0) {
    return { type: "ignore" };
  }
  const dataStr = dataLines.join("\n").trim();
  if (!dataStr) {
    if (eventName === "error") {
      return {
        type: "transport_error",
        error: { error: "transport_error", detail: "malformed_error_payload" },
      };
    }
    return { type: "ignore" };
  }

  if (eventName === "error") {
    let parsed: unknown;
    try {
      parsed = JSON.parse(dataStr);
    } catch {
      return {
        type: "transport_error",
        error: { error: "transport_error", detail: "malformed_error_payload" },
      };
    }
    if (!isPlainRecord(parsed)) {
      return {
        type: "transport_error",
        error: { error: "transport_error", detail: "malformed_error_payload" },
      };
    }
    if (parsed.error === "transport_eviction") {
      if (
        typeof parsed.cursor === "number" &&
        Number.isFinite(parsed.cursor) &&
        typeof parsed.min_seq === "number" &&
        Number.isFinite(parsed.min_seq) &&
        typeof parsed.total_evicted === "number" &&
        Number.isFinite(parsed.total_evicted)
      ) {
        return {
          type: "transport_error",
          error: {
            error: "transport_eviction",
            cursor: parsed.cursor,
            min_seq: parsed.min_seq,
            total_evicted: parsed.total_evicted,
          },
        };
      }
      return {
        type: "transport_error",
        error: {
          error: "transport_error",
          detail: "malformed_transport_eviction_payload",
        },
      };
    }
    if (typeof parsed.error === "string" && parsed.error.trim()) {
      return {
        type: "transport_error",
        error: { error: "transport_error", detail: parsed.error.trim() },
      };
    }
    return {
      type: "transport_error",
      error: { error: "transport_error", detail: "malformed_error_payload" },
    };
  }

  if (eventName !== "message" && eventName !== "replay") {
    return { type: "ignore" };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(dataStr);
  } catch {
    return { type: "ignore" };
  }
  if (!isPlainRecord(parsed) || typeof parsed.kind !== "string" || !parsed.kind.trim()) {
    return { type: "ignore" };
  }

  const sanitized: Record<string, unknown> = { ...parsed };
  delete sanitized.replayed;
  const isReplayed = eventName === "replay";
  if (isReplayed) {
    sanitized.replayed = true;
  }

  return {
    type: "event",
    event: sanitized as unknown as RunEvent,
    replayed: isReplayed,
  };
}

export interface LiveClient {
  available: boolean;
  instanceId: string;
  version: string;
  health(): Promise<HealthResponse>;
  state(): Promise<StateResponse>;
  updateConfig(updates: Record<string, unknown>): Promise<{ success: boolean; modes: unknown }>;
  pickFolder(purpose: FolderPurpose): Promise<FolderPickResponse>;
  revealFolder(purpose: FolderPurpose): Promise<RevealFolderResponse>;
  indexVault(): Promise<VaultIndexResponse>;
  getVaultSyncStatus(): Promise<VaultSyncStatusResponse>;
  authorizeVaultSync(): Promise<VaultIndexResponse>;
  reindexVaultSync(): Promise<VaultIndexResponse>;
  revokeVaultSync(): Promise<{ authorized: boolean; status: string }>;
  reconcileVaultSync(ticket_id?: string): Promise<unknown>;
  decideVaultSync(req: VaultSyncDecideRequest): Promise<VaultSyncDecideResponse>;
  startRun(req: RunRequest): Promise<RunResponse>;
  approve(req: ApproveRequest): Promise<ApproveResponse>;
  acceptProposal(req: AcceptProposalRequest | string, run_id?: string): Promise<AcceptProposalResponse>;
  editProposal(req: EditProposalRequest): Promise<EditProposalResponse>;
  consent(req: ConsentRequest): Promise<ConsentResponse>;
  cancel(req: CancelRequest): Promise<CancelResponse>;
  fixPausedRun(req: { run_id?: string; input_text?: string; source_mode?: string; retrieval_mode?: string }): Promise<RunResponse>;
  retryPausedRun(run_id?: string): Promise<RunResponse>;
  stopPausedRun(run_id?: string): Promise<{ stopped: boolean; run_id: string }>;
  translate(req: TranslateRequest): Promise<TranslateResponse>;
  journals(): Promise<JournalsResponse>;
  streamEvents(
    onEvent: (event: RunEvent) => void,
    onError: (message: string) => void,
    onTransportError?: (error: TransportErrorEvent) => void,
  ): () => void;
}

export class LiveApiError extends Error {
  readonly kind: string;
  readonly detail: string;
  readonly errorCode?: string;

  constructor(kind: string, detail?: string, errorCode?: string) {
    super(kind);
    this.name = "LiveApiError";
    this.kind = kind;
    this.detail = detail || kind;
    this.errorCode = errorCode;
  }
}

class FetchLiveClient implements LiveClient {
  readonly available = true;
  readonly instanceId: string;
  readonly version: string;
  private streamSeq = 0;

  constructor(
    token: string,
    instanceId: string,
    version: string,
  ) {
    this.instanceId = instanceId;
    this.version = version;
    // Token lives in closure scope only: attached via non-enumerable
    // properties so JSON.stringify / spread / enumeration cannot leak it.
    const headers = (): Record<string, string> => ({
      [TOKEN_HEADER]: token,
      "Content-Type": "application/json",
    });
    const authHeader = (): Record<string, string> => ({
      [TOKEN_HEADER]: token,
    });
    Object.defineProperties(this, {
      headers: { value: headers, enumerable: false, writable: false },
      authHeader: { value: authHeader, enumerable: false, writable: false },
    });
  }

  private readonly headers!: () => Record<string, string>;
  private readonly authHeader!: () => Record<string, string>;

  private async post<T>(path: string, body: unknown): Promise<T> {
    let resp: Response;
    try {
      resp = await fetch(path, {
        method: "POST",
        headers: this.headers(),
        body: JSON.stringify(body),
      });
    } catch {
      throw new Error("connection_unavailable");
    }
    if (!resp.ok) throw await this.apiError(resp);
    return (await resp.json()) as T;
  }

  private async get<T>(path: string): Promise<T> {
    let resp: Response;
    try {
      resp = await fetch(path, {
        headers: this.authHeader(),
      });
    } catch {
      throw new Error("connection_unavailable");
    }
    if (!resp.ok) throw await this.apiError(resp);
    return (await resp.json()) as T;
  }

  private async apiError(resp: Response): Promise<LiveApiError> {
    try {
      const payload = (await resp.json()) as {
        error?: { kind?: string; message?: string; error_code?: string };
      };
      const kind = payload?.error?.kind;
      const msg = payload?.error?.message;
      const code = payload?.error?.error_code;
      if (typeof kind === "string" && kind.length > 0) {
        return new LiveApiError(kind, typeof msg === "string" ? msg : kind, typeof code === "string" ? code : undefined);
      }
    } catch {
      /* fall through */
    }
    if (resp.status === 401 || resp.status === 403) {
      return new LiveApiError("authentication_error");
    }
    if (resp.status === 413) return new LiveApiError("validation_error");
    return new LiveApiError("backend_error");
  }

  async health(): Promise<HealthResponse> {
    const resp = await fetch("/api/health");
    if (!resp.ok) throw new Error("connection_unavailable");
    return (await resp.json()) as HealthResponse;
  }

  async state(): Promise<StateResponse> {
    let resp: Response;
    try {
      resp = await fetch("/api/state", {
        headers: this.authHeader(),
      });
    } catch {
      throw new Error("connection_unavailable");
    }
    if (!resp.ok) throw await this.apiError(resp);
    return (await resp.json()) as StateResponse;
  }

  updateConfig(updates: Record<string, unknown>): Promise<{ success: boolean; modes: unknown }> {
    return this.post<{ success: boolean; modes: unknown }>("/api/config", updates);
  }

  pickFolder(purpose: FolderPurpose): Promise<FolderPickResponse> {
    return this.post<FolderPickResponse>("/api/folders/pick", { purpose });
  }

  revealFolder(purpose: FolderPurpose): Promise<RevealFolderResponse> {
    return this.post<RevealFolderResponse>("/api/folders/reveal", { purpose });
  }

  indexVault(): Promise<VaultIndexResponse> {
    return this.post<VaultIndexResponse>("/api/vault/index", {});
  }

  getVaultSyncStatus(): Promise<VaultSyncStatusResponse> {
    return this.get<VaultSyncStatusResponse>("/api/vault/sync/status");
  }

  authorizeVaultSync(): Promise<VaultIndexResponse> {
    return this.post<VaultIndexResponse>("/api/vault/sync/authorize", {});
  }

  reindexVaultSync(): Promise<VaultIndexResponse> {
    return this.post<VaultIndexResponse>("/api/vault/sync/reindex", {});
  }

  revokeVaultSync(): Promise<{ authorized: boolean; status: string }> {
    return this.post<{ authorized: boolean; status: string }>("/api/vault/sync/revoke", {});
  }

  reconcileVaultSync(ticket_id?: string): Promise<unknown> {
    return this.post<unknown>("/api/vault/sync/reconcile", ticket_id ? { ticket_id } : {});
  }

  decideVaultSync(req: VaultSyncDecideRequest): Promise<VaultSyncDecideResponse> {
    return this.post<VaultSyncDecideResponse>("/api/vault/sync/decide", req);
  }

  startRun(req: RunRequest): Promise<RunResponse> {
    return this.post<RunResponse>("/api/run", req);
  }

  approve(req: ApproveRequest): Promise<ApproveResponse> {
    return this.post<ApproveResponse>("/api/approve", req);
  }

  acceptProposal(req: AcceptProposalRequest | string, run_id?: string): Promise<AcceptProposalResponse> {
    const payload = typeof req === "string" ? { proposal_hash: req, run_id } : req;
    return this.post<AcceptProposalResponse>("/api/run/accept", payload);
  }

  editProposal(req: EditProposalRequest): Promise<EditProposalResponse> {
    return this.post<EditProposalResponse>("/api/proposal/edit", req);
  }

  consent(req: ConsentRequest): Promise<ConsentResponse> {
    return this.post<ConsentResponse>("/api/consent", req);
  }

  cancel(req: CancelRequest): Promise<CancelResponse> {
    return this.post<CancelResponse>("/api/cancel", req);
  }

  fixPausedRun(req: { run_id?: string; input_text?: string; source_mode?: string; retrieval_mode?: string }): Promise<RunResponse> {
    return this.post<RunResponse>("/api/run/fix", req);
  }

  retryPausedRun(run_id?: string): Promise<RunResponse> {
    return this.post<RunResponse>("/api/run/retry", { run_id });
  }

  stopPausedRun(run_id?: string): Promise<{ stopped: boolean; run_id: string }> {
    return this.post<{ stopped: boolean; run_id: string }>("/api/run/stop", { run_id });
  }

  translate(req: TranslateRequest): Promise<TranslateResponse> {
    return this.post<TranslateResponse>("/api/translate", req);
  }

  async journals(): Promise<JournalsResponse> {
    let resp: Response;
    try {
      resp = await fetch("/api/journals", {
        headers: this.authHeader(),
      });
    } catch {
      throw new Error("connection_unavailable");
    }
    if (!resp.ok) throw await this.apiError(resp);
    return (await resp.json()) as JournalsResponse;
  }

  streamEvents(
    onEvent: (event: RunEvent) => void,
    onError: (message: string) => void,
    onTransportError?: (error: TransportErrorEvent) => void,
  ): () => void {
    const ctrl = new AbortController();
    let stopped = false;
    const client = this;
    void (async () => {
      try {
        const resp = await fetch(`/api/events?after=${client.streamSeq}`, {
          headers: {
            ...client.authHeader(),
            Accept: "text/event-stream",
          },
          signal: ctrl.signal,
        });
        if (!resp.ok || !resp.body) {
          onError("connection_unavailable");
          return;
        }
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        const splitter = createSseFrameSplitter();
        const processFrame = (frame: string): boolean => {
          const parsed = parseSseFrame(frame);
          if (parsed.type === "ignore") return false;
          if (parsed.type === "transport_error") {
            onTransportError?.(parsed.error);
            onError(parsed.error.error);
            if (parsed.error.error === "transport_eviction") {
              stopped = true;
              ctrl.abort();
              void reader.cancel().catch(() => undefined);
              return true;
            }
            return false;
          }
          if (typeof parsed.event.seq === "number" && Number.isFinite(parsed.event.seq)) {
            client.streamSeq = Math.max(client.streamSeq, parsed.event.seq);
          }
          onEvent(parsed.event);
          return false;
        };
        for (;;) {
          const { done, value } = await reader.read();
          if (stopped) break;
          const text = done
            ? decoder.decode()
            : decoder.decode(value, { stream: true });
          const frames = splitter.push(text);
          for (const frame of frames) {
            if (processFrame(frame) || stopped) return;
          }
          if (done) break;
        }
      } catch (e) {
        if (!stopped && (e as Error)?.name !== "AbortError") {
          onError("connection_unavailable");
        }
      }
    })();
    return () => {
      stopped = true;
      ctrl.abort();
    };
  }
}

const unavailable: LiveClient = {
  available: false,
  instanceId: "",
  version: "",
  health: () => Promise.reject(new Error("connection_unavailable")),
  state: () => Promise.reject(new Error("connection_unavailable")),
  updateConfig: () => Promise.reject(new Error("connection_unavailable")),
  pickFolder: () => Promise.reject(new Error("connection_unavailable")),
  revealFolder: () => Promise.reject(new Error("connection_unavailable")),
  indexVault: () => Promise.reject(new Error("connection_unavailable")),
  getVaultSyncStatus: () => Promise.reject(new Error("connection_unavailable")),
  authorizeVaultSync: () => Promise.reject(new Error("connection_unavailable")),
  reindexVaultSync: () => Promise.reject(new Error("connection_unavailable")),
  revokeVaultSync: () => Promise.reject(new Error("connection_unavailable")),
  reconcileVaultSync: (_ticket_id?: string) => Promise.reject(new Error("connection_unavailable")),
  decideVaultSync: () => Promise.reject(new Error("connection_unavailable")),
  startRun: () => Promise.reject(new Error("connection_unavailable")),
  approve: () => Promise.reject(new Error("connection_unavailable")),
  acceptProposal: () => Promise.reject(new Error("connection_unavailable")),
  editProposal: () => Promise.reject(new Error("connection_unavailable")),
  consent: () => Promise.reject(new Error("connection_unavailable")),
  cancel: () => Promise.reject(new Error("connection_unavailable")),
  fixPausedRun: () => Promise.reject(new Error("connection_unavailable")),
  retryPausedRun: () => Promise.reject(new Error("connection_unavailable")),
  stopPausedRun: () => Promise.reject(new Error("connection_unavailable")),
  translate: () => Promise.reject(new Error("connection_unavailable")),
  journals: () => Promise.reject(new Error("connection_unavailable")),
  streamEvents: (_onEvent, onError, _onTransportError) => {
    queueMicrotask(() => onError("connection_unavailable"));
    return () => undefined;
  },
};

/** Build the live client once; token never leaves module memory. */
export function createLiveClient(): LiveClient {
  const b = bootstrap();
  if (!b?.token) return unavailable;
  return new FetchLiveClient(b.token, b.instanceId ?? "", b.version ?? "");
}
