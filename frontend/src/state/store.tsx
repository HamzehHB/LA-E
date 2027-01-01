import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type {
  AppState,
  ConfigResourceState,
  CurrentRunView,
  DomainTruncationRange,
  LocalHistoryTruncationNotice,
  TruncationSequenceDomain,
} from "../contracts/ui";
import {
  SUPPORTED_INPUT_SOURCES,
  SUPPORTED_INPUT_TYPES,
  type FolderPurpose,
  type InputSourceType,
  type InputType,
  type ChunkPreview,
  type JournalItem,
  type MetadataPreview,
  type PendingSyncApprovalInfo,
  type RunEvent,
  type TranslateResponse,
  type TransportErrorEvent,
  type VaultChangeDiff,
  type VaultSyncStatusResponse,
} from "../contracts/transport";
import { FIXTURE_AUDITS, FIXTURE_RUN, FIXTURE_STAGING, IDLE_RUN } from "../fixtures/demo";
import { ERROR_CODE_TO_KEY, translate } from "../i18n/resources";
import { createLiveClient, type LiveClient } from "../live/client";

const ACTIVE_INPUT_SOURCE: InputSourceType = SUPPORTED_INPUT_SOURCES[0];
const ACTIVE_INPUT_TYPE: InputType = SUPPORTED_INPUT_TYPES[0];

function isSupportedInputSource(value: unknown): value is InputSourceType {
  return (
    typeof value === "string" &&
    (SUPPORTED_INPUT_SOURCES as readonly string[]).includes(value)
  );
}

function isSupportedInputType(value: unknown): value is InputType {
  return (
    typeof value === "string" &&
    (SUPPORTED_INPUT_TYPES as readonly string[]).includes(value)
  );
}

function extractAuditInputId(item: JournalItem): string | undefined {
  if (Array.isArray(item.provenance)) {
    for (const entry of item.provenance) {
      if (typeof entry === "string" && entry.startsWith("input_id:")) {
        const value = entry.slice("input_id:".length);
        if (value) return value;
      }
    }
  }
  if (typeof item.query_source === "string" && item.query_source.includes(":")) {
    const idx = item.query_source.indexOf(":");
    const suffix = item.query_source.slice(idx + 1);
    if (suffix.startsWith("inp-") && suffix.length > 4) {
      return suffix;
    }
  }
  return undefined;
}

function extractAuditSourceType(item: JournalItem): string | undefined {
  if (Array.isArray(item.provenance)) {
    for (const entry of item.provenance) {
      if (typeof entry === "string" && entry.startsWith("source_type:")) {
        const value = entry.slice("source_type:".length);
        if (value) return value;
      }
    }
  }
  if (typeof item.query_source === "string" && item.query_source.includes(":")) {
    const prefix = item.query_source.slice(0, item.query_source.indexOf(":"));
    if (prefix) return prefix;
  }
  return undefined;
}


function readBool(key: string): boolean {
  try {
    return localStorage.getItem(key) === "1";
  } catch {
    return false;
  }
}

function initialResources(): AppState["resources"] {
  const purposes: FolderPurpose[] = ["vault", "staging", "audit", "vector_db", "local_llm", "embedding_model"];
  const entries = purposes.map((purpose): [FolderPurpose, ConfigResourceState] => [
    purpose,
    { purpose, validity: "not_configured", display: "", reason: "" },
  ]);
  return Object.fromEntries(entries) as AppState["resources"];
}

const initialState: AppState = {
  theme: "light",
  appLanguage: "en",
  stagingLanguage: "en",
  auditLanguage: "en",
  knowledgeLanguageNote: "knowledge follows source",
  sourceMode: "test",
  retrievalType: "lexical",
  llmMode: "local",
  resources: initialResources(),
  run: { ...FIXTURE_RUN },
  runEvents: [],
  transportEviction: null,
  localHistoryTruncation: null,
  recentAudits: [...FIXTURE_AUDITS],
  recentStaging: [...FIXTURE_STAGING],
  composerOpen: false,
  composerText: "",
  journalIndex: 0,
  welcomed: readBool("lae-welcomed"),
  vectorIndex: { status: "not_configured", engine: "", baselineExists: false, reason: "" },
  vectorEngine: { status: "missing", recommended: "lancedb", selected: "" },
  embeddingModel: { recommended: "bge_m3", selected: "", available: false },
  llmAvailability: { local: "not_installed", cloud: "unavailable" },
  onboarding: {
    vectorBaselineOffered: true,
    vectorBaselineAccepted: null,
    vectorBaselineDismissed: false,
    engineOffered: true,
    engineDismissed: false,
  },
  safeStop: null,
  lastSubmittedText: "",
  inputOutcome: null,
  inputErrorCode: null,
  inputRecoveryOptions: [],
  coreErrorDetails: null,
};

interface Store {
  state: AppState;
  setTheme: (t: AppState["theme"]) => void;
  setAppLanguage: (l: AppState["appLanguage"]) => void;
  setStagingLanguage: (l: AppState["stagingLanguage"]) => void;
  setAuditLanguage: (l: AppState["auditLanguage"]) => void;
  setSourceMode: (m: AppState["sourceMode"]) => void;
  setRetrievalType: (r: AppState["retrievalType"]) => void;
  setLlmMode: (m: AppState["llmMode"]) => void;
  mockApprove: () => void;
  mockReject: () => void;
  mockEdit: (body: string) => void;
  setComposer: (open: boolean, text?: string) => void;
  rotateJournal: () => void;
  stepJournal: (delta: number) => void;
  setWelcomed: () => void;
  mockSafeStop: (stage: string, reason: string, fixTarget: string) => void;
  mockFix: () => void;
  mockStopProcess: () => void;
  mockSubmitInput: (text: string) => void;
  mockOnboardingChoice: (key: "vectorBaselineAccepted", value: boolean | null) => void;
  mockDismissOnboarding: (key: "vectorBaselineDismissed" | "engineDismissed") => void;
  mockEngineChoice: (status: AppState["vectorEngine"]["status"], selected?: string) => void;
  /** Live launcher connection (Increment 1). No-op when unavailable. */
  liveAvailable: boolean;
  liveConnected: boolean;
  liveError: string | null;
  startLiveRun: (inputText: string) => Promise<void>;
  fixInput: () => void;
  retryLastInput: () => Promise<void>;
  dismissRunOutcome: () => void;
  cancelActiveRun: () => Promise<void>;
  liveApprove: (decision: "approve" | "reject") => Promise<void>;
  liveEditProposal: (title: string, body: string, reason: string) => Promise<void>;
  liveAccept: () => Promise<void>;
  liveFix: (inputText?: string) => Promise<void>;
  liveRetry: () => Promise<void>;
  liveStop: () => Promise<void>;
  liveTranslate: (
    text: string,
    target_lang?: "en" | "fa",
    source_lang?: string,
    source_kind?: string,
    source_id?: string,
  ) => Promise<TranslateResponse>;
  liveIndexVault: () => Promise<{ indexed: boolean; reason?: string }>;
  liveAuthorizeVaultSync: () => Promise<{ indexed: boolean; reason?: string; vault_id?: string; status?: string; reindex_required?: boolean; error_code?: string }>;
  liveReindexVaultSync: () => Promise<{ indexed: boolean; reason?: string; vault_id?: string; status?: string; error_code?: string }>;
  liveRevokeVaultSync: () => Promise<{ authorized: boolean; status: string }>;
  liveReconcileVaultSync: (ticket_id?: string) => Promise<unknown>;
  liveGetVaultSyncStatus: () => Promise<VaultSyncStatusResponse | null>;
  liveRevealFolder: (purpose: FolderPurpose) => Promise<Array<{ name: string; is_dir: boolean; size: number; modified: string }>>;
  liveConsent: (decision: "approve" | "reject") => Promise<void>;
  liveDecideVaultSync: (decision: "approve" | "reject") => Promise<void>;
  liveCancel: () => Promise<void>;
  refreshJournals: () => Promise<void>;
  /** Open the native folder dialog for one purpose via the launcher. */
  pickLiveFolder: (purpose: FolderPurpose) => Promise<void>;
  retryConnection: () => Promise<void>;
  dismissLiveError: () => void;
  /** Apply a stream event to update store state and lifecycle. */
  applyEvent: (event: RunEvent) => void;
  /** Report a transport-level SSE error without injecting it into RunEvent reducers. */
  reportTransportError: (err: TransportErrorEvent) => void;
  actionInFlight: boolean;
  /** Pending live payloads surfaced from the SSE stream. */
  liveApproval: {
    proposal_hash: string;
    query_unit_id: string;
    proposal_action: string;
    title: string;
    body: string;
    confidence_level: string;
    confidence_score?: number;
    confidence_score_band?: string;
    classification_type?: string;
    destination?: string;
    reason?: string;
    evidence?: string[];
    provenance?: string[];
    uncertainties?: string[];
    is_executable?: boolean;
  } | null;
  liveConsentRequest: { consent_id: string; message: string } | null;
  pendingSyncApproval: PendingSyncApprovalInfo | null;
  liveMetadataPreview: MetadataPreview | null;
  liveChunkPreview: ChunkPreview | null;
}

export const StoreContext = createContext<Store | null>(null);
const Ctx = StoreContext;

const THEME_KEY = "lae-theme";
const WELCOME_KEY = "lae-welcomed";
export const MAX_RUN_EVENTS = 200;
/**
 * Explicit bounded capacity for per-Run deduplication identity records:
 * 2x MAX_RUN_EVENTS (400 records) covers the active 200-event retained history
 * plus one full 200-event rolling reconnect/replay window in O(1) amortized lookups
 * and strictly bounded memory per Run.
 */
export const MAX_DEDUP_RECORDS = MAX_RUN_EVENTS * 2;

/**
 * Explicit transport-only delivery metadata excluded from logical event identity.
 * All other payload fields (including `seq`, `run_seq`, unknown future fields,
 * and nested structures) participate in canonical identity comparison.
 */
export const TRANSPORT_ONLY_EVENT_KEYS: readonly string[] = Object.freeze(["replayed"]);
const TRANSPORT_ONLY_KEY_SET: ReadonlySet<string> = new Set(TRANSPORT_ONLY_EVENT_KEYS);

function isPositiveIntSeq(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v) && v > 0;
}

function canonicalSerializeValue(
  val: unknown,
  ancestors: WeakSet<object>,
  excludeKeys?: ReadonlySet<string>,
): string {
  if (val === null) return "null";
  if (val === undefined) return "undef";
  const t = typeof val;
  if (t === "boolean") return val ? "bool:true" : "bool:false";
  if (t === "number") {
    const n = val as number;
    if (Number.isNaN(n)) return "num:NaN";
    if (n === Infinity) return "num:Infinity";
    if (n === -Infinity) return "num:-Infinity";
    if (Object.is(n, -0)) return "num:-0";
    return `num:${String(n)}`;
  }
  if (t === "bigint") return `bigint:${(val as bigint).toString()}`;
  if (t === "string") return `str:${JSON.stringify(val)}`;
  if (t === "symbol") return `sym:${JSON.stringify(String(val))}`;
  if (t === "function") return `fn:${JSON.stringify((val as (...args: unknown[]) => unknown).name || "")}`;
  if (val instanceof Date) {
    const ms = val.getTime();
    return `date:${Number.isNaN(ms) ? "Invalid" : val.toISOString()}`;
  }
  if (val instanceof RegExp) {
    return `regexp:${JSON.stringify(val.toString())}`;
  }
  const obj = val as object;
  if (ancestors.has(obj)) return "cycle";
  ancestors.add(obj);
  try {
    if (Array.isArray(val)) {
      const parts: string[] = [];
      for (let i = 0; i < val.length; i++) {
        parts.push(
          Object.prototype.hasOwnProperty.call(val, i)
            ? canonicalSerializeValue(val[i], ancestors)
            : "hole",
        );
      }
      return `arr:[${parts.join(",")}]`;
    }
    const rec = val as Record<string, unknown>;
    const keys = Object.keys(rec)
      .filter((k) => !excludeKeys?.has(k))
      .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    const entries = keys.map(
      (k) => `${JSON.stringify(k)}:${canonicalSerializeValue(rec[k], ancestors)}`,
    );
    return `obj:{${entries.join(",")}}`;
  } finally {
    ancestors.delete(obj);
  }
}

/**
 * Lossless canonical representation of the complete logical event payload.
 * Preserves all known fields (`strategy`, `unit_count`, `unit_ids`, `error_code`, etc.),
 * nested objects/arrays, array order, explicit `null` vs `undefined` vs missing keys,
 * and unknown future fields, normalizing only object key order and excluding
 * `replayed` transport-delivery metadata at the top level.
 */
export function canonicalizeEventPayload(event: RunEvent): string {
  return canonicalSerializeValue(event, new WeakSet<object>(), TRANSPORT_ONLY_KEY_SET);
}

/**
 * Compute domain-separated logical event identity keys when sequence metadata is available.
 * Keeps `seq` and `run_seq` strictly separated and uses the complete canonical payload
 * so distinct payloads sharing a sequence number are never collapsed as duplicates.
 * Unsequenced mock events return [] and are never merged.
 */
export function runEventLogicalKeys(event: RunEvent, runId: string): string[] {
  const keys: string[] = [];
  const canonical = canonicalizeEventPayload(event);
  if (isPositiveIntSeq(event.seq)) {
    keys.push(`seq:${event.seq}:${canonical}`);
  }
  if (isPositiveIntSeq(event.run_seq) && runId) {
    keys.push(`run_seq:${runId}:${event.run_seq}:${canonical}`);
  }
  return keys;
}

