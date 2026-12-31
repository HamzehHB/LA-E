/**
 * 17-stage UI workflow timeline (§12). A tested, pure mapping from real
 * run-scoped lifecycle events + run state to per-stage visual state.
 *
 * The backend does not emit 17 discrete stage events; the 10 analytical
 * stages plus governance outcomes are mapped onto the required 17 labels.
 * INPUT and OUTPUT are UI boundary milestones. No stage is ever marked
 * completed without a real signal, and non-applicable stages after a
 * safe-stop/rejection are shown as "stopped"/"pending", never completed.
 */
import type { CurrentRunView } from "../contracts/ui";
import type {
  RunEvent,
  SubstageOperationalStatus,
  SubstageEvidenceCategory,
} from "../contracts/transport";

export type TimelineStageKey =
  | "input"
  | "ingestion"
  | "retrieval"
  | "comparison"
  | "relation"
  | "core"
  | "classification"
  | "proposal"
  | "confidence"
  | "knowledge_filter"
  | "llm_synthesis"
  | "human_review"
  | "explicit_approval"
  | "revalidation"
  | "controlled_execution"
  | "audit"
  | "output";

export type TimelineState = "pending" | "completed" | "current" | "stopped" | "logged" | "failed";

export interface TimelineStage {
  key: TimelineStageKey;
  label: string;
  state: TimelineState;
}

export const TIMELINE_LABELS: Record<TimelineStageKey, string> = {
  input: "INPUT",
  ingestion: "INGESTION",
  retrieval: "RETRIEVAL",
  comparison: "COMPARISON",
  relation: "RELATION ANALYSIS",
  core: "CORE ANALYSIS",
  classification: "CLASSIFICATION",
  proposal: "PROPOSAL",
  confidence: "CONFIDENCE",
  knowledge_filter: "KNOWLEDGE FILTER",
  llm_synthesis: "LLM SYNTHESIS",
  human_review: "HUMAN REVIEW",
  explicit_approval: "EXPLICIT APPROVAL",
  revalidation: "REVALIDATION",
  controlled_execution: "CONTROLLED EXECUTION",
  audit: "AUDIT",
  output: "OUTPUT",
};

const ORDER: TimelineStageKey[] = [
  "input", "ingestion", "retrieval", "comparison", "relation", "core",
  "classification", "proposal", "confidence", "knowledge_filter",
  "llm_synthesis", "human_review", "explicit_approval", "revalidation",
  "controlled_execution", "audit", "output",
];

// Backend analytical stage key -> timeline key.
const STAGE_TO_TIMELINE: Record<string, TimelineStageKey> = {
  input: "input",
  ingestion: "ingestion",
  retrieval: "retrieval",
  comparison: "comparison",
  relation: "relation",
  core: "core",
  classification: "classification",
  proposal: "proposal",
  confidence: "confidence",
  knowledge_filter: "knowledge_filter",
  representation: "knowledge_filter",
  llm_synthesis: "llm_synthesis",
  human_review: "human_review",
  cancellation: "human_review",
  explicit_approval: "explicit_approval",
  revalidation: "revalidation",
  controlled_execution: "controlled_execution",
  audit: "audit",
  output: "output",
};

export const INPUT_SUBSTAGES = [
  { key: "source_selection", label: "Source Selection" },
  { key: "encoding_boundary", label: "Encoding Boundary" },
  { key: "provenance_id", label: "Provenance ID" },
  { key: "letter_count_check", label: "Letter Count Check" },
  { key: "noise_defense", label: "Noise Defense" },
  { key: "safety_checks", label: "Initial Safety Checks" },
] as const;

export const INGESTION_SUBSTAGES = [
  { key: "reader_selection", label: "Reader Selection" },
  { key: "reading", label: "Reading" },
  { key: "cleaning", label: "Cleaning" },
  { key: "normalization", label: "Normalization" },
  { key: "parsing", label: "Parsing" },
  { key: "metadata_extraction", label: "Metadata Extraction" },
  { key: "chunking", label: "Chunking" },
  { key: "extraction", label: "Extraction" },
] as const;

export const RETRIEVAL_SUBSTAGES = [
  { key: "retrieval_method_validation", label: "Retrieval Method Validation" },
  { key: "query_preparation", label: "Query Preparation" },
  { key: "candidate_retrieval", label: "Candidate Retrieval" },
  { key: "relevance_assessment", label: "Relevance Assessment" },
  { key: "candidate_identification", label: "Candidate Identification" },
  { key: "retrieval_evidence_recording", label: "Retrieval Evidence Recording" },
] as const;

export const RETRIEVAL_SUBSTEPS = RETRIEVAL_SUBSTAGES;

const GLOBAL_RETRIEVAL_OPERATIONS = new Set<string>(["retrieval_method_validation"]);
const OPERATIONAL_RETRIEVAL_SUBSTAGES = RETRIEVAL_SUBSTAGES.filter(
  (s) => !GLOBAL_RETRIEVAL_OPERATIONS.has(s.key),
);
const OPERATIONAL_RETRIEVAL_OPERATION_KEYS = new Set<string>(
  OPERATIONAL_RETRIEVAL_SUBSTAGES.map((s) => s.key),
);

export type SubstepState = "pending" | "current" | "completed" | "failed" | "cancelled" | "stopped" | "not_reached" | "unknown";

export interface RetrievalSubstepStatus {
  key: string;
  label: string;
  state: SubstepState;
  status?: SubstageOperationalStatus;
  evidence?: SubstageEvidenceCategory;
  has_conflict?: boolean;
  raw_events?: RunEvent[];
  queryUnitId?: string;
}

export interface RetrievalUnitSubstepsView {
  queryUnitId: string;
  substeps: RetrievalSubstepStatus[];
}

export interface SubstageStateResult {
  key: string;
  label: string;
  status: SubstageOperationalStatus;
  evidence: SubstageEvidenceCategory;
  state: SubstepState;
  has_conflict: boolean;
  raw_events: RunEvent[];
  message?: string;
  errorCode?: string;
  queryUnitId?: string;
  timestamp?: string;
}

export interface ActiveSubstepState {
  operation: string;
  phase: "started" | "completed" | "failed" | "cancelled" | "stopped" | "unknown";
  isRunning: boolean;
  queryUnitId?: string;
}

export interface ActiveRetrievalUnitSubstep extends ActiveSubstepState {
  queryUnitId: string;
}

export interface ActiveRetrievalState {
  globalValidation?: ActiveSubstepState;
  units: ActiveRetrievalUnitSubstep[];
  primary?: ActiveSubstepState;
  orderingUnavailable: boolean;
  rawEvents: RunEvent[];
}

export function filterEventsByRun(events: RunEvent[], runId?: string): RunEvent[] {
  if (runId && runId.trim()) {
    // When an explicit active run_id is known, strictly isolate events to that run
    return events.filter((e) => e.run_id === runId);
  }

  // When runId is missing or omitted, do not silently merge distinct runs:
  interface RunMeta {
    runId: string;
    maxEpoch: number;
    hasInvalidTimestamp: boolean;
    count: number;
  }

  const seen = new Map<string, RunMeta>();
  for (const ev of events) {
    const rid = ev.run_id;
    if (!rid || !rid.trim()) continue;
    const ts = ev.timestamp;
    let epoch: number | null = null;
    let invalid = false;
    if (!ts || !ts.trim()) {
      invalid = true;
    } else {
      const parsed = Date.parse(ts);
      if (isNaN(parsed)) {
        invalid = true;
      } else {
        epoch = parsed;
      }
    }

    const entry = seen.get(rid);
    if (!entry) {
      seen.set(rid, {
        runId: rid,
        maxEpoch: epoch !== null ? epoch : -Infinity,
        hasInvalidTimestamp: invalid,
        count: 1,
      });
    } else {
      entry.count += 1;
      if (invalid) {
        entry.hasInvalidTimestamp = true;
      } else if (epoch !== null && epoch > entry.maxEpoch) {
        entry.maxEpoch = epoch;
      }
    }
  }

  const distinctRuns = Array.from(seen.values());
  if (distinctRuns.length === 0) {
    return events;
  }
  if (distinctRuns.length === 1) {
    // Exactly one run present: unambiguously isolate to this single run
    const singleRunId = distinctRuns[0].runId;
    return events.filter((e) => e.run_id === singleRunId);
  }

  // Multiple distinct run IDs are present without an active run_id specified.
  // We must NEVER select a run solely because its events occur later in the array.
  // We may only use timestamps when they establish an unambiguous ordering under the actual timestamp contract.

  // 1. Check timestamp validity for every distinct run:
  for (const r of distinctRuns) {
    if (r.hasInvalidTimestamp || r.maxEpoch === -Infinity) {
      // Missing or invalid timestamp on at least one event in candidate runs:
      // cannot establish unambiguous ordering reliably
      return [];
    }
  }

  // 2. Sort runs by parsed timestamp descending:
  distinctRuns.sort((a, b) => b.maxEpoch - a.maxEpoch);

  // 3. Check for equal or contradictory timestamps among top candidates:
  const topTime = distinctRuns[0].maxEpoch;
  const secondTime = distinctRuns[1].maxEpoch;
  if (topTime === secondTime) {
    // Equal or contradictory timestamps (even if formatted with different timezone offsets):
    // unambiguous latest run cannot be determined reliably
    return [];
  }

  // Unambiguous latest run established strictly by timestamp:
  const latestRunId = distinctRuns[0].runId;
  return events.filter((e) => e.run_id === latestRunId);
}

function trimmedUnitId(ev: RunEvent): string {
  return typeof ev.query_unit_id === "string" ? ev.query_unit_id.trim() : "";
}

function isRunStoppedFromEvents(filtered: readonly RunEvent[], isStopped?: boolean): boolean {
  return Boolean(
    isStopped ||
      filtered.some(
        (e) =>
          e.kind === "stopped" ||
          e.kind === "run_rejected" ||
          e.stage === "cancellation" ||
          (e as { outcome?: string }).outcome === "STOPPED",
      ),
  );
}

