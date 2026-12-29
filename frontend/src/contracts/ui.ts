/**
 * UI/view models + error model + config-state model.
 * Frontend-only presentation state. Never authoritative backend DTOs.
 */
import type {
  ConfidenceLevel,
  FilterVerdict,
  ProposalAction,
} from "./backend";
import type { CoreErrorDetails, FolderPurpose, InputSourceType, InputType, RunEvent } from "./transport";

/** @category ui-model — typed error categories */
export type AppErrorKind =
  | "configuration_error"
  | "validation_error"
  | "backend_error"
  | "processing_error"
  | "user_cancellation"
  | "unavailable_resource"
  | "connection_unavailable"
  | "unknown_error";

/** @category ui-model */
export interface AppError {
  kind: AppErrorKind;
  /** User-safe message (localized key resolved at render). */
  messageKey: string;
  detail?: string;
}

/** @category ui-model — six-state config validity */
export type ConfigValidity =
  | "not_configured"
  | "configured_valid"
  | "configured_unavailable"
  | "configured_invalid"
  | "validation_pending"
  | "validation_error";

/** @category ui-model */
export interface ConfigResourceState {
  purpose: FolderPurpose;
  validity: ConfigValidity;
  display: string;
  reason: string;
}

/** @category ui-model */
export type SourceMode = "test" | "vault";

/** @category ui-model */
export type Theme = "light" | "dark";

/** @category ui-model */
export type AppLanguage = "en" | "fa";

/** @category ui-model */
export type RetrievalType = "lexical" | "semantic";

/** @category ui-model */
export type LlmMode = "local" | "cloud" | "disabled";

/** @category ui-model */
export type StageVisualState =
  | "completed"
  | "current"
  | "pending"
  | "stopped";

/**
 * @category ui-model — §6 workflow synchronization states (driven by future live runtime).
 * Foundation fixtures only use completed/current/pending/stopped; running/blocked/
 * failed are represented in mock state for contract readiness.
 */
export type WorkflowSyncState =
  | "pending"
  | "running"
  | "completed"
  | "blocked"
  | "failed"
  | "stopped";

/** @category ui-model */
export interface WorkflowStageView {
  /** Backend stage key (1:1 with BackendStage; groups reference subsets). */
  backendStage: string;
  labelKey: string;
  state: StageVisualState;
  group?: string;
}

/** @category ui-model — mock + live human-review states (presentation-only) */
export type HumanReviewState =
  | "awaiting_review"
  | "mock_approved"
  | "mock_rejected"
  | "mock_edited_stale"
  | "live_awaiting_review"
  | "live_approved"
  | "live_rejected"
  | "live_acknowledged"
  | "live_consent_required";

/** @category ui-model — current processing/run view */
export interface CurrentRunView {
  run_id: string;
  current_stage: string;
  status: string;
  proposal_action: ProposalAction;
  /** Obsidian knowledge class (Observation/Core/Concept) — distinct from the
   *  proposal action. Source of the UI CLASS field. */
  classification_type: string;
  proposal_title: string;
  proposal_body: string;
  confidence_level: ConfidenceLevel | "";
  confidence_score?: number;
  confidence_score_band?: string;
  filter_verdict: FilterVerdict;
  proposal_hash: string;
  review_state: HumanReviewState;
  edited_body: string | null;
  error: AppError | null;
  stopped: boolean;
  stop_reason: string;
  accepted?: boolean;
  destination?: string;
  reason?: string;
  evidence?: string[];
  provenance?: string[];
  uncertainties?: string[];
  is_executable?: boolean;
  source_type?: InputSourceType;
  input_type?: InputType;
  input_id?: string;
  input_hash?: string;
  snapshot_stale?: boolean;
  index_fresh?: boolean;
  snapshot_verified?: boolean;
  sync_authorized?: boolean;
  audit_status?: "pending" | "normal_persisted" | "emergency_persisted" | "persistence_failed" | "unknown";
}