export type DedupUncertaintyReason = "expired_sequence_range" | "watermark_history_lost";

export interface DedupEvaluationResult {
  status: "duplicate" | "unique" | "unclassified_after_expiry";
  expiredCount: number;
  dedupWindowExpired: boolean;
  watermarkHistoryLost: boolean;
  uncertaintyReason?: DedupUncertaintyReason;
}

export interface BoundedEventDeduplicator {
  readonly maxRecords: number;
  readonly size: number;
  /** Count of live index keys in the global `seq` index Map (`<= maxRecords`). */
  readonly seqIndexSize: number;
  /** Count of live index keys in the per-Run `run_seq` index Map (`<= maxRecords`). */
  readonly runSeqIndexSize: number;
  /** Combined count of live index entries across both sequence-domain index Maps (`seqIndexSize + runSeqIndexSize`, bounded `<= 2 * maxRecords`). */
  readonly indexSize: number;
  readonly expiredCount: number;
  /** Maximum number of per-Run `run_seq` expiration watermarks retained concurrently. */
  readonly maxRunWatermarks: number;
  /** Count of currently retained per-Run `run_seq` expiration watermarks (`<= maxRunWatermarks`). */
  readonly runWatermarkCount: number;
  /** True once any per-Run `run_seq` watermark has been evicted due to capacity in the current lifecycle. */
  readonly watermarkHistoryLost: boolean;
  /** Cumulative count of evicted per-Run `run_seq` watermarks in the current lifecycle. */
  readonly evictedRunWatermarkCount: number;
  evaluateAndRecord(event: RunEvent, runId: string): DedupEvaluationResult;
  reset(): void;
}

interface StoredDedupRecord {
  seq?: number;
  runSeq?: number;
  runId?: string;
  seqKey?: string;
  runSeqKey?: string;
  canonicalPayload: string;
}

interface RunWatermarkEntry {
  maxExpiredRunSeq: number;
  /** True iff no watermark eviction had occurred before this Run's watermark was first inserted and it has never been evicted. */
  complete: boolean;
}

/**
 * Create a count-bounded FIFO event deduplicator with domain-separated indices.
 *
 * Memory-bound and fail-closed eviction guarantees:
 * - Stored records are strictly count-bounded at `maxRecords` (`size <= maxRecords`).
 * - Each sequence-domain index Map is bounded by retained records (`seqIndexSize <= size <= maxRecords`,
 *   `runSeqIndexSize <= size <= maxRecords`), so combined `indexSize = seqIndexSize + runSeqIndexSize`
 *   never exceeds `2 * maxRecords`, and FIFO eviction removes corresponding entries from both Maps.
 * - Per-Run `run_seq` expiration watermarks are scoped by `run_id` and count-bounded at `maxRunWatermarks`
 *   (defaulting to `maxRecords`). Once any Run's watermark is evicted, `watermarkHistoryLost` becomes true
 *   for the current deduplicator lifecycle until explicit `reset()`.
 * - Runs whose `complete` watermark remains continuously retained preserve exact per-Run `run_seq` bounds
 *   without cross-Run numeric contamination; any `run_seq` event whose `run_id` lacks a continuously
 *   retained complete watermark after eviction (including evicted Runs or new Runs on an un-reset reusable
 *   instance) fails closed to `unclassified_after_expiry` (`uncertaintyReason: "watermark_history_lost"`)
 *   rather than `unique`, while global `seq` remains independent.
 * - Because individual canonicalized event payloads vary in serialized length, this guarantees a strict
 *   record, index, and watermark count bound rather than a strict byte-level memory bound.
 */
export function createBoundedEventDeduplicator(
  maxRecords = MAX_DEDUP_RECORDS,
  maxRunWatermarks?: number,
): BoundedEventDeduplicator {
  const cap = Math.max(1, Math.floor(maxRecords));
  const watermarkCap =
    maxRunWatermarks === undefined ? cap : Math.max(1, Math.floor(maxRunWatermarks));
  const records: StoredDedupRecord[] = [];
  const bySeqKey = new Map<string, Set<string>>();
  const byRunSeqKey = new Map<string, Set<string>>();
  let expiredCount = 0;
  let maxExpiredSeq: number | undefined;
  const maxExpiredRunSeqByRun = new Map<string, RunWatermarkEntry>();
  let runSeqWatermarkHistoryLost = false;
  let evictedRunWatermarkCount = 0;

  const addIndex = (map: Map<string, Set<string>>, key: string, payload: string) => {
    let bucket = map.get(key);
    if (!bucket) {
      bucket = new Set<string>();
      map.set(key, bucket);
    }
    bucket.add(payload);
  };

  const removeIndex = (map: Map<string, Set<string>>, key: string, payload: string) => {
    const bucket = map.get(key);
    if (!bucket) return;
    bucket.delete(payload);
    if (bucket.size === 0) {
      map.delete(key);
    }
  };

  const evictOldestIfNeeded = () => {
    while (records.length >= cap) {
      const oldest = records.shift();
      if (!oldest) break;
      if (oldest.seqKey) removeIndex(bySeqKey, oldest.seqKey, oldest.canonicalPayload);
      if (oldest.runSeqKey) removeIndex(byRunSeqKey, oldest.runSeqKey, oldest.canonicalPayload);
      expiredCount += 1;
      if (oldest.seq !== undefined) {
        maxExpiredSeq = maxExpiredSeq === undefined ? oldest.seq : Math.max(maxExpiredSeq, oldest.seq);
      }
      if (oldest.runSeq !== undefined && oldest.runId) {
        const prevEntry = maxExpiredRunSeqByRun.get(oldest.runId);
        if (prevEntry !== undefined) {
          prevEntry.maxExpiredRunSeq = Math.max(prevEntry.maxExpiredRunSeq, oldest.runSeq);
        } else {
          const hadPriorHistoryLoss = runSeqWatermarkHistoryLost;
          if (maxExpiredRunSeqByRun.size >= watermarkCap) {
            const oldestRunKey = maxExpiredRunSeqByRun.keys().next().value;
            if (oldestRunKey !== undefined) {
              maxExpiredRunSeqByRun.delete(oldestRunKey);
              runSeqWatermarkHistoryLost = true;
              evictedRunWatermarkCount += 1;
            }
          }
          maxExpiredRunSeqByRun.set(oldest.runId, {
            maxExpiredRunSeq: oldest.runSeq,
            complete: !hadPriorHistoryLoss,
          });
        }
      }
    }
  };

  return {
    get maxRecords() {
      return cap;
    },
    get size() {
      return records.length;
    },
    get seqIndexSize() {
      return bySeqKey.size;
    },
    get runSeqIndexSize() {
      return byRunSeqKey.size;
    },
    get indexSize() {
      return bySeqKey.size + byRunSeqKey.size;
    },
    get expiredCount() {
      return expiredCount;
    },
    get maxRunWatermarks() {
      return watermarkCap;
    },
    get runWatermarkCount() {
      return maxExpiredRunSeqByRun.size;
    },
    get watermarkHistoryLost() {
      return runSeqWatermarkHistoryLost;
    },
    get evictedRunWatermarkCount() {
      return evictedRunWatermarkCount;
    },
    evaluateAndRecord(event: RunEvent, runId: string): DedupEvaluationResult {
      const hasGlobalSeq = isPositiveIntSeq(event.seq);
      const hasRunSeq = isPositiveIntSeq(event.run_seq) && Boolean(runId);

      // Never deduplicate unsequenced events via fabricated identities.
      if (!hasGlobalSeq && !hasRunSeq) {
        return {
          status: "unique",
          expiredCount,
          dedupWindowExpired: expiredCount > 0,
          watermarkHistoryLost: runSeqWatermarkHistoryLost,
        };
      }

      const canonicalPayload = canonicalizeEventPayload(event);
      const seqKey = hasGlobalSeq ? `seq:${event.seq}` : undefined;
      const runSeqKey = hasRunSeq ? `run_seq:${runId}:${event.run_seq}` : undefined;

      const matchedSeq = seqKey ? Boolean(bySeqKey.get(seqKey)?.has(canonicalPayload)) : false;
      const matchedRunSeq = runSeqKey
        ? Boolean(byRunSeqKey.get(runSeqKey)?.has(canonicalPayload))
        : false;
      if (matchedSeq || matchedRunSeq) {
        return {
          status: "duplicate",
          expiredCount,
          dedupWindowExpired: expiredCount > 0,
          watermarkHistoryLost: runSeqWatermarkHistoryLost,
        };
      }

      // Detect whether this sequence falls inside an already-expired range in its own domain,
      // or whether bounded per-Run watermark history was lost so uniqueness can no longer be proved.
      const fallsInExpiredSeq =
        hasGlobalSeq && maxExpiredSeq !== undefined && event.seq! <= maxExpiredSeq;
      const runWatermarkEntry = hasRunSeq ? maxExpiredRunSeqByRun.get(runId) : undefined;
      const fallsInExpiredRunSeq =
        hasRunSeq &&
        runWatermarkEntry !== undefined &&
        event.run_seq! <= runWatermarkEntry.maxExpiredRunSeq;
      const runSeqHistoryUncertain =
        hasRunSeq &&
        runSeqWatermarkHistoryLost &&
        (runWatermarkEntry === undefined || !runWatermarkEntry.complete);
      const fallsInExpiredRange = expiredCount > 0 && (fallsInExpiredSeq || fallsInExpiredRunSeq);
      const isUnclassified = fallsInExpiredRange || runSeqHistoryUncertain;
      const uncertaintyReason: DedupUncertaintyReason | undefined = fallsInExpiredRange
        ? "expired_sequence_range"
        : runSeqHistoryUncertain
          ? "watermark_history_lost"
          : undefined;

      evictOldestIfNeeded();

      const rec: StoredDedupRecord = {
        seq: isPositiveIntSeq(event.seq) ? event.seq : undefined,
        runSeq: hasRunSeq && isPositiveIntSeq(event.run_seq) ? event.run_seq : undefined,
        runId: hasRunSeq ? runId : undefined,
        seqKey,
        runSeqKey,
        canonicalPayload,
      };
      records.push(rec);
      if (seqKey) addIndex(bySeqKey, seqKey, canonicalPayload);
      if (runSeqKey) addIndex(byRunSeqKey, runSeqKey, canonicalPayload);

      return {
        status: isUnclassified ? "unclassified_after_expiry" : "unique",
        expiredCount,
        dedupWindowExpired: expiredCount > 0,
        watermarkHistoryLost: runSeqWatermarkHistoryLost,
        ...(uncertaintyReason ? { uncertaintyReason } : {}),
      };
    },
    reset() {
      records.length = 0;
      bySeqKey.clear();
      byRunSeqKey.clear();
      expiredCount = 0;
      maxExpiredSeq = undefined;
      maxExpiredRunSeqByRun.clear();
      runSeqWatermarkHistoryLost = false;
      evictedRunWatermarkCount = 0;
    },
  };
}

export interface RetentionAppendResult {
  events: RunEvent[];
  localHistoryTruncation: LocalHistoryTruncationNotice | null;
  wasDuplicate: boolean;
}

/**
 * Append a run-scoped event to bounded frontend history with explicit
 * sequence-domain-separated truncation accounting and bounded duplicate recognition.
 */