function toActiveSubstepState(
  ev: RunEvent,
  runStopped: boolean,
  unitId?: string,
): ActiveSubstepState {
  const withUnit = (
    phase: ActiveSubstepState["phase"],
    isRunning: boolean,
  ): ActiveSubstepState => ({
    operation: ev.operation!,
    phase,
    isRunning,
    ...(unitId ? { queryUnitId: unitId } : {}),
  });

  if (ev.phase === "completed") {
    return withUnit("completed", false);
  }
  if (ev.phase === "started") {
    return withUnit("started", !runStopped);
  }
  if (ev.phase === "failed" || ev.phase === "cancelled" || ev.phase === "stopped") {
    return withUnit(ev.phase, false);
  }
  if (!ev.phase && ev.kind === "stage_failed") {
    return withUnit("failed", false);
  }
  if (!ev.phase) {
    // Explicit legacy policy: if no phase field, treat as started / running
    // unless the run has stopped, but never falsely infer completed.
    return withUnit("started", !runStopped);
  }
  // Unknown / unexpected phase:
  // Must NOT be treated as started with running icon or completed.
  return withUnit("unknown", false);
}

function resolveSingleOrderedActive(
  pool: readonly RunEvent[],
  filteredRunEvents: readonly RunEvent[],
  allEvents: readonly RunEvent[],
  runStopped: boolean,
  explicitUnitId?: string,
): { active?: ActiveSubstepState; orderingUnavailable: boolean } {
  if (pool.length === 0) {
    return { active: undefined, orderingUnavailable: false };
  }

  const seqVal = validateEventSequences(pool, filteredRunEvents, allEvents);
  if (seqVal.hasSequenceAnomaly) {
    return { active: undefined, orderingUnavailable: true };
  }
  if (pool.length > 1 && !seqVal.trustworthy) {
    // Never use input array order as temporal evidence when multiple events lack trustworthy ordering.
    return { active: undefined, orderingUnavailable: true };
  }

  const winningEv =
    pool.length === 1
      ? pool[0]
      : [...pool].sort((a, b) => compareTemporalOrder(a, b, seqVal.domain)!)[pool.length - 1];
  const resolvedUnitId = explicitUnitId ?? (trimmedUnitId(winningEv) || undefined);
  return {
    active: toActiveSubstepState(winningEv, runStopped, resolvedUnitId),
    orderingUnavailable: false,
  };
}

/**
 * Derive active Retrieval substep state with strict sequence-domain ordering
 * and independent multi-unit attribution. Never uses array position as temporal
 * evidence when ordering across multiple Retrieval events is untrustworthy.
 */
export function deriveActiveRetrievalState(
  events: RunEvent[],
  runId?: string,
  isStopped?: boolean,
  queryUnitId?: string,
): ActiveRetrievalState {
  const filtered = filterEventsByRun(events, runId);
  const runStopped = isRunStoppedFromEvents(filtered, isStopped);
  const targetUnitId = queryUnitId?.trim() || undefined;

  if (targetUnitId) {
    const unitPool = filtered.filter(
      (e) =>
        e.stage === "retrieval" &&
        !GLOBAL_RETRIEVAL_OPERATIONS.has(e.operation ?? "") &&
        trimmedUnitId(e) === targetUnitId &&
        Boolean(e.operation),
    );
    const res = resolveSingleOrderedActive(unitPool, filtered, events, runStopped, targetUnitId);
    return {
      units: res.active ? [{ ...res.active, queryUnitId: targetUnitId }] : [],
      primary: res.active,
      orderingUnavailable: res.orderingUnavailable,
      rawEvents: sortEventsCanonically(unitPool),
    };
  }

  const { globalValidationEvents, unitMap, legacyUnitlessOperationalEvents } =
    partitionRetrievalEvents(filtered);
  const validGlobalOps = globalValidationEvents.filter((e) => Boolean(e.operation));
  const legacyOps = legacyUnitlessOperationalEvents.filter((e) => Boolean(e.operation));
  const rawEvents = sortEventsCanonically([
    ...validGlobalOps,
    ...Array.from(unitMap.values()).flat(),
    ...legacyOps,
  ]);

  const globalValRes = resolveSingleOrderedActive(validGlobalOps, filtered, events, runStopped, undefined);

  if (unitMap.size === 0) {
    const pool = [...validGlobalOps, ...legacyOps];
    const poolRes = resolveSingleOrderedActive(pool, filtered, events, runStopped);
    return {
      globalValidation: globalValRes.active,
      units: [],
      primary: poolRes.active,
      orderingUnavailable: poolRes.orderingUnavailable,
      rawEvents,
    };
  }

  if (unitMap.size === 1) {
    const [onlyUid, onlyUnitEventsRaw] = Array.from(unitMap.entries())[0];
    const unitOps = onlyUnitEventsRaw.filter((e) => Boolean(e.operation));
    const unitRes = resolveSingleOrderedActive(unitOps, filtered, events, runStopped, onlyUid);
    const units: ActiveRetrievalUnitSubstep[] = unitRes.active
      ? [{ ...unitRes.active, queryUnitId: onlyUid }]
      : [];

    const combined = [...validGlobalOps, ...unitOps, ...legacyOps];
    const combinedRes = resolveSingleOrderedActive(combined, filtered, events, runStopped);
    return {
      globalValidation: globalValRes.active,
      units,
      primary: combinedRes.active,
      orderingUnavailable: combinedRes.orderingUnavailable,
      rawEvents,
    };
  }

  // Multiple Query Units: evaluate each unit independently without inventing cross-unit temporal ordering.
  const allUnitOps = Array.from(unitMap.values()).flat().filter((e) => Boolean(e.operation));
  const allUnitSeqVal = validateEventSequences(allUnitOps, filtered, events);
  if (allUnitSeqVal.hasSequenceAnomaly) {
    return {
      globalValidation: globalValRes.active,
      units: [],
      primary: undefined,
      orderingUnavailable: true,
      rawEvents,
    };
  }

  const orderedUnitIds = sortedUnitIdsForRetrieval(unitMap, filtered, events);
  const units: ActiveRetrievalUnitSubstep[] = [];
  let anyUnitOrderingUnavailable = false;

  for (const uid of orderedUnitIds) {
    const unitOps = (unitMap.get(uid) ?? []).filter((e) => Boolean(e.operation));
    const uRes = resolveSingleOrderedActive(unitOps, filtered, events, runStopped, uid);
    if (uRes.orderingUnavailable) {
      anyUnitOrderingUnavailable = true;
    } else if (uRes.active) {
      units.push({ ...uRes.active, queryUnitId: uid });
    }
  }

  // Never collapse multiple Query Units into a single unit via primary.
  return {
    globalValidation: globalValRes.active,
    units,
    primary: undefined,
    orderingUnavailable: anyUnitOrderingUnavailable || (units.length === 0 && rawEvents.length > 0),
    rawEvents,
  };
}

export function deriveActiveSubstep(
  stage: "input" | "ingestion" | "retrieval",
  events: RunEvent[],
  runId?: string,
  isStopped?: boolean,
  queryUnitId?: string,
): ActiveSubstepState | undefined {
  if (stage === "retrieval") {
    return deriveActiveRetrievalState(events, runId, isStopped, queryUnitId).primary;
  }

  const filtered = filterEventsByRun(events, runId);
  const runStopped = isRunStoppedFromEvents(filtered, isStopped);

  for (let i = filtered.length - 1; i >= 0; i--) {
    const ev = filtered[i];
    if (ev.stage === stage && ev.operation && ev.operation !== "handoff") {
      return toActiveSubstepState(ev, runStopped);
    }
  }
  return undefined;
}

export function deriveActiveRetrievalSubstep(
  events: RunEvent[],
  runId?: string,
  isStopped?: boolean,
  queryUnitId?: string,
): ActiveSubstepState | undefined {
  return deriveActiveSubstep("retrieval", events, runId, isStopped, queryUnitId);
}

function findLastMatching(events: RunEvent[], predicate: (e: RunEvent) => boolean): RunEvent | undefined {
  for (let i = events.length - 1; i >= 0; i--) {
    if (predicate(events[i])) return events[i];
  }
  return undefined;
}

function eventProvenance(ev?: RunEvent): SubstageEvidenceCategory {
  return ev?.replayed === true ? "replayed_stream" : "direct_stream";
}

