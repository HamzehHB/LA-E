/**
 * Launcher wire format (Increment 2, implemented).
 * Served by src/living_authenticity/adapter/server.py on 127.0.0.1 only:
 * GET /api/health, GET /api/journals, GET /api/events (SSE),
 * POST /api/folders/pick, POST /api/run, POST /api/approve,
 * POST /api/consent, POST /api/cancel, POST /api/proposal/edit.
 */
import type { AuditStorageCategory, ProposalAction } from "./backend";

/** @category transport */
export type FolderPurpose =
  | "vault"
  | "staging"
  | "audit"
  | "vector_db"
  | "local_llm"
  | "embedding_model";

/** @category transport */
export type FolderPickStatus =
  | "configured"
  | "invalid"
  | "unavailable"
  | "cancelled";

/** @category transport — POST /api/folders/pick */
export interface FolderPickRequest {
  purpose: FolderPurpose;
}

/** @category transport — POST /api/folders/pick response */
export interface FolderPickResponse {
  purpose: FolderPurpose;
  status: FolderPickStatus;
  /** Backend-computed safe display label; never an authority signal. */
  display: string;
  reason: string;
  error_code?: string;
  conflict_folders?: string[];
  validated_at: string;
}

/** @category transport — GET /api/health response */
export interface HealthResponse {
  app: "living-authenticity";
  version: string;
  instance_id: string;
}

/** @category transport — supported Stage 1 input sources */
export const SUPPORTED_INPUT_SOURCES = ["chat_input"] as const;

/** @category transport */
export type InputSourceType = (typeof SUPPORTED_INPUT_SOURCES)[number];

/** @category transport — supported Stage 1 input types */
export const SUPPORTED_INPUT_TYPES = ["text"] as const;

/** @category transport */
export type InputType = (typeof SUPPORTED_INPUT_TYPES)[number];

/** @category transport — POST /api/run */
export interface RunRequest {
  input_text: string;
  source_mode: "personal_vault" | "examples";
  /** Requested retrieval mode; backend validates against registry and fails safely when unavailable. */
  retrieval_mode?: "lexical" | "semantic" | "hybrid";
  app_language: "en" | "fa";
  staging_language: "en" | "fa";
  audit_language: "en" | "fa";
  source_type?: InputSourceType;
  input_type?: InputType;
  resumed_from_run_id?: string;
}

/** @category transport — POST /api/run response */
export interface RunResponse {
  run_id: string;
  accepted: boolean;
  reason: string;
  /** Effective retrieval actually used for this run. */
  retrieval_mode?: "lexical" | "semantic" | "hybrid";
  source_type?: InputSourceType;
  input_type?: InputType;
  input_id?: string;
  resumed_from_run_id?: string;
}

/** @category transport — POST /api/approve */
export interface ApproveRequest {
  proposal_hash: string;
  query_unit_id: string;
  /** Explicit UI decision; maps to backend y/yes-equivalent semantics. */
  decision: "approve" | "reject";
  run_id: string;
  proposal_action?: string;
}

/** @category transport — POST /api/approve response */
export interface ApproveResponse {
  proposal_hash: string;
  approved: boolean;
  reason: string;
}

/** @category transport — POST /api/consent (per-call cloud consent) */
export interface ConsentRequest {
  consent_id: string;
  /** Explicit UI decision for exactly one pending consent. */
  decision: "approve" | "reject";
}

/** @category transport — POST /api/consent response */
export interface ConsentResponse {
  consent_id: string;
  approved: boolean;
}

/** @category transport — POST /api/proposal/edit (server-side rehash) */
export interface EditProposalRequest {
  title?: string;
  body?: string;
  reason?: string;
  /** Accepted for interface compatibility; ignored/non-authoritative. */
  proposal_hash?: string;
}

/** @category transport — POST /api/proposal/edit response */
export interface EditProposalResponse {
  proposal_hash: string;
  supersedes: string;
  query_unit_id: string;
  proposal_action: ProposalAction;
  title: string;
  body: string;
  confidence_level: string;
  review_state: string;
  reason: string;
}