/** @category ui-model — journal row (rendered from fixture) */
export interface JournalRow {
  id: string;
  timestamp: string;
  statusKey: string;
  stagingNoteKey: string | null;
  /** Stable backend identity for cross-journal correlation (§4). Optional:
   *  fixtures omit these; live records populate them from persisted data. */
  runId?: string;
  proposalHash?: string;
  proposal_hash?: string;
  record_id?: string;
  artifactReference?: string;
  digest?: string;
  title?: string;
  summary?: string;
  excerpt?: string;
  staging_available?: boolean;
  narrative?: string;
  narrative_language?: string;
  emergency?: boolean;
  inputId?: string;
  inputHash?: string;
  sourceType?: string;
}

/** @category ui-model — explicit transport-level evidence loss (never a fabricated run or substage failure) */
export interface TransportEvictionNotice {
  cursor: number;
  minSeq: number;
  totalEvicted: number;
  detectedAt: string;
}

/** @category ui-model — explicit sequence-domain classification for local history truncation */
export type TruncationSequenceDomain =
  | "seq"
  | "run_seq"
  | "both"
  | "mixed"
  | "unavailable";

/** @category ui-model — single-domain numeric truncation bounds (never mixes seq and run_seq) */
export interface DomainTruncationRange {
  minDropped: number;
  maxDropped: number;
  minRetained?: number;
}

/** @category ui-model — explicit frontend-local event retention truncation (distinct from backend transport_eviction) */
export interface LocalHistoryTruncationNotice {
  runId: string;
  retainedLimit: number;
  droppedCount: number;
  /** Explicit sequence domain classification across dropped/retained events. */
  sequenceDomain: TruncationSequenceDomain;
  /** Global `seq` domain bounds — present ONLY when `seq` is consistent (non-mixed). */
  seqRange?: DomainTruncationRange;
  /** Per-Run `run_seq` domain bounds — present ONLY when `run_seq` is consistent AND does not span multiple distinct Query Units or mix known Query Unit attribution with missing/empty `query_unit_id`. */
  runSeqRange?: DomainTruncationRange;
  /** Single Query Unit ID observed on `run_seq` events (O(1) tracker to detect multi-unit or ambiguous attribution without unbounded storage). */
  runSeqUnitId?: string;
  /** O(1) sticky flag: true when any dropped or retained `run_seq` event lacked a non-empty `query_unit_id`. */
  runSeqSawUnattributed?: boolean;
  /** True when `run_seq` range was suppressed because events spanned multiple distinct Query Units. */
  runSeqSuppressedForMultiUnit?: boolean;
  /** True when `run_seq` range was suppressed because known Query Unit attribution was mixed with missing or empty `query_unit_id` values. */
  runSeqSuppressedForAmbiguousUnit?: boolean;
  /** True when bounded deduplication identity records have expired for this Run. */
  dedupIdentityExpired?: boolean;
  /** Cumulative count of expired deduplication identity records. */
  expiredDedupRecords?: number;
  /** Count of events whose sequence fell within the expired deduplication range and could not be safely classified as duplicates. */
  unclassifiedAfterDedupExpiry?: number;
  detectedAt: string;
}

/** @category ui-model */
export interface AppState {
  theme: Theme;
  appLanguage: AppLanguage;
  stagingLanguage: AppLanguage;
  auditLanguage: AppLanguage;
  knowledgeLanguageNote: string;
  sourceMode: SourceMode;
  retrievalType: RetrievalType;
  llmMode: LlmMode;
  resources: Record<FolderPurpose, ConfigResourceState>;
  run: CurrentRunView;
  /** @category ui-model — live run-scoped SSE events for the active run (bounded). */
  runEvents: RunEvent[];
  /** @category ui-model — explicit SSE transport eviction notice when retained replay bounds are exceeded. */
  transportEviction?: TransportEvictionNotice | null;
  /** @category ui-model — explicit frontend-local retention truncation notice when MAX_RUN_EVENTS is exceeded. */
  localHistoryTruncation?: LocalHistoryTruncationNotice | null;
  recentAudits: JournalRow[];
  recentStaging: JournalRow[];
  composerOpen: boolean;
  composerText: string;
  journalIndex: number;
  /** @category ui-model — first-launch Welcome dismissed (persisted). */
  welcomed: boolean;
  /** @category ui-model — §§3–4, 7–11 vector-index lifecycle (fixtures only) */
  vectorIndex: VectorIndexState;
  /** @category ui-model — §10 vector engine install state (fixtures only) */
  vectorEngine: VectorEngineState;
  /** @category ui-model — §11 embedding-model state (fixtures only) */
  embeddingModel: EmbeddingModelState;
  /** @category ui-model — §§13–14 LLM availability (fixtures only) */
  llmAvailability: LlmAvailability;
  /** @category ui-model — §§7–8, 17–18 onboarding decisions (fixtures only) */
  onboarding: OnboardingState;
  /** @category ui-model — §§15–16, 19–21 safe-stop/fix/resume (fixtures only) */
  safeStop: SafeStopState | null;
  lastSubmittedText?: string;
  inputOutcome?: "ACCEPTED" | "REJECTED" | "NEEDS_CLARIFICATION" | "STOPPED" | "ERROR" | null;
  inputErrorCode?: string | null;
  inputRecoveryOptions?: string[];
  coreErrorDetails?: CoreErrorDetails | null;
}