function evaluateSubstageSlice(
  substages: ReadonlyArray<{ readonly key: string; readonly label: string }>,
  stageEvents: RunEvent[],
  runEvents: RunEvent[],
  allEvents: RunEvent[],
  isRunStopped: boolean,
): SubstageStateResult[] {
  if (substages.length === 0) return [];

  // Group all events by canonical substage operation
  const eventsByOp = new Map<string, RunEvent[]>();
  for (const ev of stageEvents) {
    if (ev.operation) {
      const list = eventsByOp.get(ev.operation) ?? [];
      list.push(ev);
      eventsByOp.set(ev.operation, list);
    }
  }

  // First pass: evaluate substages that have observed events
  interface EvaluatedObserved {
    status: SubstageOperationalStatus;
    evidence: SubstageEvidenceCategory;
    state: SubstepState;
    hasConflict: boolean;
    hasExplicitFailure: boolean;
    latestEv: RunEvent;
  }
  const observedEval = new Map<string, EvaluatedObserved>();

  for (const sub of substages) {
    const opEvents = eventsByOp.get(sub.key);
    if (!opEvents || opEvents.length === 0) continue;

    const startEvents = opEvents.filter(
      (e) =>
        e.phase === "started" ||
        (!e.phase &&
          e.kind !== "error" &&
          e.kind !== "stopped" &&
          e.kind !== "stage_failed"),
    );
    const completedEvents = opEvents.filter((e) => e.phase === "completed");
    const failureEvents = opEvents.filter(
      (e) => e.phase === "failed" || e.kind === "error" || e.kind === "stage_failed",
    );
    const cancelledEvents = opEvents.filter((e) => e.phase === "cancelled");
    const stoppedEvents = opEvents.filter((e) => e.phase === "stopped");

    const hasCompleted = completedEvents.length > 0;
    const hasExplicitFailure = failureEvents.length > 0;
    const hasCancelled = cancelledEvents.length > 0;
    const hasStopped = stoppedEvents.length > 0;
    const hasStarted = startEvents.length > 0;
    const hasOtherUnknownPhase = opEvents.some((e) =>
      Boolean(e.phase && !["started", "completed", "failed", "cancelled", "stopped"].includes(e.phase))
    );

    const terminalCount =
      (hasCompleted ? 1 : 0) +
      (hasExplicitFailure ? 1 : 0) +
      (hasCancelled ? 1 : 0) +
      (hasStopped ? 1 : 0);

    const opSeqVal = validateEventSequences(opEvents, runEvents, allEvents);
    const hasAnySeq = opEvents.some((e) => isSeqPresent(e.run_seq) || isSeqPresent(e.seq));
    const orderedOpEvents = opSeqVal.trustworthy
      ? [...opEvents].sort((a, b) => compareTemporalOrder(a, b, opSeqVal.domain)!)
      : sortEventsCanonically(opEvents);
    const latestEv = orderedOpEvents[orderedOpEvents.length - 1];

    const areExactUnsequencedCopies = (evts: readonly RunEvent[]): boolean => {
      if (evts.length <= 1) return true;
      if (evts.some((e) => isSeqPresent(e.run_seq) || isSeqPresent(e.seq))) return false;
      const first = evts[0];
      return evts.every(
        (e) =>
          (e.kind ?? "") === (first.kind ?? "") &&
          (e.stage ?? "") === (first.stage ?? "") &&
          (e.operation ?? "") === (first.operation ?? "") &&
          (e.phase ?? "") === (first.phase ?? "") &&
          (e.message ?? "") === (first.message ?? "") &&
          (e.timestamp ?? "") === (first.timestamp ?? "") &&
          (e.error_code ?? "") === (first.error_code ?? "") &&
          Boolean(e.replayed) === Boolean(first.replayed),
      );
    };

    const hasDuplicateStart = startEvents.length > 1;
    const hasAmbiguousDuplicateCompletion =
      completedEvents.length > 1 && !areExactUnsequencedCopies(completedEvents);

    let hasInvertedStartTerminalOrder = false;
    if (opSeqVal.trustworthy && startEvents.length === 1) {
      const startEv = startEvents[0];
      const allTerminals = [
        ...completedEvents,
        ...failureEvents,
        ...cancelledEvents,
        ...stoppedEvents,
      ];
      hasInvertedStartTerminalOrder = allTerminals.some((termEv) => {
        const ord = compareTemporalOrder(termEv, startEv, opSeqVal.domain);
        return ord !== null && ord <= 0;
      });
    }

    const hasUntrustedStartTerminalOrder =
      hasAnySeq && !opSeqVal.trustworthy && startEvents.length > 0 && terminalCount === 1;

    if (
      terminalCount > 1 ||
      hasOtherUnknownPhase ||
      opSeqVal.hasSequenceAnomaly ||
      hasDuplicateStart ||
      hasAmbiguousDuplicateCompletion ||
      hasInvertedStartTerminalOrder
    ) {
      // Contradictory terminal outcomes, duplicate/inverted lifecycle, or sequence anomaly
      observedEval.set(sub.key, {
        status: "unknown",
        evidence: "gap_unconfirmed",
        state: "unknown",
        hasConflict: true,
        hasExplicitFailure: false,
        latestEv,
      });
    } else if (hasUntrustedStartTerminalOrder) {
      // Mixed or partial sequence domains between start and terminal event -> fail closed without conflict
      observedEval.set(sub.key, {
        status: "unknown",
        evidence: "none",
        state: "unknown",
        hasConflict: false,
        hasExplicitFailure: false,
        latestEv,
      });
    } else if (hasCancelled) {
      const decisiveEv = findLastMatching(orderedOpEvents, (e) => e.phase === "cancelled") ?? latestEv;
      observedEval.set(sub.key, {
        status: "cancelled",
        evidence: eventProvenance(decisiveEv),
        state: "cancelled",
        hasConflict: false,
        hasExplicitFailure: false,
        latestEv: decisiveEv,
      });
    } else if (hasExplicitFailure) {
      const decisiveEv =
        findLastMatching(
          orderedOpEvents,
          (e) => e.phase === "failed" || e.kind === "error" || e.kind === "stage_failed",
        ) ??
        latestEv;
      observedEval.set(sub.key, {
        status: "failed",
        evidence: eventProvenance(decisiveEv),
        state: "failed",
        hasConflict: false,
        hasExplicitFailure: true,
        latestEv: decisiveEv,
      });
    } else if (hasCompleted) {
      const decisiveEv = findLastMatching(orderedOpEvents, (e) => e.phase === "completed") ?? latestEv;
      observedEval.set(sub.key, {
        status: "completed",
        evidence: eventProvenance(decisiveEv),
        state: "completed",
        hasConflict: false,
        hasExplicitFailure: false,
        latestEv: decisiveEv,
      });
    } else if (hasStopped) {
      // Substage explicitly stopped without completed, failed, or cancelled:
      // Conservative handling per contract: preserves decisive event provenance (direct_stream / replayed_stream)
      // or gap_unconfirmed if downstream sequence inconsistency exists.
      // Stopped is not an operational status; never mapped to failed or cancelled.
      const subIdx = substages.findIndex((s) => s.key === sub.key);
      const hasLaterSubstageEvents = substages.slice(subIdx + 1).some((s) => (eventsByOp.get(s.key)?.length ?? 0) > 0);
      const decisiveEv = findLastMatching(orderedOpEvents, (e) => e.phase === "stopped") ?? latestEv;
      observedEval.set(sub.key, {
        status: "unknown",
        evidence: hasLaterSubstageEvents ? "gap_unconfirmed" : eventProvenance(decisiveEv),
        state: "unknown",
        hasConflict: false,
        hasExplicitFailure: false,
        latestEv: decisiveEv,
      });
    } else if (hasStarted) {
      const subIdx = substages.findIndex((s) => s.key === sub.key);
      const hasLaterSubstageEvents = substages.slice(subIdx + 1).some((s) => (eventsByOp.get(s.key)?.length ?? 0) > 0);

      if (hasLaterSubstageEvents) {
        // Earlier substage started but never completed while later work began:
        // Must NOT remain current or be inferred completed -> unknown / gap_unconfirmed
        observedEval.set(sub.key, {
          status: "unknown",
          evidence: "gap_unconfirmed",
          state: "unknown",
          hasConflict: false,
          hasExplicitFailure: false,
          latestEv,
        });
      } else if (isRunStopped) {
        // Parent run cancellation or termination alone does not establish an event gap.
        // When a substage has an explicit started event, no terminal event, the parent run stops,
        // and no subsequent substage events exist: conservative result is unknown / none / unknown.
        observedEval.set(sub.key, {
          status: "unknown",
          evidence: "none",
          state: "unknown",
          hasConflict: false,
          hasExplicitFailure: false,
          latestEv,
        });
      } else {
        // Substage is actively running: decisive event establishing running state is the start event
        const decisiveEv =
          findLastMatching(
            orderedOpEvents,
            (e) => e.phase === "started" || (!e.phase && e.kind !== "error" && e.kind !== "stopped"),
          ) ?? latestEv;
        observedEval.set(sub.key, {
          status: "running",
          evidence: eventProvenance(decisiveEv),
          state: "current",
          hasConflict: false,
          hasExplicitFailure: false,
          latestEv: decisiveEv,
        });
      }
    } else {
      observedEval.set(sub.key, {
        status: "unknown",
        evidence: "gap_unconfirmed",
        state: "unknown",
        hasConflict: true,
        hasExplicitFailure: false,
        latestEv,
      });
    }
  }

  return substages.map((sub, idx) => {
    const obs = observedEval.get(sub.key);
    let status: SubstageOperationalStatus = "unknown";
    let evidence: SubstageEvidenceCategory = "none";
    let state: SubstepState = "unknown";
    let hasConflict = false;
    let message: string | undefined = undefined;
    let errorCode: string | undefined = undefined;
    let eventQueryUnitId: string | undefined = undefined;
    let timestamp: string | undefined = undefined;

    if (obs) {
      status = obs.status;
      evidence = obs.evidence;
      state = obs.state;
      hasConflict = obs.hasConflict;
      message = obs.latestEv.message;
      errorCode = obs.latestEv.error_code;
      eventQueryUnitId = trimmedUnitId(obs.latestEv) || undefined;
      timestamp = obs.latestEv.timestamp;
    } else {
      const hasDownstreamEvents = substages.slice(idx + 1).some((s) => observedEval.has(s.key));

      if (hasDownstreamEvents) {
        // Intermediate substage unevidenced while later substage has events -> sequence inconsistency
        status = "unknown";
        evidence = "gap_unconfirmed";
        state = "unknown";
      } else {
        // Conservative default: zero manufactured pending, zero manufactured not_reached;
        // absence of events without positive structural causal proof is unknown / none
        status = "unknown";
        evidence = "none";
        state = "unknown";
      }
    }

    return {
      key: sub.key,
      label: sub.label,
      status,
      evidence,
      state,
      has_conflict: hasConflict,
      raw_events: eventsByOp.get(sub.key) ?? [],
      message,
      errorCode,
      queryUnitId: eventQueryUnitId,
      timestamp,
    };
  });
}

function aggregateObservedProvenance(results: readonly SubstageStateResult[]): SubstageEvidenceCategory {
  const streamed = results.filter(
    (r) => r.evidence === "direct_stream" || r.evidence === "replayed_stream",
  );
  if (streamed.length === 0) return "direct_stream";
  return streamed.every((r) => r.evidence === "replayed_stream") ? "replayed_stream" : "direct_stream";
}

function aggregateOperationalResults(
  key: string,
  label: string,
  slices: readonly SubstageStateResult[],
): SubstageStateResult {
  if (slices.length === 1) {
    return slices[0];
  }

  const combinedRaw = slices.flatMap((s) => s.raw_events);
  const conflicted = slices.filter((s) => s.has_conflict);
  if (conflicted.length > 0) {
    const rep = conflicted[0];
    return {
      key,
      label,
      status: "unknown",
      evidence: "gap_unconfirmed",
      state: "unknown",
      has_conflict: true,
      raw_events: combinedRaw,
      message: rep.message,
      errorCode: rep.errorCode,
      timestamp: rep.timestamp,
    };
  }

  const failed = slices.filter((s) => s.status === "failed");
  if (failed.length > 0) {
    const rep = failed[0];
    return {
      key,
      label,
      status: "failed",
      evidence: aggregateObservedProvenance(failed),
      state: "failed",
      has_conflict: false,
      raw_events: combinedRaw,
      message: rep.message,
      errorCode: rep.errorCode,
      timestamp: rep.timestamp,
    };
  }

  const running = slices.filter((s) => s.status === "running");
  if (running.length > 0) {
    const rep = running[0];
    return {
      key,
      label,
      status: "running",
      evidence: aggregateObservedProvenance(running),
      state: "current",
      has_conflict: false,
      raw_events: combinedRaw,
      message: rep.message,
      timestamp: rep.timestamp,
    };
  }

  if (slices.every((s) => s.status === "completed")) {
    const rep = slices[slices.length - 1];
    return {
      key,
      label,
      status: "completed",
      evidence: aggregateObservedProvenance(slices),
      state: "completed",
      has_conflict: false,
      raw_events: combinedRaw,
      message: rep.message,
      timestamp: rep.timestamp,
    };
  }

  const cancelled = slices.filter((s) => s.status === "cancelled");
  if (cancelled.length > 0) {
    const rep = cancelled[0];
    return {
      key,
      label,
      status: "cancelled",
      evidence: aggregateObservedProvenance(cancelled),
      state: "cancelled",
      has_conflict: false,
      raw_events: combinedRaw,
      message: rep.message,
      timestamp: rep.timestamp,
    };
  }

  const gaps = slices.filter((s) => s.evidence === "gap_unconfirmed");
  if (gaps.length > 0) {
    const rep = gaps[0];
    return {
      key,
      label,
      status: "unknown",
      evidence: "gap_unconfirmed",
      state: "unknown",
      has_conflict: false,
      raw_events: combinedRaw,
      message: rep.message,
      timestamp: rep.timestamp,
    };
  }

  const observed = slices.filter((s) => s.raw_events.length > 0 || s.evidence !== "none");
  if (observed.length > 0) {
    const rep = observed[observed.length - 1];
    return {
      key,
      label,
      status: "unknown",
      evidence: aggregateObservedProvenance(observed),
      state: "unknown",
      has_conflict: false,
      raw_events: combinedRaw,
      message: rep.message,
      timestamp: rep.timestamp,
    };
  }

  return {
    key,
    label,
    status: "unknown",
    evidence: "none",
    state: "unknown",
    has_conflict: false,
    raw_events: [],
  };
}