/** @category transport — POST /api/cancel (cooperative run cancellation) */
export interface CancelRequest {
  run_id: string;
}

/** @category transport — POST /api/cancel response */
export interface CancelResponse {
  run_id: string;
  status: "cancel_requested" | "already_completed";
  reason: string;
}

/** @category transport — GET /api/journals item */
export interface JournalItem {
  record_id: string;
  run_id: string;
  proposal_hash: string;
  timestamp: string;
  storage_category: AuditStorageCategory;
  outcome: string;
  artifact_reference: string;
  artifact_path?: string;
  staging_available: boolean;
  digest?: string;
  title?: string;
  summary?: string;
  excerpt?: string;
  narrative?: string;
  narrative_language?: string;
  emergency?: boolean;
  input_hash?: string;
  query_source?: string;
  provenance?: string[];
}

/** @category transport — GET /api/journals response */
export interface JournalsResponse {
  audits: JournalItem[];
  staging: JournalItem[];
}

/** @category transport — Structured Core validation issue */
export interface CoreErrorIssue {
  code: string;
  actual?: string;
  folder?: string;
  files?: string[];
  entries?: string[];
}

/** @category transport — Structured privacy-safe Core validation error details */
export interface CoreErrorDetails {
  file: string;
  issues: CoreErrorIssue[];
  required_header: string;
}

/** @category transport — ephemeral read-only preview rendered by backend in staging_language */
export interface MetadataPreview {
  run_id: string;
  staging_language: "en" | "fa";
  rendered_block: string;
}

/** @category transport — single ephemeral read-only chunk item */
export interface ChunkPreviewItem {
  chunk_id: string;
  position: number;
  section: string;
  char_count: number;
  dir: "ltr" | "rtl";
  text: string;
}

/** @category transport — ephemeral read-only chunk preview from backend */
export interface ChunkPreview {
  run_id: string;
  chunk_count: number;
  items: ChunkPreviewItem[];
}

/** @category transport — GET /api/state response */
export interface StateResponse {
  app: string;
  version: string;
  instance_id: string;
  modes: {
    source_mode: "personal_vault" | "examples";
    retrieval_mode: "lexical" | "semantic";
    app_language: "en" | "fa";
    staging_language: "en" | "fa";
    audit_language: "en" | "fa";
  };
  folders: Record<FolderPurpose, {
    status: FolderPickStatus;
    display: string;
    configured: boolean;
    reason?: string;
    error_code?: string;
  }>;
  llm: {
    provider: string;
    model: string;
    endpoint: string;
    local_available: boolean;
    cloud_available: boolean;
    supported_providers?: string[];
  };
  active_run_id: string;
  paused_run: {
    run_id: string;
    input_text: string;
    source_mode: string;
    retrieval_mode: string;
    error: string;
    error_message: string;
    error_code?: string;
    error_category?: string;
    failed_stage?: string;
    recovery_options?: string[];
    core_error_details?: CoreErrorDetails | null;
    timestamp: string;
  } | null;
  pending_sync_approval?: PendingSyncApprovalInfo | null;
  metadata_preview?: MetadataPreview | null;
  chunk_preview?: ChunkPreview | null;
}

/** @category transport — Vault change diff */
export interface VaultChangeDiff {
  added: string[];
  modified: string[];
  removed: string[];
  unchanged?: string[];
  renamed_hint?: Array<[string, string]>;
  stale: boolean;
}

/** @category transport — Pending Vault sync approval */
export interface PendingSyncApprovalInfo {
  run_id: string;
  vault_id: string;
  approval_id: string;
  diff: VaultChangeDiff;
  message: string;
  created_at: string;
}

/** @category transport — POST /api/vault/sync/decide */
export interface VaultSyncDecideRequest {
  run_id: string;
  vault_id: string;
  decision: "approve" | "reject";
  approval_id: string;
}

export interface VaultSyncDecideResponse {
  status: "ok";
  run_id: string;
  vault_id: string;
  decision: "approve" | "reject";
  ticket_id?: string | null;
  expires_at?: number;
}

