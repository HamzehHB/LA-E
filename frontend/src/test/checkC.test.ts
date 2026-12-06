import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { Workflow } from "../components/Workflow";
import { StoreContext } from "../state/store";
import {
  deriveStageSubsteps,
  deriveWorkflowRetrievalCheckC,
  evaluateRetrievalCheckC,
} from "../components/workflowStages";
import type { RunEvent } from "../contracts/transport";

const RUN_ID = "run-check-c";
const UNIT_A = "ku-111111111111";
const UNIT_B = "ku-222222222222";

const CAPS = [
  "query_preparation",
  "candidate_retrieval",
  "relevance_assessment",
  "candidate_identification",
  "retrieval_evidence_recording",
] as const;

function mkRet(
  op: (typeof CAPS)[number],
  phase: "started" | "completed" | "failed" | "cancelled",
  seq: number,
  unitId = UNIT_A,
  runId = RUN_ID,
): RunEvent {
  return {
    seq,
    run_seq: seq,
    kind: "status",
    run_id: runId,
    stage: "retrieval",
    operation: op,
    phase,
    query_unit_id: unitId,
    message: `${op}:${phase}`,
    timestamp: `2026-11-25T00:00:${String(seq).padStart(2, "0")}Z`,
  };
}

function mkAnalytical(
  stage: string,
  seq: number,
  kind: "stage_started" | "stage_completed" | "stopped" = "stage_started",
  unitId = UNIT_A,
  runId = RUN_ID,
): RunEvent {
  return {
    seq,
    run_seq: seq,
    kind,
    run_id: runId,
    stage,
    query_unit_id: unitId,
    message: unitId,
    timestamp: `2026-11-25T00:00:${String(seq).padStart(2, "0")}Z`,
  };
}

function allFiveCaps(startSeq = 1, unitId = UNIT_A, runId = RUN_ID): RunEvent[] {
  const out: RunEvent[] = [];
  let s = startSeq;
  for (const cap of CAPS) {
    out.push(mkRet(cap, "started", s++, unitId, runId));
    out.push(mkRet(cap, "completed", s++, unitId, runId));
  }
  return out;
}

const GUARANTEED_INSTRUMENTATION = {
  retrievalMethod: "semantic",
  emitsAllFiveCapabilities: true,
  observerActive: true,
};