function sortedUnitIdsForRetrieval(
  unitMap: ReadonlyMap<string, RunEvent[]>,
  runEvents: readonly RunEvent[],
  allEvents: readonly RunEvent[],
): string[] {
  const unitIds = Array.from(unitMap.keys());
  if (unitIds.length <= 1) return unitIds;

  const allUnitEvents = unitIds.flatMap((id) => unitMap.get(id) ?? []);
  const seqVal = validateEventSequences(allUnitEvents, runEvents, allEvents);
  if (seqVal.trustworthy) {
    const minPosByUnit = new Map<string, number>();
    for (const unitId of unitIds) {
      const evts = unitMap.get(unitId) ?? [];
      let minVal = Infinity;
      for (const e of evts) {
        const val = seqVal.domain === "run_seq" ? e.run_seq : e.seq;
        if (isPositiveInt(val) && val < minVal) minVal = val;
      }
      minPosByUnit.set(unitId, minVal);
    }
    return unitIds.sort((a, b) => {
      const va = minPosByUnit.get(a) ?? Infinity;
      const vb = minPosByUnit.get(b) ?? Infinity;
      if (va !== vb) return va - vb;
      return a < b ? -1 : a > b ? 1 : 0;
    });
  }

  return unitIds.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

function partitionRetrievalEvents(runEvents: readonly RunEvent[]): {
  globalValidationEvents: RunEvent[];
  unitMap: Map<string, RunEvent[]>;
  legacyUnitlessOperationalEvents: RunEvent[];
} {
  const globalValidationEvents: RunEvent[] = [];
  const unitMap = new Map<string, RunEvent[]>();
  const legacyUnitlessOperationalEvents: RunEvent[] = [];

  for (const e of runEvents) {
    if (e.stage !== "retrieval") continue;
    const op = e.operation ?? "";
    const qid = trimmedUnitId(e);
    if (GLOBAL_RETRIEVAL_OPERATIONS.has(op)) {
      if (!qid) {
        globalValidationEvents.push(e);
      }
      continue;
    }
    if (!OPERATIONAL_RETRIEVAL_OPERATION_KEYS.has(op)) continue;
    if (qid) {
      const list = unitMap.get(qid) ?? [];
      list.push(e);
      unitMap.set(qid, list);
    } else {
      legacyUnitlessOperationalEvents.push(e);
    }
  }

  return { globalValidationEvents, unitMap, legacyUnitlessOperationalEvents };
}

export function deriveStageSubsteps(
  stage: "input" | "ingestion" | "retrieval",
  events: RunEvent[],
  runId?: string,
  queryUnitId?: string,
  isStageStopped?: boolean,
): SubstageStateResult[] {
  const substages =
    stage === "input"
      ? INPUT_SUBSTAGES
      : stage === "ingestion"
        ? INGESTION_SUBSTAGES
        : stage === "retrieval"
          ? RETRIEVAL_SUBSTAGES
          : [];

  if (substages.length === 0) return [];

  const runEvents = filterEventsByRun(events, runId);
  const isRunStopped = Boolean(
    isStageStopped ||
    runEvents.some(
      (e) =>
        e.kind === "stopped" ||
        e.kind === "run_rejected" ||
        e.stage === "cancellation" ||
        (e as { outcome?: string }).outcome === "STOPPED"
    )
  );

  if (stage !== "retrieval") {
    const stageEvents = runEvents.filter((e) => e.stage === stage);
    return evaluateSubstageSlice(substages, stageEvents, runEvents, events, isRunStopped);
  }

  const targetUnitId = queryUnitId?.trim();
  if (targetUnitId) {
    // Strict unit-scoped view: match ONLY operational events belonging to this Query Unit;
    // global retrieval_method_validation and other Query Units' events are never unit evidence.
    const unitEvents = runEvents.filter(
      (e) =>
        e.stage === "retrieval" &&
        !GLOBAL_RETRIEVAL_OPERATIONS.has(e.operation ?? "") &&
        trimmedUnitId(e) === targetUnitId,
    );
    return evaluateSubstageSlice(RETRIEVAL_SUBSTAGES, unitEvents, runEvents, events, isRunStopped);
  }

  // Global view: separate global retrieval_method_validation from unit-scoped operational Retrieval
  const { globalValidationEvents, unitMap, legacyUnitlessOperationalEvents } =
    partitionRetrievalEvents(runEvents);

  if (unitMap.size === 0) {
    // Legacy unitless events or validation-only path
    return evaluateSubstageSlice(
      RETRIEVAL_SUBSTAGES,
      [...globalValidationEvents, ...legacyUnitlessOperationalEvents],
      runEvents,
      events,
      isRunStopped,
    );
  }

  const orderedUnitIds = sortedUnitIdsForRetrieval(unitMap, runEvents, events);
  const unitSlices = orderedUnitIds.map((uid) =>
    evaluateSubstageSlice(
      OPERATIONAL_RETRIEVAL_SUBSTAGES,
      unitMap.get(uid) ?? [],
      runEvents,
      events,
      isRunStopped,
    ),
  );
  if (legacyUnitlessOperationalEvents.length > 0) {
    unitSlices.push(
      evaluateSubstageSlice(
        OPERATIONAL_RETRIEVAL_SUBSTAGES,
        legacyUnitlessOperationalEvents,
        runEvents,
        events,
        isRunStopped,
      ),
    );
  }

  const operationalResults = OPERATIONAL_RETRIEVAL_SUBSTAGES.map((sub, opIdx) =>
    aggregateOperationalResults(
      sub.key,
      sub.label,
      unitSlices.map((slice) => slice[opIdx]),
    ),
  );

  const hasAnyOperationalObserved = unitSlices.some((slice) =>
    slice.some((r) => r.raw_events.length > 0),
  );

  const validationSub = RETRIEVAL_SUBSTAGES[0];
  let validationResult: SubstageStateResult;
  if (globalValidationEvents.length > 0) {
    validationResult = evaluateSubstageSlice(
      [validationSub],
      globalValidationEvents,
      runEvents,
      events,
      isRunStopped,
    )[0];
  } else {
    validationResult = {
      key: validationSub.key,
      label: validationSub.label,
      status: "unknown",
      evidence: hasAnyOperationalObserved ? "gap_unconfirmed" : "none",
      state: "unknown",
      has_conflict: false,
      raw_events: [],
    };
  }

  return [validationResult, ...operationalResults];
}

export function deriveRetrievalUnitSubsteps(
  stageState: TimelineState,
  events: RunEvent[],
  runId?: string,
): RetrievalUnitSubstepsView[] {
  const runEvents = filterEventsByRun(events, runId);
  const isRunStopped = Boolean(
    stageState === "stopped" ||
    stageState === "failed" ||
    runEvents.some(
      (e) =>
        e.kind === "stopped" ||
        e.kind === "run_rejected" ||
        e.stage === "cancellation" ||
        (e as { outcome?: string }).outcome === "STOPPED"
    )
  );
  const { unitMap } = partitionRetrievalEvents(runEvents);
  if (unitMap.size === 0) return [];

  const orderedUnitIds = sortedUnitIdsForRetrieval(unitMap, runEvents, events);
  return orderedUnitIds.map((uid) => {
    const unitResults = evaluateSubstageSlice(
      OPERATIONAL_RETRIEVAL_SUBSTAGES,
      unitMap.get(uid) ?? [],
      runEvents,
      events,
      isRunStopped,
    );
    return {
      queryUnitId: uid,
      substeps: unitResults.map((r) => ({
        key: r.key,
        label: r.label,
        state: r.state,
        status: r.status,
        evidence: r.evidence,
        has_conflict: r.has_conflict,
        raw_events: r.raw_events,
        queryUnitId: uid,
      })),
    };
  });
}

export function deriveRetrievalSubstep(events: RunEvent[], runId?: string): string | undefined {
  const active = deriveActiveRetrievalSubstep(events, runId);
  return active ? active.operation : undefined;
}

export function deriveRetrievalSubsteps(
  stageState: TimelineState,
  events: RunEvent[],
  runId?: string,
  queryUnitId?: string,
): RetrievalSubstepStatus[] {
  const isStopped = stageState === "stopped" || stageState === "failed";
  const stageResults = deriveStageSubsteps("retrieval", events, runId, queryUnitId, isStopped);
  return stageResults.map((r) => ({
    key: r.key,
    label: r.label,
    state: r.state,
    status: r.status,
    evidence: r.evidence,
    has_conflict: r.has_conflict,
    raw_events: r.raw_events,
    ...(r.queryUnitId ? { queryUnitId: r.queryUnitId } : {}),
  }));
}


/**
 * Derive the 17-stage timeline from real events + run state.
 * - completed: a real completion signal was observed for that stage.
 * - current: the furthest stage reached so far without a completion signal.
 * - stopped: reached but the run ended early (safe-stop / rejection / error).
 * - pending: never reached.
 */
export function deriveWorkflow(
  run: Pick<CurrentRunView, "run_id" | "current_stage" | "stopped" | "status"> & { audit_status?: string },
  events: RunEvent[],
): TimelineStage[] {
  const completed = new Set<TimelineStageKey>();
  let sawRun = false;
  let reviewRequired = false;
  let approvalDecided = false;
  let approvalApproved = false;
  let revalidationValid: boolean | null = null;
  let executionExecuted = false;
  let terminal = false;
  let stopped = run.stopped;
  let cancelledStage: TimelineStageKey | null = null;
  let failedStage: TimelineStageKey | null = null;
  let auditTimelineState: TimelineState | null = null;
  let explicitAuditFailure = false;
  let decisiveAuditEvent = false;
  let emergencyAuditObserved = false;
  let ambiguousAuditMetadata = false;
  let sawCorePreflightStarted = false;
  let sawCorePreflightCompleted = false;
  let sawIngestionStarted = false;
  let hasCoreError = false;
  let stoppedAtInputStage = false;

  for (const e of events) {
    switch (e.kind) {
      case "run_started":
        sawRun = true;
        break;
      case "stage_started":
        if (e.stage === "core_preflight") sawCorePreflightStarted = true;
        if (e.stage === "ingestion") sawIngestionStarted = true;
        break;
      case "stage_completed": {
        if (e.stage === "core_preflight") sawCorePreflightCompleted = true;
        const key = STAGE_TO_TIMELINE[e.stage];
        if (key) completed.add(key);
        break;
      }
      case "human_review_required":
        reviewRequired = true;
        break;
      case "approval_decided":
        if (/cancel/i.test(e.message)) {
          break;
        }
        approvalDecided = true;
        approvalApproved = /approve/i.test(e.message);
        break;
      case "revalidation_result":
        revalidationValid = /valid|pass/i.test(e.message);
        break;
      case "execution_result":
        if (/executed|success/i.test(e.message)) executionExecuted = true;
        break;
      case "audit_persisted": {
        if (e.durability && ["unconfirmed", "failed", "unconfigured"].includes(e.durability)) {
          explicitAuditFailure = true;
        }
        const isEmergency =
          e.audit_mode === "emergency" ||
          e.audit_partition === "errors" ||
          /emergency/i.test(e.message) ||
          e.operation === "emergency";
        const isNormal =
          !isEmergency &&
          (e.audit_mode === "normal" ||
            (!e.audit_mode && /normal mode/i.test(e.message))) &&
          (e.audit_partition === undefined ||
            ["passed", "failed", "mixed"].includes(e.audit_partition));

        // Explicit audit failure is sticky: once explicit failure occurs,
        // subsequent audit persistence events cannot overwrite it or complete audit.
        if (explicitAuditFailure) {
          break;
        }

        if (isEmergency) {
          emergencyAuditObserved = true;
          auditTimelineState = "logged";
          decisiveAuditEvent = true;
          completed.delete("audit");
        } else if (isNormal) {
          // Normal persistence requires that no prior emergency or ambiguous evidence occurred.
          if (!emergencyAuditObserved && !ambiguousAuditMetadata) {
            auditTimelineState = "completed";
            completed.add("audit");
            decisiveAuditEvent = true;
          }
        } else {
          // Missing, malformed, or ambiguous audit metadata
          ambiguousAuditMetadata = true;
          decisiveAuditEvent = true;
          if (!emergencyAuditObserved) {
            auditTimelineState = null;
          }
          completed.delete("audit");
        }
        break;
      }
      case "audit_failed":
        explicitAuditFailure = true;
        decisiveAuditEvent = true;
        auditTimelineState = "failed";
        completed.delete("audit");
        break;
      case "warning":
        if ((e.stage === "audit" || /audit/i.test(e.message)) && /failed to persist|persistence fail/i.test(e.message)) {
          explicitAuditFailure = true;
          decisiveAuditEvent = true;
          auditTimelineState = "failed";
          completed.delete("audit");
        }
        break;
      case "run_completed":
      case "completed":
        terminal = true;
        break;
      case "stage_failed": {
        stopped = true;
        const key = STAGE_TO_TIMELINE[e.stage];
        if (key) {
          failedStage = key;
          completed.delete(key);
        }
        if (auditTimelineState !== "logged") {
          completed.delete("audit");
        }
        completed.delete("output");
        break;
      }
      case "run_rejected":
      case "stopped":
      case "error":
        stopped = true;
        if (
          e.kind === "run_rejected" &&
          !failedStage &&
          typeof e.failed_stage === "string" &&
          STAGE_TO_TIMELINE[e.failed_stage]
        ) {
          failedStage = STAGE_TO_TIMELINE[e.failed_stage];
        }
        if (
          (e.stage === "input" || e.outcome === "NEEDS_CLARIFICATION") &&
          !completed.has("input")
        ) {
          stoppedAtInputStage = true;
        }
        if (
          (e.kind === "run_rejected" || e.kind === "error") &&
          typeof e.error_code === "string" &&
          e.error_code.startsWith("core_")
        ) {
          hasCoreError = true;
        }
        if (e.stage === "audit_persistence") {
          explicitAuditFailure = true;
          decisiveAuditEvent = true;
          auditTimelineState = "failed";
        }
        if (e.stage === "cancellation" || /cancel/i.test(e.message)) {
          if (/during approval|during review/i.test(e.message) || (reviewRequired && !approvalApproved)) {
            cancelledStage = "human_review";
          } else if (/before execution/i.test(e.message)) {
            cancelledStage = "controlled_execution";
          }
        }
        if (auditTimelineState !== "logged") {
          completed.delete("audit");
        }
        completed.delete("output");
        break;
      default:
        break;
    }
  }

  // LLM synthesis completes once human review is requested (it runs
  // immediately before review in the real pipeline).
  if (reviewRequired) completed.add("llm_synthesis");
  if (approvalApproved) completed.add("explicit_approval");
  if (revalidationValid) completed.add("revalidation");
  if (executionExecuted) completed.add("controlled_execution");
  // Human review is completed only after an explicit human decision is made.
  // When a run terminates due to cancellation, error, or failure before a decision,
  // human review must NOT be marked completed so as not to falsely imply a decision occurred.
  if (reviewRequired && approvalDecided && cancelledStage !== "human_review") {
    completed.add("human_review");
  }
  // INPUT completes ONLY from an explicit backend stage_completed("input") event
  // or when a genuine downstream operational stage (excluding cross-cutting audit/output)
  // completed without an input-stage stop/rejection. Audit persistence alone
  // (e.g., persisting a failed/clarification Stage 1 audit record) must NEVER
  // implicitly mark INPUT as completed.
  const hasDownstreamPipelineCompletion = Array.from(completed).some(
    (k) => k !== "input" && k !== "audit" && k !== "output",
  );
  if (hasDownstreamPipelineCompletion && !stoppedAtInputStage) {
    completed.add("input");
  }

  // Precedence 2: Authoritative run.audit_status when no decisive audit event exists.
  // Invariant: A successful snapshot (normal_persisted) must NEVER override explicit failure evidence
  // (audit_failed or authoritative persistence failure warnings), nor emergency or ambiguous evidence.
  if (run.audit_status) {
    if (run.audit_status === "persistence_failed") {
      explicitAuditFailure = true;
      auditTimelineState = "failed";
      completed.delete("audit");
    } else if (!explicitAuditFailure) {
      if (run.audit_status === "emergency_persisted") {
        emergencyAuditObserved = true;
        auditTimelineState = "logged";
        completed.delete("audit");
      } else if (run.audit_status === "normal_persisted") {
        if (!decisiveAuditEvent && !ambiguousAuditMetadata && !emergencyAuditObserved) {
          auditTimelineState = "completed";
          completed.add("audit");
        }
      }
    }
  }

  // Precedence 3: Conservative terminal fallback only when neither source establishes the outcome.
  // If the run reached a terminal state without stop, but audit persistence
  // was never confirmed by an audit event or audit_status:
  // - If execution executed, durable audit was mandatory, so its absence is an audit failure.
  // - In all cases, audit must never remain 'completed' without proof.
  // - When ambiguous audit metadata was received, do not claim persistence failed physically.
  if (terminal && !stopped && !auditTimelineState && !completed.has("audit")) {
    if (executionExecuted && !ambiguousAuditMetadata) {
      auditTimelineState = "failed";
    }
  }

  // Output stage completion:
  // Completes when execution succeeded, run reached terminal state without stopping,
  // and normal audit was confirmed (completed) without failure, emergency, or ambiguity.
  if (terminal && !stopped && executionExecuted) {
    if (
      !explicitAuditFailure &&
      !emergencyAuditObserved &&
      !ambiguousAuditMetadata &&
      (auditTimelineState === "completed" || completed.has("audit"))
    ) {
      if (auditTimelineState !== "failed") {
        completed.add("output");
      }
    }
  }

  // If audit failed, was emergency, or was ambiguous/not confirmed, output cannot be completed
  if (
    auditTimelineState === "failed" ||
    explicitAuditFailure ||
    emergencyAuditObserved ||
    ambiguousAuditMetadata ||
    auditTimelineState !== "completed"
  ) {
    completed.delete("output");
  }

  // Furthest reached index = last completed pipeline stage (excluding cross-cutting audit).
  let reached = -1;
  ORDER.forEach((k, i) => {
    if (k !== "audit" && completed.has(k)) reached = i;
  });

  // Stop boundary index: precisely where the run halted
  let stopStageIndex = -1;
  const stoppedAtCorePreflight =
    !sawIngestionStarted &&
    !cancelledStage &&
    ((sawCorePreflightStarted && !sawCorePreflightCompleted) || hasCoreError);
  if (stopped && !stoppedAtCorePreflight) {
    if (stoppedAtInputStage) {
      stopStageIndex = 0; // Stopped at input (even if cross-cutting audit succeeded)
    } else if (cancelledStage) {
      stopStageIndex = ORDER.indexOf(cancelledStage);
    } else if (failedStage) {
      stopStageIndex = ORDER.indexOf(failedStage);
    } else if (run.current_stage && STAGE_TO_TIMELINE[run.current_stage]) {
      stopStageIndex = ORDER.indexOf(STAGE_TO_TIMELINE[run.current_stage]);
    } else if (reached >= 0) {
      stopStageIndex = reached + 1;
    } else {
      stopStageIndex = 0; // Stopped at input
    }
  }

  // Active frontier index for an active run (sawRun / real run_id, not terminal, not stopped)
  let activeIndex = -1;
  const isRealRun = Boolean(run.run_id && !run.run_id.startsWith("run-fixture"));
  if (!stopped && !terminal && (sawRun || isRealRun)) {
    if (run.current_stage && STAGE_TO_TIMELINE[run.current_stage]) {
      const explicitKey = STAGE_TO_TIMELINE[run.current_stage];
      activeIndex = ORDER.indexOf(explicitKey);
    }
    if (activeIndex < 0) {
      activeIndex = reached + 1;
    }
  }

  return ORDER.map((key, i) => {
    let state: TimelineState;
    if (key === "audit") {
      if (auditTimelineState) {
        state = auditTimelineState;
      } else if (stopped && stopStageIndex !== -1 && i > stopStageIndex) {
        state = "pending";
      } else if (completed.has(key)) {
        state = "completed";
      } else if (stopped) {
        state = i === stopStageIndex ? "stopped" : "pending";
      } else {
        state = "pending";
      }
    } else if (completed.has(key)) {
      state = "completed";
    } else if (stopped) {
      if (i === stopStageIndex) {
        state = "stopped";
      } else {
        state = "pending";
      }
    } else if (i === activeIndex) {
      state = "current";
    } else {
      state = "pending";
    }
    return { key, label: TIMELINE_LABELS[key], state };
  });
}

/**
 * §2/§1 terminal-success indicator. A run is shown as a successful terminal
 * run ONLY when the real lifecycle provides sufficient, unambiguous evidence:
 *   - a terminal event was observed (run_completed / completed);
 *   - the proposal reached Human Review and was explicitly APPROVED;
 *   - revalidation passed;
 *   - ControlledExecutor actually executed;
 *   - normal durable audit persistence was confirmed by a valid audit_persisted
 *     event or authoritative normal_persisted audit status;
 *   - no stop / error / rejection / audit persistence failure occurred anywhere.
 *
 * An ambiguous, partial, rejected, NEEDS_REVIEW, DO_NOT_IMPORT, or safe-stopped
 * sequence is NEVER reported as success. This is a strict AND over real signals
 * — never a fallback. When the backend exposes an authoritative run status it
 * remains the source of truth; this helper is used only to color the timeline
 * and never to authorize anything.
 */
export function isTerminalSuccess(
  events: RunEvent[],
  auditStatus?:
    | string
    | {
        audit_status?: string;
        run_outcome?: string;
        units_cancelled?: number;
        files_failed?: number;
        units_failed_operational?: number;
        recoverable_errors?: number;
      },
): boolean {
  if (auditStatus && typeof auditStatus === "object") {
    if (auditStatus.run_outcome && auditStatus.run_outcome !== "full_success") {
      return false;
    }
    if (auditStatus.units_cancelled && auditStatus.units_cancelled > 0) {
      return false;
    }
    if (auditStatus.files_failed && auditStatus.files_failed > 0) {
      return false;
    }
    if (auditStatus.units_failed_operational && auditStatus.units_failed_operational > 0) {
      return false;
    }
  }
  let terminal = false;
  let reviewRequired = false;
  let approved = false;
  let revalidated = false;
  let executed = false;
  let stopped = false;
  let auditFailed = false;
  let normalAuditConfirmed = false;
  let emergencyAuditObserved = false;
  let ambiguousAuditMetadata = false;

  const rawAuditStatus =
    typeof auditStatus === "string"
      ? auditStatus
      : auditStatus && typeof auditStatus === "object"
      ? auditStatus.audit_status
      : undefined;

  for (const e of events) {
    switch (e.kind) {
      case "run_completed":
      case "completed":
        terminal = true;
        break;
      case "human_review_required":
        reviewRequired = true;
        break;
      case "approval_decided":
        if (!/cancel/i.test(e.message)) {
          approved = /approve/i.test(e.message);
        } else {
          approved = false;
        }
        break;
      case "revalidation_result":
        revalidated = /valid|pass/i.test(e.message);
        break;
      case "execution_result":
        executed = /executed|success/i.test(e.message);
        break;
      case "audit_persisted": {
        if (e.durability && ["unconfirmed", "failed", "unconfigured"].includes(e.durability)) {
          auditFailed = true;
        }
        const isEmergency =
          e.audit_mode === "emergency" ||
          e.audit_partition === "errors" ||
          /emergency/i.test(e.message) ||
          e.operation === "emergency";
        const isNormal =
          !isEmergency &&
          (e.audit_mode === "normal" ||
            (!e.audit_mode && /normal mode/i.test(e.message))) &&
          (e.audit_partition === undefined ||
            ["passed", "failed", "mixed"].includes(e.audit_partition));

        if (isEmergency) {
          emergencyAuditObserved = true;
        } else if (isNormal) {
          if (!emergencyAuditObserved && !ambiguousAuditMetadata && !auditFailed) {
            normalAuditConfirmed = true;
          }
        } else {
          ambiguousAuditMetadata = true;
        }
        break;
      }
      case "audit_failed":
        auditFailed = true;
        break;
      case "warning":
        // Only warnings that actually establish audit persistence failure invalidate terminal success
        if (
          (e.stage === "audit" || /audit/i.test(e.message)) &&
          /failed to persist|persistence fail/i.test(e.message)
        ) {
          auditFailed = true;
        }
        break;
      case "stage_failed":
        stopped = true;
        break;
      case "run_rejected":
      case "stopped":
      case "error":
        stopped = true;
        if (e.stage === "audit_persistence") {
          auditFailed = true;
        }
        break;
      default:
        break;
    }
  }

  if (rawAuditStatus === "persistence_failed") {
    auditFailed = true;
  } else if (
    rawAuditStatus === "normal_persisted" &&
    !auditFailed &&
    !emergencyAuditObserved &&
    !ambiguousAuditMetadata
  ) {
    normalAuditConfirmed = true;
  }

  return (
    terminal &&
    reviewRequired &&
    approved &&
    revalidated &&
    executed &&
    normalAuditConfirmed &&
    !emergencyAuditObserved &&
    !ambiguousAuditMetadata &&
    !auditFailed &&
    !stopped
  );
}

const RETRIEVAL_CAPABILITY_KEYS = [
  "query_preparation",
  "candidate_retrieval",
  "relevance_assessment",
  "candidate_identification",
  "retrieval_evidence_recording",
] as const;

const ANALYTICAL_STAGES = new Set<string>([
  "comparison",
  "relation",
  "core",
  "classification",
  "proposal",
  "confidence",
  "knowledge_filter",
  "representation",
  "llm_synthesis",
]);

export type SequenceDomain = "run_seq" | "seq" | "none";

export interface RetrievalInstrumentationContract {
  retrievalMethod?: string;
  emitsAllFiveCapabilities?: boolean;
  observerActive?: boolean;
  requiresStartEvent?: boolean;
}

export interface CheckCEvaluationResult {
  applies: boolean;
  status: SubstageOperationalStatus;
  evidence: SubstageEvidenceCategory;
  hasConflict: boolean;
  conflictReason: string | null;
  structuralGap: boolean;
  structuralGapReason: string | null;
  contradictoryEvents: RunEvent[];
  rawEvidence: RunEvent[];
  orderingDomain: SequenceDomain;
  orderingTrustworthy: boolean;
  unavailableReason: string | null;
}

export interface WorkflowCheckCEntry {
  queryUnitId: string;
  retrievalMethodObserved: string | null;
  runtimeInstrumentationGuaranteed: false;
  runFinalizationAvailable: false;
  result: CheckCEvaluationResult;
}

function isPositiveInt(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v) && v > 0;
}