/**
 * @category ui-model — §4 vector-index lifecycle.
 * Path exists ≠ usable; model configured ≠ embeddings available;
 * embedded ≠ authorized for indexing (see IndexingEligibility).
 */
export type VectorIndexStatus =
  | "not_configured"
  | "engine_unavailable"
  | "configured_empty"
  | "initializing"
  | "ready"
  | "updating"
  | "failed"
  | "stale_or_requires_rebuild";

/** @category ui-model */
export interface VectorIndexState {
  status: VectorIndexStatus;
  engine: string;
  baselineExists: boolean;
  reason: string;
}

/**
 * @category ui-model — §3 indexing eligibility (future-integration contract preview).
 * Only eligible staged/approved artifacts may enter the vector store.
 * Filename, location, timestamp, similarity, confidence, parsing success,
 * retrieval, classification, and proposal NEVER independently authorize.
 */
export interface IndexingEligibility {
  eligible: boolean;
  sourceIdentity: string;
  runId: string;
  provenance: string[];
  artifactIdentity: string;
  approvalState: string;
  revalidationState: string;
  reason: string;
}

/** @category ui-model — §10 vector engine install lifecycle (mock only) */
export type VectorEngineStatus =
  | "missing"
  | "install_available"
  | "user_declined"
  | "installing"
  | "ready"
  | "alternate_configured";

/** @category ui-model */
export interface VectorEngineState {
  status: VectorEngineStatus;
  recommended: "lancedb";
  selected: string;
}

/** @category ui-model — §11 embedding-model selection (mock only) */
export interface EmbeddingModelState {
  recommended: "bge_m3";
  selected: string;
  /** Never true unless the configured model is actually available. */
  available: boolean;
}

/**
 * @category ui-model — §§13–14, 16 LLM availability (mock only).
 * Local: not_installed | path_missing | path_invalid | runtime_not_running | ready.
 * Cloud: unavailable | invalid | available.
 */
export type LocalLlmStatus =
  | "not_installed"
  | "path_missing"
  | "path_invalid"
  | "runtime_not_running"
  | "ready";

/** @category ui-model */
export type CloudLlmStatus = "unavailable" | "invalid" | "available";

/** @category ui-model */
export interface LlmAvailability {
  local: LocalLlmStatus;
  cloud: CloudLlmStatus;
}

/** @category ui-model — §§7–8, 17–18 first-use onboarding (mock only) */
export interface OnboardingState {
  vectorBaselineOffered: boolean;
  vectorBaselineAccepted: boolean | null;
  vectorBaselineDismissed: boolean;
  engineOffered: boolean;
  engineDismissed: boolean;
}

/**
 * @category ui-model — §§15–16, 19–21 safe-stop (mock only).
 * Fix resumes the SAME run_id after backend revalidation; Stop ends it
 * as a terminal auditable safe-stopped state. Color is supplementary;
 * meaning is carried by labels + state.
 */
export interface SafeStopState {
  runId: string;
  stage: string;
  reason: string;
  fixLabelKey: string;
  fixTarget: string;
  userChoice: "undecided" | "fix" | "stop";
  resumed: boolean;
}