describe("Phase 4 — Increment 2: Check C Evidence, Safety & Runtime Integration", () => {
  describe("Core Check C Evidence & Fail-Closed Structural Inference", () => {
    it("6. Fully instrumented method with all 5 capabilities completed before analytical stage yields no false gap", () => {
      const events: RunEvent[] = [...allFiveCaps(1), mkAnalytical("comparison", 11)];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(true);
      expect(res.status).toBe("completed");
      expect(res.evidence).toBe("direct_stream");
      expect(res.hasConflict).toBe(false);
      expect(res.structuralGap).toBe(false);
      expect(res.orderingDomain).toBe("run_seq");
      expect(res.orderingTrustworthy).toBe(true);
      expect(res.unavailableReason).toBeNull();
    });

    it("7. Missing retrieval stream fails closed without emitting structural_inference (no Run finalization)", () => {
      const events: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkAnalytical("comparison", 5),
      ];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.hasConflict).toBe(false);
      expect(res.structuralGap).toBe(false);
      expect(res.structuralGapReason).toBeNull();
      expect(res.unavailableReason).toBe("AUTHORITATIVE_RUN_FINALIZATION_UNAVAILABLE");
      expect(res.rawEvidence).toHaveLength(2);
    });

    it("8. Retrieval failure followed by analytical execution yields explicit contradiction", () => {
      const failEv = mkRet("candidate_retrieval", "failed", 3);
      const analEv = mkAnalytical("comparison", 4);
      const events: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "completed", 2),
        failEv,
        analEv,
      ];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.hasConflict).toBe(true);
      expect(res.conflictReason).toBe("ANALYTICAL_STAGE_AFTER_RETRIEVAL_FAILURE");
      expect(res.contradictoryEvents).toEqual([failEv, analEv]);
    });

    it("9. Retrieval cancellation followed by analytical execution yields explicit contradiction", () => {
      const cancelEv = mkRet("query_preparation", "cancelled", 1);
      const analEv = mkAnalytical("llm_synthesis", 2);
      const events: RunEvent[] = [cancelEv, analEv];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.hasConflict).toBe(true);
      expect(res.conflictReason).toBe("ANALYTICAL_STAGE_AFTER_RETRIEVAL_CANCELLATION");
      expect(res.contradictoryEvents).toEqual([cancelEv, analEv]);
    });

    it("10. Missing retrieval events with analytical event does not invent failure, cancellation, or lost-event gap", () => {
      const events: RunEvent[] = [mkAnalytical("comparison", 5)];
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.hasConflict).toBe(false);
      expect(res.conflictReason).toBeNull();
      expect(res.structuralGap).toBe(false);
    });

    it("11. Method without guaranteed capability observer produces no structural inference", () => {
      const events: RunEvent[] = [mkAnalytical("comparison", 5)];
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, {
        retrievalMethod: "lexical",
        emitsAllFiveCapabilities: true,
        observerActive: false,
      });
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.structuralGap).toBe(false);
      expect(res.hasConflict).toBe(false);
    });

    it("12. Unknown retrieval method or unknown instrumentation preserves unknown/none", () => {
      const events: RunEvent[] = [mkAnalytical("comparison", 5)];
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, undefined);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.structuralGap).toBe(false);
      expect(res.hasConflict).toBe(false);
      expect(res.unavailableReason).toBe("MISSING_RUNTIME_INSTRUMENTATION_AND_RUN_FINALIZATION");
    });

    it("13. No retrieval or analytical events yields unknown/none", () => {
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [], GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(false);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.hasConflict).toBe(false);
    });

    it("14. Valid analytical event with incomplete instrumentation evidence preserves uncertainty", () => {
      const events: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkAnalytical("proposal", 3),
      ];
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, {
        retrievalMethod: "semantic",
        emitsAllFiveCapabilities: false,
        observerActive: true,
      });
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.structuralGap).toBe(false);
      expect(res.hasConflict).toBe(false);
    });

    it("15. Foreign Query Unit events do not satisfy or invalidate target Query Unit Check C", () => {
      const events: RunEvent[] = [
        mkRet("query_preparation", "failed", 1, UNIT_B),
        mkAnalytical("comparison", 2, "stage_started", UNIT_B),
        mkAnalytical("comparison", 3, "stage_started", UNIT_A, "other-run"),
      ];
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(false);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.hasConflict).toBe(false);
    });

    it("terminal SSE notifications alone do not establish stream closure or structural_inference", () => {
      const events: RunEvent[] = [
        {
          seq: 1,
          run_seq: 1,
          kind: "status",
          run_id: RUN_ID,
          stage: "retrieval",
          operation: "retrieval_method_validation",
          phase: "completed",
          message: "validated",
          timestamp: "2026-11-25T00:00:01Z",
          ...({ strategy: "semantic" } as Record<string, unknown>),
        },
        mkRet("query_preparation", "started", 2),
        mkAnalytical("comparison", 3),
        {
          seq: 4,
          run_seq: 4,
          kind: "stage_completed",
          run_id: RUN_ID,
          stage: "retrieval",
          message: "parent stage completed",
          timestamp: "2026-11-25T00:00:04Z",
        },
        {
          seq: 5,
          run_seq: 5,
          kind: "run_completed",
          run_id: RUN_ID,
          stage: "output",
          message: "done",
          timestamp: "2026-11-25T00:00:05Z",
        },
      ];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.structuralGap).toBe(false);
      expect(res.unavailableReason).toBe("AUTHORITATIVE_RUN_FINALIZATION_UNAVAILABLE");

      const entries = deriveWorkflowRetrievalCheckC(RUN_ID, events, "semantic");
      expect(entries).toHaveLength(1);
      expect(entries[0].runtimeInstrumentationGuaranteed).toBe(false);
      expect(entries[0].runFinalizationAvailable).toBe(false);
      expect(entries[0].result.structuralGap).toBe(false);
      expect(entries[0].result.evidence).toBe("none");
    });

    it("intra-retrieval skipped intermediate capability yields unknown/gap_unconfirmed without structural_inference", () => {
      const events: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "completed", 2),
        // candidate_retrieval skipped completely
        mkRet("relevance_assessment", "started", 3),
        mkRet("relevance_assessment", "completed", 4),
        mkAnalytical("comparison", 5),
      ];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.hasConflict).toBe(false);
      expect(res.structuralGap).toBe(false);
    });
  });

  describe("Event Ordering & Sequence Domain Validation", () => {
    it("orders accurately using same-domain run_seq without seq", () => {
      const events: RunEvent[] = allFiveCaps(1)
        .concat(mkAnalytical("comparison", 11))
        .map((e) => ({ ...e, seq: undefined }));

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events);
      expect(res.status).toBe("completed");
      expect(res.evidence).toBe("direct_stream");
      expect(res.orderingDomain).toBe("run_seq");
      expect(res.orderingTrustworthy).toBe(true);
    });

    it("orders accurately using same-domain global seq without run_seq", () => {
      const events: RunEvent[] = allFiveCaps(10)
        .concat(mkAnalytical("comparison", 25))
        .map((e) => ({ ...e, run_seq: null }));

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events);
      expect(res.status).toBe("completed");
      expect(res.evidence).toBe("direct_stream");
      expect(res.orderingDomain).toBe("seq");
      expect(res.orderingTrustworthy).toBe(true);
    });

    it("treats mixed sequence domains (run_seq-only vs seq-only) as untrusted relative order", () => {
      const mixedCompleted: RunEvent[] = allFiveCaps(1).map((e, idx) =>
        idx % 2 === 0 ? { ...e, seq: undefined } : { ...e, run_seq: undefined },
      );
      mixedCompleted.push({ ...mkAnalytical("comparison", 99), seq: undefined });

      const resComp = evaluateRetrievalCheckC(UNIT_A, RUN_ID, mixedCompleted);
      expect(resComp.orderingDomain).toBe("none");
      expect(resComp.orderingTrustworthy).toBe(false);
      expect(resComp.status).toBe("unknown");
      expect(resComp.evidence).toBe("none");
      expect(resComp.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");

      const failRunSeqOnly: RunEvent = { ...mkRet("query_preparation", "failed", 10), seq: undefined };
      const analSeqOnly: RunEvent = { ...mkAnalytical("comparison", 2), run_seq: undefined };
      const resFail = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [failRunSeqOnly, analSeqOnly]);
      expect(resFail.orderingDomain).toBe("none");
      expect(resFail.orderingTrustworthy).toBe(false);
      expect(resFail.hasConflict).toBe(false);
      expect(resFail.status).toBe("unknown");
      expect(resFail.evidence).toBe("none");
      expect(resFail.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");
      expect(resFail.rawEvidence).toHaveLength(2);
    });

    it("treats missing sequence values as untrusted ordering without fabricating conflicts or gaps", () => {
      const noSeqFail: RunEvent = { ...mkRet("query_preparation", "failed", 1), seq: undefined, run_seq: undefined };
      const noSeqAnal: RunEvent = { ...mkAnalytical("comparison", 2), seq: undefined, run_seq: undefined };

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [noSeqFail, noSeqAnal]);
      expect(res.orderingDomain).toBe("none");
      expect(res.orderingTrustworthy).toBe(false);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.hasConflict).toBe(false);
      expect(res.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");
      expect(res.rawEvidence).toHaveLength(2);
    });

    it("detects duplicate run_seq and duplicate seq values across the run/stream", () => {
      const dupRunSeqEvents: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        { ...mkRet("query_preparation", "completed", 1), seq: 2 },
        mkAnalytical("comparison", 3),
      ];
      const r1 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, dupRunSeqEvents);
      expect(r1.hasConflict).toBe(true);
      expect(r1.status).toBe("unknown");
      expect(r1.evidence).toBe("gap_unconfirmed");
      expect(r1.conflictReason).toBe("DUPLICATE_SEQUENCE_VALUE");
      expect(r1.contradictoryEvents).toHaveLength(2);

      // Duplicate seq across two units
      const dupGlobalSeq: RunEvent[] = [
        { ...mkRet("query_preparation", "started", 5), run_seq: 1 },
        { ...mkRet("query_preparation", "started", 5, UNIT_B), run_seq: 2 },
        { ...mkAnalytical("comparison", 6), run_seq: 3 },
      ];
      const r2 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, dupGlobalSeq);
      expect(r2.hasConflict).toBe(true);
      expect(r2.conflictReason).toBe("DUPLICATE_SEQUENCE_VALUE");
      expect(r2.contradictoryEvents).toHaveLength(2);
    });

    it("detects conflicting run_seq vs global seq relative orderings", () => {
      const evA: RunEvent = { ...mkRet("query_preparation", "started", 1), run_seq: 2, seq: 1 };
      const evB: RunEvent = { ...mkAnalytical("comparison", 2), run_seq: 1, seq: 2 };

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [evA, evB]);
      expect(res.hasConflict).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.conflictReason).toBe("CONFLICTING_SEQUENCE_DOMAINS");
      expect(res.orderingTrustworthy).toBe(false);
      expect(res.contradictoryEvents).toHaveLength(2);
    });

    it("detects malformed or non-positive sequence values", () => {
      for (const badVal of [0, -1, 1.5]) {
        const events: RunEvent[] = [
          { ...mkRet("query_preparation", "started", 1), run_seq: badVal },
          mkAnalytical("comparison", 2),
        ];
        const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events);
        expect(res.hasConflict).toBe(true);
        expect(res.evidence).toBe("gap_unconfirmed");
        expect(res.conflictReason).toBe("MALFORMED_SEQUENCE_VALUE");
        expect(res.orderingTrustworthy).toBe(false);
      }
    });
  });

  describe("Complete Failure, Cancellation & Capability Lifecycle Validation", () => {
    it("does NOT treat failure AFTER analytical activity as prior failure (even when first in array)", () => {
      const analEv = mkAnalytical("comparison", 2);
      const laterFailEv = mkRet("candidate_retrieval", "failed", 5);
      // Put laterFailEv BEFORE analEv in array order!
      const events: RunEvent[] = [laterFailEv, analEv];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events);
      expect(res.hasConflict).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.conflictReason).toBe("RETRIEVAL_FAILURE_AFTER_ANALYTICAL_STAGE");
      expect(res.contradictoryEvents).toEqual([analEv, laterFailEv]);
    });

    it("does NOT treat cancellation AFTER analytical activity as prior cancellation (even when first in array)", () => {
      const analEv = mkAnalytical("comparison", 2);
      const laterCancelEv = mkRet("relevance_assessment", "cancelled", 6);
      const events: RunEvent[] = [laterCancelEv, analEv];

      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, events);
      expect(res.hasConflict).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.conflictReason).toBe("RETRIEVAL_CANCELLATION_AFTER_ANALYTICAL_STAGE");
      expect(res.contradictoryEvents).toEqual([analEv, laterCancelEv]);
    });

    it("detects multiple failure events across capabilities", () => {
      const f1 = mkRet("query_preparation", "failed", 1);
      const f2 = mkRet("candidate_retrieval", "failed", 2);
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [f1, f2, mkAnalytical("comparison", 3)]);
      expect(res.hasConflict).toBe(true);
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.conflictReason).toBe("MULTIPLE_RETRIEVAL_FAILURES");
      expect(res.contradictoryEvents).toHaveLength(2);
    });

    it("detects multiple cancellation events", () => {
      const c1 = mkRet("query_preparation", "cancelled", 1);
      const c2 = mkRet("candidate_retrieval", "cancelled", 2);
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [c1, c2, mkAnalytical("comparison", 3)]);
      expect(res.hasConflict).toBe(true);
      expect(res.evidence).toBe("gap_unconfirmed");
      expect(res.conflictReason).toBe("MULTIPLE_RETRIEVAL_CANCELLATIONS");
      expect(res.contradictoryEvents).toHaveLength(2);
    });

    it("detects failure + cancellation on same capability and completed + failed on same capability", () => {
      const failAndCancel: RunEvent[] = [
        mkRet("candidate_retrieval", "failed", 1),
        mkRet("candidate_retrieval", "cancelled", 2),
        mkAnalytical("comparison", 3),
      ];
      const r1 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, failAndCancel);
      expect(r1.hasConflict).toBe(true);
      expect(r1.evidence).toBe("gap_unconfirmed");
      expect(r1.conflictReason).toBe("CONFLICTING_CAPABILITY_LIFECYCLE");

      const compAndFail: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "completed", 2),
        mkRet("query_preparation", "failed", 3),
        mkAnalytical("comparison", 4),
      ];
      const r2 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, compAndFail);
      expect(r2.hasConflict).toBe(true);
      expect(r2.evidence).toBe("gap_unconfirmed");
      expect(r2.conflictReason).toBe("CONFLICTING_CAPABILITY_LIFECYCLE");
    });

    it("detects duplicate started and duplicate completed events", () => {
      const dupStart: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "started", 2),
        mkAnalytical("comparison", 3),
      ];
      const r1 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, dupStart);
      expect(r1.hasConflict).toBe(true);
      expect(r1.conflictReason).toBe("DUPLICATE_CAPABILITY_STARTED");

      const dupComp: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "completed", 2),
        mkRet("query_preparation", "completed", 3),
        mkAnalytical("comparison", 4),
      ];
      const r2 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, dupComp);
      expect(r2.hasConflict).toBe(true);
      expect(r2.conflictReason).toBe("DUPLICATE_CAPABILITY_COMPLETED");
    });

    it("flags completed without started when instrumentation requires start, and preserves unknown/none when contract is unknown", () => {
      const capsWithoutStart: RunEvent[] = [];
      let s = 1;
      for (const cap of CAPS) {
        capsWithoutStart.push(mkRet(cap, "completed", s++));
      }
      capsWithoutStart.push(mkAnalytical("comparison", s));

      const rStrict = evaluateRetrievalCheckC(UNIT_A, RUN_ID, capsWithoutStart, {
        retrievalMethod: "lexical",
        requiresStartEvent: true,
      });
      expect(rStrict.hasConflict).toBe(true);
      expect(rStrict.evidence).toBe("gap_unconfirmed");
      expect(rStrict.conflictReason).toBe("COMPLETED_WITHOUT_STARTED");

      const rUnknownContract = evaluateRetrievalCheckC(UNIT_A, RUN_ID, capsWithoutStart, undefined);
      expect(rUnknownContract.hasConflict).toBe(false);
      expect(rUnknownContract.status).toBe("unknown");
      expect(rUnknownContract.evidence).toBe("none");
    });

    it("detects inverted capability order and retrieval capabilities executing after analytical stage", () => {
      const inverted: RunEvent[] = [
        mkRet("query_preparation", "completed", 1),
        mkRet("query_preparation", "started", 2),
        mkAnalytical("comparison", 3),
      ];
      const r1 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, inverted);
      expect(r1.hasConflict).toBe(true);
      expect(r1.conflictReason).toBe("CONFLICTING_CAPABILITY_ORDER");

      const capAfterAnalytical: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "completed", 2),
        mkRet("candidate_retrieval", "started", 3),
        mkRet("candidate_retrieval", "completed", 4),
        mkRet("relevance_assessment", "started", 5),
        mkRet("relevance_assessment", "completed", 6),
        mkRet("candidate_identification", "started", 7),
        mkRet("candidate_identification", "completed", 8),
        mkAnalytical("comparison", 9),
        mkRet("retrieval_evidence_recording", "started", 10),
        mkRet("retrieval_evidence_recording", "completed", 11),
      ];
      const r2 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, capAfterAnalytical);
      expect(r2.hasConflict).toBe(true);
      expect(r2.conflictReason).toBe("RETRIEVAL_CAPABILITY_AFTER_ANALYTICAL_STAGE");
    });

    it("16. Permuting equivalent event arrays yields identical Check C results across all categories", () => {
      const datasets: RunEvent[][] = [
        [...allFiveCaps(1), mkAnalytical("comparison", 11)],
        [
          mkRet("query_preparation", "started", 1),
          mkRet("query_preparation", "completed", 2),
          mkRet("candidate_retrieval", "failed", 3),
          mkAnalytical("comparison", 4),
        ],
        [mkAnalytical("comparison", 2), mkRet("candidate_retrieval", "failed", 5)],
        [
          { ...mkRet("query_preparation", "failed", 1), seq: undefined },
          { ...mkAnalytical("comparison", 2), run_seq: undefined },
        ],
        [
          mkRet("query_preparation", "completed", 1),
          mkRet("query_preparation", "failed", 2),
          mkAnalytical("comparison", 3),
        ],
      ];

      for (const base of datasets) {
        const reversed = [...base].reverse();
        const rotated = [...base.slice(1), base[0]];
        const r1 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, base, GUARANTEED_INSTRUMENTATION);
        const r2 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, reversed, GUARANTEED_INSTRUMENTATION);
        const r3 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, rotated, GUARANTEED_INSTRUMENTATION);
        expect(r2).toEqual(r1);
        expect(r3).toEqual(r1);
      }
    });
  });

  describe("kind='stopped' vs phase Field Distinction", () => {
    it("treats kind='stopped' on llm_synthesis as analytical stop, distinct from status phase='stopped'", () => {
      const stopKindEvents: RunEvent[] = [
        ...allFiveCaps(1),
        {
          seq: 11,
          run_seq: 11,
          kind: "stopped",
          run_id: RUN_ID,
          stage: "llm_synthesis",
          query_unit_id: UNIT_A,
          message: "llm_safe_stop",
          timestamp: "2026-11-25T00:00:11Z",
        },
      ];
      const rKind = evaluateRetrievalCheckC(UNIT_A, RUN_ID, stopKindEvents);
      expect(rKind.applies).toBe(true);
      expect(rKind.status).toBe("completed");

      const statusPhaseStopped: RunEvent[] = [
        ...allFiveCaps(1),
        {
          seq: 11,
          run_seq: 11,
          kind: "status",
          run_id: RUN_ID,
          stage: "llm_synthesis",
          phase: "stopped",
          query_unit_id: UNIT_A,
          message: "synthetic status",
          timestamp: "2026-11-25T00:00:11Z",
        },
      ];
      const rPhase = evaluateRetrievalCheckC(UNIT_A, RUN_ID, statusPhaseStopped);
      expect(rPhase.applies).toBe(false);
    });

    it("keeps kind='stopped' on stage='retrieval' distinct from status phase='stopped' on retrieval capabilities", () => {
      const retKindStopped: RunEvent[] = [
        {
          seq: 1,
          run_seq: 1,
          kind: "stopped",
          run_id: RUN_ID,
          stage: "retrieval",
          operation: "query_preparation",
          query_unit_id: UNIT_A,
          message: "halted",
          timestamp: "2026-11-25T00:00:01Z",
        },
        mkAnalytical("comparison", 2),
      ];
      const rRetStopKind = evaluateRetrievalCheckC(UNIT_A, RUN_ID, retKindStopped);
      expect(rRetStopKind.hasConflict).toBe(false);
      expect(rRetStopKind.status).toBe("unknown");
      expect(rRetStopKind.evidence).toBe("none");

      const capPhaseStopped: RunEvent[] = [
        {
          seq: 1,
          run_seq: 1,
          kind: "status",
          run_id: RUN_ID,
          stage: "retrieval",
          operation: "candidate_retrieval",
          phase: "stopped",
          query_unit_id: UNIT_A,
          message: "halted",
          timestamp: "2026-11-25T00:00:01Z",
        },
        mkAnalytical("comparison", 2),
      ];
      const rCapPhaseStopped = evaluateRetrievalCheckC(UNIT_A, RUN_ID, capPhaseStopped);
      expect(rCapPhaseStopped.hasConflict).toBe(true);
      expect(rCapPhaseStopped.evidence).toBe("gap_unconfirmed");
      expect(rCapPhaseStopped.conflictReason).toBe("UNRECOGNIZED_OR_STOPPED_CAPABILITY_PHASE");
    });
  });

  describe("Runtime Workflow.tsx Integration", () => {
    it("connects Check C to Workflow and renders completed status when all 5 capabilities complete before analytical work", () => {
      const events: RunEvent[] = [
        {
          seq: 1,
          run_seq: 1,
          kind: "run_started",
          run_id: RUN_ID,
          stage: "input",
          message: "started",
          timestamp: "2026-11-25T00:00:01Z",
        },
        ...allFiveCaps(2),
        mkAnalytical("comparison", 12),
      ];

      const testState = {
        appLanguage: "en" as const,
        retrievalType: "lexical" as const,
        run: {
          run_id: RUN_ID,
          current_stage: "comparison",
          stopped: false,
          status: "comparing",
          review_state: "awaiting_review",
        },
        runEvents: events,
      };

      render(
        React.createElement(
          StoreContext.Provider,
          { value: { state: testState } as never },
          React.createElement(Workflow),
        ),
      );

      const checkCRoot = screen.getByTestId("retrieval-check-c");
      const entry = within(checkCRoot).getByText(`Unit: ${UNIT_A}`).closest("[data-check-c-unit]");
      expect(entry).not.toBeNull();
      expect(entry).toHaveAttribute("data-check-c-unit", UNIT_A);
      expect(entry).toHaveAttribute("data-status", "completed");
      expect(entry).toHaveAttribute("data-evidence", "direct_stream");
      expect(entry).toHaveAttribute("data-conflict", "false");
      expect(entry).toHaveAttribute("data-structural-gap", "false");
    });

    it("renders Check C conflict badge in Workflow when retrieval fails before analytical stage", () => {
      const events: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "failed", 2),
        mkAnalytical("comparison", 3),
      ];
      const testState = {
        appLanguage: "en" as const,
        retrievalType: "semantic" as const,
        run: {
          run_id: RUN_ID,
          current_stage: "comparison",
          stopped: false,
          status: "comparing",
          review_state: "awaiting_review",
        },
        runEvents: events,
      };

      render(
        React.createElement(
          StoreContext.Provider,
          { value: { state: testState } as never },
          React.createElement(Workflow),
        ),
      );

      const checkCRoot = screen.getByTestId("retrieval-check-c");
      const entry = within(checkCRoot).getByText(`Unit: ${UNIT_A}`).closest("[data-check-c-unit]");
      expect(entry).toHaveAttribute("data-status", "unknown");
      expect(entry).toHaveAttribute("data-evidence", "gap_unconfirmed");
      expect(entry).toHaveAttribute("data-conflict", "true");
      expect(within(checkCRoot).getByText("Conflict")).toBeInTheDocument();
    });

    it("fails closed in Workflow even with selected semantic mode, completed validation, and run_completed SSE", () => {
      const events: RunEvent[] = [
        {
          seq: 1,
          run_seq: 1,
          kind: "status",
          run_id: RUN_ID,
          stage: "retrieval",
          operation: "retrieval_method_validation",
          phase: "completed",
          message: "validated semantic",
          timestamp: "2026-11-25T00:00:01Z",
          ...({ strategy: "semantic" } as Record<string, unknown>),
        },
        mkAnalytical("comparison", 2),
        {
          seq: 3,
          run_seq: 3,
          kind: "stage_completed",
          run_id: RUN_ID,
          stage: "retrieval",
          message: "retrieval completed",
          timestamp: "2026-11-25T00:00:03Z",
        },
        {
          seq: 4,
          run_seq: 4,
          kind: "run_completed",
          run_id: RUN_ID,
          stage: "output",
          message: "completed",
          timestamp: "2026-11-25T00:00:04Z",
        },
      ];
      const testState = {
        appLanguage: "en" as const,
        retrievalType: "semantic" as const,
        run: {
          run_id: RUN_ID,
          current_stage: "output",
          stopped: false,
          status: "completed",
          review_state: "awaiting_review",
        },
        runEvents: events,
      };

      render(
        React.createElement(
          StoreContext.Provider,
          { value: { state: testState } as never },
          React.createElement(Workflow),
        ),
      );

      const checkCRoot = screen.getByTestId("retrieval-check-c");
      const entry = within(checkCRoot).getByText(`Unit: ${UNIT_A}`).closest("[data-check-c-unit]");
      expect(entry).toHaveAttribute("data-status", "unknown");
      expect(entry).toHaveAttribute("data-evidence", "none");
      expect(entry).toHaveAttribute("data-conflict", "false");
      expect(entry).toHaveAttribute("data-structural-gap", "false");
    });

    it("does not render Check C when no analytical stage events exist", () => {
      const events: RunEvent[] = [
        {
          seq: 1,
          run_seq: 1,
          kind: "status",
          run_id: RUN_ID,
          stage: "retrieval",
          operation: "retrieval_method_validation",
          phase: "completed",
          message: "ready",
          timestamp: "2026-11-25T00:00:01Z",
        },
      ];
      const testState = {
        appLanguage: "en" as const,
        retrievalType: "lexical" as const,
        run: {
          run_id: RUN_ID,
          current_stage: "retrieval",
          stopped: false,
          status: "retrieval",
          review_state: "awaiting_review",
        },
        runEvents: events,
      };

      render(
        React.createElement(
          StoreContext.Provider,
          { value: { state: testState } as never },
          React.createElement(Workflow),
        ),
      );

      expect(screen.queryByTestId("retrieval-check-c")).not.toBeInTheDocument();
      const retrievalLi = screen.getByRole("listitem", { name: /^RETRIEVAL:/i });
      const substepsList = within(retrievalLi).getByRole("list", { name: "Retrieval Substeps" });
      expect(within(substepsList).getAllByRole("listitem")).toHaveLength(6);
    });
  });

  describe("Intra-Retrieval Gap Temporal Ordering & Anchor Requirements", () => {
    it("requires trustworthy common sequence domain for intra-retrieval gap (run_seq and seq)", () => {
      const runSeqOnly: RunEvent[] = [
        { ...mkRet("query_preparation", "started", 1), seq: undefined },
        { ...mkRet("query_preparation", "completed", 2), seq: undefined },
        { ...mkRet("relevance_assessment", "started", 3), seq: undefined },
        { ...mkRet("relevance_assessment", "completed", 4), seq: undefined },
        { ...mkAnalytical("comparison", 5), seq: undefined },
      ];
      const rRunSeq = evaluateRetrievalCheckC(UNIT_A, RUN_ID, runSeqOnly, GUARANTEED_INSTRUMENTATION);
      expect(rRunSeq.status).toBe("unknown");
      expect(rRunSeq.evidence).toBe("gap_unconfirmed");
      expect(rRunSeq.orderingDomain).toBe("run_seq");
      expect(rRunSeq.orderingTrustworthy).toBe(true);
      expect(rRunSeq.structuralGap).toBe(false);

      const globalSeqOnly: RunEvent[] = [
        { ...mkRet("query_preparation", "started", 10), run_seq: null },
        { ...mkRet("query_preparation", "completed", 11), run_seq: null },
        { ...mkRet("relevance_assessment", "started", 12), run_seq: null },
        { ...mkRet("relevance_assessment", "completed", 13), run_seq: null },
        { ...mkAnalytical("comparison", 14), run_seq: null },
      ];
      const rGlobalSeq = evaluateRetrievalCheckC(UNIT_A, RUN_ID, globalSeqOnly, GUARANTEED_INSTRUMENTATION);
      expect(rGlobalSeq.status).toBe("unknown");
      expect(rGlobalSeq.evidence).toBe("gap_unconfirmed");
      expect(rGlobalSeq.orderingDomain).toBe("seq");
      expect(rGlobalSeq.orderingTrustworthy).toBe(true);
      expect(rGlobalSeq.structuralGap).toBe(false);
    });

    it("returns unknown/none when intra-retrieval gap events use mixed domains or lack sequence values", () => {
      const mixedDomains: RunEvent[] = [
        { ...mkRet("query_preparation", "started", 1), seq: undefined },
        { ...mkRet("query_preparation", "completed", 2), seq: undefined },
        { ...mkRet("relevance_assessment", "started", 3), run_seq: undefined },
        { ...mkRet("relevance_assessment", "completed", 4), run_seq: undefined },
        { ...mkAnalytical("comparison", 5), seq: undefined },
      ];
      const rMixed = evaluateRetrievalCheckC(UNIT_A, RUN_ID, mixedDomains, GUARANTEED_INSTRUMENTATION);
      expect(rMixed.status).toBe("unknown");
      expect(rMixed.evidence).toBe("none");
      expect(rMixed.hasConflict).toBe(false);
      expect(rMixed.structuralGap).toBe(false);
      expect(rMixed.orderingDomain).toBe("none");
      expect(rMixed.orderingTrustworthy).toBe(false);
      expect(rMixed.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");
      expect(rMixed.rawEvidence).toHaveLength(5);

      const missingSeqs: RunEvent[] = [
        { ...mkRet("query_preparation", "started", 1), seq: undefined, run_seq: undefined },
        { ...mkRet("query_preparation", "completed", 2), seq: undefined, run_seq: undefined },
        { ...mkRet("relevance_assessment", "started", 3), seq: undefined, run_seq: undefined },
        { ...mkRet("relevance_assessment", "completed", 4), seq: undefined, run_seq: undefined },
        { ...mkAnalytical("comparison", 5), seq: undefined, run_seq: undefined },
      ];
      const rMissing = evaluateRetrievalCheckC(UNIT_A, RUN_ID, missingSeqs, GUARANTEED_INSTRUMENTATION);
      expect(rMissing.status).toBe("unknown");
      expect(rMissing.evidence).toBe("none");
      expect(rMissing.hasConflict).toBe(false);
      expect(rMissing.structuralGap).toBe(false);
      expect(rMissing.orderingDomain).toBe("none");
      expect(rMissing.orderingTrustworthy).toBe(false);
      expect(rMissing.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");
      expect(rMissing.rawEvidence).toHaveLength(5);
    });

    it("is permutation-invariant for both trustworthy and untrusted intra-retrieval gaps", () => {
      const trusted: RunEvent[] = [
        mkRet("query_preparation", "started", 1),
        mkRet("query_preparation", "completed", 2),
        mkRet("relevance_assessment", "started", 3),
        mkAnalytical("comparison", 4),
      ];
      const untrusted: RunEvent[] = trusted.map((e, i) =>
        i % 2 === 0 ? { ...e, seq: undefined } : { ...e, run_seq: undefined },
      );

      for (const base of [trusted, untrusted]) {
        const r1 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, base, GUARANTEED_INSTRUMENTATION);
        const r2 = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [...base].reverse(), GUARANTEED_INSTRUMENTATION);
        const r3 = evaluateRetrievalCheckC(
          UNIT_A,
          RUN_ID,
          [...base.slice(2), base[0], base[1]],
          GUARANTEED_INSTRUMENTATION,
        );
        expect(r2).toEqual(r1);
        expect(r3).toEqual(r1);
      }
    });

    it("returns unknown/none when later canonical capability lacks any earlier Retrieval anchor event", () => {
      const onlyLaterCap: RunEvent[] = [
        mkRet("relevance_assessment", "started", 1),
        mkRet("relevance_assessment", "completed", 2),
        mkAnalytical("comparison", 3),
      ];
      const res = evaluateRetrievalCheckC(UNIT_A, RUN_ID, onlyLaterCap, GUARANTEED_INSTRUMENTATION);
      expect(res.applies).toBe(true);
      expect(res.status).toBe("unknown");
      expect(res.evidence).toBe("none");
      expect(res.hasConflict).toBe(false);
      expect(res.structuralGap).toBe(false);
      expect(res.unavailableReason).toBe("AUTHORITATIVE_RUN_FINALIZATION_UNAVAILABLE");
      expect(res.rawEvidence).toHaveLength(3);
    });
  });

  describe("Untrusted Failure & Cancellation Ordering Evidence Safety", () => {
    it("returns unknown/none with UNTRUSTED_EVENT_ORDERING for failure + analytical under mixed or missing sequences, invariant to reversal", () => {
      const mixedPair: RunEvent[] = [
        { ...mkRet("candidate_retrieval", "failed", 1), seq: undefined },
        { ...mkAnalytical("comparison", 5), run_seq: undefined },
      ];
      const missingPair: RunEvent[] = [
        { ...mkRet("candidate_retrieval", "failed", 1), seq: undefined, run_seq: undefined },
        { ...mkAnalytical("comparison", 5), seq: undefined, run_seq: undefined },
      ];

      for (const base of [mixedPair, missingPair]) {
        const forward = evaluateRetrievalCheckC(UNIT_A, RUN_ID, base, GUARANTEED_INSTRUMENTATION);
        const reversed = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [...base].reverse(), GUARANTEED_INSTRUMENTATION);
        expect(forward.applies).toBe(true);
        expect(forward.status).toBe("unknown");
        expect(forward.evidence).toBe("none");
        expect(forward.hasConflict).toBe(false);
        expect(forward.structuralGap).toBe(false);
        expect(forward.orderingDomain).toBe("none");
        expect(forward.orderingTrustworthy).toBe(false);
        expect(forward.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");
        expect(forward.rawEvidence).toHaveLength(2);
        expect(reversed).toEqual(forward);
      }
    });

    it("returns unknown/none with UNTRUSTED_EVENT_ORDERING for cancellation + analytical under mixed or missing sequences, invariant to reversal", () => {
      const mixedPair: RunEvent[] = [
        { ...mkRet("query_preparation", "cancelled", 1), seq: undefined },
        { ...mkAnalytical("llm_synthesis", 2), run_seq: undefined },
      ];
      const missingPair: RunEvent[] = [
        { ...mkRet("query_preparation", "cancelled", 1), seq: undefined, run_seq: undefined },
        { ...mkAnalytical("llm_synthesis", 2), seq: undefined, run_seq: undefined },
      ];

      for (const base of [mixedPair, missingPair]) {
        const forward = evaluateRetrievalCheckC(UNIT_A, RUN_ID, base, GUARANTEED_INSTRUMENTATION);
        const reversed = evaluateRetrievalCheckC(UNIT_A, RUN_ID, [...base].reverse(), GUARANTEED_INSTRUMENTATION);
        expect(forward.applies).toBe(true);
        expect(forward.status).toBe("unknown");
        expect(forward.evidence).toBe("none");
        expect(forward.hasConflict).toBe(false);
        expect(forward.structuralGap).toBe(false);
        expect(forward.orderingDomain).toBe("none");
        expect(forward.orderingTrustworthy).toBe(false);
        expect(forward.unavailableReason).toBe("UNTRUSTED_EVENT_ORDERING");
        expect(forward.rawEvidence).toHaveLength(2);
        expect(reversed).toEqual(forward);
      }
    });

    it("preserves prior failure and cancellation conflicts under valid same-domain ordering", () => {
      const seqOnlyFail: RunEvent[] = [
        { ...mkRet("candidate_retrieval", "failed", 2), run_seq: null },
        { ...mkAnalytical("comparison", 3), run_seq: null },
      ];
      const rFail = evaluateRetrievalCheckC(UNIT_A, RUN_ID, seqOnlyFail);
      expect(rFail.hasConflict).toBe(true);
      expect(rFail.evidence).toBe("gap_unconfirmed");
      expect(rFail.conflictReason).toBe("ANALYTICAL_STAGE_AFTER_RETRIEVAL_FAILURE");
      expect(rFail.orderingDomain).toBe("seq");

      const runSeqOnlyCancel: RunEvent[] = [
        { ...mkRet("query_preparation", "cancelled", 1), seq: undefined },
        { ...mkAnalytical("llm_synthesis", 2), seq: undefined },
      ];
      const rCancel = evaluateRetrievalCheckC(UNIT_A, RUN_ID, runSeqOnlyCancel);
      expect(rCancel.hasConflict).toBe(true);
      expect(rCancel.evidence).toBe("gap_unconfirmed");
      expect(rCancel.conflictReason).toBe("ANALYTICAL_STAGE_AFTER_RETRIEVAL_CANCELLATION");
      expect(rCancel.orderingDomain).toBe("run_seq");
    });
  });

  describe("deriveStageSubsteps() Lifecycle Ambiguity Sanity Checks", () => {
    it("flags duplicate started events as conflict instead of unsupported running", () => {
      const events: RunEvent[] = [
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 1,
          seq: 1,
          stage: "input",
          operation: "source_selection",
          phase: "started",
          message: "start 1",
          timestamp: "t1",
        },
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 2,
          seq: 2,
          stage: "input",
          operation: "source_selection",
          phase: "started",
          message: "start 2",
          timestamp: "t2",
        },
      ];
      const res = deriveStageSubsteps("input", events, RUN_ID);
      const src = res.find((s) => s.key === "source_selection");
      expect(src?.status).toBe("unknown");
      expect(src?.status).not.toBe("running");
      expect(src?.evidence).toBe("gap_unconfirmed");
      expect(src?.has_conflict).toBe(true);
    });

    it("flags distinct or sequenced duplicate completions as conflict instead of unsupported completed", () => {
      const events: RunEvent[] = [
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 1,
          seq: 1,
          stage: "ingestion",
          operation: "reading",
          phase: "completed",
          message: "done 1",
          timestamp: "t1",
        },
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 2,
          seq: 2,
          stage: "ingestion",
          operation: "reading",
          phase: "completed",
          message: "done 2",
          timestamp: "t2",
        },
      ];
      const res = deriveStageSubsteps("ingestion", events, RUN_ID);
      const reading = res.find((s) => s.key === "reading");
      expect(reading?.status).toBe("unknown");
      expect(reading?.status).not.toBe("completed");
      expect(reading?.evidence).toBe("gap_unconfirmed");
      expect(reading?.has_conflict).toBe(true);
    });

    it("flags contradictory terminal events and inverted start/completion ordering", () => {
      const contradictory: RunEvent[] = [
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 1,
          stage: "input",
          operation: "source_selection",
          phase: "completed",
          message: "",
          timestamp: "t1",
        },
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 2,
          stage: "input",
          operation: "source_selection",
          phase: "failed",
          message: "",
          timestamp: "t2",
        },
      ];
      const rContradict = deriveStageSubsteps("input", contradictory, RUN_ID)[0];
      expect(rContradict.status).toBe("unknown");
      expect(rContradict.evidence).toBe("gap_unconfirmed");
      expect(rContradict.has_conflict).toBe(true);

      const inverted: RunEvent[] = [
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 1,
          stage: "input",
          operation: "source_selection",
          phase: "completed",
          message: "",
          timestamp: "t1",
        },
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 2,
          stage: "input",
          operation: "source_selection",
          phase: "started",
          message: "",
          timestamp: "t2",
        },
      ];
      const rInverted = deriveStageSubsteps("input", inverted, RUN_ID)[0];
      expect(rInverted.status).toBe("unknown");
      expect(rInverted.status).not.toBe("completed");
      expect(rInverted.evidence).toBe("gap_unconfirmed");
      expect(rInverted.has_conflict).toBe(true);
    });

    it("fails closed on mixed sequence domains between started and completed and stays permutation-invariant", () => {
      const mixedStartComp: RunEvent[] = [
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 1,
          stage: "input",
          operation: "source_selection",
          phase: "started",
          message: "",
          timestamp: "t1",
        },
        {
          kind: "status",
          run_id: RUN_ID,
          seq: 2,
          stage: "input",
          operation: "source_selection",
          phase: "completed",
          message: "",
          timestamp: "t2",
        },
      ];
      const rMixed = deriveStageSubsteps("input", mixedStartComp, RUN_ID)[0];
      expect(rMixed.status).toBe("unknown");
      expect(rMixed.status).not.toBe("completed");
      expect(rMixed.evidence).toBe("none");
      expect(rMixed.has_conflict).toBe(false);

      const validForward: RunEvent[] = [
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 1,
          seq: 1,
          stage: "input",
          operation: "source_selection",
          phase: "started",
          message: "start msg",
          timestamp: "t1",
        },
        {
          kind: "status",
          run_id: RUN_ID,
          run_seq: 2,
          seq: 2,
          stage: "input",
          operation: "source_selection",
          phase: "completed",
          message: "done msg",
          timestamp: "t2",
        },
      ];
      const rF = deriveStageSubsteps("input", validForward, RUN_ID)[0];
      const rR = deriveStageSubsteps("input", [...validForward].reverse(), RUN_ID)[0];
      expect(rR.status).toBe(rF.status);
      expect(rR.evidence).toBe(rF.evidence);
      expect(rR.state).toBe(rF.state);
      expect(rR.has_conflict).toBe(rF.has_conflict);
      expect(rR.message).toBe(rF.message);
      expect(rR.timestamp).toBe(rF.timestamp);
    });
  });
});