function isSeqPresent(v: unknown): boolean {
  return v !== undefined && v !== null;
}

function compareTextTie(a: unknown, b: unknown): number {
  const sa = typeof a === "string" ? a : a === undefined || a === null ? "" : String(a);
  const sb = typeof b === "string" ? b : b === undefined || b === null ? "" : String(b);
  return sa < sb ? -1 : sa > sb ? 1 : 0;
}

function compareNumberTie(a: unknown, b: unknown): number {
  const na = typeof a === "number" && Number.isFinite(a) ? a : null;
  const nb = typeof b === "number" && Number.isFinite(b) ? b : null;
  if (na !== null && nb !== null) {
    return na - nb;
  }
  if (na === null && nb === null) {
    return compareTextTie(a, b);
  }
  return na === null ? -1 : 1;
}

/**
 * Purely deterministic canonical comparator used only to keep returned
 * arrays (rawEvidence, contradictoryEvents) permutation-invariant.
 * Never used to infer temporal execution ordering.
 */
function compareEventsCanonically(a: RunEvent, b: RunEvent): number {
  return (
    compareTextTie(a.kind, b.kind) ||
    compareTextTie(a.stage, b.stage) ||
    compareTextTie(a.operation, b.operation) ||
    compareTextTie(a.phase, b.phase) ||
    compareTextTie(a.timestamp, b.timestamp) ||
    compareTextTie(a.message, b.message) ||
    compareTextTie(a.error_code, b.error_code) ||
    compareNumberTie(a.run_seq, b.run_seq) ||
    compareNumberTie(a.seq, b.seq) ||
    compareTextTie(a.query_unit_id, b.query_unit_id) ||
    compareTextTie(a.run_id, b.run_id)
  );
}