export function appendRunEventWithRetention(
  currentEvents: readonly RunEvent[],
  event: RunEvent,
  runId: string,
  prevTruncation: LocalHistoryTruncationNotice | null | undefined,
  deduplicator?: BoundedEventDeduplicator,
  limit = MAX_RUN_EVENTS,
  preEvaluatedDedup?: DedupEvaluationResult,
): RetentionAppendResult {
  const sameRunPrev =
    prevTruncation && prevTruncation.runId === runId ? prevTruncation : null;

  const dedupRes =
    preEvaluatedDedup ?? (deduplicator ? deduplicator.evaluateAndRecord(event, runId) : undefined);

  if (dedupRes?.status === "duplicate") {
    return {
      events: [...currentEvents],
      localHistoryTruncation: sameRunPrev,
      wasDuplicate: true,
    };
  }

  let dropped: RunEvent[] = [];
  let retained: RunEvent[];
  if (currentEvents.length < limit) {
    retained = [...currentEvents, event];
  } else {
    const dropCount = currentEvents.length - limit + 1;
    dropped = currentEvents.slice(0, dropCount);
    retained = [...currentEvents.slice(dropCount), event];
  }

  const newDroppedCount = (sameRunPrev?.droppedCount ?? 0) + dropped.length;
  const expiredDetected = Boolean(
    sameRunPrev?.dedupIdentityExpired ||
      dedupRes?.dedupWindowExpired ||
      dedupRes?.status === "unclassified_after_expiry",
  );
  const unclassifiedIncrement = dedupRes?.status === "unclassified_after_expiry" ? 1 : 0;

  if (newDroppedCount === 0 && !sameRunPrev && unclassifiedIncrement === 0) {
    return {
      events: retained,
      localHistoryTruncation: null,
      wasDuplicate: false,
    };
  }

  // Strictly separated Global `seq` domain bounds (never combined with `run_seq`)
  const prevHadSeqRange = Boolean(sameRunPrev?.seqRange);
  const prevDroppedHadConsistentSeq =
    sameRunPrev && sameRunPrev.droppedCount > 0 ? prevHadSeqRange : true;
  const newDroppedAllHaveSeq = dropped.every((d) => isPositiveIntSeq(d.seq));
  const retainedAllHaveSeq = retained.every((r) => isPositiveIntSeq(r.seq));
  const anySeqSeen =
    prevHadSeqRange ||
    dropped.some((d) => isPositiveIntSeq(d.seq)) ||
    retained.some((r) => isPositiveIntSeq(r.seq));

  let seqRange: DomainTruncationRange | undefined;
  if (
    newDroppedCount > 0 &&
    prevDroppedHadConsistentSeq &&
    newDroppedAllHaveSeq &&
    retainedAllHaveSeq
  ) {
    const droppedSeqs: number[] = [];
    if (sameRunPrev?.seqRange) {
      droppedSeqs.push(sameRunPrev.seqRange.minDropped, sameRunPrev.seqRange.maxDropped);
    }
    for (const d of dropped) {
      droppedSeqs.push(d.seq!);
    }
    const retainedSeqs = retained.map((r) => r.seq!);
    seqRange = {
      minDropped: Math.min(...droppedSeqs),
      maxDropped: Math.max(...droppedSeqs),
      ...(retainedSeqs.length > 0 ? { minRetained: Math.min(...retainedSeqs) } : {}),
    };
  }

  // Strictly separated Per-Run `run_seq` domain bounds
  // Suppressed when `run_seq` spans multiple distinct Query Units OR mixes known
  // Query Unit attribution with missing/empty `query_unit_id` values.
  let sawUnattributedRunSeq = Boolean(sameRunPrev?.runSeqSawUnattributed);
  const distinctRunSeqUnits = new Set<string>();
  if (sameRunPrev?.runSeqUnitId) {
    distinctRunSeqUnits.add(sameRunPrev.runSeqUnitId);
  }
  for (const e of [...dropped, ...retained]) {
    if (!isPositiveIntSeq(e.run_seq)) continue;
    const uid = typeof e.query_unit_id === "string" ? e.query_unit_id.trim() : "";
    if (uid) {
      distinctRunSeqUnits.add(uid);
    } else {
      sawUnattributedRunSeq = true;
    }
  }
  const runSeqSuppressedForMultiUnit =
    Boolean(sameRunPrev?.runSeqSuppressedForMultiUnit) || distinctRunSeqUnits.size > 1;
  const runSeqSuppressedForAmbiguousUnit =
    Boolean(sameRunPrev?.runSeqSuppressedForAmbiguousUnit) ||
    (distinctRunSeqUnits.size >= 1 && sawUnattributedRunSeq);
  const runSeqRangeSuppressed =
    runSeqSuppressedForMultiUnit || runSeqSuppressedForAmbiguousUnit;
  const nextRunSeqUnitId =
    !runSeqRangeSuppressed && distinctRunSeqUnits.size === 1
      ? Array.from(distinctRunSeqUnits)[0]
      : undefined;

  const prevHadRunSeqRange = Boolean(sameRunPrev?.runSeqRange);
  const prevDroppedHadConsistentRunSeq =
    sameRunPrev && sameRunPrev.droppedCount > 0 ? prevHadRunSeqRange : true;
  const newDroppedAllHaveRunSeq = dropped.every((d) => isPositiveIntSeq(d.run_seq));
  const retainedAllHaveRunSeq = retained.every((r) => isPositiveIntSeq(r.run_seq));
  const anyRunSeqSeen =
    prevHadRunSeqRange ||
    Boolean(sameRunPrev?.runSeqSuppressedForMultiUnit) ||
    Boolean(sameRunPrev?.runSeqSuppressedForAmbiguousUnit) ||
    dropped.some((d) => isPositiveIntSeq(d.run_seq)) ||
    retained.some((r) => isPositiveIntSeq(r.run_seq));

  let runSeqRange: DomainTruncationRange | undefined;
  if (
    !runSeqRangeSuppressed &&
    newDroppedCount > 0 &&
    prevDroppedHadConsistentRunSeq &&
    newDroppedAllHaveRunSeq &&
    retainedAllHaveRunSeq
  ) {
    const droppedRunSeqs: number[] = [];
    if (sameRunPrev?.runSeqRange) {
      droppedRunSeqs.push(sameRunPrev.runSeqRange.minDropped, sameRunPrev.runSeqRange.maxDropped);
    }
    for (const d of dropped) {
      droppedRunSeqs.push(d.run_seq!);
    }
    const retainedRunSeqs = retained.map((r) => r.run_seq!);
    runSeqRange = {
      minDropped: Math.min(...droppedRunSeqs),
      maxDropped: Math.max(...droppedRunSeqs),
      ...(retainedRunSeqs.length > 0 ? { minRetained: Math.min(...retainedRunSeqs) } : {}),
    };
  }

  let sequenceDomain: TruncationSequenceDomain;
  if (seqRange && runSeqRange) {
    sequenceDomain = "both";
  } else if (seqRange) {
    sequenceDomain = "seq";
  } else if (runSeqRange) {
    sequenceDomain = "run_seq";
  } else if (
    (anySeqSeen && anyRunSeqSeen && !runSeqRangeSuppressed) ||
    (anySeqSeen && !seqRange) ||
    (anyRunSeqSeen && !runSeqRange && !runSeqRangeSuppressed)
  ) {
    sequenceDomain = "mixed";
  } else {
    sequenceDomain = "unavailable";
  }

  const expiredDedupRecords = Math.max(
    sameRunPrev?.expiredDedupRecords ?? 0,
    dedupRes?.expiredCount ?? 0,
  );
  const unclassifiedAfterDedupExpiry =
    (sameRunPrev?.unclassifiedAfterDedupExpiry ?? 0) + unclassifiedIncrement;

  const localHistoryTruncation: LocalHistoryTruncationNotice = {
    runId,
    retainedLimit: limit,
    droppedCount: newDroppedCount,
    sequenceDomain,
    ...(seqRange ? { seqRange } : {}),
    ...(runSeqRange ? { runSeqRange } : {}),
    ...(nextRunSeqUnitId ? { runSeqUnitId: nextRunSeqUnitId } : {}),
    ...(sawUnattributedRunSeq ? { runSeqSawUnattributed: true } : {}),
    ...(runSeqSuppressedForMultiUnit ? { runSeqSuppressedForMultiUnit: true } : {}),
    ...(runSeqSuppressedForAmbiguousUnit ? { runSeqSuppressedForAmbiguousUnit: true } : {}),
    ...(expiredDetected ? { dedupIdentityExpired: true } : {}),
    ...(expiredDedupRecords > 0 ? { expiredDedupRecords } : {}),
    ...(unclassifiedAfterDedupExpiry > 0 ? { unclassifiedAfterDedupExpiry } : {}),
    detectedAt: sameRunPrev?.detectedAt ?? new Date().toISOString(),
  };

  return {
    events: retained,
    localHistoryTruncation,
    wasDuplicate: false,
  };
}