/** @category transport — POST /api/translate */
export interface TranslateRequest {
  text: string;
  target_lang?: "en" | "fa";
  source_lang?: string;
  source_kind?: string;
  source_id?: string;
}

export interface TranslateResponse {
  translated_text: string;
  target_lang: string;
  source_kind?: string;
  source_id?: string;
  source_language?: string;
  target_language?: string;
  source_text?: string;
  status?: "current" | "stale" | "missing" | "invalid" | "unavailable" | "failed" | "unverifiable" | string;
  source_hash?: string;
  translated_hash?: string;
  translator?: string;
  translated_at?: string;
  version?: string;
  persisted?: boolean;
}

/** @category transport — POST /api/folders/reveal */
export interface RevealFolderResponse {
  purpose: FolderPurpose;
  display: string;
  items: Array<{
    name: string;
    is_dir: boolean;
    size: number;
    modified: string;
  }>;
}

/** @category transport — POST /api/vault/index */
export interface VaultIndexResponse {
  indexed: boolean;
  files_discovered: number;
  notes_indexed: number;
  files_skipped: number;
  reason?: string;
  vault_id?: string;
  status?: string;
  last_synced_at?: string;
  reindex_required?: boolean;
  embedding_status?: string;
  error_code?: string;
}

/** @category transport — GET /api/vault/sync/status */
export interface VaultSyncStatusResponse {
  authorized: boolean;
  vault_id: string;
  sync_active: boolean;
  status:
    | "unauthorized"
    | "authorizing"
    | "sync_active"
    | "change_detected"
    | "sync_in_progress"
    | "fresh"
    | "stale"
    | "reindex_required"
    | "error"
    | "revoked";
  last_synced_at?: string;
  indexed_notes: number;
  indexed_vectors: number;
  error?: string | null;
  reindex_required?: boolean;
  embedding_status?: string;
  embedding_error_code?: string;
}

/** @category transport — POST /api/run/accept request */
export interface AcceptProposalRequest {
  proposal_hash: string;
  run_id: string;
  proposal_action?: string;
}

/** @category transport — POST /api/run/accept */
export interface AcceptProposalResponse {
  accepted: boolean;
  action: string;
  run_id: string;
  proposal_hash?: string;
}

/**
 * @category transport — GET /api/events (SSE) envelope.
 * Every run-scoped event carries run_id. Content is user-safe operational
 * info only: never private LLM reasoning, secrets, or raw tracebacks.
 * Kinds cover run/stage lifecycle, live approval + consent gates, and
 * observational backend results (revalidation/execution).
 */
export type RunEventKind =
  | "run_started"
  | "run_completed"
  | "run_rejected"
  | "stage_started"
  | "stage_completed"
  | "stage_failed"
  | "status"
  | "warning"
  | "error"
  | "stopped"
  | "human_review_required"
  | "approval_decided"
  | "consent_required"
  | "revalidation_result"
  | "execution_result"
  | "completed"
  | "sync_approval_required"
  | "audit_persisted"
  | "audit_failed";

/** @category transport */
export type SubstageOperationalStatus =
  | "pending"
  | "running"
  | "completed"
  | "failed"
  | "cancelled"
  | "not_reached"
  | "unknown";

/** @category transport */
export type SubstageEvidenceCategory =
  | "direct_stream"
  | "replayed_stream"
  | "backend_report"
  | "structural_inference"
  | "gap_unconfirmed"
  | "none";