function sortEventsCanonically(evts: readonly RunEvent[]): RunEvent[] {
  return [...evts].sort(compareEventsCanonically);
}

interface SequenceValidationResult {
  domain: SequenceDomain;
  trustworthy: boolean;
  hasSequenceAnomaly: boolean;
  anomalyReason: string | null;
  anomalousEvents: RunEvent[];
}

function validateEventSequences(
  relevantEvents: readonly RunEvent[],
  runScopedEvents: readonly RunEvent[],
  allEvents: readonly RunEvent[],
): SequenceValidationResult {
  if (relevantEvents.length === 0) {
    return {
      domain: "none",
      trustworthy: false,
      hasSequenceAnomaly: false,
      anomalyReason: null,
      anomalousEvents: [],
    };
  }

  // 1. Malformed / non-positive sequence values
  const malformed = new Set<RunEvent>();
  for (const e of relevantEvents) {
    if ((isSeqPresent(e.run_seq) && !isPositiveInt(e.run_seq)) || (isSeqPresent(e.seq) && !isPositiveInt(e.seq))) {
      malformed.add(e);
    }
  }
  if (malformed.size > 0) {
    return {
      domain: "none",
      trustworthy: false,
      hasSequenceAnomaly: true,
      anomalyReason: "MALFORMED_SEQUENCE_VALUE",
      anomalousEvents: sortEventsCanonically(Array.from(malformed)),
    };
  }

  // 2. Duplicate sequence values (run_seq within the run; global seq across stream)
  const runSeqCounts = new Map<number, number>();
  for (const e of runScopedEvents) {
    if (isPositiveInt(e.run_seq)) {
      runSeqCounts.set(e.run_seq, (runSeqCounts.get(e.run_seq) ?? 0) + 1);
    }
  }
  const seqCounts = new Map<number, number>();
  for (const e of allEvents) {
    if (isPositiveInt(e.seq)) {
      seqCounts.set(e.seq, (seqCounts.get(e.seq) ?? 0) + 1);
    }
  }

  const dupRunSeqs = new Set<number>();
  const dupSeqs = new Set<number>();
  for (const e of relevantEvents) {
    if (isPositiveInt(e.run_seq) && (runSeqCounts.get(e.run_seq) ?? 0) >= 2) {
      dupRunSeqs.add(e.run_seq);
    }
    if (isPositiveInt(e.seq) && (seqCounts.get(e.seq) ?? 0) >= 2) {
      dupSeqs.add(e.seq);
    }
  }

  if (dupRunSeqs.size > 0 || dupSeqs.size > 0) {
    const runScopedSet = new Set<RunEvent>(runScopedEvents);
    const colliding: RunEvent[] = [];
    for (const e of allEvents) {
      const hasDupRunSeq = runScopedSet.has(e) && isPositiveInt(e.run_seq) && dupRunSeqs.has(e.run_seq);
      const hasDupSeq = isPositiveInt(e.seq) && dupSeqs.has(e.seq);
      if (hasDupRunSeq || hasDupSeq) {
        colliding.push(e);
      }
    }
    return {
      domain: "none",
      trustworthy: false,
      hasSequenceAnomaly: true,
      anomalyReason: "DUPLICATE_SEQUENCE_VALUE",
      anomalousEvents: sortEventsCanonically(colliding),
    };
  }

  // 3. Cross-domain order conflict (run_seq vs seq disagreeing on relative order)
  const conflictingDomains = new Set<RunEvent>();
  for (let i = 0; i < relevantEvents.length; i++) {
    const a = relevantEvents[i];
    if (!isPositiveInt(a.run_seq) || !isPositiveInt(a.seq)) continue;
    for (let j = i + 1; j < relevantEvents.length; j++) {
      const b = relevantEvents[j];
      if (!isPositiveInt(b.run_seq) || !isPositiveInt(b.seq)) continue;
      if (Math.sign(a.run_seq - b.run_seq) !== Math.sign(a.seq - b.seq)) {
        conflictingDomains.add(a);
        conflictingDomains.add(b);
      }
    }
  }
  if (conflictingDomains.size > 0) {
    return {
      domain: "none",
      trustworthy: false,
      hasSequenceAnomaly: true,
      anomalyReason: "CONFLICTING_SEQUENCE_DOMAINS",
      anomalousEvents: sortEventsCanonically(Array.from(conflictingDomains)),
    };
  }

  // 4. Comparable single-domain determination (never mix run_seq and seq)
  const allHaveRunSeq = relevantEvents.every((e) => isPositiveInt(e.run_seq));
  if (allHaveRunSeq) {
    return {
      domain: "run_seq",
      trustworthy: true,
      hasSequenceAnomaly: false,
      anomalyReason: null,
      anomalousEvents: [],
    };
  }
  const allHaveSeq = relevantEvents.every((e) => isPositiveInt(e.seq));
  if (allHaveSeq) {
    return {
      domain: "seq",
      trustworthy: true,
      hasSequenceAnomaly: false,
      anomalyReason: null,
      anomalousEvents: [],
    };
  }
  return {
    domain: "none",
    trustworthy: false,
    hasSequenceAnomaly: false,
    anomalyReason: null,
    anomalousEvents: [],
  };
}