export function StoreProvider({ children }: { children: ReactNode }) {
  // Live client: created once, token stays in module memory (never stored).
  const [live] = useState<LiveClient>(() => createLiveClient());
  const [state, setState] = useState<AppState>(() => {
    let theme = initialState.theme;
    let welcomed = false;
    try {
      const saved = localStorage.getItem(THEME_KEY);
      if (saved === "dark" || saved === "light") {
        theme = saved;
      }
      welcomed = localStorage.getItem(WELCOME_KEY) === "1";
    } catch {
      /* ignore */
    }
    const initialRun = live.available ? { ...IDLE_RUN } : { ...FIXTURE_RUN };
    const initialAudits = live.available ? [] : [...FIXTURE_AUDITS];
    const initialStaging = live.available ? [] : [...FIXTURE_STAGING];
    return {
      ...initialState,
      theme,
      welcomed,
      run: initialRun,
      recentAudits: initialAudits,
      recentStaging: initialStaging,
    };
  });
  const [liveConnected, setLiveConnected] = useState(false);
  const [liveError, setLiveError] = useState<string | null>(null);
  const [actionInFlight, setActionInFlight] = useState(false);
  const [liveApproval, setLiveApproval] = useState<Store["liveApproval"]>(null);
  const [liveConsentRequest, setLiveConsentRequest] = useState<
    Store["liveConsentRequest"]
  >(null);
  const [pendingSyncApproval, setPendingSyncApproval] = useState<PendingSyncApprovalInfo | null>(null);
  const [liveMetadataPreview, setLiveMetadataPreview] = useState<MetadataPreview | null>(null);
  const [liveChunkPreview, setLiveChunkPreview] = useState<ChunkPreview | null>(null);
  const lastInstanceIdRef = useRef<string>("");
  const currentRunIdRef = useRef<string>(live.available ? "" : "run-fixture-001");
  const isStoppedRef = useRef<boolean>(false);
  const previousRunIdRef = useRef<string>("");
  const retiredRunIdsRef = useRef<Set<string>>(new Set());
  const deduplicatorRef = useRef<BoundedEventDeduplicator>(
    createBoundedEventDeduplicator(MAX_DEDUP_RECORDS),
  );
  const seenEventRunIdRef = useRef<string>("");

  const retireRunId = (id: string) => {
    if (id && !id.startsWith("run-fixture")) {
      retiredRunIdsRef.current.add(id);
      previousRunIdRef.current = id;
    }
  };

  const stateRef = useRef(state);
  stateRef.current = state;

  const reportTransportError = (err: TransportErrorEvent) => {
    setLiveConnected(false);
    if (err.error === "transport_eviction") {
      setLiveError("transport_eviction");
      setState((s) => ({
        ...s,
        transportEviction: {
          cursor: err.cursor,
          minSeq: err.min_seq,
          totalEvicted: err.total_evicted,
          detectedAt: new Date().toISOString(),
        },
      }));
      return;
    }
    setLiveError("transport_error");
  };

  const applyEvent = (event: RunEvent) => {
    if (!event || typeof event.kind !== "string" || !event.kind.trim()) {
      return;
    }
    const runId = typeof event.run_id === "string" ? event.run_id : "";
    const stage = typeof event.stage === "string" ? event.stage : "";
    const message = typeof event.message === "string" ? event.message : "";
    const extra = event as RunEvent & Record<string, unknown>;

    const activeRunId = currentRunIdRef.current;
    const isFixtureOrIdle = !activeRunId || activeRunId.startsWith("run-fixture");

    // 1. Run identity correlation:
    // When an active real run exists, every lifecycle and decision event must carry the exact matching run_id.
    // Events lacking a run_id or carrying a foreign run_id are rejected before state mutation or connection updates.
    if (!isFixtureOrIdle && (!runId || runId !== activeRunId)) {
      return;
    }

    // 2. Retired/previous-run rejection: If the event carries any previously retired run ID, it is stale.
    if (runId && (retiredRunIdsRef.current.has(runId) || (previousRunIdRef.current && runId === previousRunIdRef.current))) {
      return;
    }

    // 3. Idle / fixture gate: When no real run is active, ONLY a legitimate run_started event
    // with a valid non-empty run_id can initialize a new run. Ordinary events or events without
    // run_id cannot initialize or mutate the run state.
    if (isFixtureOrIdle && (event.kind !== "run_started" || !runId)) {
      return;
    }

    // 4. Stale event protection on stopped runs: If the active run has been stopped or rejected,
    // prevent delayed lifecycle events from reviving it to running.
    if (!isFixtureOrIdle && isStoppedRef.current && (!runId || runId === activeRunId)) {
      if (
        event.kind !== "stopped" &&
        event.kind !== "run_rejected" &&
        event.kind !== "error" &&
        event.kind !== "warning" &&
        event.kind !== "audit_persisted" &&
        event.kind !== "audit_failed"
      ) {
        return;
      }
    }

    // Connection-state ordering: Event is verified as valid for the current/new run;
    // mark connection live now without allowing rejected foreign/stale events to do so.
    setLiveConnected(true);

    if (event.kind === "run_started" && runId) {
      if (currentRunIdRef.current && currentRunIdRef.current !== runId) {
        retireRunId(currentRunIdRef.current);
      }
      currentRunIdRef.current = runId;
      isStoppedRef.current = false;
      setLiveApproval(null);
      setPendingSyncApproval(null);
      setLiveMetadataPreview(null);
      setLiveChunkPreview(null);
    } else if (
      event.kind === "stopped" ||
      event.kind === "run_rejected" ||
      event.kind === "error"
    ) {
      isStoppedRef.current = true;
    }

    const effectiveRunId = runId || currentRunIdRef.current;
    if (effectiveRunId && seenEventRunIdRef.current !== effectiveRunId) {
      deduplicatorRef.current.reset();
      seenEventRunIdRef.current = effectiveRunId;
    }
    const dedupRes = deduplicatorRef.current.evaluateAndRecord(event, effectiveRunId);
    if (dedupRes.status === "duplicate") {
      // Duplicate or replayed delivery of an already-received logical event within
      // the bounded dedup window: preserve retained events and counters unchanged.
      return;
    }

    // Retain a bounded, run-scoped event log for Current Audit + timeline.
    setState((s) => {
      const rid = typeof event.run_id === "string" ? event.run_id : "";
      const isFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
      if (!isFixture && (!rid || rid !== s.run.run_id)) {
        return s;
      }
      if (rid && (retiredRunIdsRef.current.has(rid) || (previousRunIdRef.current && rid === previousRunIdRef.current))) {
        return s;
      }
      if (isFixture && event.kind !== "run_started") {
        return s;
      }
      const isNewRun = event.kind === "run_started" && Boolean(rid) && (isFixture || s.run.run_id !== rid);
      const baseEvents = isFixture || isNewRun ? [] : s.runEvents;
      const retention = appendRunEventWithRetention(
        baseEvents,
        event,
        rid || effectiveRunId,
        isNewRun ? null : s.localHistoryTruncation,
        undefined,
        MAX_RUN_EVENTS,
        dedupRes,
      );
      return {
        ...s,
        runEvents: retention.events,
        localHistoryTruncation: retention.localHistoryTruncation,
        ...(isNewRun ? { transportEviction: null } : {}),
      };
    });

    // Stale event protection: If this run has been stopped or rejected,
    // prevent any delayed SSE events from reviving it to RUNNING or AWAITING_REVIEW.
    const isCurFixture = !stateRef.current.run.run_id || stateRef.current.run.run_id.startsWith("run-fixture");
    if (!isCurFixture && stateRef.current.run.stopped && (!runId || runId === stateRef.current.run.run_id)) {
      if (
        event.kind !== "stopped" &&
        event.kind !== "run_rejected" &&
        event.kind !== "error" &&
        event.kind !== "warning" &&
        event.kind !== "audit_persisted" &&
        event.kind !== "audit_failed"
      ) {
        return;
      }
    }
    if (
      event.kind === "status" &&
      (message.startsWith("retrieval strategy:") || message.startsWith("retrieval mode:"))
    ) {
      const effective = message.includes("semantic") ? "semantic" : "lexical";
      setState((s) => ({
        ...s,
        retrievalType: effective,
        run: {
          ...s.run,
          status: message,
          ...(typeof extra.snapshot_stale === "boolean" ? { snapshot_stale: extra.snapshot_stale } : {}),
          ...(typeof extra.index_fresh === "boolean" ? { index_fresh: extra.index_fresh } : {}),
          ...(typeof extra.snapshot_verified === "boolean" ? { snapshot_verified: extra.snapshot_verified } : {}),
          ...(typeof extra.sync_authorized === "boolean" ? { sync_authorized: extra.sync_authorized } : {}),
        },
      }));
      return;
    }
    if (event.kind === "sync_approval_required") {
      const vaultId = String(extra.vault_id ?? "");
      const approvalId = extra.approval_id !== undefined && extra.approval_id !== null
        ? String(extra.approval_id).trim()
        : "";
      const diff = extra.diff as VaultChangeDiff | undefined;
      if (!approvalId) {
        // Do not silently accept or dispatch a pending approval event without a valid non-empty approval ID.
        return;
      }
      if (runId && diff) {
        if (stateRef.current.run.stopped && (!runId || runId === stateRef.current.run.run_id)) {
          return;
        }
        setPendingSyncApproval({
          run_id: runId,
          vault_id: vaultId,
          approval_id: approvalId,
          diff,
          message: message || "Obsidian Vault changes detected — synchronization requires approval before retrieval",
          created_at: event.timestamp || new Date().toISOString(),
        });
        setState((s) => {
          if (s.run.stopped && (!runId || runId === s.run.run_id)) {
            return s;
          }
          return {
            ...s,
            run: {
              ...s.run,
              run_id: runId || s.run.run_id,
              status: "awaiting Vault synchronization approval",
            },
          };
        });
      }
      return;
    }
    if (event.kind === "human_review_required") {
      const proposalHash = String(extra.proposal_hash ?? "");
      if (proposalHash) {
        if (stateRef.current.run.stopped && (!runId || runId === stateRef.current.run.run_id)) {
          return;
        }
        const confScore = typeof extra.confidence_score === "number"
          ? extra.confidence_score
          : (extra.confidence_score !== undefined && extra.confidence_score !== null && String(extra.confidence_score).trim() !== "" ? Number(extra.confidence_score) : undefined);
        const confBand = String(
          extra.confidence_score_band ??
            (confScore !== undefined
              ? confScore >= 0.8
                ? "high"
                : confScore >= 0.5
                  ? "moderate"
                  : "low"
              : ""),
        );
        const classType = String(extra.classification_type ?? "");
        const action = String(extra.proposal_action ?? "");
        const isExecutable = extra.is_executable !== undefined ? Boolean(extra.is_executable) : action === "CREATE";
        const destination = String(extra.destination ?? "");
        const reason = String(extra.reason ?? "");
        const evidence = Array.isArray(extra.evidence) ? (extra.evidence as string[]) : [];
        const provenance = Array.isArray(extra.provenance) ? (extra.provenance as string[]) : [];
        const uncertainties = Array.isArray(extra.uncertainties) ? (extra.uncertainties as string[]) : [];
        const awaitingStatus = isExecutable
          ? "awaiting explicit approval"
          : "awaiting human review / acknowledgment";

        setLiveApproval({
          proposal_hash: proposalHash,
          query_unit_id: String(extra.query_unit_id ?? ""),
          proposal_action: action,
          title: String(extra.title ?? ""),
          body: String(extra.body ?? ""),
          confidence_level: String(extra.confidence_level ?? ""),
          confidence_score: confScore,
          confidence_score_band: confBand,
          classification_type: classType,
          destination,
          reason,
          evidence,
          provenance,
          uncertainties,
          is_executable: isExecutable,
        });
        setState((s) => {
          if (s.run.stopped && (!runId || runId === s.run.run_id)) {
            return s;
          }
          return {
            ...s,
            run: {
              ...s.run,
              run_id: runId || s.run.run_id,
              proposal_action:
                (action as CurrentRunView["proposal_action"]) ||
                s.run.proposal_action,
              classification_type: classType,
              proposal_title: String(extra.title ?? s.run.proposal_title),
              proposal_body: String(extra.body ?? s.run.proposal_body),
              confidence_level: String(extra.confidence_level ?? "") as CurrentRunView["confidence_level"],
              confidence_score: confScore,
              confidence_score_band: confBand,
              proposal_hash: proposalHash,
              destination,
              reason,
              evidence,
              provenance,
              uncertainties,
              is_executable: isExecutable,
              review_state: "live_awaiting_review",
              current_stage: "human_review",
              status: awaitingStatus,
              error: null,
            },
          };
        });
      }
      return;
    }
    if (event.kind === "consent_required") {
      const consentId = String(extra.consent_id ?? "");
      if (consentId) {
        if (stateRef.current.run.stopped && (!runId || runId === stateRef.current.run.run_id)) {
          return;
        }
        setLiveConsentRequest({ consent_id: consentId, message });
        setState((s) => {
          if (s.run.stopped && (!runId || runId === s.run.run_id)) {
            return s;
          }
          return {
            ...s,
            run: { ...s.run, review_state: "live_consent_required" },
          };
        });
      }
      return;
    }
    if (event.kind === "approval_decided") {
      setLiveApproval(null);
      setState((s) => {
        if (s.run.stopped && (!runId || runId === s.run.run_id)) {
          return s;
        }
        const isApprove = /approve/i.test(message);
        const isReject = /reject/i.test(message);
        const isAck = /acknowledged|ack/i.test(message);
        const nextReviewState = isApprove
          ? "live_approved"
          : isReject
            ? "live_rejected"
            : isAck
              ? "live_acknowledged"
              : s.run.review_state;
        const nextStatus = isApprove
          ? "proposal approved"
          : isReject
            ? "proposal rejected"
            : isAck
              ? "proposal acknowledged"
              : message || s.run.status;
        return {
          ...s,
          run: {
            ...s.run,
            review_state: nextReviewState,
            status: nextStatus,
            accepted: isAck ? true : s.run.accepted,
          },
        };
      });
      return;
    }
    if (
      event.kind === "run_started" ||
      event.kind === "run_completed" ||
      event.kind === "stage_started" ||
      event.kind === "stage_completed" ||
      event.kind === "revalidation_result" ||
      event.kind === "execution_result" ||
      event.kind === "status" ||
      event.kind === "completed"
    ) {
      setState((s) => {
        const isFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
        // Prevent uncorrelated events or events from a different run from corrupting the active run
        if (!isFixture && (!runId || runId !== s.run.run_id)) {
          return s;
        }
        if (runId && (retiredRunIdsRef.current.has(runId) || (previousRunIdRef.current && runId === previousRunIdRef.current))) {
          return s;
        }
        if (isFixture && event.kind !== "run_started") {
          return s;
        }
        // Prevent stale events from reviving a run that was stopped or rejected
        if (s.run.stopped && (!runId || runId === s.run.run_id)) {
          return s;
        }
        const validEventSourceType =
          event.kind === "status" &&
          stage === "input" &&
          event.operation === "source_selection" &&
          event.phase === "completed" &&
          isSupportedInputSource(event.source_type)
            ? event.source_type
            : event.kind === "stage_completed" &&
                stage === "input" &&
                isSupportedInputSource(event.source_type)
              ? event.source_type
              : undefined;
        const validEventInputType =
          event.kind === "status" &&
          stage === "input" &&
          event.operation === "encoding_boundary" &&
          event.phase === "completed" &&
          isSupportedInputType(event.input_type)
            ? event.input_type
            : event.kind === "stage_completed" &&
                stage === "input" &&
                isSupportedInputType(event.input_type)
              ? event.input_type
              : undefined;
        return {
          ...s,
          run: {
            ...s.run,
            run_id: runId || s.run.run_id,
            current_stage: stage || (event.kind === "run_started" ? (stage || "input") : s.run.current_stage),
            status: message || s.run.status,
            stopped: false,
            stop_reason: event.kind === "run_started" ? "" : s.run.stop_reason,
            audit_status: event.kind === "run_started" ? "pending" : s.run.audit_status,
            ...(event.kind === "run_started"
              ? {
                  proposal_action: "" as CurrentRunView["proposal_action"],
                  classification_type: "",
                  proposal_title: "",
                  proposal_body: "",
                  proposal_hash: "",
                  confidence_level: "" as CurrentRunView["confidence_level"],
                  confidence_score: undefined,
                  confidence_score_band: "",
                  filter_verdict: "" as CurrentRunView["filter_verdict"],
                  review_state: "awaiting_review" as CurrentRunView["review_state"],
                  is_executable: undefined,
                  source_type: undefined,
                  input_type: undefined,
                  input_id: undefined,
                  input_hash: undefined,
                  snapshot_stale: undefined,
                  index_fresh: undefined,
                  snapshot_verified: undefined,
                  sync_authorized: undefined,
                }
              : {}),
            ...(validEventSourceType ? { source_type: validEventSourceType } : {}),
            ...(validEventInputType ? { input_type: validEventInputType } : {}),
            ...(typeof extra.input_id === "string" && extra.input_id ? { input_id: extra.input_id } : {}),
            ...(typeof extra.input_hash === "string" && extra.input_hash ? { input_hash: extra.input_hash } : {}),
            ...(typeof extra.snapshot_stale === "boolean" ? { snapshot_stale: extra.snapshot_stale } : {}),
            ...(typeof extra.index_fresh === "boolean" ? { index_fresh: extra.index_fresh } : {}),
            ...(typeof extra.snapshot_verified === "boolean" ? { snapshot_verified: extra.snapshot_verified } : {}),
            ...(typeof extra.sync_authorized === "boolean" ? { sync_authorized: extra.sync_authorized } : {}),
          },
        };
      });
      if (event.kind === "completed" || event.kind === "run_completed") {
        setPendingSyncApproval(null);
        void refreshJournalsQuiet();
      } else if (event.kind === "stage_completed" && stage === "ingestion" && live.available) {
        const expectedRid = runId || currentRunIdRef.current;
        void live
          .state()
          .then((st) => {
            const cp = st?.chunk_preview ?? null;
            if (cp && Array.isArray(cp.items) && cp.items.length > 0) {
              if (!expectedRid || !cp.run_id || cp.run_id === expectedRid) {
                setLiveChunkPreview({
                  run_id: String(cp.run_id || ""),
                  chunk_count: typeof cp.chunk_count === "number" ? cp.chunk_count : cp.items.length,
                  items: cp.items.map((item) => ({
                    chunk_id: String(item.chunk_id || ""),
                    position: Number(item.position || 0),
                    section: String(item.section || ""),
                    char_count: Number(item.char_count || 0),
                    dir: item.dir === "rtl" ? "rtl" : "ltr",
                    text: String(item.text || ""),
                  })),
                });
              }
            }
            const p = st?.metadata_preview ?? null;
            if (!p || typeof p.rendered_block !== "string") return;
            if (expectedRid && p.run_id && p.run_id !== expectedRid) return;
            setLiveMetadataPreview({
              run_id: String(p.run_id || ""),
              staging_language: p.staging_language === "fa" ? "fa" : "en",
              rendered_block: p.rendered_block,
            });
          })
          .catch(() => {
            /* non-fatal ephemeral preview fetch */
          });
      }
      return;
    }
    if (event.kind === "audit_persisted") {
      const isEmergency =
        event.audit_mode === "emergency" ||
        event.audit_partition === "errors" ||
        /emergency/i.test(message) ||
        event.operation === "emergency";
      setState((s) => {
        const isFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
        if (!isFixture && (!runId || runId !== s.run.run_id)) {
          return s;
        }
        return {
          ...s,
          run: {
            ...s.run,
            audit_status: isEmergency ? "emergency_persisted" : "normal_persisted",
          },
        };
      });
      void refreshJournalsQuiet();
      return;
    }
    if (event.kind === "audit_failed") {
      setState((s) => {
        const isFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
        if (!isFixture && (!runId || runId !== s.run.run_id)) {
          return s;
        }
        return {
          ...s,
          run: {
            ...s.run,
            audit_status: "persistence_failed",
          },
        };
      });
      return;
    }
    if (event.kind === "warning") {
      setState((s) => {
        const isFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
        // If this warning is uncorrelated or belongs to a different run, ignore it.
        if (!isFixture && (!runId || runId !== s.run.run_id)) {
          return s;
        }
        if (runId && (retiredRunIdsRef.current.has(runId) || (previousRunIdRef.current && runId === previousRunIdRef.current))) {
          return s;
        }
        if (isFixture) {
          return s;
        }
        return {
          ...s,
          run: {
            ...s.run,
            run_id: runId || s.run.run_id,
            current_stage: s.run.stopped
              ? s.run.current_stage
              : (s.run.current_stage || stage || "input"),
            stopped: s.run.stopped,
            stop_reason: s.run.stop_reason,
            status: message || s.run.status,
          },
        };
      });
      return;
    }
    if (event.kind === "stage_failed") {
      setState((s) => {
        const isFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
        if (!isFixture && (!runId || runId !== s.run.run_id)) {
          return s;
        }
        if (runId && (retiredRunIdsRef.current.has(runId) || (previousRunIdRef.current && runId === previousRunIdRef.current))) {
          return s;
        }
        if (isFixture) {
          return s;
        }
        if (s.run.stopped && (!runId || runId === s.run.run_id)) {
          return s;
        }
        return {
          ...s,
          inputErrorCode: event.error_code ?? s.inputErrorCode,
          run: {
            ...s.run,
            run_id: runId || s.run.run_id,
            current_stage: stage || s.run.current_stage,
            status: message || s.run.status,
            ...(typeof extra.input_id === "string" && extra.input_id ? { input_id: extra.input_id } : {}),
            ...(typeof extra.input_hash === "string" && extra.input_hash ? { input_hash: extra.input_hash } : {}),
          },
        };
      });
      return;
    }
    if (
      event.kind === "run_rejected" ||
      event.kind === "stopped" ||
      event.kind === "error"
    ) {
      const isFixture = !stateRef.current.run.run_id || stateRef.current.run.run_id.startsWith("run-fixture");
      if (!isFixture && (!runId || runId !== stateRef.current.run.run_id)) {
        return;
      }
      setPendingSyncApproval(null);
      setLiveApproval(null);
      const isPausedRun = event.kind === "run_rejected" && stage === "paused";
      const outcome = (event.outcome as AppState["inputOutcome"]) ||
        (event.kind === "stopped" ? "STOPPED" : "REJECTED");
      setState((s) => {
        const sIsFixture = !s.run.run_id || s.run.run_id.startsWith("run-fixture");
        if (!sIsFixture && (!runId || runId !== s.run.run_id)) {
          return s;
        }
        if (isPausedRun) {
          return {
            ...s,
            inputOutcome: null,
            inputErrorCode: event.error_code ?? null,
            inputRecoveryOptions: event.recovery_options ?? ["retry", "fix_input", "stop"],
            coreErrorDetails: event.core_error_details ?? null,
            safeStop: null,
            run: {
              ...s.run,
              run_id: runId || s.run.run_id,
              current_stage: "paused",
              stopped: true,
              stop_reason: message,
              status: message || s.run.status,
              ...(typeof event.input_id === "string" && event.input_id ? { input_id: event.input_id } : {}),
              ...(typeof event.input_hash === "string" && event.input_hash ? { input_hash: event.input_hash } : {}),
            },
          };
        }
        const restoreDraft =
          outcome === "NEEDS_CLARIFICATION" &&
          !s.composerText &&
          Boolean(s.lastSubmittedText);
        return {
          ...s,
          inputOutcome: outcome,
          inputErrorCode: event.error_code ?? null,
          inputRecoveryOptions: event.recovery_options ?? ["fix_input", "stop"],
          coreErrorDetails: null,
          ...(restoreDraft
            ? { composerOpen: true, composerText: s.lastSubmittedText }
            : {}),
          run: {
            ...s.run,
            run_id: runId || s.run.run_id,
            current_stage: stage || s.run.current_stage || "input",
            stopped: true,
            stop_reason: message,
            status: message || s.run.status,
            ...(typeof event.input_id === "string" && event.input_id ? { input_id: event.input_id } : {}),
            ...(typeof event.input_hash === "string" && event.input_hash ? { input_hash: event.input_hash } : {}),
          },
        };
      });
      return;
    }
  };

  const refreshJournalsQuiet = async () => {
    if (!live.available) return;
    try {
      const data = await live.journals();
      setState((s) => ({
        ...s,
        recentAudits: (data?.audits || []).map((a) => ({
          id: a.record_id,
          timestamp: a.timestamp,
          statusKey:
            a.outcome === "passed" || a.outcome === "executed"
              ? "journal.passed"
              : a.outcome === "staged_audit_pending"
                ? "journal.auditPending"
                : a.outcome === "staging_unlinked"
                  ? "journal.stagingOrphan"
                  : "journal.failed",
          stagingNoteKey: a.staging_available
            ? "journal.stagingAvailable"
            : "journal.stagingNotCreated",
          runId: a.run_id || undefined,
          proposalHash: a.proposal_hash || undefined,
          proposal_hash: a.proposal_hash || undefined,
          record_id: a.record_id,
          artifactReference: a.artifact_reference || undefined,
          digest: a.digest,
          title: a.title,
          summary: a.summary,
          staging_available: a.staging_available,
          narrative: a.narrative,
          narrative_language: a.narrative_language,
          emergency: a.emergency,
          inputId: extractAuditInputId(a),
          inputHash: a.input_hash || undefined,
          sourceType: extractAuditSourceType(a),
        })),
        recentStaging: (data?.staging || []).map((r) => ({
          id: r.record_id,
          timestamp: r.timestamp,
          statusKey:
            r.outcome === "staged_audit_pending"
              ? "journal.auditPending"
              : r.outcome === "staging_unlinked"
                ? "journal.stagingOrphan"
                : r.staging_available
                  ? "journal.staged"
                  : "journal.failed",
          stagingNoteKey: null,
          runId: r.run_id || undefined,
          proposalHash: r.proposal_hash || undefined,
          proposal_hash: r.proposal_hash || undefined,
          record_id: r.record_id,
          artifactReference: r.artifact_reference || undefined,
          title: r.title,
          excerpt: r.excerpt,
          staging_available: r.staging_available,
          emergency: r.emergency,
        })),
      }));
    } catch {
      /* journals are observational; stream stays authoritative */
    }
  };

  const startLiveRunFn = async (inputText: string) => {
    if (stateRef.current.run.run_id && !stateRef.current.run.run_id.startsWith("run-fixture")) {
      retireRunId(stateRef.current.run.run_id);
    }
    if (currentRunIdRef.current && !currentRunIdRef.current.startsWith("run-fixture")) {
      retireRunId(currentRunIdRef.current);
    }
    currentRunIdRef.current = "";
    isStoppedRef.current = false;
    deduplicatorRef.current.reset();
    seenEventRunIdRef.current = "";
    setState((s) => ({
      ...s,
      lastSubmittedText: inputText,
      inputOutcome: null,
      inputErrorCode: null,
      inputRecoveryOptions: [],
      coreErrorDetails: null,
      safeStop: null,
    }));
    if (!live.available) {
      setLiveError("connection_unavailable");
      setState((s) => ({
        ...s,
        run: {
          ...IDLE_RUN,
          current_stage: "input",
          stopped: true,
          stop_reason: "Backend connection is unavailable",
          status: "Backend not connected",
        },
        inputOutcome: "ERROR",
        inputErrorCode: "connection_unavailable",
      }));
      return;
    }
    setLiveError(null);
    setLiveApproval(null);
    setPendingSyncApproval(null);
    setLiveMetadataPreview(null);
    setLiveChunkPreview(null);
    setState((s) => ({
      ...s,
      runEvents: [],
      transportEviction: null,
      localHistoryTruncation: null,
      inputOutcome: null,
      inputErrorCode: null,
      inputRecoveryOptions: [],
      coreErrorDetails: null,
      safeStop: null,
      run: {
        ...s.run,
        run_id: "",
        current_stage: "input",
        status: "submitted — validating input",
        stopped: false,
        stop_reason: "",
        review_state: "awaiting_review",
        error: null,
        proposal_action: "" as CurrentRunView["proposal_action"],
        classification_type: "",
        proposal_title: "",
        proposal_body: "",
        proposal_hash: "",
        confidence_level: "" as CurrentRunView["confidence_level"],
        confidence_score: undefined,
        confidence_score_band: "",
        filter_verdict: "" as CurrentRunView["filter_verdict"],
        is_executable: undefined,
        source_type: undefined,
        input_type: undefined,
        input_id: undefined,
        input_hash: undefined,
        snapshot_stale: undefined,
        index_fresh: undefined,
        snapshot_verified: undefined,
        sync_authorized: undefined,
      },
    }));
    try {
      const res = await live.startRun({
        input_text: inputText,
        source_mode: state.sourceMode === "vault" ? "personal_vault" : "examples",
        retrieval_mode: state.retrievalType,
        app_language: state.appLanguage,
        staging_language: state.stagingLanguage,
        audit_language: state.auditLanguage,
        source_type: ACTIVE_INPUT_SOURCE,
        input_type: ACTIVE_INPUT_TYPE,
      });
      if (res.run_id) {
        if (currentRunIdRef.current && currentRunIdRef.current !== res.run_id) {
          retireRunId(currentRunIdRef.current);
        }
        currentRunIdRef.current = res.run_id;
        isStoppedRef.current = false;
      }
      setState((s) => {
        const matchingEvents = s.runEvents.filter((ev) => !ev.run_id || ev.run_id === res.run_id);
        const alreadyAdvanced = s.run.run_id === res.run_id && s.run.current_stage !== "input";
        return {
          ...s,
          runEvents: matchingEvents,
          run: {
            ...s.run,
            run_id: res.run_id,
            ...(isSupportedInputSource(res.source_type) ? { source_type: res.source_type } : {}),
            ...(isSupportedInputType(res.input_type) ? { input_type: res.input_type } : {}),
            ...(res.input_id ? { input_id: res.input_id } : {}),
            current_stage: alreadyAdvanced ? s.run.current_stage : "input",
            status: alreadyAdvanced
              ? s.run.status
              : (
                "submitted — validating input (retrieval: " +
                (res.retrieval_mode ?? state.retrievalType) +
                ")"
              ),
            stopped: s.run.run_id === res.run_id ? s.run.stopped : false,
            stop_reason: s.run.run_id === res.run_id ? s.run.stop_reason : "",
            review_state: alreadyAdvanced ? s.run.review_state : "awaiting_review",
            error: null,
          },
        };
      });
    } catch (e) {
      const rawMsg = (e as Error)?.message ?? "backend_error";
      const apiKind = (e as { kind?: string })?.kind ?? rawMsg;
      const apiCode = (e as { errorCode?: string })?.errorCode;
      const apiDetail = (e as { detail?: string })?.detail;
      const displayMsg =
        apiCode === "run_blocked_reindex_in_progress"
          ? translate(stateRef.current.appLanguage, ERROR_CODE_TO_KEY[apiCode])
          : (apiDetail || rawMsg);
      const isValidation = apiKind === "validation_error";
      setLiveError(displayMsg);
      setState((s) => ({
        ...s,
        inputOutcome: isValidation ? "REJECTED" : "ERROR",
        inputErrorCode: apiCode || apiKind || "backend_error",
        inputRecoveryOptions: isValidation ? ["fix_input", "stop"] : ["retry", "stop"],
        run: {
          ...s.run,
          stopped: true,
          stop_reason: displayMsg,
          status: displayMsg,
        },
      }));
    }
  };

  const value = useMemo<Store>(
    () => ({
      state,
      setTheme: (theme) => {
        // Theme only; never secrets/paths.
        try {
          localStorage.setItem(THEME_KEY, theme);
        } catch {
          /* ignore */
        }
        setState((s) => ({ ...s, theme }));
      },
      setAppLanguage: (appLanguage) => {
        setState((s) => ({ ...s, appLanguage }));
        if (live.available) {
          live.updateConfig({ app_language: appLanguage })
            .then(() => setLiveError(null))
            .catch((e) => setLiveError((e as Error)?.message || "connection_unavailable"));
        }
      },
      setStagingLanguage: (stagingLanguage) => {
        setState((s) => ({ ...s, stagingLanguage }));
        if (live.available) {
          live.updateConfig({ staging_language: stagingLanguage })
            .then(() => {
              setLiveError(null);
              void live
                .state()
                .then((st) => {
                  const cp = st?.chunk_preview ?? null;
                  if (cp && Array.isArray(cp.items) && cp.items.length > 0) {
                    setLiveChunkPreview({
                      run_id: String(cp.run_id || ""),
                      chunk_count: typeof cp.chunk_count === "number" ? cp.chunk_count : cp.items.length,
                      items: cp.items.map((item) => ({
                        chunk_id: String(item.chunk_id || ""),
                        position: Number(item.position || 0),
                        section: String(item.section || ""),
                        char_count: Number(item.char_count || 0),
                        dir: item.dir === "rtl" ? "rtl" : "ltr",
                        text: String(item.text || ""),
                      })),
                    });
                  }
                  const p = st?.metadata_preview ?? null;
                  if (p && typeof p.rendered_block === "string") {
                    setLiveMetadataPreview({
                      run_id: String(p.run_id || ""),
                      staging_language: p.staging_language === "fa" ? "fa" : "en",
                      rendered_block: p.rendered_block,
                    });
                  } else {
                    setLiveMetadataPreview(null);
                  }
                })
                .catch(() => {
                  /* non-fatal preview refresh */
                });
            })
            .catch((e) => setLiveError((e as Error)?.message || "connection_unavailable"));
        }
      },
      setAuditLanguage: (auditLanguage) => {
        setState((s) => ({ ...s, auditLanguage }));
        if (live.available) {
          live.updateConfig({ audit_language: auditLanguage })
            .then(() => setLiveError(null))
            .catch((e) => setLiveError((e as Error)?.message || "connection_unavailable"));
        }
      },
      setSourceMode: (sourceMode) => {
        setState((s) => ({ ...s, sourceMode }));
        if (live.available) {
          live.updateConfig({ source_mode: sourceMode === "vault" ? "personal_vault" : "examples" })
            .then(() => setLiveError(null))
            .catch((e) => setLiveError((e as Error)?.message || "connection_unavailable"));
        }
      },
      setRetrievalType: (retrievalType) => {
        setState((s) => ({ ...s, retrievalType }));
        if (live.available) {
          live.updateConfig({ retrieval_mode: retrievalType })
            .then(() => setLiveError(null))
            .catch((e) => setLiveError((e as Error)?.message || "connection_unavailable"));
        }
      },
      setLlmMode: (llmMode) => {
        const prevLlmMode = stateRef.current.llmMode;
        if (llmMode === prevLlmMode) return;
        const providerMap: Record<AppState["llmMode"], "ollama" | "cloud" | "disabled"> = {
          local: "ollama",
          cloud: "cloud",
          disabled: "disabled",
        };
        setState((s) => ({ ...s, llmMode }));
        if (live.available) {
          live.updateConfig({ llm: { provider: providerMap[llmMode] } })
            .then(() => setLiveError(null))
            .catch((e) => {
              setState((s) => ({ ...s, llmMode: prevLlmMode }));
              setLiveError((e as Error)?.message || "connection_unavailable");
            });
        }
      },
      // Mock-only transitions, clearly prefixed.
      mockApprove: () =>
        setState((s) => ({ ...s, run: { ...s.run, review_state: "mock_approved" } })),
      mockReject: () =>
        setState((s) => ({ ...s, run: { ...s.run, review_state: "mock_rejected" } })),
      mockEdit: (body) =>
        setState((s) => ({
          ...s,
          run: {
            ...s.run,
            edited_body: body,
            is_executable: s.run.proposal_action === "CREATE",
            review_state: "mock_edited_stale",
          },
        })),
      setComposer: (open, text) =>
        setState((s) => ({ ...s, composerOpen: open, composerText: text ?? s.composerText })),
      rotateJournal: () =>
        setState((s) => ({
          ...s,
          journalIndex: (s.journalIndex + 1) % Math.max(1, s.recentAudits.length),
        })),
      stepJournal: (delta) =>
        setState((s) => {
          const n = Math.max(1, s.recentAudits.length);
          return { ...s, journalIndex: (s.journalIndex + delta + n) % n };
        }),
      setWelcomed: () => {
        try {
          localStorage.setItem(WELCOME_KEY, "1");
        } catch {
          /* ignore */
        }
        setState((s) => ({ ...s, welcomed: true }));
      },
      // §§15–21: mock safe-stop only; Fix keeps SAME run_id (resume), Stop ends it.
      mockSafeStop: (stage, reason, fixTarget) =>
        setState((s) => ({
          ...s,
          run: { ...s.run, stopped: true, stop_reason: reason },
          safeStop: {
            runId: s.run.run_id,
            stage,
            reason,
            fixLabelKey: "ui.safestop.fix",
            fixTarget,
            userChoice: "undecided",
            resumed: false,
          },
        })),
      mockFix: () =>
        setState((s) =>
          s.safeStop === null
            ? s
            : {
                ...s,
                run: { ...s.run, stopped: false, stop_reason: "" },
                safeStop: { ...s.safeStop, userChoice: "fix", resumed: true },
              },
        ),
      mockStopProcess: () =>
        setState((s) =>
          s.safeStop === null
            ? s
            : {
                ...s,
                safeStop: { ...s.safeStop, userChoice: "stop", resumed: false },
              },
        ),
      mockSubmitInput: (text: string) => {
        // Truth-in-representation: never synthesize fake proposals or mock events.
        // Delegate directly to authoritative backend execution.
        const trimmed = text.trim();
        if (!trimmed) return;
        void startLiveRunFn(trimmed);
      },
      mockOnboardingChoice: (key, value) =>
        setState((s) => ({ ...s, onboarding: { ...s.onboarding, [key]: value } })),
      mockDismissOnboarding: (key) =>
        setState((s) => ({ ...s, onboarding: { ...s.onboarding, [key]: true } })),
      mockEngineChoice: (status, selected) =>
        setState((s) => ({
          ...s,
          vectorEngine: { ...s.vectorEngine, status, selected: selected ?? s.vectorEngine.selected },
          vectorIndex: {
            ...s.vectorIndex,
            status: status === "ready" ? "configured_empty" : status === "alternate_configured" ? "configured_empty" : "engine_unavailable",
            engine: selected ?? s.vectorEngine.selected,
          },
        })),
      // Live launcher wiring (Increment 1); fixtures stay for demo/tests.
      liveAvailable: live.available,
      liveConnected,
      liveError,
      liveApproval,
      liveConsentRequest,
      startLiveRun: startLiveRunFn,
      fixInput: () => {
        if (stateRef.current.run.run_id && !stateRef.current.run.run_id.startsWith("run-fixture")) {
          retireRunId(stateRef.current.run.run_id);
        }
        if (currentRunIdRef.current && !currentRunIdRef.current.startsWith("run-fixture")) {
          retireRunId(currentRunIdRef.current);
        }
        currentRunIdRef.current = "";
        isStoppedRef.current = false;
        setPendingSyncApproval(null);
        setState((s) => ({
          ...s,
          composerOpen: true,
          composerText: s.lastSubmittedText || s.composerText,
          inputOutcome: null,
          inputErrorCode: null,
          safeStop: null,
          run: {
            ...IDLE_RUN,
            run_id: "",
            current_stage: "",
            stopped: false,
            stop_reason: "",
            status: "",
          },
        }));
      },
      retryLastInput: async () => {
        const textToRetry = state.lastSubmittedText;
        if (!textToRetry) return;
        if (stateRef.current.run.run_id && !stateRef.current.run.run_id.startsWith("run-fixture")) {
          retireRunId(stateRef.current.run.run_id);
        }
        if (currentRunIdRef.current && !currentRunIdRef.current.startsWith("run-fixture")) {
          retireRunId(currentRunIdRef.current);
        }
        currentRunIdRef.current = "";
        isStoppedRef.current = false;
        deduplicatorRef.current.reset();
        seenEventRunIdRef.current = "";
        if (!live.available) {
          setLiveError("connection_unavailable");
          setState((s) => ({
            ...s,
            run: {
              ...IDLE_RUN,
              current_stage: "input",
              stopped: true,
              stop_reason: "Backend connection is unavailable",
              status: "Backend not connected",
            },
            inputOutcome: "ERROR",
            inputErrorCode: "connection_unavailable",
          }));
          return;
        }
        setLiveError(null);
        setLiveApproval(null);
        setPendingSyncApproval(null);
        setState((s) => ({
          ...s,
          runEvents: [],
          transportEviction: null,
          localHistoryTruncation: null,
          inputOutcome: null,
          inputErrorCode: null,
          run: {
            ...s.run,
            run_id: "",
            current_stage: "input",
            status: "submitted retry — validating input",
            stopped: false,
            stop_reason: "",
            review_state: "awaiting_review",
            error: null,
            classification_type: "",
            confidence_level: "" as CurrentRunView["confidence_level"],
            confidence_score: undefined,
            confidence_score_band: "",
            source_type: undefined,
            input_type: undefined,
            input_id: undefined,
            input_hash: undefined,
            snapshot_stale: undefined,
            index_fresh: undefined,
            snapshot_verified: undefined,
            sync_authorized: undefined,
          },
        }));
        try {
          const res = await live.startRun({
            input_text: textToRetry,
            source_mode: state.sourceMode === "vault" ? "personal_vault" : "examples",
            retrieval_mode: state.retrievalType,
            app_language: state.appLanguage,
            staging_language: state.stagingLanguage,
            audit_language: state.auditLanguage,
            source_type: ACTIVE_INPUT_SOURCE,
            input_type: ACTIVE_INPUT_TYPE,
          });
          if (res.run_id) {
            if (currentRunIdRef.current && currentRunIdRef.current !== res.run_id) {
              retireRunId(currentRunIdRef.current);
            }
            currentRunIdRef.current = res.run_id;
            isStoppedRef.current = false;
          }
          setState((s) => {
            const matchingEvents = s.runEvents.filter((ev) => !ev.run_id || ev.run_id === res.run_id);
            const alreadyAdvanced = s.run.run_id === res.run_id && s.run.current_stage !== "input";
            return {
              ...s,
              runEvents: matchingEvents,
              inputOutcome: null,
              inputErrorCode: null,
              run: {
                ...s.run,
                run_id: res.run_id,
                ...(isSupportedInputSource(res.source_type) ? { source_type: res.source_type } : {}),
                ...(isSupportedInputType(res.input_type) ? { input_type: res.input_type } : {}),
                ...(res.input_id ? { input_id: res.input_id } : {}),
                current_stage: alreadyAdvanced ? s.run.current_stage : "input",
                status: alreadyAdvanced ? s.run.status : "submitted retry — validating input",
                stopped: s.run.run_id === res.run_id ? s.run.stopped : false,
                stop_reason: s.run.run_id === res.run_id ? s.run.stop_reason : "",
                review_state: alreadyAdvanced ? s.run.review_state : "awaiting_review",
                error: null,
              },
            };
          });
        } catch (e) {
          const rawMsg = (e as Error)?.message ?? "backend_error";
          const apiKind = (e as { kind?: string })?.kind ?? rawMsg;
          const apiCode = (e as { errorCode?: string })?.errorCode;
          const apiDetail = (e as { detail?: string })?.detail;
          const displayMsg = apiDetail || rawMsg;
          const isValidation = apiKind === "validation_error";
          setLiveError(displayMsg);
          setState((s) => ({
            ...s,
            inputOutcome: isValidation ? "REJECTED" : "ERROR",
            inputErrorCode: apiCode || apiKind || "backend_error",
            inputRecoveryOptions: isValidation ? ["fix_input", "stop"] : ["retry", "stop"],
            run: {
              ...s.run,
              stopped: true,
              stop_reason: displayMsg,
              status: displayMsg,
            },
          }));
        }
      },
      dismissRunOutcome: () => {
        if (stateRef.current.run.run_id && !stateRef.current.run.run_id.startsWith("run-fixture")) {
          retireRunId(stateRef.current.run.run_id);
        }
        if (currentRunIdRef.current && !currentRunIdRef.current.startsWith("run-fixture")) {
          retireRunId(currentRunIdRef.current);
        }
        currentRunIdRef.current = "";
        isStoppedRef.current = false;
        setLiveError(null);
        setPendingSyncApproval(null);
        setLiveMetadataPreview(null);
        setLiveChunkPreview(null);
        setState((s) => ({
          ...s,
          runEvents: [],
          inputOutcome: null,
          inputErrorCode: null,
          coreErrorDetails: null,
          run: {
            ...IDLE_RUN,
            run_id: "",
          },
        }));
      },
      cancelActiveRun: async () => {
        isStoppedRef.current = true;
        setPendingSyncApproval(null);
        if (live.available && state.run.run_id) {
          try {
            await live.cancel({ run_id: state.run.run_id });
          } catch {
            /* ignore */
          }
        }
        setState((s) => ({
          ...s,
          run: {
            ...s.run,
            stopped: true,
            stop_reason: "Operation cancelled by user",
            status: "stopped by user",
          },
          inputOutcome: "STOPPED",
        }));
      },
      liveApprove: async (decision) => {
        if (!live.available || !liveApproval) return;
        if (!state.run.run_id) {
          setLiveError("Missing run ID for approval");
          return;
        }
        setLiveError(null);
        setActionInFlight(true);
        try {
          await live.approve({
            proposal_hash: liveApproval.proposal_hash,
            query_unit_id: liveApproval.query_unit_id,
            decision,
            run_id: state.run.run_id,
            proposal_action: liveApproval.proposal_action,
          });
          setState((s) => ({
            ...s,
            run: {
              ...s.run,
              review_state:
                decision === "approve" ? "live_approved" : "live_rejected",
              status: decision === "approve" ? "proposal approved" : "proposal rejected",
            },
          }));
          setLiveApproval(null);
          void refreshJournalsQuiet();
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        } finally {
          setActionInFlight(false);
        }
      },
      liveEditProposal: async (title, body, reason) => {
        if (!live.available || !liveApproval) return;
        setLiveError(null);
        setActionInFlight(true);
        try {
          const res = await live.editProposal({
            title,
            body,
            reason,
            proposal_hash: liveApproval.proposal_hash,
          });
          // The backend returns the authoritative edited proposal with a
          // recomputed hash; the UI reflects it and stays in review state,
          // requiring a fresh explicit approval before any execution.
          const baseProv = Array.isArray(liveApproval.provenance) ? [...liveApproval.provenance] : [];
          if (res.supersedes) {
            const supTag = `supersedes:${res.supersedes}`;
            if (!baseProv.includes(supTag)) {
              baseProv.push(supTag);
            }
          }
          setLiveApproval({
            proposal_hash: res.proposal_hash,
            query_unit_id: res.query_unit_id,
            proposal_action: res.proposal_action,
            title: res.title,
            body: res.body,
            confidence_level: res.confidence_level,
            confidence_score: liveApproval.confidence_score,
            confidence_score_band: liveApproval.confidence_score_band,
            classification_type: liveApproval.classification_type,
            destination: liveApproval.destination,
            reason: reason || liveApproval.reason,
            evidence: liveApproval.evidence,
            provenance: baseProv,
            uncertainties: liveApproval.uncertainties,
            is_executable: res.proposal_action === "CREATE",
          });
          setState((s) => ({
            ...s,
            run: {
              ...s.run,
              proposal_action: res.proposal_action,
              proposal_title: res.title,
              proposal_body: res.body,
              edited_body: res.body,
              proposal_hash: res.proposal_hash,
              provenance: baseProv,
              review_state: "live_awaiting_review",
              is_executable: res.proposal_action === "CREATE",
              status: res.proposal_action === "CREATE"
                ? "proposal edited — fresh approval required"
                : "proposal edited — acknowledgment required",
            },
          }));
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        } finally {
          setActionInFlight(false);
        }
      },
      liveAccept: async () => {
        if (!live.available) return;
        const proposalHash = liveApproval?.proposal_hash || state.run.proposal_hash;
        if (!proposalHash) {
          setLiveError("Missing proposal hash for acknowledgment");
          return;
        }
        if (!state.run.run_id) {
          setLiveError("Missing run ID for acknowledgment");
          return;
        }
        setLiveError(null);
        setActionInFlight(true);
        try {
          await live.acceptProposal({
            proposal_hash: proposalHash,
            run_id: state.run.run_id,
            proposal_action: liveApproval?.proposal_action || state.run.proposal_action,
          });
          setState((s) => ({
            ...s,
            run: {
              ...s.run,
              accepted: true,
              status: "proposal acknowledged",
              review_state: "live_acknowledged",
            },
          }));
          setLiveApproval(null);
          void refreshJournalsQuiet();
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        } finally {
          setActionInFlight(false);
        }
      },
      liveFix: async (inputText) => {
        if (!live.available) return;
        setLiveError(null);
        try {
          const trimmedInput = typeof inputText === "string" ? inputText.trim() : "";
          const payload: { run_id?: string; input_text?: string; source_mode?: string; retrieval_mode?: string } = {
            run_id: state.run.run_id,
            source_mode: state.sourceMode === "vault" ? "personal_vault" : "examples",
            retrieval_mode: state.retrievalType,
          };
          if (trimmedInput) {
            payload.input_text = inputText;
          }
          const res = await live.fixPausedRun(payload);
          if (res && res.run_id) {
            if (currentRunIdRef.current && currentRunIdRef.current !== res.run_id) {
              retireRunId(currentRunIdRef.current);
            }
            currentRunIdRef.current = res.run_id;
            isStoppedRef.current = false;
          }
          setState((s) => ({
            ...s,
            runEvents: [],
            inputOutcome: null,
            inputErrorCode: null,
            inputRecoveryOptions: [],
            coreErrorDetails: null,
            safeStop: null,
            run: {
              ...s.run,
              run_id: res.run_id,
              proposal_action: "" as CurrentRunView["proposal_action"],
              classification_type: "",
              proposal_title: "",
              proposal_body: "",
              proposal_hash: "",
              confidence_level: "" as CurrentRunView["confidence_level"],
              confidence_score: undefined,
              confidence_score_band: "",
              review_state: "awaiting_review",
              is_executable: undefined,
              source_type: undefined,
              input_type: undefined,
              input_id: undefined,
              input_hash: undefined,
              ...(isSupportedInputSource(res.source_type) ? { source_type: res.source_type } : {}),
              ...(isSupportedInputType(res.input_type) ? { input_type: res.input_type } : {}),
              current_stage: "input",
              status: "resumed with corrected parameters",
              stopped: false,
              stop_reason: "",
              error: null,
            },
          }));
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        }
      },
      liveRetry: async () => {
        if (!live.available) return;
        setLiveError(null);
        try {
          const res = await live.retryPausedRun(state.run.run_id);
          if (res && res.run_id) {
            if (currentRunIdRef.current && currentRunIdRef.current !== res.run_id) {
              retireRunId(currentRunIdRef.current);
            }
            currentRunIdRef.current = res.run_id;
            isStoppedRef.current = false;
            setState((s) => ({
              ...s,
              runEvents: [],
              inputOutcome: null,
              inputErrorCode: null,
              inputRecoveryOptions: [],
              coreErrorDetails: null,
              safeStop: null,
              run: {
                ...s.run,
                run_id: res.run_id,
                proposal_action: "" as CurrentRunView["proposal_action"],
                classification_type: "",
                proposal_title: "",
                proposal_body: "",
                proposal_hash: "",
                confidence_level: "" as CurrentRunView["confidence_level"],
                confidence_score: undefined,
                confidence_score_band: "",
                review_state: "awaiting_review",
                is_executable: undefined,
                source_type: undefined,
                input_type: undefined,
                input_id: undefined,
                input_hash: undefined,
                ...(isSupportedInputSource(res.source_type) ? { source_type: res.source_type } : {}),
                ...(isSupportedInputType(res.input_type) ? { input_type: res.input_type } : {}),
                current_stage: "input",
                status: "retrying paused run",
                stopped: false,
                stop_reason: "",
                error: null,
              },
            }));
          }
        } catch (e) {
          const errMsg = (e as Error)?.message ?? "backend_error";
          setLiveError(errMsg);
          setState((s) => ({
            ...s,
            run: {
              ...s.run,
              stopped: true,
              stop_reason: errMsg,
            },
          }));
        }
      },
      liveStop: async () => {
        if (!live.available) return;
        setLiveError(null);
        try {
          await live.stopPausedRun(state.run.run_id);
          setLiveMetadataPreview(null);
          setLiveChunkPreview(null);
          setState((s) => ({
            ...s,
            inputErrorCode: null,
            inputRecoveryOptions: [],
            coreErrorDetails: null,
            safeStop: {
              runId: s.run.run_id,
              stage: s.run.current_stage || "paused",
              reason: s.run.stop_reason || "stopped by user",
              fixTarget: "",
              fixLabelKey: "ui.safestop.fix",
              userChoice: "stop",
              resumed: false,
            },
            run: {
              ...s.run,
              stopped: true,
              status: "run stopped cleanly by user",
              stop_reason: "stopped by user",
            },
          }));
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        }
      },
      liveTranslate: async (text, target_lang, source_lang, source_kind, source_id) => {
        const fallbackTarget = target_lang ?? (state.appLanguage === "fa" ? "fa" : "en");
        if (!live.available) {
          return {
            translated_text: text,
            target_lang: fallbackTarget,
            target_language: fallbackTarget,
            source_language: source_lang,
            source_text: text,
            source_kind: source_kind ?? "dynamic_text",
            source_id: source_id ?? "",
            status: "unavailable",
            translator: "disconnected",
            persisted: false,
          };
        }
        try {
          const res = await live.translate({
            text,
            target_lang: fallbackTarget,
            source_lang,
            source_kind: source_kind ?? "dynamic_text",
            source_id: source_id ?? "",
          });
          return res;
        } catch {
          return {
            translated_text: text,
            target_lang: fallbackTarget,
            target_language: fallbackTarget,
            source_language: source_lang,
            source_text: text,
            source_kind: source_kind ?? "dynamic_text",
            source_id: source_id ?? "",
            status: "unavailable",
            translator: "error",
            persisted: false,
          };
        }
      },
      liveIndexVault: async () => {
        if (!live.available) return { indexed: false, reason: "Live client unavailable" };
        try {
          const res = await live.indexVault();
          return res;
        } catch (e) {
          return { indexed: false, reason: (e as Error)?.message ?? "Indexing failed" };
        }
      },
      liveAuthorizeVaultSync: async () => {
        if (!live.available) return { indexed: false, reason: "Live client unavailable" };
        try {
          const res = await live.authorizeVaultSync();
          return res;
        } catch (e) {
          return { indexed: false, reason: (e as Error)?.message ?? "Authorization failed" };
        }
      },
      liveReindexVaultSync: async () => {
        if (!live.available) return { indexed: false, reason: "Live client unavailable" };
        try {
          const res = await live.reindexVaultSync();
          return res;
        } catch (e) {
          const apiCode = (e as { errorCode?: string })?.errorCode;
          const apiDetail = (e as { detail?: string })?.detail;
          const rawReason = apiDetail || (e as Error)?.message || "Full re-index failed";
          const localized =
            apiCode && apiCode in ERROR_CODE_TO_KEY
              ? translate(stateRef.current.appLanguage, ERROR_CODE_TO_KEY[apiCode])
              : rawReason;
          setLiveError(localized);
          return { indexed: false, reason: localized, error_code: apiCode };
        }
      },
      liveRevokeVaultSync: async () => {
        if (!live.available) return { authorized: false, status: "unauthorized" };
        try {
          return await live.revokeVaultSync();
        } catch {
          return { authorized: false, status: "error" };
        }
      },
      liveReconcileVaultSync: async (ticket_id?: string) => {
        if (!live.available) return null;
        try {
          return await live.reconcileVaultSync(ticket_id);
        } catch {
          return null;
        }
      },
      liveGetVaultSyncStatus: async () => {
        if (!live.available) return null;
        try {
          return await live.getVaultSyncStatus();
        } catch {
          return null;
        }
      },
      liveRevealFolder: async (purpose) => {
        if (!live.available) return [];
        try {
          const res = await live.revealFolder(purpose);
          return res.items || [];
        } catch {
          return [];
        }
      },
      liveConsent: async (decision) => {
        if (!live.available || !liveConsentRequest) return;
        setLiveError(null);
        try {
          await live.consent({
            consent_id: liveConsentRequest.consent_id,
            decision,
          });
          setLiveConsentRequest(null);
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        }
      },
      liveDecideVaultSync: async (decision: "approve" | "reject") => {
        if (!live.available || !pendingSyncApproval) return;
        const approvalId = pendingSyncApproval.approval_id ? pendingSyncApproval.approval_id.trim() : "";
        if (!approvalId) {
          setLiveError("missing_approval_id");
          return;
        }
        setLiveError(null);
        try {
          const res = await live.decideVaultSync({
            run_id: pendingSyncApproval.run_id,
            vault_id: pendingSyncApproval.vault_id,
            decision,
            approval_id: approvalId,
          });
          setPendingSyncApproval(null);
          setState((s) => ({
            ...s,
            run: {
              ...s.run,
              status:
                decision === "approve"
                  ? "synchronizing Obsidian Vault..."
                  : "synchronization rejected — halting run safely",
            },
          }));
          if (decision === "approve" && res && res.ticket_id && !state.run.run_id) {
            await live.reconcileVaultSync(res.ticket_id);
          }
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
        }
      },
      pendingSyncApproval,
      liveMetadataPreview,
      liveChunkPreview,
      liveCancel: async () => {
        if (!live.available) {
          setLiveError("connection_unavailable");
          return;
        }
        const runId = state.run.run_id;
        if (!runId) return;
        setLiveError(null);
        setState((s) => ({
          ...s,
          run: { ...s.run,
                 status: "cancellation requested — stopping at next safe boundary" },
        }));
        try {
          const res = await live.cancel({ run_id: runId });
          if (res && res.status === "already_completed") {
            setState((s) => ({
              ...s,
              run: { ...s.run,
                     status: "run already reached a terminal state",
                     stopped: true, stop_reason: "already completed" },
            }));
          }
        } catch (e) {
          setLiveError((e as Error)?.message ?? "backend_error");
          setState((s) => ({
            ...s,
            run: { ...s.run, status: "cancellation could not be requested" },
          }));
        }
      },
      refreshJournals: async () => {
        await refreshJournalsQuiet();
      },
      pickLiveFolder: async (purpose) => {
        if (!live.available) {
          setLiveError("connection_unavailable");
          return;
        }
        setLiveError(null);
        let prevRes = state.resources[purpose];
        let prevMode = state.sourceMode;
        setState((s) => {
          prevRes = s.resources[purpose];
          prevMode = s.sourceMode;
          return {
            ...s,
            resources: {
              ...s.resources,
              [purpose]: {
                ...s.resources[purpose],
                validity: "validation_pending",
                reason: "",
              },
            },
          };
        });
        try {
          const res = await live.pickFolder(purpose);
          const roleLabel = (lang: "en" | "fa", role: string): string => {
            const key = `ui.folder.role.${role}` as Parameters<typeof translate>[1];
            const translated = translate(lang, key);
            return translated && translated !== key ? translated : role;
          };
          const formatFolderReason = (lang: "en" | "fa"): string => {
            const code = res.error_code || "";
            const conflicts = Array.isArray(res.conflict_folders) ? res.conflict_folders : [];
            if (code === "folder_overlap" && conflicts.length >= 2) {
              return translate(lang, "ui.folder.error.overlap", {
                first: roleLabel(lang, conflicts[0]),
                second: roleLabel(lang, conflicts[1]),
              });
            }
            if (code === "folder_inside_repository" && conflicts.length >= 2) {
              return translate(lang, "ui.folder.error.inside_repository", {
                first: roleLabel(lang, conflicts[0]),
                second: roleLabel(lang, conflicts[1]),
              });
            }
            if (code === "folder_symlink_rejected") {
              return translate(lang, "ui.folder.error.symlink");
            }
            if (code === "folder_not_directory") {
              return translate(lang, "ui.folder.error.not_directory");
            }
            if (code === "folder_empty_path") {
              return translate(lang, "ui.folder.error.empty");
            }
            if (code === "folder_ineligible") {
              return res.reason || translate(lang, "ui.folder.error.ineligible");
            }
            if (code === "folder_invalid_embedding_model") {
              return translate(lang, "ui.folder.error.invalid_embedding_model");
            }
            if (code === "folder_invalid_local_llm") {
              return translate(lang, "ui.folder.error.invalid_local_llm");
            }
            return res.reason;
          };
          const isPickValid = res.status === "configured";
          const isPickInvalid = res.status === "invalid";
          const invalidReasonToSurface = isPickInvalid
            ? formatFolderReason(stateRef.current.appLanguage)
            : "";
          setState((s) => {
            const wasValid = prevRes.validity === "configured_valid";
            if (res.status === "cancelled") {
              if (wasValid) {
                // User cancelled changing an existing valid folder: preserve existing valid configuration
                return {
                  ...s,
                  sourceMode: prevMode,
                  resources: {
                    ...s.resources,
                    [res.purpose]: {
                      ...prevRes,
                      validity: "configured_valid",
                    },
                  },
                };
              } else {
                // User cancelled initial folder selection: remain not_configured and revert to test mode
                return {
                  ...s,
                  sourceMode: res.purpose === "vault" ? "test" : s.sourceMode,
                  resources: {
                    ...s.resources,
                    [res.purpose]: {
                      ...s.resources[res.purpose],
                      validity: "not_configured",
                      display: "",
                      reason: res.reason || "Selection cancelled",
                    },
                  },
                };
              }
            }

            const isValid = isPickValid;
            const isInvalid = isPickInvalid;
            const newValidity = isValid
              ? "configured_valid"
              : isInvalid
                ? "configured_invalid"
                : "configured_unavailable";

            const displayReason = isValid ? "" : formatFolderReason(s.appLanguage);

            const nextSourceMode =
              res.purpose === "vault"
                ? (isValid ? "vault" : (wasValid ? prevMode : "test"))
                : s.sourceMode;

            return {
              ...s,
              sourceMode: nextSourceMode,
              resources: {
                ...s.resources,
                [res.purpose]: {
                  ...s.resources[res.purpose],
                  validity: newValidity,
                  display: res.display || (isValid ? "" : (wasValid ? prevRes.display : "")),
                  reason: displayReason,
                },
              },
            };
          });
          if (invalidReasonToSurface) {
            setLiveError(invalidReasonToSurface);
          }
          void refreshJournalsQuiet();
        } catch (e) {
          const errMsg = (e as Error)?.message ?? "backend_error";
          setLiveError(errMsg);
          setState((s) => {
            const wasValid = prevRes.validity === "configured_valid";
            return {
              ...s,
              sourceMode: wasValid ? prevMode : (purpose === "vault" ? "test" : s.sourceMode),
              resources: {
                ...s.resources,
                [purpose]: {
                  ...s.resources[purpose],
                  validity: wasValid ? "configured_valid" : "validation_error",
                  display: wasValid ? prevRes.display : "",
                  reason: errMsg,
                },
              },
            };
          });
        }
      },
      retryConnection: async () => {
        setLiveError(null);
        if (!live.available) {
          setLiveError("connection_unavailable");
          return;
        }
        try {
          await live.health();
          setLiveConnected(true);
          const st = await live.state();
          if (st?.instance_id) {
            if (lastInstanceIdRef.current && lastInstanceIdRef.current !== st.instance_id) {
              setPendingSyncApproval(null);
              setLiveMetadataPreview(null);
              setLiveChunkPreview(null);
            }
            lastInstanceIdRef.current = st.instance_id;
          }
          if (st?.chunk_preview && Array.isArray(st.chunk_preview.items) && st.chunk_preview.items.length > 0) {
            setLiveChunkPreview({
              run_id: String(st.chunk_preview.run_id || ""),
              chunk_count: typeof st.chunk_preview.chunk_count === "number" ? st.chunk_preview.chunk_count : st.chunk_preview.items.length,
              items: st.chunk_preview.items.map((item) => ({
                chunk_id: String(item.chunk_id || ""),
                position: Number(item.position || 0),
                section: String(item.section || ""),
                char_count: Number(item.char_count || 0),
                dir: item.dir === "rtl" ? "rtl" : "ltr",
                text: String(item.text || ""),
              })),
            });
          } else {
            setLiveChunkPreview(null);
          }
          if (st?.metadata_preview && typeof st.metadata_preview.rendered_block === "string") {
            setLiveMetadataPreview({
              run_id: String(st.metadata_preview.run_id || ""),
              staging_language: st.metadata_preview.staging_language === "fa" ? "fa" : "en",
              rendered_block: st.metadata_preview.rendered_block,
            });
          } else {
            setLiveMetadataPreview(null);
          }
          if (st?.pending_sync_approval) {
            const apprId = st.pending_sync_approval.approval_id ? String(st.pending_sync_approval.approval_id).trim() : "";
            if (apprId) {
              setPendingSyncApproval({
                ...st.pending_sync_approval,
                approval_id: apprId,
              });
            } else {
              setPendingSyncApproval(null);
            }
          } else if (!st?.active_run_id) {
            setPendingSyncApproval(null);
          }
          setState((s) => {
            const res = { ...s.resources };
            if (st && st.folders) {
              for (const [purpose, info] of Object.entries(st.folders)) {
                const p = purpose as FolderPurpose;
                if (res[p]) {
                  const mappedValidity =
                    info.configured || info.status === "configured"
                      ? "configured_valid"
                      : info.status === "invalid"
                        ? "configured_invalid"
                        : "not_configured";
                  const mappedReason =
                    info.error_code === "folder_symlink_rejected"
                      ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.symlink")
                      : info.error_code === "folder_not_directory"
                        ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.not_directory")
                        : info.error_code === "folder_invalid_embedding_model"
                          ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.invalid_embedding_model")
                          : info.error_code === "folder_invalid_local_llm"
                            ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.invalid_local_llm")
                            : (info.reason ?? res[p].reason);
                  res[p] = {
                    ...res[p],
                    validity: mappedValidity,
                    display: info.display,
                    reason: mappedReason,
                  };
                }
              }
            }
            const hydratedLlmMode: AppState["llmMode"] =
              st?.llm?.provider === "ollama"
                ? "local"
                : st?.llm?.provider === "cloud"
                  ? "cloud"
                  : st?.llm?.provider === "disabled"
                    ? "disabled"
                    : s.llmMode;
            return {
              ...s,
              resources: res,
              sourceMode: st?.modes?.source_mode ? (st.modes.source_mode === "personal_vault" ? "vault" : "test") : s.sourceMode,
              retrievalType: st?.modes?.retrieval_mode ?? s.retrievalType,
              llmMode: hydratedLlmMode,
              appLanguage: st?.modes?.app_language ?? s.appLanguage,
              stagingLanguage: st?.modes?.staging_language ?? s.stagingLanguage,
              auditLanguage: st?.modes?.audit_language ?? s.auditLanguage,
            };
          });
          void refreshJournalsQuiet();
        } catch (e) {
          setLiveConnected(false);
          setLiveError((e as Error)?.message || "connection_unavailable");
        }
      },
      actionInFlight,
      applyEvent,
      reportTransportError,
      dismissLiveError: () => {
        setLiveError(null);
      },
    }),
    [
      state,
      live,
      liveConnected,
      liveError,
      liveApproval,
      liveConsentRequest,
      pendingSyncApproval,
      liveMetadataPreview,
      liveChunkPreview,
      actionInFlight,
    ],
  );
  // SSE stream lifecycle: connect once when live is available; abort on unmount.
  useEffect(() => {
    if (!live.available) return;
    const stop = live.streamEvents(
      (event) => applyEvent(event),
      (message) => {
        setLiveConnected(false);
        setLiveError(message);
      },
      (err) => reportTransportError(err),
    );
    void live.health().then(
      async () => {
        setLiveConnected(true);
        void refreshJournalsQuiet();
        try {
          const st = await live.state();
          if (st?.instance_id) {
            if (lastInstanceIdRef.current && lastInstanceIdRef.current !== st.instance_id) {
              setPendingSyncApproval(null);
              setLiveMetadataPreview(null);
              setLiveChunkPreview(null);
            }
            lastInstanceIdRef.current = st.instance_id;
          }
          if (st?.chunk_preview && Array.isArray(st.chunk_preview.items) && st.chunk_preview.items.length > 0) {
            setLiveChunkPreview({
              run_id: String(st.chunk_preview.run_id || ""),
              chunk_count: typeof st.chunk_preview.chunk_count === "number" ? st.chunk_preview.chunk_count : st.chunk_preview.items.length,
              items: st.chunk_preview.items.map((item) => ({
                chunk_id: String(item.chunk_id || ""),
                position: Number(item.position || 0),
                section: String(item.section || ""),
                char_count: Number(item.char_count || 0),
                dir: item.dir === "rtl" ? "rtl" : "ltr",
                text: String(item.text || ""),
              })),
            });
          } else {
            setLiveChunkPreview(null);
          }
          if (st?.metadata_preview && typeof st.metadata_preview.rendered_block === "string") {
            setLiveMetadataPreview({
              run_id: String(st.metadata_preview.run_id || ""),
              staging_language: st.metadata_preview.staging_language === "fa" ? "fa" : "en",
              rendered_block: st.metadata_preview.rendered_block,
            });
          } else {
            setLiveMetadataPreview(null);
          }
          if (st?.pending_sync_approval) {
            const apprId = st.pending_sync_approval.approval_id ? String(st.pending_sync_approval.approval_id).trim() : "";
            if (apprId) {
              setPendingSyncApproval({
                ...st.pending_sync_approval,
                approval_id: apprId,
              });
            } else {
              setPendingSyncApproval(null);
            }
          } else if (!st?.active_run_id) {
            setPendingSyncApproval(null);
          }
          setState((s) => {
            const res = { ...s.resources };
            if (st && st.folders) {
              for (const [purpose, info] of Object.entries(st.folders)) {
                const p = purpose as FolderPurpose;
                if (res[p]) {
                  const mappedValidity =
                    info.configured || info.status === "configured"
                      ? "configured_valid"
                      : info.status === "invalid"
                        ? "configured_invalid"
                        : "not_configured";
                  const mappedReason =
                    info.error_code === "folder_symlink_rejected"
                      ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.symlink")
                      : info.error_code === "folder_not_directory"
                        ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.not_directory")
                        : info.error_code === "folder_invalid_embedding_model"
                          ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.invalid_embedding_model")
                          : info.error_code === "folder_invalid_local_llm"
                            ? translate(st?.modes?.app_language ?? s.appLanguage, "ui.folder.error.invalid_local_llm")
                            : (info.reason ?? res[p].reason);
                  res[p] = {
                    ...res[p],
                    validity: mappedValidity,
                    display: info.display,
                    reason: mappedReason,
                  };
                }
              }
            }
            if (st?.paused_run?.run_id) {
              currentRunIdRef.current = st.paused_run.run_id;
            }
            const hydratedLlmMode: AppState["llmMode"] =
              st?.llm?.provider === "ollama"
                ? "local"
                : st?.llm?.provider === "cloud"
                  ? "cloud"
                  : st?.llm?.provider === "disabled"
                    ? "disabled"
                    : s.llmMode;
            return {
              ...s,
              resources: res,
              sourceMode: st?.modes?.source_mode ? (st.modes.source_mode === "personal_vault" ? "vault" : "test") : s.sourceMode,
              retrievalType: st?.modes?.retrieval_mode ?? s.retrievalType,
              llmMode: hydratedLlmMode,
              appLanguage: st?.modes?.app_language ?? s.appLanguage,
              stagingLanguage: st?.modes?.staging_language ?? s.stagingLanguage,
              auditLanguage: st?.modes?.audit_language ?? s.auditLanguage,
              ...(st?.paused_run
                ? {
                    inputOutcome: null,
                    inputErrorCode: st.paused_run.error_code ?? null,
                    inputRecoveryOptions: st.paused_run.recovery_options ?? ["retry", "fix_input", "stop"],
                    coreErrorDetails: st.paused_run.core_error_details ?? null,
                  }
                : {}),
              run: st?.paused_run
                ? {
                    ...s.run,
                    run_id: st.paused_run.run_id,
                    current_stage: "paused",
                    stopped: true,
                    stop_reason: st.paused_run.error_message,
                  }
                : st?.active_run_id
                  ? {
                      ...s.run,
                      run_id: st.active_run_id,
                      current_stage: s.run.current_stage || "input",
                      stopped: false,
                    }
                  : !s.run.run_id && (s.run.stopped || s.inputOutcome !== null || s.inputErrorCode !== null)
                    ? s.run
                    : !s.run.run_id || s.run.run_id.startsWith("run-fixture")
                      ? { ...IDLE_RUN }
                      : s.run,
            };
          });
        } catch {
          /* bootstrap fallback */
        }
      },
      () => setLiveConnected(false),
    );
    return stop;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [live]);

  useEffect(() => {
    const timer = setInterval(() => {
      setState((s) => {
        const count = Math.max(1, s.recentAudits.length);
        return {
          ...s,
          journalIndex: (s.journalIndex + 1) % count,
        };
      });
    }, 5000);
    return () => clearInterval(timer);
  }, []);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useStore(): Store {
  const v = useContext(Ctx);
  if (!v) throw new Error("store missing");
  return v;
}