/** @category transport */
export interface RunEvent {
  seq?: number;
  run_seq?: number | null;
  kind: RunEventKind;
  run_id?: string | null;
  stage: string;
  operation?: string;
  message: string;
  timestamp: string;
  strategy?: string;
  /** Client-attached transport delivery provenance, set ONLY when received via SSE `event: replay` framing. Never a backend lifecycle payload field. */
  replayed?: boolean;
  proposal_hash?: string;
  query_unit_id?: string;
  proposal_action?: ProposalAction;
  title?: string;
  body?: string;
  confidence_level?: string;
  confidence_score?: number;
  confidence_score_band?: string;
  classification_type?: string;
  consent_id?: string;
  outcome?: "ACCEPTED" | "REJECTED" | "NEEDS_CLARIFICATION" | "STOPPED" | "ERROR";
  error_code?: string;
  failed_stage?: string;
  recovery_options?: string[];
  core_error_details?: CoreErrorDetails | null;
  source_type?: string;
  input_type?: string;
  input_id?: string;
  reader?: string;
  reader_id?: string;
  raw_length?: number;
  cleaned_length?: number;
  normalized_length?: number;
  note_type?: string;
  relations_count?: number;
  tags_count?: number;
  headings_count?: number;
  has_frontmatter?: boolean;
  structural_issues_count?: number;
  has_title?: boolean;
  has_relations?: boolean;
  has_tags?: boolean;
  has_origin?: boolean;
  origin_kind?: "Personal" | "External" | "Unknown";
  has_origin_source?: boolean;
  has_registration_date?: boolean;
  invalid_declared_date?: boolean;
  has_related_concepts?: boolean;
  related_concepts_count?: number;
  has_alternative_title?: boolean;
  has_open_questions?: boolean;
  open_questions_count?: number;
  chunk_count?: number | null;
  chunk_sizes?: number[];
  min_chunk_chars?: number;
  max_chunk_chars?: number;
  total_chunk_chars?: number;
  max_chunk_chars_limit?: number;
  oversized_chunk_count?: number;
  overlap_chars?: number;
  pending_fields?: string[];
  resumed_from_run_id?: string;
  input_hash?: string;
  vault_id?: string;
  diff?: VaultChangeDiff;
  terminal_outcome?: string;
  reason?: string;
  status?: string;
  phase?: "started" | "completed" | "failed" | "cancelled" | "stopped";
  destination?: string;
  evidence?: string[];
  provenance?: string[];
  uncertainties?: string[];
  is_executable?: boolean;
  audit_mode?: "normal" | "emergency" | "failed" | "unconfigured";
  audit_partition?: "passed" | "failed" | "errors" | "mixed";
  audit_partitions?: string[];
  record_id?: string;
  durability?: string;
  source_file?: string;
  run_outcome?: string;
  files_seen?: number;
  files_failed?: number;
  files_failed_operational?: number;
  files_failed_validation?: number;
  files_skipped?: number;
  units_attempted?: number;
  units_cancelled?: number;
  units_failed_operational?: number;
  recoverable_errors?: number;
  persisted?: boolean;
  byte_length?: number;
  /** Structured Stage 1 live reasoning trace fields (real runtime data only; never raw private text). */
  checked?: string;
  observed?: string;
  rule?: string;
  result?: string;
  next_step?: string;
  trace_key?: string;
  trace_data?: Record<string, string | number | boolean>;
  snapshot_stale?: boolean;
  index_fresh?: boolean;
  snapshot_verified?: boolean;
  sync_authorized?: boolean;
  snapshot_fallback?: boolean;
  runtime_status?: "already_running" | "started" | "failed";
  model?: string;
  model_available?: boolean;
  started_by_app?: boolean;
  folder_verified?: boolean;
  warning_code?: string;
  timeout_seconds?: number;
  elapsed_seconds?: number;
  prompt_eval_count?: number;
  eval_count?: number;
  done_reason?: string;
  estimated_prompt_tokens?: number;
  prompt_token_budget?: number;
  effective_context_length?: number;
  context_length_source?: string;
  reserved_output_tokens?: number;
  staging_language?: string;
  audit_language?: string;
  audit_narrative_language?: string;
  translation_provider?: string;
  translation_provider_available?: boolean;
}

/** @category transport — GET /api/events SSE `event: error` transport eviction payload */
export interface TransportEvictionEvent {
  error: "transport_eviction";
  cursor: number;
  min_seq: number;
  total_evicted: number;
}

/** @category transport — GET /api/events SSE `event: error` malformed or generic transport error */
export interface TransportStreamErrorEvent {
  error: "transport_error";
  detail: string;
}

/** @category transport — SSE transport-level error notifications (never RunEvents) */
export type TransportErrorEvent =
  | TransportEvictionEvent
  | TransportStreamErrorEvent;