function compareTemporalOrder(a: RunEvent, b: RunEvent, domain: SequenceDomain): number | null {
  if (domain === "none") return null;
  const va = domain === "run_seq" ? a.run_seq : a.seq;
  const vb = domain === "run_seq" ? b.run_seq : b.seq;
  if (!isPositiveInt(va) || !isPositiveInt(vb)) return null;
  return va - vb;
}

interface CapabilityBucket {
  cap: (typeof RETRIEVAL_CAPABILITY_KEYS)[number];
  all: RunEvent[];
  starts: RunEvent[];
  completions: RunEvent[];
  failures: RunEvent[];
  cancellations: RunEvent[];
  statusStopped: RunEvent[];
  unknownPhase: RunEvent[];
}

function emptyCheckCResult(): CheckCEvaluationResult {
  return {
    applies: false,
    status: "unknown",
    evidence: "none",
    hasConflict: false,
    conflictReason: null,
    structuralGap: false,
    structuralGapReason: null,
    contradictoryEvents: [],
    rawEvidence: [],
    orderingDomain: "none",
    orderingTrustworthy: false,
    unavailableReason: null,
  };
}

/**
 * Evaluate Check C (Post-Retrieval analytical stage vs Retrieval capability lifecycle)
 * for a single Query Unit using strictly permutation-invariant, domain-safe,
 * fail-closed, evidence-bounded rules.
 */
export function evaluateRetrievalCheckC(
  targetUnitId: string,
  runId: string,
  events: readonly RunEvent[],
  instrumentation?: RetrievalInstrumentationContract,
): CheckCEvaluationResult {
  if (!runId || !runId.trim() || !targetUnitId || !targetUnitId.trim()) {
    return emptyCheckCResult();
  }

  const runScopedEvents = events.filter((e) => e.run_id === runId);
  const unitEvents = runScopedEvents.filter((e) => e.query_unit_id === targetUnitId);

  const retrievalCapabilityEvents = unitEvents.filter(
    (e) =>
      e.stage === "retrieval" &&
      typeof e.operation === "string" &&
      (RETRIEVAL_CAPABILITY_KEYS as readonly string[]).includes(e.operation) &&
      (e.kind === "status" || e.kind === "error"),
  );

  const analyticalEvents = unitEvents.filter(
    (e) =>
      ANALYTICAL_STAGES.has(e.stage) &&
      (e.kind === "stage_started" || e.kind === "stage_completed" || e.kind === "stopped"),
  );

  // Outcome D: No attributed analytical event
  if (analyticalEvents.length === 0) {
    return {
      ...emptyCheckCResult(),
      rawEvidence: sortEventsCanonically(retrievalCapabilityEvents),
    };
  }

  const relevantEvents = [...retrievalCapabilityEvents, ...analyticalEvents];
  const rawEvidence = sortEventsCanonically(relevantEvents);

  // Sequence validation across domain boundaries
  const seqVal = validateEventSequences(relevantEvents, runScopedEvents, events);
  if (seqVal.hasSequenceAnomaly) {
    return {
      applies: true,
      status: "unknown",
      evidence: "gap_unconfirmed",
      hasConflict: true,
      conflictReason: seqVal.anomalyReason,
      structuralGap: false,
      structuralGapReason: null,
      contradictoryEvents: seqVal.anomalousEvents,
      rawEvidence,
      orderingDomain: "none",
      orderingTrustworthy: false,
      unavailableReason: seqVal.anomalyReason,
    };
  }

  // Partition all events for all 5 capabilities
  const buckets: CapabilityBucket[] = RETRIEVAL_CAPABILITY_KEYS.map((cap) => {
    const capEvents = sortEventsCanonically(
      retrievalCapabilityEvents.filter((e) => e.operation === cap),
    );
    const starts = capEvents.filter((e) => e.kind === "status" && e.phase === "started");
    const completions = capEvents.filter((e) => e.kind === "status" && e.phase === "completed");
    const failures = capEvents.filter((e) => (e.kind === "status" && e.phase === "failed") || e.kind === "error");
    const cancellations = capEvents.filter((e) => e.kind === "status" && e.phase === "cancelled");
    const statusStopped = capEvents.filter((e) => e.kind === "status" && e.phase === "stopped");
    const unknownPhase = capEvents.filter(
      (e) =>
        e.kind === "status" &&
        e.phase !== "started" &&
        e.phase !== "completed" &&
        e.phase !== "failed" &&
        e.phase !== "cancelled" &&
        e.phase !== "stopped",
    );
    return {
      cap,
      all: capEvents,
      starts,
      completions,
      failures,
      cancellations,
      statusStopped,
      unknownPhase,
    };
  });

  const makeConflict = (reason: string, evs: RunEvent[]): CheckCEvaluationResult => ({
    applies: true,
    status: "unknown",
    evidence: "gap_unconfirmed",
    hasConflict: true,
    conflictReason: reason,
    structuralGap: false,
    structuralGapReason: null,
    contradictoryEvents: evs,
    rawEvidence,
    orderingDomain: seqVal.domain,
    orderingTrustworthy: seqVal.trustworthy,
    unavailableReason: null,
  });

  // 1. Same-capability terminal conflicts
  for (const b of buckets) {
    const terminalTypes =
      (b.completions.length > 0 ? 1 : 0) +
      (b.failures.length > 0 ? 1 : 0) +
      (b.cancellations.length > 0 ? 1 : 0);
    if (terminalTypes > 1 || (b.statusStopped.length > 0 && terminalTypes > 0)) {
      return makeConflict(
        "CONFLICTING_CAPABILITY_LIFECYCLE",
        sortEventsCanonically([...b.completions, ...b.failures, ...b.cancellations, ...b.statusStopped]),
      );
    }
  }

  const allFailures = sortEventsCanonically(buckets.flatMap((b) => b.failures));
  const allCancellations = sortEventsCanonically(buckets.flatMap((b) => b.cancellations));

  // 2. Cross-capability failure + cancellation within the same unit
  if (allFailures.length > 0 && allCancellations.length > 0) {
    return makeConflict(
      "CONFLICTING_CAPABILITY_LIFECYCLE",
      sortEventsCanonically([...allFailures, ...allCancellations]),
    );
  }

  // 3. Multiple failure events
  if (allFailures.length > 1) {
    return makeConflict("MULTIPLE_RETRIEVAL_FAILURES", allFailures);
  }

  // 4. Multiple cancellation events
  if (allCancellations.length > 1) {
    return makeConflict("MULTIPLE_RETRIEVAL_CANCELLATIONS", allCancellations);
  }

  // 5. Duplicate started events
  for (const b of buckets) {
    if (b.starts.length > 1) {
      return makeConflict("DUPLICATE_CAPABILITY_STARTED", sortEventsCanonically(b.starts));
    }
  }

  // 6. Duplicate completed events
  for (const b of buckets) {
    if (b.completions.length > 1) {
      return makeConflict("DUPLICATE_CAPABILITY_COMPLETED", sortEventsCanonically(b.completions));
    }
  }

  // 7. Status phase="stopped" or unrecognized capability phase
  const allStatusStopped = buckets.flatMap((b) => b.statusStopped);
  const allUnknownPhase = buckets.flatMap((b) => b.unknownPhase);
  if (allStatusStopped.length > 0 || allUnknownPhase.length > 0) {
    return makeConflict(
      "UNRECOGNIZED_OR_STOPPED_CAPABILITY_PHASE",
      sortEventsCanonically([...allStatusStopped, ...allUnknownPhase]),
    );
  }

  // 8. Completed without started when contract requires a start event
  const requiresStart =
    instrumentation?.requiresStartEvent === true || instrumentation?.emitsAllFiveCapabilities === true;
  if (requiresStart) {
    for (const b of buckets) {
      if (b.completions.length > 0 && b.starts.length === 0) {
        return makeConflict("COMPLETED_WITHOUT_STARTED", sortEventsCanonically(b.completions));
      }
    }
  }

  // 9. Intra-capability and cross-capability ordering checks when ordering is trustworthy
  if (seqVal.trustworthy) {
    for (const b of buckets) {
      if (b.starts.length === 1) {
        const startEv = b.starts[0];
        const terms = sortEventsCanonically([...b.completions, ...b.failures, ...b.cancellations]);
        for (const termEv of terms) {
          const ord = compareTemporalOrder(termEv, startEv, seqVal.domain);
          if (ord !== null && ord <= 0) {
            return makeConflict("CONFLICTING_CAPABILITY_ORDER", sortEventsCanonically([startEv, termEv]));
          }
        }
      }
    }

    for (let i = 0; i < buckets.length; i++) {
      const eiList = [...buckets[i].all].sort((a, b) => compareTemporalOrder(a, b, seqVal.domain)!);
      for (let j = i + 1; j < buckets.length; j++) {
        const ejList = [...buckets[j].all].sort((a, b) => compareTemporalOrder(a, b, seqVal.domain)!);
        for (const ei of eiList) {
          for (const ej of ejList) {
            const ord = compareTemporalOrder(ej, ei, seqVal.domain);
            if (ord !== null && ord < 0) {
              return makeConflict("OUT_OF_ORDER_RETRIEVAL_CAPABILITIES", sortEventsCanonically([ej, ei]));
            }
          }
        }
      }
    }
  }

  // Evaluate single failure or single cancellation against ALL analytical events
  if (allFailures.length === 1 || allCancellations.length === 1) {
    const isFail = allFailures.length === 1;
    const termEv = isFail ? allFailures[0] : allCancellations[0];

    if (!seqVal.trustworthy) {
      // Untrusted ordering: do NOT use array order or sorting to invent a gap or conflict
      return {
        applies: true,
        status: "unknown",
        evidence: "none",
        hasConflict: false,
        conflictReason: null,
        structuralGap: false,
        structuralGapReason: null,
        contradictoryEvents: [],
        rawEvidence,
        orderingDomain: "none",
        orderingTrustworthy: false,
        unavailableReason: "UNTRUSTED_EVENT_ORDERING",
      };
    }

    const sortedAnalytical = [...analyticalEvents].sort(
      (a, b) => compareTemporalOrder(a, b, seqVal.domain)!,
    );
    const laterAnalytical = sortedAnalytical.find(
      (a) => compareTemporalOrder(a, termEv, seqVal.domain)! > 0,
    );
    if (laterAnalytical) {
      return makeConflict(
        isFail ? "ANALYTICAL_STAGE_AFTER_RETRIEVAL_FAILURE" : "ANALYTICAL_STAGE_AFTER_RETRIEVAL_CANCELLATION",
        [termEv, laterAnalytical],
      );
    }

    const earlierAnalytical = sortedAnalytical.find(
      (a) => compareTemporalOrder(a, termEv, seqVal.domain)! < 0,
    );
    if (earlierAnalytical) {
      return makeConflict(
        isFail ? "RETRIEVAL_FAILURE_AFTER_ANALYTICAL_STAGE" : "RETRIEVAL_CANCELLATION_AFTER_ANALYTICAL_STAGE",
        [earlierAnalytical, termEv],
      );
    }
  }

  // Check if any retrieval capability event occurred AFTER the earliest analytical event
  if (seqVal.trustworthy) {
    const sortedAnalytical = [...analyticalEvents].sort(
      (a, b) => compareTemporalOrder(a, b, seqVal.domain)!,
    );
    const earliestAnalytical = sortedAnalytical[0];
    const sortedRetrieval = [...retrievalCapabilityEvents].sort(
      (a, b) => compareTemporalOrder(a, b, seqVal.domain)!,
    );
    const laterRet = sortedRetrieval.find(
      (r) => compareTemporalOrder(r, earliestAnalytical, seqVal.domain)! > 0,
    );
    if (laterRet) {
      return makeConflict("RETRIEVAL_CAPABILITY_AFTER_ANALYTICAL_STAGE", [earliestAnalytical, laterRet]);
    }
  }

  // Valid full 5-capability completion before analytical stage (requires trustworthy sequence domain)
  const allFiveStartedAndCompleted = buckets.every(
    (b) => b.starts.length === 1 && b.completions.length === 1,
  );
  if (seqVal.trustworthy && allFiveStartedAndCompleted) {
    const lastCompletedEv = buckets[buckets.length - 1].completions[0];
    return {
      applies: true,
      status: "completed",
      evidence: eventProvenance(lastCompletedEv),
      hasConflict: false,
      conflictReason: null,
      structuralGap: false,
      structuralGapReason: null,
      contradictoryEvents: [],
      rawEvidence,
      orderingDomain: seqVal.domain,
      orderingTrustworthy: true,
      unavailableReason: null,
    };
  }

  // Intra-retrieval skipped intermediate capability inconsistency:
  // Requires a trustworthy common sequence domain AND observed events that
  // temporally bracket the incomplete capability (an observed event at index <= idx
  // strictly preceding an observed event at a strictly later capability index > idx).
  let hasIntraRetrievalGap = false;
  if (seqVal.trustworthy) {
    for (let idx = 0; idx < buckets.length; idx++) {
      if (buckets[idx].completions.length > 0) continue;
      const earlierAnchorEvents = buckets.slice(0, idx + 1).flatMap((b) => b.all);
      const laterCapEvents = buckets.slice(idx + 1).flatMap((b) => b.all);
      if (earlierAnchorEvents.length === 0 || laterCapEvents.length === 0) continue;
      const bracketed = earlierAnchorEvents.some((earlierEv) =>
        laterCapEvents.some((laterEv) => {
          const ord = compareTemporalOrder(laterEv, earlierEv, seqVal.domain);
          return ord !== null && ord > 0;
        }),
      );
      if (bracketed) {
        hasIntraRetrievalGap = true;
        break;
      }
    }
  }
  if (hasIntraRetrievalGap) {
    return {
      applies: true,
      status: "unknown",
      evidence: "gap_unconfirmed",
      hasConflict: false,
      conflictReason: null,
      structuralGap: false,
      structuralGapReason: null,
      contradictoryEvents: [],
      rawEvidence,
      orderingDomain: seqVal.domain,
      orderingTrustworthy: true,
      unavailableReason: "AUTHORITATIVE_RUN_FINALIZATION_UNAVAILABLE",
    };
  }

  // Fail closed: do NOT emit structural_inference without an authoritative Run-finalization
  // and trustworthy runtime instrumentation contract.
  const instrumentationProvided =
    Boolean(instrumentation?.retrievalMethod && instrumentation.retrievalMethod.trim()) &&
    instrumentation?.emitsAllFiveCapabilities === true &&
    instrumentation?.observerActive === true;

  const unavailableReason = !seqVal.trustworthy
    ? "UNTRUSTED_EVENT_ORDERING"
    : instrumentationProvided
      ? "AUTHORITATIVE_RUN_FINALIZATION_UNAVAILABLE"
      : "MISSING_RUNTIME_INSTRUMENTATION_AND_RUN_FINALIZATION";

  return {
    applies: true,
    status: "unknown",
    evidence: "none",
    hasConflict: false,
    conflictReason: null,
    structuralGap: false,
    structuralGapReason: null,
    contradictoryEvents: [],
    rawEvidence,
    orderingDomain: seqVal.domain,
    orderingTrustworthy: seqVal.trustworthy,
    unavailableReason,
  };
}

/**
 * Derive Check C entries for the Workflow UI using only real runtime events.
 * Does NOT manufacture instrumentation guarantees or Run finalization closure.
 */
export function deriveWorkflowRetrievalCheckC(
  runId: string | undefined,
  events: readonly RunEvent[],
  selectedRetrievalMethod?: string,
): WorkflowCheckCEntry[] {
  const runScopedEvents = filterEventsByRun([...events], runId);
  if (runScopedEvents.length === 0) return [];

  const distinctRunIds = Array.from(
    new Set(
      runScopedEvents
        .map((e) => (typeof e.run_id === "string" ? e.run_id.trim() : ""))
        .filter((id) => Boolean(id)),
    ),
  );
  const effectiveRunId =
    runId && runId.trim()
      ? runId.trim()
      : distinctRunIds.length === 1
        ? distinctRunIds[0]
        : "";
  if (!effectiveRunId) return [];

  let retrievalMethodObserved: string | null = null;
  for (const ev of runScopedEvents) {
    if (
      ev.kind === "status" &&
      ev.stage === "retrieval" &&
      ev.operation === "retrieval_method_validation" &&
      ev.phase === "completed"
    ) {
      const strat = ev.strategy;
      if (typeof strat === "string" && strat.trim()) {
        retrievalMethodObserved = strat.trim();
      }
    }
  }

  const unitIds = Array.from(
    new Set(
      runScopedEvents
        .map((e) => (typeof e.query_unit_id === "string" ? e.query_unit_id.trim() : ""))
        .filter((id) => Boolean(id)),
    ),
  ).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));

  const entries: WorkflowCheckCEntry[] = [];
  for (const unitId of unitIds) {
    const result = evaluateRetrievalCheckC(unitId, effectiveRunId, runScopedEvents, {
      retrievalMethod: retrievalMethodObserved ?? selectedRetrievalMethod,
      emitsAllFiveCapabilities: false,
      observerActive: false,
    });
    if (result.applies) {
      entries.push({
        queryUnitId: unitId,
        retrievalMethodObserved,
        runtimeInstrumentationGuaranteed: false,
        runFinalizationAvailable: false,
        result,
      });
    }
  }
  return entries;
}
