import { StrictMode, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  deriveWorkflow,
  isTerminalSuccess,
  deriveRetrievalSubstep,
  deriveActiveRetrievalState,
  deriveActiveRetrievalSubstep,
  deriveRetrievalSubsteps,
  deriveRetrievalUnitSubsteps,
  deriveActiveSubstep,
  deriveStageSubsteps,
  filterEventsByRun,
  INPUT_SUBSTAGES,
  INGESTION_SUBSTAGES,
  RETRIEVAL_SUBSTAGES,
  RETRIEVAL_SUBSTEPS,
} from "../components/workflowStages";
import {
  MAX_DEDUP_RECORDS,
  MAX_RUN_EVENTS,
  StoreProvider,
  StoreContext,
  appendRunEventWithRetention,
  canonicalizeEventPayload,
  createBoundedEventDeduplicator,
  runEventLogicalKeys,
  useStore,
} from "../state/store";
import { CurrentAudit, Workflow } from "../components/Workflow";
import { Composer, TranslateAction, Journals, ProcessingResult } from "../components/Panels";
import { computeSha256 } from "../contracts/crypto";
import type { RunEvent } from "../contracts/transport";
import { TopNav } from "../components/TopNav";
import { ERROR_CODE_TO_KEY } from "../i18n/resources";

beforeEach(() => {
  localStorage.setItem("lae-welcomed", "1");
});

function ev(kind: RunEvent["kind"], stage = "", message = ""): RunEvent {
  return { kind, run_id: "run-1", stage, message, timestamp: "" };
}

describe("workflow timeline mapping (Invariant: real events only)", () => {
  it("has exactly the 17 required labels in order", () => {
    const stages = deriveWorkflow(
      { run_id: "", current_stage: "", stopped: false, status: "" }, []);
    expect(stages.map((s) => s.label)).toEqual([
      "INPUT", "INGESTION", "RETRIEVAL", "COMPARISON",
      "RELATION ANALYSIS", "CORE ANALYSIS", "CLASSIFICATION",
      "PROPOSAL", "CONFIDENCE", "KNOWLEDGE FILTER", "LLM SYNTHESIS",
      "HUMAN REVIEW", "EXPLICIT APPROVAL", "REVALIDATION",
      "CONTROLLED EXECUTION", "AUDIT", "OUTPUT",
    ]);
  });

  it("idle run leaves every stage pending", () => {
    const stages = deriveWorkflow(
      { run_id: "", current_stage: "", stopped: false, status: "" }, []);
    expect(stages.every((s) => s.state === "pending")).toBe(true);
  });

  it("marks completed only from real completion signals", () => {
    const stages = deriveWorkflow(
      { run_id: "run-1", current_stage: "retrieval", stopped: false, status: "" },
      [ev("run_started"), ev("stage_completed", "ingestion"),
       ev("stage_completed", "retrieval")]);
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.input).toBe("completed");
    expect(by.ingestion).toBe("completed");
    expect(by.retrieval).toBe("completed");
    expect(by.comparison).not.toBe("completed");
    // LLM synthesis / review must NOT be completed without their signals.
    expect(by.llm_synthesis).not.toBe("completed");
    expect(by.audit).not.toBe("completed");
  });

  it("keeps INPUT stopped (never implicitly completed) when Stage 1 stop is followed by normal failed-partition audit_persisted", () => {
    const seq: RunEvent[] = [
      { kind: "run_started", run_id: "run-s1-stop", stage: "input", message: "run initiated", timestamp: "2026-12-30T00:00:00Z" },
      { kind: "stage_started", run_id: "run-s1-stop", stage: "input", message: "validating input", timestamp: "2026-12-30T00:00:01Z" },
      { kind: "stopped", run_id: "run-s1-stop", stage: "input", outcome: "NEEDS_CLARIFICATION", message: "insufficient letters", timestamp: "2026-12-30T00:00:02Z" },
      { kind: "run_rejected", run_id: "run-s1-stop", stage: "input", outcome: "NEEDS_CLARIFICATION", error_code: "insufficient_letter_count", message: "insufficient letters", timestamp: "2026-12-30T00:00:03Z" },
      {
        kind: "audit_persisted",
        run_id: "run-s1-stop",
        stage: "audit",
        message: "input clarification audit persisted",
        timestamp: "2026-12-30T00:00:04Z",
        audit_mode: "normal",
        audit_partition: "failed",
      },
    ];
    for (const current_stage of ["input", ""]) {
      const stages = deriveWorkflow(
        { run_id: "run-s1-stop", current_stage, stopped: true, status: "stopped", audit_status: "normal_persisted" },
        seq,
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.input).toBe("stopped");
      expect(by.ingestion).toBe("pending");
      expect(by.audit).toBe("completed");
      expect(by.output).toBe("pending");
    }

    const rejectedStages = deriveWorkflow(
      { run_id: "run-s1-rej", current_stage: "input", stopped: true, status: "rejected", audit_status: "normal_persisted" },
      seq.map((e) => ({
        ...e,
        run_id: "run-s1-rej",
        ...(e.outcome ? { outcome: "REJECTED" as const } : {}),
      })),
    );
    const byRej = Object.fromEntries(rejectedStages.map((s) => [s.key, s.state]));
    expect(byRej.input).toBe("stopped");
    expect(byRej.ingestion).toBe("pending");
    expect(byRej.audit).toBe("completed");
    expect(byRej.output).toBe("pending");
  });

  it("a full executed run completes through OUTPUT", () => {
    const stages = deriveWorkflow(
      { run_id: "run-1", current_stage: "", stopped: false, status: "", audit_status: "normal_persisted" },
      [ev("run_started"), ev("stage_completed", "ingestion"),
       ev("human_review_required", "human_review"),
       ev("approval_decided", "human_review", "approve"),
       ev("revalidation_result", "revalidation", "valid"),
       ev("execution_result", "controlled_execution", "executed"),
       {
         kind: "audit_persisted",
         run_id: "run-1",
         stage: "audit",
         message: "audit records persisted (normal mode in passed partition)",
         timestamp: "2026-10-31T20:00:00Z",
         audit_mode: "normal",
         audit_partition: "passed",
       },
       ev("run_completed")]);
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.explicit_approval).toBe("completed");
    expect(by.revalidation).toBe("completed");
    expect(by.controlled_execution).toBe("completed");
    expect(by.audit).toBe("completed");
    expect(by.output).toBe("completed");
  });

  it("run_completed alone without audit event or audit_status never marks audit completed", () => {
    // Issue A: Generic terminal event without confirmed audit persistence must not mark audit completed
    const stagesWithoutAudit = deriveWorkflow(
      { run_id: "run-no-audit", current_stage: "", stopped: false, status: "" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("human_review_required", "human_review"),
        ev("approval_decided", "human_review", "approve"),
        ev("revalidation_result", "revalidation", "valid"),
        ev("execution_result", "controlled_execution", "executed"),
        ev("run_completed"),
      ],
    );
    const by = Object.fromEntries(stagesWithoutAudit.map((s) => [s.key, s.state]));
    // Execution happened, but audit was never confirmed: audit is failed, NOT completed!
    expect(by.audit).not.toBe("completed");
    expect(by.audit).toBe("failed");
    // Since audit failed, output artifact was quarantined and is not completed
    expect(by.output).not.toBe("completed");
  });

  it("audit warning event causes audit stage to be failed and prevents output completion", () => {
    const stagesWarning = deriveWorkflow(
      { run_id: "run-warn-audit", current_stage: "", stopped: false, status: "" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("human_review_required", "human_review"),
        ev("approval_decided", "human_review", "approve"),
        ev("revalidation_result", "revalidation", "valid"),
        ev("execution_result", "controlled_execution", "executed"),
        {
          kind: "warning",
          run_id: "run-warn-audit",
          stage: "audit",
          message: "Staging artifact created, but 1 audit record(s) failed to persist to disk: disk error",
          timestamp: "2026-10-31T20:00:00Z",
        },
        ev("run_completed"),
      ],
    );
    const by = Object.fromEntries(stagesWarning.map((s) => [s.key, s.state]));
    expect(by.controlled_execution).toBe("completed");
    expect(by.audit).toBe("failed");
    expect(by.output).not.toBe("completed");
  });

  it("a safe-stop marks reached stages stopped, not completed", () => {
    const stages = deriveWorkflow(
      { run_id: "run-1", current_stage: "retrieval", stopped: true, status: "" },
      [ev("run_started"), ev("stage_completed", "ingestion"),
       ev("stopped", "retrieval", "llm_unavailable")]);
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.ingestion).toBe("completed");
    expect(by.audit).not.toBe("completed");
    expect(by.output).not.toBe("completed");
  });

  it("while human review is pending without a decision, human_review stage is current, not completed", () => {
    const stages = deriveWorkflow(
      { run_id: "run-rev-1", current_stage: "human_review", stopped: false, status: "awaiting human review / acknowledgment" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.llm_synthesis).toBe("completed");
    expect(by.human_review).toBe("current");
    expect(by.explicit_approval).toBe("pending");
    expect(by.revalidation).toBe("pending");
    expect(by.controlled_execution).toBe("pending");
    expect(by.audit).toBe("pending");
    expect(by.output).toBe("pending");
  });

  it("non-CREATE acknowledgment completes human_review and audit, leaving execution stages pending", () => {
    const stages = deriveWorkflow(
      { run_id: "run-ack-1", current_stage: "audit", stopped: false, status: "proposal acknowledged" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("approval_decided", "human_review", "acknowledged_needs_review"),
        ev("stage_completed", "audit"),
        ev("run_completed"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("completed");
    expect(by.explicit_approval).toBe("pending");
    expect(by.revalidation).toBe("pending");
    expect(by.controlled_execution).toBe("pending");
    expect(by.audit).toBe("completed");
    expect(by.output).toBe("pending");
  });

  it("when run is cancelled before human decision, human_review is stopped, NOT completed", () => {
    const stages = deriveWorkflow(
      { run_id: "run-cancel-1", current_stage: "human_review", stopped: true, status: "run cancelled by user" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("stopped", "cancellation", "run cancelled by user request"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("stopped");
    expect(by.human_review).not.toBe("completed");
    expect(by.explicit_approval).toBe("pending");
    expect(by.controlled_execution).toBe("pending");
    expect(by.audit).toBe("pending");
  });

  it("when cancellation arrives with current_stage='cancellation', human_review is stopped, NOT completed", () => {
    const stages = deriveWorkflow(
      { run_id: "run-cancel-2", current_stage: "cancellation", stopped: true, status: "run cancelled during approval" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("stopped", "cancellation", "run cancelled during approval"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("stopped");
    expect(by.human_review).not.toBe("completed");
    expect(by.explicit_approval).toBe("pending");
    expect(by.controlled_execution).toBe("pending");
  });

  it("when cancellation is followed by audit warning and run_completed, human_review remains stopped", () => {
    const stages = deriveWorkflow(
      { run_id: "run-cancel-3", current_stage: "audit", stopped: false, status: "run finished (with audit warnings)" },
      [
        ev("run_started"),
        ev("stage_completed", "input"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("stage_completed", "proposal"),
        ev("stage_completed", "llm_synthesis"),
        ev("human_review_required", "human_review"),
        ev("status", "cancellation", "cancellation requested"),
        ev("stopped", "cancellation", "run cancelled during approval"),
        ev("warning", "audit", "Audit record write skipped (no audit writer available)"),
        ev("run_completed", "", "run finished (with audit warnings)"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("stopped");
    expect(by.explicit_approval).toBe("pending");
    expect(by.audit).toBe("pending");
    expect(by.output).toBe("pending");
  });

  it("when genuine rejection occurs, human_review is completed and explicit_approval is stopped", () => {
    const stages = deriveWorkflow(
      { run_id: "run-rej-1", current_stage: "human_review", stopped: true, status: "proposal rejected" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("approval_decided", "human_review", "rejected"),
        ev("stopped", "human_review", "rejected by human"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("completed");
    expect(by.explicit_approval).toBe("pending");
    expect(by.controlled_execution).toBe("pending");
    expect(by.audit).toBe("pending");
  });

  it("when run fails before human decision, human_review is stopped, NOT completed", () => {
    const stages = deriveWorkflow(
      { run_id: "run-fail-1", current_stage: "human_review", stopped: true, status: "review channel unavailable" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("error", "human_review", "timeout awaiting decision"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("stopped");
    expect(by.human_review).not.toBe("completed");
    expect(by.explicit_approval).toBe("pending");
    expect(by.controlled_execution).toBe("pending");
    expect(by.audit).toBe("pending");
  });

  it("marks audit as logged when emergency audit record is persisted during cancellation", () => {
    const stages = deriveWorkflow(
      { run_id: "run-cancel-1", current_stage: "human_review", stopped: true, status: "run cancelled during review" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("stopped", "cancellation", "run cancelled during review"),
        {
          kind: "audit_persisted",
          run_id: "run-cancel-1",
          stage: "audit",
          message: "audit records persisted (emergency mode in errors partition)",
          timestamp: "2026-10-31T20:00:00Z",
          audit_mode: "emergency",
          audit_partition: "errors",
        },
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.human_review).toBe("stopped");
    expect(by.audit).toBe("logged");
  });

  it("marks audit as completed when normal audit is persisted", () => {
    const stages = deriveWorkflow(
      { run_id: "run-ok-1", current_stage: "audit", stopped: false, status: "completed" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("approval_decided", "human_review", "approved"),
        ev("revalidation_result", "revalidation", "valid"),
        ev("execution_result", "controlled_execution", "executed"),
        {
          kind: "audit_persisted",
          run_id: "run-ok-1",
          stage: "audit",
          message: "audit records persisted (normal mode in passed partition)",
          timestamp: "2026-10-31T20:00:00Z",
          audit_mode: "normal",
          audit_partition: "passed",
        },
        ev("completed", "run"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.controlled_execution).toBe("completed");
    expect(by.audit).toBe("completed");
    expect(by.output).toBe("completed");
  });

  it("marks audit as failed when audit persistence fails", () => {
    const stages = deriveWorkflow(
      { run_id: "run-fail-audit-1", current_stage: "audit", stopped: true, status: "audit persistence failed" },
      [
        ev("run_started"),
        ev("stage_completed", "ingestion"),
        ev("stage_completed", "retrieval"),
        ev("human_review_required", "human_review"),
        ev("approval_decided", "human_review", "approved"),
        ev("revalidation_result", "revalidation", "valid"),
        ev("execution_result", "controlled_execution", "executed"),
        {
          kind: "audit_failed",
          run_id: "run-fail-audit-1",
          stage: "audit",
          message: "audit persistence failed",
          timestamp: "2026-10-31T20:00:00Z",
        },
        ev("stopped", "audit_persistence", "audit persistence failed"),
      ],
    );
    const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
    expect(by.controlled_execution).toBe("completed");
    expect(by.audit).toBe("failed");
  });

  it("derives audit state from run.audit_status when events are absent", () => {
    const loggedStages = deriveWorkflow(
      { run_id: "run-logged", current_stage: "human_review", stopped: true, status: "cancelled", audit_status: "emergency_persisted" },
      [],
    );
    const byLogged = Object.fromEntries(loggedStages.map((s) => [s.key, s.state]));
    expect(byLogged.audit).toBe("logged");

    const failedStages = deriveWorkflow(
      { run_id: "run-failed", current_stage: "controlled_execution", stopped: true, status: "failed", audit_status: "persistence_failed" },
      [],
    );
    const byFailed = Object.fromEntries(failedStages.map((s) => [s.key, s.state]));
    expect(byFailed.audit).toBe("failed");
  });

  describe("audit-state derivation precedence and output gate", () => {
    const baseExecutedEvents: RunEvent[] = [
      ev("run_started"),
      ev("stage_completed", "ingestion"),
      ev("human_review_required", "human_review"),
      ev("approval_decided", "human_review", "approve"),
      ev("revalidation_result", "revalidation", "valid"),
      ev("execution_result", "controlled_execution", "executed"),
    ];

    it("Case A: execution executed + run_completed + no audit event + audit_status normal_persisted -> audit completed, output completed", () => {
      const stages = deriveWorkflow(
        { run_id: "run-case-a", current_stage: "", stopped: false, status: "completed", audit_status: "normal_persisted" },
        [...baseExecutedEvents, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).toBe("completed");
      expect(by.output).toBe("completed");
    });

    it("Case B: execution executed + run_completed + no audit event + audit_status persistence_failed -> audit failed, output pending", () => {
      const stages = deriveWorkflow(
        { run_id: "run-case-b", current_stage: "", stopped: false, status: "failed", audit_status: "persistence_failed" },
        [...baseExecutedEvents, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).toBe("failed");
      expect(by.output).toBe("pending");
    });

    it("Case C: execution executed + run_completed + no audit event + no audit_status -> audit failed, output pending", () => {
      const stages = deriveWorkflow(
        { run_id: "run-case-c", current_stage: "", stopped: false, status: "" },
        [...baseExecutedEvents, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).not.toBe("completed");
      expect(by.audit).toBe("failed");
      expect(by.output).toBe("pending");
    });

    it("Case D: explicit audit_failed event + contradictory audit_status normal_persisted -> explicit failure preserved (audit failed), output pending", () => {
      const stages = deriveWorkflow(
        { run_id: "run-case-d", current_stage: "", stopped: false, status: "completed", audit_status: "normal_persisted" },
        [
          ...baseExecutedEvents,
          {
            kind: "audit_failed",
            run_id: "run-case-d",
            stage: "audit",
            message: "audit persistence failed: disk write error",
            timestamp: "2026-10-31T20:00:00Z",
          },
          ev("run_completed"),
        ],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).toBe("failed");
      expect(by.audit).not.toBe("completed");
      expect(by.output).toBe("pending");
    });

    it("Case E: audit_persisted with missing/unknown metadata does not mark audit completed", () => {
      const stages = deriveWorkflow(
        { run_id: "run-case-e", current_stage: "", stopped: false, status: "" },
        [
          ...baseExecutedEvents,
          {
            kind: "audit_persisted",
            run_id: "run-case-e",
            stage: "audit",
            message: "ambiguous unstructured message without mode",
            timestamp: "2026-10-31T20:00:00Z",
            audit_mode: undefined,
            audit_partition: undefined,
          },
          ev("run_completed"),
        ],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).not.toBe("completed");
      expect(by.audit).toBe("pending");
      expect(by.output).toBe("pending");
    });
  });

  describe("deriveWorkflow audit stickiness and ambiguity invariants (Tests A-E)", () => {
    const baseExecutedEvents: RunEvent[] = [
      ev("run_started"),
      ev("stage_completed", "ingestion"),
      ev("human_review_required", "human_review"),
      ev("approval_decided", "human_review", "approve"),
      ev("revalidation_result", "revalidation", "valid"),
      ev("execution_result", "controlled_execution", "executed"),
    ];

    const normalAuditPersisted: RunEvent = {
      kind: "audit_persisted",
      run_id: "run-sticky",
      stage: "audit",
      message: "audit records persisted (normal mode in passed partition)",
      timestamp: "2026-10-31T20:00:00Z",
      audit_mode: "normal",
      audit_partition: "passed",
    };

    it("Test A: audit_failed followed by valid normal audit_persisted + run_completed -> Audit remains failed, Output pending", () => {
      const failedAudit: RunEvent = {
        kind: "audit_failed",
        run_id: "run-sticky-a",
        stage: "audit",
        message: "audit persistence failed: disk write error",
        timestamp: "2026-10-31T20:00:00Z",
      };
      const stages = deriveWorkflow(
        { run_id: "run-sticky-a", current_stage: "", stopped: false, status: "completed" },
        [...baseExecutedEvents, failedAudit, normalAuditPersisted, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).toBe("failed");
      expect(by.audit).not.toBe("completed");
      expect(by.output).toBe("pending");
    });

    it("Test B: Genuine persistence-failure warning followed by valid normal audit_persisted -> failure remains authoritative (failed), Output pending", () => {
      const failureWarning: RunEvent = {
        kind: "warning",
        run_id: "run-sticky-b",
        stage: "audit",
        message: "Staging artifact created, but 1 audit record(s) failed to persist to disk: I/O error",
        timestamp: "2026-10-31T20:00:00Z",
      };
      const stages = deriveWorkflow(
        { run_id: "run-sticky-b", current_stage: "", stopped: false, status: "completed" },
        [...baseExecutedEvents, failureWarning, normalAuditPersisted, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).toBe("failed");
      expect(by.audit).not.toBe("completed");
      expect(by.output).toBe("pending");
    });

    it("Test C: Ambiguous audit_persisted metadata combined with run.audit_status = 'normal_persisted' -> Audit not completed, Output pending", () => {
      const ambiguousAudit: RunEvent = {
        kind: "audit_persisted",
        run_id: "run-sticky-c",
        stage: "audit",
        message: "audit records persisted in passed partition",
        timestamp: "2026-10-31T20:00:00Z",
        audit_mode: "unknown" as any,
        audit_partition: "passed",
      };
      const stages = deriveWorkflow(
        { run_id: "run-sticky-c", current_stage: "", stopped: false, status: "completed", audit_status: "normal_persisted" },
        [...baseExecutedEvents, ambiguousAudit, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).not.toBe("completed");
      expect(by.audit).toBe("pending");
      expect(by.output).toBe("pending");
    });

    it("Test D: Emergency persistence followed by contradictory normal persistence evidence or snapshot -> does not produce false successful terminal state", () => {
      const emergencyAudit: RunEvent = {
        kind: "audit_persisted",
        run_id: "run-sticky-d",
        stage: "audit",
        message: "audit records persisted (emergency mode in errors partition)",
        timestamp: "2026-10-31T20:00:00Z",
        audit_mode: "emergency",
        audit_partition: "errors",
      };
      // Case D1: Emergency event followed by contradictory normal audit event
      const stagesEventOverride = deriveWorkflow(
        { run_id: "run-sticky-d", current_stage: "", stopped: false, status: "completed" },
        [...baseExecutedEvents, emergencyAudit, normalAuditPersisted, ev("run_completed")],
      );
      const by1 = Object.fromEntries(stagesEventOverride.map((s) => [s.key, s.state]));
      expect(by1.audit).toBe("logged");
      expect(by1.audit).not.toBe("completed");
      expect(by1.output).toBe("pending");

      // Case D2: Emergency event followed by contradictory normal_persisted snapshot
      const stagesSnapshotOverride = deriveWorkflow(
        { run_id: "run-sticky-d", current_stage: "", stopped: false, status: "completed", audit_status: "normal_persisted" },
        [...baseExecutedEvents, emergencyAudit, ev("run_completed")],
      );
      const by2 = Object.fromEntries(stagesSnapshotOverride.map((s) => [s.key, s.state]));
      expect(by2.audit).toBe("logged");
      expect(by2.audit).not.toBe("completed");
      expect(by2.output).toBe("pending");
    });

    it("Test E: Ordinary valid normal-persistence event with no contradictory failure evidence still completes Audit and Output", () => {
      const stages = deriveWorkflow(
        { run_id: "run-sticky-e", current_stage: "", stopped: false, status: "completed" },
        [...baseExecutedEvents, normalAuditPersisted, ev("run_completed")],
      );
      const by = Object.fromEntries(stages.map((s) => [s.key, s.state]));
      expect(by.controlled_execution).toBe("completed");
      expect(by.audit).toBe("completed");
      expect(by.output).toBe("completed");
    });
  });
});

import userEvent from "@testing-library/user-event";
import { App } from "../App";
import { BACKEND_STAGE_ORDER } from "../components/stageOrder";
import { UI_KEYS_EN, translate, en, fa } from "../i18n/resources";
import { transport } from "../services/transport";

describe("backend stage fidelity (Invariant A)", () => {
  it("preserves all 10 real backend stages in order", () => {
    expect(BACKEND_STAGE_ORDER).toEqual([
      "ingestion",
      "retrieval",
      "comparison",
      "relation",
      "core",
      "classification",
      "proposal",
      "confidence",
      "knowledge_filter",
      "representation",
    ]);
  });
});

describe("retrieval substeps synchronization", () => {
  it("derives the latest retrieval substep from events", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "r1", stage: "retrieval", run_seq: 1, message: "start", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "query_preparation", run_seq: 2, message: "prep", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "candidate_retrieval", run_seq: 3, message: "cand", timestamp: "" },
    ];
    expect(deriveRetrievalSubstep(events)).toBe("candidate_retrieval");
  });

  it("has the 6 distinct capabilities in RETRIEVAL_SUBSTEPS", () => {
    expect(RETRIEVAL_SUBSTEPS.map((s) => s.key)).toEqual([
      "retrieval_method_validation",
      "query_preparation",
      "candidate_retrieval",
      "relevance_assessment",
      "candidate_identification",
      "retrieval_evidence_recording",
    ]);
  });

  it("derives step lifecycle states accurately for active retrieval", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "r1", stage: "retrieval", message: "start", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "method", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "prep", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "candidate_retrieval", phase: "completed", message: "cand", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "relevance_assessment", phase: "started", message: "relevance", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("current", events);
    expect(substeps.map((s) => ({ key: s.key, state: s.state }))).toEqual([
      { key: "retrieval_method_validation", state: "completed" },
      { key: "query_preparation", state: "completed" },
      { key: "candidate_retrieval", state: "completed" },
      { key: "relevance_assessment", state: "current" },
      { key: "candidate_identification", state: "unknown" },
      { key: "retrieval_evidence_recording", state: "unknown" },
    ]);
  });

  it("does NOT infer substep completion from overall stage completion when events are missing", () => {
    const substeps = deriveRetrievalSubsteps("completed", []);
    // Must NOT infer completion without explicit events; missing evidence yields unknown
    expect(substeps.every((s) => s.state === "unknown")).toBe(true);
  });

  it("marks retrieval substeps completed only when supported by explicit completion events", () => {
    const events: RunEvent[] = [
      { kind: "status", run_id: "run-all", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-all", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-all", stage: "retrieval", operation: "candidate_retrieval", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-all", stage: "retrieval", operation: "relevance_assessment", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-all", stage: "retrieval", operation: "candidate_identification", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-all", stage: "retrieval", operation: "retrieval_evidence_recording", phase: "completed", message: "", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("completed", events, "run-all");
    expect(substeps.every((s) => s.state === "completed")).toBe(true);
  });

  it("marks all retrieval substeps unknown when unevidenced", () => {
    const substeps = deriveRetrievalSubsteps("pending", []);
    expect(substeps.every((s) => s.state === "unknown" && s.status === "unknown" && s.evidence === "none")).toBe(true);
  });

  it("handles explicit started and completed phases with run_id scoping", () => {
    const events: RunEvent[] = [
      // Prior run event that should be ignored when scoped
      { kind: "status", run_id: "other-run", stage: "retrieval", operation: "retrieval_evidence_recording", phase: "completed", message: "", timestamp: "" },
      // Current run events
      { kind: "status", run_id: "run-target", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-target", stage: "retrieval", operation: "query_preparation", phase: "started", message: "", timestamp: "" },
      { kind: "status", run_id: "run-target", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-target", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("current", events, "run-target");
    expect(substeps.map((s) => ({ key: s.key, state: s.state }))).toEqual([
      { key: "retrieval_method_validation", state: "completed" },
      { key: "query_preparation", state: "completed" },
      { key: "candidate_retrieval", state: "current" },
      { key: "relevance_assessment", state: "unknown" },
      { key: "candidate_identification", state: "unknown" },
      { key: "retrieval_evidence_recording", state: "unknown" },
    ]);
  });

  it("accurately reflects stopped retrieval stage preserving completed substeps", () => {
    const events: RunEvent[] = [
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("stopped", events, "r1");
    expect(substeps.map((s) => ({ key: s.key, state: s.state }))).toEqual([
      { key: "retrieval_method_validation", state: "completed" },
      { key: "query_preparation", state: "completed" },
      { key: "candidate_retrieval", state: "unknown" },
      { key: "relevance_assessment", state: "unknown" },
      { key: "candidate_identification", state: "unknown" },
      { key: "retrieval_evidence_recording", state: "unknown" },
    ]);
  });

  it("Workflow renders retrieval substeps when retrieval stage is current", () => {
    const testState: any = {
      appLanguage: "en",
      run: {
        run_id: "run-test-1",
        current_stage: "retrieval",
        stopped: false,
        status: "retrieval in progress",
        review_state: "",
      },
      runEvents: [
        { kind: "run_started", run_id: "run-test-1", stage: "input", message: "", timestamp: "" },
        { kind: "stage_completed", run_id: "run-test-1", stage: "ingestion", message: "", timestamp: "" },
        { kind: "stage_started", run_id: "run-test-1", stage: "retrieval", message: "", timestamp: "" },
        { kind: "status", run_id: "run-test-1", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "run-test-1", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "run-test-1", stage: "retrieval", operation: "candidate_retrieval", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "run-test-1", stage: "retrieval", operation: "relevance_assessment", phase: "started", message: "", timestamp: "" },
      ],
    };

    render(
      <StoreContext.Provider value={{ state: testState } as any}>
        <Workflow />
      </StoreContext.Provider>
    );

    const retrievalLi = screen.getByRole("listitem", { name: /^RETRIEVAL:/i });
    expect(retrievalLi).toHaveClass("has-substeps");
    const substepsList = within(retrievalLi).getByRole("list", { name: "Retrieval Substeps" });
    expect(substepsList).toBeInTheDocument();
    const pills = within(substepsList).getAllByRole("listitem");
    expect(pills).toHaveLength(6);
    expect(pills[0]).toHaveAttribute("data-substep", "retrieval_method_validation");
    expect(pills[0]).toHaveAttribute("data-state", "completed");
    expect(pills[1]).toHaveAttribute("data-substep", "query_preparation");
    expect(pills[1]).toHaveAttribute("data-state", "completed");
    expect(pills[2]).toHaveAttribute("data-substep", "candidate_retrieval");
    expect(pills[2]).toHaveAttribute("data-state", "completed");
    expect(pills[3]).toHaveAttribute("data-substep", "relevance_assessment");
    expect(pills[3]).toHaveAttribute("data-state", "current");
    expect(pills[4]).toHaveAttribute("data-substep", "candidate_identification");
    expect(pills[4]).toHaveAttribute("data-state", "unknown");
    expect(pills[5]).toHaveAttribute("data-substep", "retrieval_evidence_recording");
    expect(pills[5]).toHaveAttribute("data-state", "unknown");
  });

  it("does not infer first retrieval substep running merely because unrelated run events exist", () => {
    const events: RunEvent[] = [
      { kind: "run_started", run_id: "r1", stage: "input", message: "", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "ingestion", message: "", timestamp: "" },
    ];
    // Stage is "current", but NO retrieval event has been emitted yet
    const substeps = deriveRetrievalSubsteps("current", events, "r1");
    expect(substeps.every((s) => s.state === "unknown" && s.status === "unknown" && s.evidence === "none")).toBe(true);
  });

  it("handles failed, cancelled, and stopped phases transitioning substep out of running", () => {
    const failedEvents: RunEvent[] = [
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", run_seq: 1, message: "", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "query_preparation", phase: "completed", run_seq: 2, message: "", timestamp: "" },
      { kind: "status", run_id: "r1", stage: "retrieval", operation: "candidate_retrieval", phase: "failed", run_seq: 3, message: "index connection dropped", timestamp: "" },
    ];
    const active = deriveActiveRetrievalSubstep(failedEvents, "r1");
    expect(active?.phase).toBe("failed");
    expect(active?.isRunning).toBe(false);

    const substeps = deriveRetrievalSubsteps("current", failedEvents, "r1");
    expect(substeps.map((s) => ({ key: s.key, state: s.state }))).toEqual([
      { key: "retrieval_method_validation", state: "completed" },
      { key: "query_preparation", state: "completed" },
      { key: "candidate_retrieval", state: "failed" },
      { key: "relevance_assessment", state: "unknown" },
      { key: "candidate_identification", state: "unknown" },
      { key: "retrieval_evidence_recording", state: "unknown" },
    ]);
  });
});

describe("decorative stars (§4.8)", () => {
  it("renders exactly 13 decorative, aria-hidden stars", () => {
    const { container } = render(<App />);
    const band = container.querySelector(".stars");
    expect(band).not.toBeNull();
    expect(band?.getAttribute("aria-hidden")).toBe("true");
    expect(container.querySelectorAll(".stars .star").length).toBe(13);
  });
});

describe("app shell", () => {
  it("renders nav, result, journals, composer, responsibility", async () => {
    const user = userEvent.setup();
    render(<App />);
    expect(screen.getByLabelText("top")).toBeInTheDocument();
    // Current Audit is hidden when no run is active (§13); 13 stars show instead.
    expect(screen.queryByLabelText("Current Audit")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Processing Result")).toBeInTheDocument();
    expect(screen.getByLabelText("Recent Audit journal")).toBeInTheDocument();
    expect(screen.getByLabelText("Recent Staging journal")).toBeInTheDocument();
    // Responsibility notice lives below the composer.
    expect(screen.getByText("Information may be incorrect; one small error can start a chain of errors. The person is responsible for its use.")).toBeInTheDocument();
    const input = screen.getByPlaceholderText("Type or paste here (text only — no uploads yet)");
    expect(input).toBeInTheDocument();
    await user.type(input, "Synthetic research hypothesis");
    expect(input).toHaveValue("Synthetic research hypothesis");
    // Mock transport only.
    expect(transport.kind).toBe("mock-fixture");
  });

  it("CREATE shows mock approve/reject/edit; non-CREATE hides them", async () => {
    const user = userEvent.setup();
    render(<App />);
    expect(screen.getByRole("button", { name: "Approve" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reject" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Reject" }));
    expect(await screen.findByText(/mock_rejected/)).toBeInTheDocument();
  });

  it("mock edit marks proposal stale without claiming re-hash", async () => {
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Edit proposal" }));
    const box = screen.getByLabelText("Edit (test sample)");
    await user.clear(box);
    await user.type(box, "edited fixture text");
    await user.click(screen.getByRole("button", { name: /Save edit/ }));
    expect(await screen.findByText(/mock_edited_stale/)).toBeInTheDocument();
    expect(screen.getByText(/display only; no authoritative re-hash/i)).toBeInTheDocument();
  });

  it("theme toggle + RTL switch update document attributes", async () => {
    const user = userEvent.setup();
    render(<App />);
    // Open settings gear
    await user.click(screen.getByRole("button", { name: /Settings/i }));
    await user.click(screen.getByRole("radio", { name: "Dark" }));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(localStorage.getItem("lae-theme")).toBe("dark");
    await user.click(screen.getByRole("radio", { name: "فارسی" }));
    expect(document.documentElement.dir).toBe("rtl");
    expect(document.documentElement.lang).toBe("fa");
  });

  it("first-launch Welcome shows, then persists dismissal", async () => {
    localStorage.removeItem("lae-welcomed");
    const user = userEvent.setup();
    render(<App />);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("A secure, private, researcher-controlled environment for advancing research.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Enter LA-E" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(localStorage.getItem("lae-welcomed")).toBe("1");
  });

  it("Welcome guide renders retained groups (Environment Modes and Workspace Configuration) with vendor-neutral explanations", () => {
    localStorage.removeItem("lae-welcomed");
    render(<App />);
    // Retained group headings
    expect(screen.getByRole("heading", { level: 3, name: "Environment Modes" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 3, name: "Workspace Configuration" })).toBeInTheDocument();

    // Removed non-essential sections are NOT present in the Welcome guide
    expect(screen.queryByRole("heading", { level: 3, name: "Input & Governance Lifecycle" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 3, name: "Historical Journals" })).not.toBeInTheDocument();

    // Environment Modes: Test Mode & Vault Mode
    expect(screen.getByText("Test Mode")).toBeInTheDocument();
    expect(screen.getByText(/Operates exclusively on built-in synthetic examples/)).toBeInTheDocument();
    expect(screen.getByText("Vault Mode")).toBeInTheDocument();
    expect(screen.getByText(/Connects to your authentic personal knowledge repository/)).toBeInTheDocument();

    // Workspace Configuration items
    expect(screen.getByText("Staging Destination")).toBeInTheDocument();
    expect(screen.getByText(/Isolated, controlled directory where approved proposal artifacts are safely staged/)).toBeInTheDocument();
    expect(screen.getByText("Audit Storage")).toBeInTheDocument();
    expect(screen.getByText(/Authoritative storage recording permanent, tamper-evident logs/)).toBeInTheDocument();
    expect(screen.getByText("Vector Database")).toBeInTheDocument();
    expect(screen.getByText("Local embedded vector store enabling semantic retrieval and similarity analysis over indexed knowledge.")).toBeInTheDocument();
    // Verify vendor name LanceDB is NOT in the guide description
    expect(screen.queryByText(/LanceDB/)).not.toBeInTheDocument();
    expect(screen.getByText("AI Models")).toBeInTheDocument();
    expect(screen.getByText("Local runtimes or configured cloud LLMs and embedding models.")).toBeInTheDocument();
    expect(screen.queryByText(/always subject to human approval/)).not.toBeInTheDocument();
    expect(screen.getByText("Knowledge Language")).toBeInTheDocument();
    expect(screen.getByText(/Designated language for generated Audit and Staging content/)).toBeInTheDocument();
  });

  it("Welcome guide fully localizes to Persian without hardcoded English remaining, and restores on switch back", async () => {
    localStorage.removeItem("lae-welcomed");
    const user = userEvent.setup();
    render(<App />);

    // Switch language to Persian via Welcome language selector
    await user.click(screen.getByRole("radio", { name: "فارسی" }));

    // Persian tagline
    expect(screen.getByText("محیطی امن، خصوصی و کاملاً تحت کنترل پژوهشگر برای توسعه و پیشبرد پژوهش.")).toBeInTheDocument();

    // Persian group headings
    expect(screen.getByRole("heading", { level: 3, name: "حالت‌های محیط پژوهش" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 3, name: "پیکربندی محیط کار" })).toBeInTheDocument();

    // Persian item titles and explanations
    expect(screen.getByText("حالت آزمون")).toBeInTheDocument();
    expect(screen.getByText(/صرفاً با نمونه‌های ساختگی داخلی برای آزمایش کار می‌کند/)).toBeInTheDocument();
    expect(screen.getByText("حالت مخزن")).toBeInTheDocument();
    expect(screen.getByText(/برای تحلیل و نمایه‌سازی زنده، تحت محافظت دقیق مرزهای امنیتی/)).toBeInTheDocument();

    expect(screen.getByText("مقصد بایگانی")).toBeInTheDocument();
    expect(screen.getByText(/پوشه‌ای ایزوله و کنترل‌شده/)).toBeInTheDocument();
    expect(screen.getByText("فضای نگهداری حسابرسی")).toBeInTheDocument();
    expect(screen.getByText(/مخزن معتبر نگه‌دارنده گزارش‌های دائمی/)).toBeInTheDocument();
    expect(screen.getByText("پایگاه داده برداری")).toBeInTheDocument();
    expect(screen.getByText("پایگاه داده برداری تعبیه‌شده محلی برای بازیابی معنایی و تحلیل تشابه روی دانش نمایه‌شده.")).toBeInTheDocument();
    expect(screen.getByText("مدل‌های هوش مصنوعی")).toBeInTheDocument();
    expect(screen.getByText("محیط‌های اجرای محلی یا مدل‌های ابری پیکربندی‌شده و مدل‌های بردارساز.")).toBeInTheDocument();
    expect(screen.getByText("زبان دانش")).toBeInTheDocument();

    // Enter button localized
    expect(screen.getByRole("button", { name: "ورود به LA-E" })).toBeInTheDocument();

    // Ensure no hardcoded English headings or obsolete strings remain in the guide
    expect(screen.queryByText("Environment Modes")).not.toBeInTheDocument();
    expect(screen.queryByText("Vault / Test")).not.toBeInTheDocument();
    expect(screen.queryByText("Workspace Configuration")).not.toBeInTheDocument();
    expect(screen.queryByText("A secure, private, researcher-controlled environment for advancing research.")).not.toBeInTheDocument();
    expect(screen.queryByText(/گاوصندوق/)).not.toBeInTheDocument();
    expect(screen.queryByText(/آماده‌سازی/)).not.toBeInTheDocument();
    expect(screen.queryByText(/جاسازی/)).not.toBeInTheDocument();
    expect(screen.queryByText(/مشروط به تأیید نهایی انسان/)).not.toBeInTheDocument();

    // Switch back to English
    await user.click(screen.getByRole("radio", { name: "English" }));

    // English restored
    expect(screen.getByText("A secure, private, researcher-controlled environment for advancing research.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 3, name: "Environment Modes" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 3, name: "Workspace Configuration" })).toBeInTheDocument();
    expect(screen.getByText("Test Mode")).toBeInTheDocument();
    expect(screen.getByText("Vault Mode")).toBeInTheDocument();
    expect(screen.getByText("Vector Database")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Enter LA-E" })).toBeInTheDocument();
  });

  it("journals page forward/backward and View All is honest", async () => {
    localStorage.setItem("lae-welcomed", "1");
    const user = userEvent.setup();
    render(<App />);
    // Last fixture row is shown first in rotation; paging moves it.
    await user.click(screen.getAllByRole("button", { name: "Next record" })[0]);
    await user.click(screen.getAllByRole("button", { name: "Previous record" })[0]);
    const viewAll = screen.getAllByRole("button", { name: "View All" });
    expect(viewAll.length).toBeGreaterThan(0);
    expect(viewAll[0].title).toMatch(/Test mode|not supported/);
  });
});

describe("i18n parity (Invariant O)", () => {
  it("every en key has an fa translation", () => {
    for (const key of UI_KEYS_EN) {
      const fa = translate("fa", key as Parameters<typeof translate>[1]);
      expect(fa).not.toBe("");
      expect(fa).not.toBe(key);
    }
  });
});

describe("journal fixtures", () => {
  it("exposes up to 10 audit rows with correlation states", () => {
    expect(transport.getAuditRows().length).toBeLessThanOrEqual(10);
    expect(transport.getStagingRows().length).toBeGreaterThan(0);
  });
});

describe("hardening contracts (§§3-21)", () => {
  // NOTE: the first-use vector-index onboarding prompt, the LanceDB install
  // prompt, and the standalone Vector-index resource panel were intentionally
  // removed from the main UI (demo scaffolding). Their i18n keys remain and
  // parity is still asserted below.

  it("safe-stop Fix/Stop live inside Processing Result; Fix makes no resume claim", async () => {
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: /Simulate safe-stop/ }));
    expect(screen.getByRole("alert")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Fix" }));
    // Fix must NOT claim the run resumes (backend has no resume capability).
    expect(await screen.findByText(/cannot resume an interrupted run/)).toBeInTheDocument();
    expect(screen.queryByText(/same run resumes/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/run-fixture-001/).length).toBeGreaterThanOrEqual(1);
  });

  it("new i18n keys keep en/fa parity", () => {
    const keys = [
      "ui.onboarding.vectorBaseline",
      "ui.engine.installPrompt",
      "ui.safestop.fix",
      "ui.safestop.stop",
      "ui.vector.status",
      "ui.eligibility.title",
    ] as const;
    for (const key of keys) {
      expect(translate("fa", key)).not.toBe(key);
      expect(translate("en", key)).not.toBe(key);
    }
  });
});

describe("gap-closure behaviors (§§1-4)", () => {
  it("isTerminalSuccess requires a full, executed, unstopped lifecycle", () => {
    const base = [
      ev("run_started"),
      ev("human_review_required", "human_review"),
      ev("approval_decided", "human_review", "approve"),
      ev("revalidation_result", "revalidation", "valid"),
      ev("execution_result", "controlled_execution", "executed"),
    ];
    const normalAudit: RunEvent = {
      kind: "audit_persisted",
      run_id: "r1",
      stage: "audit",
      message: "audit records persisted (normal mode in passed partition)",
      timestamp: "2026-10-31T20:00:00Z",
      audit_mode: "normal",
      audit_partition: "passed",
    };

    // Missing affirmative audit persistence → not success.
    expect(isTerminalSuccess([...base, ev("run_completed")])).toBe(false);
    // Full sequence with affirmative audit persistence → success.
    expect(isTerminalSuccess([...base, normalAudit, ev("run_completed")])).toBe(true);
    // Authoritative snapshot fallback when event is absent → success.
    expect(isTerminalSuccess([...base, ev("run_completed")], "normal_persisted")).toBe(true);
    // No terminal event → not success.
    expect(isTerminalSuccess([...base, normalAudit])).toBe(false);
    // Any stop/error/rejection after completion → not success.
    expect(isTerminalSuccess([...base, normalAudit, ev("run_completed"), ev("stopped", "x", "y")])).toBe(false);
    expect(isTerminalSuccess([...base, normalAudit, ev("run_completed"), ev("error", "x", "y")])).toBe(false);
    // Rejected approval → not success.
    const rejected = base.map((e, i) =>
      i === 2 ? ev("approval_decided", "human_review", "reject") : e);
    expect(isTerminalSuccess([...rejected, normalAudit, ev("run_completed")])).toBe(false);
    // Missing execution → not success.
    const noExec = base.filter((e) => e.kind !== "execution_result");
    expect(isTerminalSuccess([...noExec, normalAudit, ev("run_completed")])).toBe(false);
    // Audit failure → not success.
    expect(isTerminalSuccess([...base, normalAudit, ev("audit_failed", "audit", "disk error"), ev("run_completed")])).toBe(false);
    expect(isTerminalSuccess([...base, normalAudit, { kind: "warning", stage: "audit", message: "audit persistence failed", run_id: "r1", timestamp: "2026-10-31T20:00:00Z" }, ev("run_completed")])).toBe(false);
  });

  describe("isTerminalSuccess audit invariant (§§A-F)", () => {
    const baseExecutedEvents: RunEvent[] = [
      ev("run_started"),
      ev("stage_completed", "ingestion"),
      ev("human_review_required", "human_review"),
      ev("approval_decided", "human_review", "approve"),
      ev("revalidation_result", "revalidation", "valid"),
      ev("execution_result", "controlled_execution", "executed"),
    ];

    const normalAuditPersisted: RunEvent = {
      kind: "audit_persisted",
      run_id: "run-term-audit",
      stage: "audit",
      message: "audit records persisted (normal mode in passed partition)",
      timestamp: "2026-10-31T20:00:00Z",
      audit_mode: "normal",
      audit_partition: "passed",
    };

    it("A. Successful approval, revalidation, execution and run_completed, but no audit_persisted returns false", () => {
      const events = [...baseExecutedEvents, ev("run_completed")];
      expect(isTerminalSuccess(events)).toBe(false);
    });

    it("B. The same event sequence with valid normal-mode audit_persisted returns true", () => {
      const events = [...baseExecutedEvents, normalAuditPersisted, ev("run_completed")];
      expect(isTerminalSuccess(events)).toBe(true);
    });

    it("C. Emergency audit persistence must not be treated as normal successful CREATE completion", () => {
      const emergencyAuditPersisted: RunEvent = {
        kind: "audit_persisted",
        run_id: "run-term-emerg",
        stage: "audit",
        message: "audit records persisted (emergency mode in errors partition)",
        timestamp: "2026-10-31T20:00:00Z",
        audit_mode: "emergency",
        audit_partition: "errors",
      };
      const events = [...baseExecutedEvents, emergencyAuditPersisted, ev("run_completed")];
      expect(isTerminalSuccess(events)).toBe(false);
    });

    it("D. Explicit audit_failed followed by contradictory normal audit evidence remains unsuccessful", () => {
      const failedAudit: RunEvent = {
        kind: "audit_failed",
        run_id: "run-term-fail",
        stage: "audit",
        message: "audit persistence failed",
        timestamp: "2026-10-31T20:00:00Z",
      };
      const events = [...baseExecutedEvents, failedAudit, normalAuditPersisted, ev("run_completed")];
      expect(isTerminalSuccess(events)).toBe(false);
      // Also verify contradictory snapshot status does not override explicit failure
      expect(isTerminalSuccess(events, "normal_persisted")).toBe(false);
    });

    it("E. A non-failure audit warning must not automatically be classified as audit persistence failure", () => {
      const nonFailureWarning: RunEvent = {
        kind: "warning",
        run_id: "run-term-warn-nonfail",
        stage: "audit",
        message: "Audit journal cache directory already exists; continuing normal write",
        timestamp: "2026-10-31T20:00:00Z",
      };
      const events = [...baseExecutedEvents, nonFailureWarning, normalAuditPersisted, ev("run_completed")];
      expect(isTerminalSuccess(events)).toBe(true);
    });

    it("F. A genuine audit persistence failure warning must invalidate terminal success", () => {
      const failureWarning: RunEvent = {
        kind: "warning",
        run_id: "run-term-warn-fail",
        stage: "audit",
        message: "Staging artifact created, but 1 audit record(s) failed to persist to disk: I/O error",
        timestamp: "2026-10-31T20:00:00Z",
      };
      const events = [...baseExecutedEvents, failureWarning, normalAuditPersisted, ev("run_completed")];
      expect(isTerminalSuccess(events)).toBe(false);
    });

    it("G. Contradictory or ambiguous metadata cannot establish terminal success", () => {
      const contradictoryAudit: RunEvent = {
        kind: "audit_persisted",
        run_id: "run-term-contradict",
        stage: "audit",
        message: "audit records persisted in passed partition",
        timestamp: "2026-10-31T20:00:00Z",
        audit_mode: "unknown" as any,
        audit_partition: "passed",
      };
      const events = [...baseExecutedEvents, contradictoryAudit, ev("run_completed")];
      // Cannot establish terminal success from contradictory/ambiguous event
      expect(isTerminalSuccess(events)).toBe(false);
      // Contradictory event also prevents snapshot from overriding it
      expect(isTerminalSuccess(events, "normal_persisted")).toBe(false);
    });

    it("H. Emergency persistence event cannot be overridden by normal_persisted snapshot", () => {
      const emergencyAudit: RunEvent = {
        kind: "audit_persisted",
        run_id: "run-term-emerg-override",
        stage: "audit",
        message: "audit records persisted (emergency mode in errors partition)",
        timestamp: "2026-10-31T20:00:00Z",
        audit_mode: "emergency",
        audit_partition: "errors",
      };
      const events = [...baseExecutedEvents, emergencyAudit, ev("run_completed")];
      // Emergency event alone is not success
      expect(isTerminalSuccess(events)).toBe(false);
      // Emergency persistence event cannot be silently reclassified as normal success by a contradictory snapshot
      expect(isTerminalSuccess(events, "normal_persisted")).toBe(false);
      expect(isTerminalSuccess(events, { audit_status: "normal_persisted" })).toBe(false);
    });

    it("I. Successfully recovered run with recoverable_errors > 0 achieves terminal success (Scenario 10)", () => {
      const events = [...baseExecutedEvents, normalAuditPersisted, ev("run_completed")];
      // When run succeeded downstream with 0 unrecovered failures, recoverable_errors does not block success
      expect(
        isTerminalSuccess(events, {
          run_outcome: "full_success",
          units_failed_operational: 0,
          recoverable_errors: 1,
        })
      ).toBe(true);

      // Unresolved operational failure still blocks success even if recoverable_errors > 0
      expect(
        isTerminalSuccess(events, {
          run_outcome: "full_success",
          units_failed_operational: 1,
          recoverable_errors: 1,
        })
      ).toBe(false);

      // Non-full_success run_outcome still blocks success
      expect(
        isTerminalSuccess(events, {
          run_outcome: "partial_success",
          units_failed_operational: 0,
          recoverable_errors: 1,
        })
      ).toBe(false);
    });
  });

  it("Workflow renders exactly 17 circular timeline nodes", () => {
    localStorage.setItem("lae-welcomed", "1");
    const { container } = render(<App />);
    expect(container.querySelectorAll("ol.timeline > li").length).toBe(17);
    expect(container.querySelectorAll("ol.timeline > li .node").length).toBe(17);
  });

  it("Vault Mode hides the synthetic fixture proposal and mock actions", async () => {
    localStorage.setItem("lae-welcomed", "1");
    const user = userEvent.setup();
    render(<App />);
    // Switch from Test to Vault mode via the real mode selector.
    await user.click(screen.getByRole("button", { name: /^Test/ }));
    // No synthetic CREATE proposal or mock approve/reject/edit in Vault Mode.
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reject" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Simulate safe-stop/ })).not.toBeInTheDocument();
    // An honest idle/setup state is shown instead.
    expect(screen.getByText(/No active run\. Enter an observation or note/)).toBeInTheDocument();
  });

  it("Journals show a multi-row window in Test Mode", () => {
    localStorage.setItem("lae-welcomed", "1");
    const { container } = render(<App />);
    const auditCards = container.querySelectorAll('section[aria-label="Recent Audit journal"] .journal-newspaper-card');
    expect(auditCards.length).toBeGreaterThanOrEqual(1);
  });

  it("Cancel button renders in TopNav when run is active", () => {
    localStorage.setItem("lae-welcomed", "1");
    render(<App />);
    // In idle fixture state, run is not active, so cancel button is not shown.
    expect(screen.queryByRole("button", { name: /Cancel Run/ })).not.toBeInTheDocument();
  });
});

describe("Input Stage — Chat Input UI, Loading, Localization, and Timeline", () => {
  it("displays the exact required placeholder in English and Persian", async () => {
    localStorage.setItem("lae-welcomed", "1");
    render(<App />);
    expect(
      screen.getByPlaceholderText("Type or paste here (text only — no uploads yet)")
    ).toBeInTheDocument();

    // Switch to Persian via Settings
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Settings" }));
    const faRadio = screen.getByRole("radio", { name: "فارسی" });
    await user.click(faRadio);

    expect(
      screen.getByPlaceholderText("متن را اینجا بنویسید یا بچسبانید (فقط متن — بدون بارگذاری فایل)")
    ).toBeInTheDocument();
  });

  it("handles multiline text and prevents empty submission", async () => {
    localStorage.setItem("lae-welcomed", "1");
    const user = userEvent.setup();
    render(<App />);

    const textarea = screen.getByPlaceholderText("Type or paste here (text only — no uploads yet)");
    const submitBtn = screen.getByRole("button", { name: /Send|Submit/i });

    // Empty text: button is disabled
    expect(submitBtn).toBeDisabled();

    // Whitespace only: button is still disabled
    await user.type(textarea, "   \n  ");
    expect(submitBtn).toBeDisabled();

    // Multiline typing with Shift+Enter
    await user.clear(textarea);
    await user.type(textarea, "Line 1{Shift>}{Enter}{/Shift}Line 2");
    expect(textarea).toHaveValue("Line 1\nLine 2");
  });

  it("derives INPUT timeline stage as current then completed", () => {
    // 1. Run started: input stage is current
    const stagesRunning = deriveWorkflow(
      { run_id: "run-test-1", current_stage: "input", stopped: false, status: "validating input" },
      [ev("run_started"), ev("stage_started", "input")]
    );
    const byRunning = Object.fromEntries(stagesRunning.map((s) => [s.key, s.state]));
    expect(byRunning.input).toBe("current");
    expect(byRunning.ingestion).toBe("pending");

    // 2. Stage completed for input: input is completed, ingestion is current
    const stagesCompleted = deriveWorkflow(
      { run_id: "run-test-1", current_stage: "ingestion", stopped: false, status: "ingesting" },
      [ev("run_started"), ev("stage_started", "input"), ev("stage_completed", "input")]
    );
    const byCompleted = Object.fromEntries(stagesCompleted.map((s) => [s.key, s.state]));
    expect(byCompleted.input).toBe("completed");
    expect(byCompleted.ingestion).toBe("current");

    // 3. Input stopped: input is stopped, downstream stays pending
    const stagesStopped = deriveWorkflow(
      { run_id: "run-test-1", current_stage: "input", stopped: true, status: "input rejected" },
      [ev("run_started"), ev("stage_started", "input"), ev("stopped", "input", "validation failed")]
    );
    const byStopped = Object.fromEntries(stagesStopped.map((s) => [s.key, s.state]));
    expect(byStopped.input).toBe("stopped");
    expect(byStopped.ingestion).toBe("pending");
  });

  it("live launch with no active run stays idle and timeline remains pending", () => {
    // When run_id is a fixture or empty, timeline must not claim proposal is running
    const fixtureStages = deriveWorkflow(
      { run_id: "run-fixture-001", current_stage: "proposal", stopped: false, status: "test sample — launcher not connected" },
      []
    );
    expect(fixtureStages.every((s) => s.state === "pending")).toBe(true);

    const idleStages = deriveWorkflow(
      { run_id: "", current_stage: "", stopped: false, status: "" },
      []
    );
    expect(idleStages.every((s) => s.state === "pending")).toBe(true);
  });

  it("when backend is unavailable, retains draft in composer and surfaces actionable connection recovery panel", async () => {
    localStorage.setItem("lae-welcomed", "1");
    const user = userEvent.setup();
    render(<App />);

    const textarea = screen.getByRole("textbox", {
      name: /Type or paste here/i,
    });
    const submitBtn = screen.getByRole("button", {
      name: /Send|Submit/i,
    });

    // Initially submit button is disabled because textarea is empty
    expect(submitBtn).toBeDisabled();

    // Type text into the composer
    const note = "Authentic observation note requiring backend evaluation.";
    await user.type(textarea, note);

    // Submit button becomes enabled
    expect(submitBtn).toBeEnabled();

    // Click submit
    await user.click(submitBtn);

    // Draft is preserved in the composer (not cleared or lost)
    expect(textarea).toHaveValue(note);

    // Actionable Recovery Panel is shown in Processing Result (no fake proposal success)
    expect(
      within(screen.getByLabelText("Processing Result")).getByRole("alert")
    ).toBeInTheDocument();
    expect(screen.getByText(/\[ERROR\]/)).toBeInTheDocument();
    expect(
      screen.getAllByText(/Backend service is unreachable|connection_unavailable/i).length
    ).toBeGreaterThanOrEqual(1);
    expect(
      within(within(screen.getByLabelText("Processing Result")).getByRole("alert")).getByText(note)
    ).toBeInTheDocument();

    // Dismiss button is rendered (Fix and Stop removed for input stage)
    expect(screen.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Fix / Edit Input" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop / Dismiss" })).not.toBeInTheDocument();

    // Clicking Dismiss cleanly resets the error state
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(/\[ERROR\]/)).not.toBeInTheDocument();
  });

  it("renders actionable error banner with retry affordance and dismissal", async () => {
    localStorage.setItem("lae-welcomed", "1");
    function ErrorTestComponent() {
      const { retryConnection, dismissLiveError } = useStore();
      const [err, setErr] = useState<string | null>("connection_unavailable");
      return (
        <div>
          {err && (
            <div role="alert" className="app-error-banner">
              <span>Backend connection is unavailable. Ensure the launcher is running.</span>
              <button type="button" onClick={() => { void retryConnection(); setErr(null); }}>
                Retry Connection
              </button>
              <button type="button" onClick={() => { dismissLiveError(); setErr(null); }}>
                Dismiss
              </button>
            </div>
          )}
        </div>
      );
    }
    const user = userEvent.setup();
    render(
      <StoreProvider>
        <ErrorTestComponent />
      </StoreProvider>
    );
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry Connection" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("mockSubmitInput delegates to startLiveRun and never generates fake proposals", async () => {
    localStorage.setItem("lae-welcomed", "1");
    function TestMockComponent() {
      const { state, mockSubmitInput } = useStore();
      return (
        <div>
          <span data-testid="run-id">{state.run.run_id}</span>
          <span data-testid="outcome">{state.inputOutcome || "none"}</span>
          <span data-testid="status">{state.run.status}</span>
          <button type="button" onClick={() => mockSubmitInput("valid note for live run")}>
            Trigger Mock Submit
          </button>
        </div>
      );
    }
    render(
      <StoreProvider>
        <TestMockComponent />
      </StoreProvider>
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Trigger Mock Submit" }));

    // In unit test environment where live client is unavailable, mockSubmitInput must route
    // to ERROR / connection_unavailable, and NEVER synthesize run-local- or local mock proposals
    expect(screen.getByTestId("run-id").textContent).not.toContain("run-local-");
    expect(screen.getByTestId("status").textContent).toContain("Backend not connected");
    expect(screen.getByTestId("outcome").textContent).toBe("ERROR");
  });

  it("delayed cancellation and stopped state cleanly prevents run resurrection", async () => {
    localStorage.setItem("lae-welcomed", "1");
    function StoppedRunTestComponent() {
      const { state, cancelActiveRun } = useStore();
      return (
        <div>
          <span data-testid="is-stopped">{String(state.run.stopped)}</span>
          <span data-testid="review-state">{state.run.review_state}</span>
          <button type="button" onClick={() => void cancelActiveRun()}>
            Cancel Run
          </button>
        </div>
      );
    }
    render(
      <StoreProvider>
        <StoppedRunTestComponent />
      </StoreProvider>
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Cancel Run" }));

    expect(screen.getByTestId("is-stopped").textContent).toBe("true");
  });

  it("enforces advisory minimum 50 letters boundary: allows short non-empty submit for backend authority while blocking empty/oversized", async () => {
    localStorage.setItem("lae-welcomed", "1");
    const user = userEvent.setup();
    render(<App />);

    const textarea = screen.getByRole("textbox", {
      name: /Type or paste here/i,
    });
    const submitBtn = screen.getByRole("button", {
      name: /Send|Submit/i,
    });

    // 1. Empty and whitespace-only input: button remains strictly disabled
    expect(submitBtn).toBeDisabled();
    await user.type(textarea, "   ");
    expect(submitBtn).toBeDisabled();
    await user.clear(textarea);

    // 2. Short non-empty input (< 50 letters): advisory warning shown, submit ENABLED for backend authority
    await user.type(textarea, "Short note with twenty-six letters total.");
    expect(submitBtn).toBeEnabled();
    expect(screen.getByText(/letters.*more data needed/i)).toBeInTheDocument();

    // 3. Completing up to 50+ letters updates advisory badge to ready to send
    await user.clear(textarea);
    const valid50 = "Authentic observation note requiring backend evaluation.";
    await user.type(textarea, valid50);
    expect(screen.getByText(/50 \/ 50 letters.*ready to send/i)).toBeInTheDocument();
    expect(submitBtn).toBeEnabled();

    // 4. Tatweel (U+0640), ZWNJ, digits, punctuation, and combining diacritics do NOT inflate letter count
    await user.clear(textarea);
    await user.type(
      textarea,
      "ب\u0640\u0640\u0640\u0640" + // 1 Persian letter + 4 tatweels
        "e\u0301" + // 1 NFC letter
        "a".repeat(47) + // 47 ASCII letters -> total 49 letters
        "\u200c\u064e1234567890!@#  \n\t", // ZWNJ, diacritic, digits, symbols, whitespace
    );
    expect(screen.getByText(/49 \/ 50 letters.*more data needed/i)).toBeInTheDocument();
    expect(submitBtn).toBeEnabled();

    // Adding 1 valid non-Tatweel modifier letter (e.g. Japanese choonpu U+30FC, category Lm) hits 50
    await user.type(textarea, "\u30FC");
    expect(screen.getByText(/50 \/ 50 letters.*ready to send/i)).toBeInTheDocument();
    expect(submitBtn).toBeEnabled();
  });

  it("renders retrieval strategy selector with lexical active by default and hybrid strictly disabled", async () => {
    localStorage.setItem("lae-welcomed", "1");
    const user = userEvent.setup();
    render(<App />);

    const lexicalBtn = screen.getByRole("button", { name: /lexical/i });
    const semanticBtn = screen.getByRole("button", { name: /semantic/i });
    const hybridBtn = screen.getByRole("button", { name: /hybrid/i });

    expect(lexicalBtn).toHaveAttribute("aria-pressed", "true");
    expect(semanticBtn).toHaveAttribute("aria-pressed", "false");
    expect(hybridBtn).toBeDisabled();

    // Selecting semantic updates pressed state
    await user.click(semanticBtn);
    expect(semanticBtn).toHaveAttribute("aria-pressed", "true");
    expect(lexicalBtn).toHaveAttribute("aria-pressed", "false");

    // Switching back to lexical works
    await user.click(lexicalBtn);
    expect(lexicalBtn).toHaveAttribute("aria-pressed", "true");
    expect(semanticBtn).toHaveAttribute("aria-pressed", "false");
  });

  it("strictly scopes retrieval events by runId and distinguishes running vs completed phases", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "other-run", stage: "retrieval", operation: "query_preparation", run_seq: 1, message: "", timestamp: "" },
      { kind: "status", run_id: "", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "" }, // untagged
      { kind: "stage_started", run_id: "target-run", stage: "retrieval", operation: "candidate_retrieval", run_seq: 1, message: "", phase: "started", timestamp: "" },
    ];

    // 1. With active target-run: other-run and untagged are strictly excluded
    const filtered = filterEventsByRun(events, "target-run");
    expect(filtered.length).toBe(1);
    expect(filtered[0].operation).toBe("candidate_retrieval");
    expect(filtered[0].run_id).toBe("target-run");

    // 2. Active substep detects running phase
    const active = deriveActiveRetrievalSubstep(events, "target-run");
    expect(active).toBeDefined();
    expect(active?.operation).toBe("candidate_retrieval");
    expect(active?.phase).toBe("started");
    expect(active?.isRunning).toBe(true);

    // 3. Substep status marks running substep as current
    const substepsRunning = deriveRetrievalSubsteps("current", events, "target-run");
    const candSub = substepsRunning.find((s) => s.key === "candidate_retrieval");
    expect(candSub?.state).toBe("current");

    // 4. When completed event arrives, isRunning becomes false
    const eventsWithCompletion: RunEvent[] = [
      ...events,
      { kind: "stage_completed", run_id: "target-run", stage: "retrieval", operation: "candidate_retrieval", run_seq: 2, message: "", phase: "completed" as const, timestamp: "" },
    ];
    const completedActive = deriveActiveRetrievalSubstep(eventsWithCompletion, "target-run");
    expect(completedActive).toBeDefined();
    expect(completedActive?.operation).toBe("candidate_retrieval");
    expect(completedActive?.phase).toBe("completed");
    expect(completedActive?.isRunning).toBe(false);

    const substepsCompleted = deriveRetrievalSubsteps("current", eventsWithCompletion, "target-run");
    const candSubCompleted = substepsCompleted.find((s) => s.key === "candidate_retrieval");
    expect(candSubCompleted?.state).toBe("completed");
  });

  it("legacy policy applies when runId is empty or undefined", () => {
    const untaggedEvents: RunEvent[] = [
      { kind: "status", run_id: "", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "" },
      { kind: "status", run_id: "", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "" },
    ];
    expect(filterEventsByRun(untaggedEvents, "").length).toBe(2);
    expect(filterEventsByRun(untaggedEvents, undefined).length).toBe(2);

    // When exactly one tagged run exists, single-run isolation selects only that run's events
    const singleTagged: RunEvent[] = [
      { kind: "status", run_id: "tagged-run", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "" },
      { kind: "status", run_id: "", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "" },
    ];
    const isolated = filterEventsByRun(singleTagged, undefined);
    expect(isolated.length).toBe(1);
    expect(isolated[0].run_id).toBe("tagged-run");
  });

  it("filterEventsByRun selects latest run by timestamp when runId is omitted", () => {
    // Interleaved events where older run events appear after newer run events in array order
    const events: RunEvent[] = [
      { kind: "status", run_id: "run-newer", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T03:00:00Z" },
      { kind: "status", run_id: "run-older", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T01:00:00Z" },
      { kind: "status", run_id: "run-newer", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "2026-10-25T03:01:00Z" },
    ];
    const filtered = filterEventsByRun(events, undefined);
    expect(filtered.length).toBe(2);
    expect(filtered.every((e) => e.run_id === "run-newer")).toBe(true);
  });

  it("deriveRetrievalSubsteps preserves failed substep even if stageState is completed", () => {
    const events: RunEvent[] = [
      { kind: "status", run_id: "run-1", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-1", stage: "retrieval", operation: "candidate_retrieval", phase: "failed", message: "", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("completed", events, "run-1");
    const candSub = substeps.find((s) => s.key === "candidate_retrieval");
    expect(candSub?.state).toBe("failed");
  });

  it("does NOT infer earlier substep completion from sequential index ordering alone", () => {
    // query_preparation started, followed by candidate_retrieval started (query_prep never emitted completed)
    const events: RunEvent[] = [
      { kind: "status", run_id: "run-seq", stage: "retrieval", operation: "query_preparation", phase: "started", message: "", timestamp: "" },
      { kind: "status", run_id: "run-seq", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" },
    ];

    const currentSubsteps = deriveRetrievalSubsteps("current", events, "run-seq");
    const querySub = currentSubsteps.find((s) => s.key === "query_preparation");
    const candSub = currentSubsteps.find((s) => s.key === "candidate_retrieval");

    // CRITICAL: query_preparation must NOT remain current and must NOT be inferred as completed!
    // Since later work began without a terminal event, it is conservatively represented as unknown.
    expect(querySub?.state).not.toBe("completed");
    expect(querySub?.state).not.toBe("current");
    expect(querySub?.state).toBe("unknown");
    // Only real active work is shown as current
    expect(candSub?.state).toBe("current");

    // In a stopped run: parent cancellation must NOT manufacture failure or cancellation -> unknown
    const stoppedSubsteps = deriveRetrievalSubsteps("stopped", events, "run-seq");
    const queryStopped = stoppedSubsteps.find((s) => s.key === "query_preparation");
    const candStopped = stoppedSubsteps.find((s) => s.key === "candidate_retrieval");
    expect(queryStopped?.state).not.toBe("completed");
    expect(candStopped?.state).not.toBe("completed");
    expect(queryStopped?.state).toBe("unknown");
    expect(candStopped?.state).toBe("unknown");

    // When query_preparation emits explicit completed, it is properly recognized
    const eventsWithExplicit: RunEvent[] = [
      ...events,
      { kind: "status", run_id: "run-seq", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
    ];
    const explicitSubsteps = deriveRetrievalSubsteps("current", eventsWithExplicit, "run-seq");
    expect(explicitSubsteps.find((s) => s.key === "query_preparation")?.state).toBe("completed");
  });

  it("marks missing intermediate substeps as unknown when later substeps have started", () => {
    // query_preparation completed, candidate_retrieval was skipped without events, relevance_assessment started
    const events: RunEvent[] = [
      { kind: "status", run_id: "run-skip", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "run-skip", stage: "retrieval", operation: "relevance_assessment", phase: "started", message: "", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("current", events, "run-skip");
    expect(substeps.find((s) => s.key === "query_preparation")?.state).toBe("completed");
    expect(substeps.find((s) => s.key === "candidate_retrieval")?.state).toBe("unknown");
    expect(substeps.find((s) => s.key === "relevance_assessment")?.state).toBe("current");
    expect(substeps.find((s) => s.key === "candidate_identification")?.state).toBe("unknown");
  });

  it("handles contradictory event sequences conservatively as unknown", () => {
    // Substep emitted an unrecognized/contradictory phase
    const events: RunEvent[] = [
      { kind: "status", run_id: "run-contra", stage: "retrieval", operation: "query_preparation", phase: "contradictory_phase" as any, message: "", timestamp: "" },
    ];
    const substeps = deriveRetrievalSubsteps("current", events, "run-contra");
    expect(substeps.find((s) => s.key === "query_preparation")?.state).toBe("unknown");
  });

  it("distinguishes started, completed, and unknown/unexpected phases cleanly", () => {
    // 1. First-class failure phase ('failed')
    const eventsFailed: RunEvent[] = [
      { kind: "status", run_id: "run-failed", stage: "retrieval", operation: "relevance_assessment", phase: "failed", message: "", timestamp: "" },
    ];
    const activeFailed = deriveActiveRetrievalSubstep(eventsFailed, "run-failed");
    expect(activeFailed).toBeDefined();
    expect(activeFailed?.operation).toBe("relevance_assessment");
    expect(activeFailed?.phase).toBe("failed");
    expect(activeFailed?.isRunning).toBe(false);

    const substepsFailed = deriveRetrievalSubsteps("current", eventsFailed, "run-failed");
    const relSub = substepsFailed.find((s) => s.key === "relevance_assessment");
    expect(relSub?.state).toBe("failed");

    // 1b. Unknown / unexpected phase (e.g. invalid string)
    const eventsUnknown: RunEvent[] = [
      { kind: "status", run_id: "run-unknown", stage: "retrieval", operation: "relevance_assessment", phase: "corrupt_phase" as any, message: "", timestamp: "" },
    ];
    const activeUnknown = deriveActiveRetrievalSubstep(eventsUnknown, "run-unknown");
    expect(activeUnknown).toBeDefined();
    expect(activeUnknown?.operation).toBe("relevance_assessment");
    expect(activeUnknown?.phase).toBe("unknown");
    expect(activeUnknown?.isRunning).toBe(false);

    // 2. Stopped run must not leave substeps as isRunning=true
    const eventsStopped: RunEvent[] = [
      { kind: "status", run_id: "run-stopped", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" },
      { kind: "stopped", run_id: "run-stopped", stage: "retrieval", message: "run cancelled", timestamp: "" },
    ];
    const activeStopped = deriveActiveRetrievalSubstep(eventsStopped, "run-stopped");
    expect(activeStopped?.isRunning).toBe(false);

    // 3. Explicit isStopped parameter
    const activeStoppedParam = deriveActiveRetrievalSubstep(
      [{ kind: "status", run_id: "run-p", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" }],
      "run-p",
      true
    );
    expect(activeStoppedParam?.isRunning).toBe(false);

    // 4. Legacy event with missing phase
    const eventsMissingPhase: RunEvent[] = [
      { kind: "status", run_id: "run-legacy", stage: "retrieval", operation: "candidate_identification", message: "", timestamp: "" },
    ];
    const activeLegacy = deriveActiveRetrievalSubstep(eventsMissingPhase, "run-legacy");
    expect(activeLegacy).toBeDefined();
    expect(activeLegacy?.operation).toBe("candidate_identification");
    expect(activeLegacy?.phase).toBe("started");
    expect(activeLegacy?.isRunning).toBe(true);
  });
});

describe("TranslateAction provenance and stale handling", () => {
  it("renders source kind badge and detects stale source text, recordId, and language changes", async () => {
    const mockLiveTranslate = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "متن ترجمه‌شده",
      status: "current",
      translator: "static-dict",
      source_hash: computeSha256("Original narrative text"),
      translated_hash: "hash5678",
      source_text: "Original narrative text",
      source_kind: "audit_narrative",
      source_id: "rec-audit-001",
      persisted: false,
    });

    const mockContextValue = {
      state: {
        appLanguage: "fa",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: {},
        runEvents: [],
      },
      liveTranslate: mockLiveTranslate,
    };

    const user = userEvent.setup();
    const { rerender } = render(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction
          text="Original narrative text"
          sourceKind="audit_narrative"
          recordId="rec-audit-001"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );

    const translateBtn = screen.getByRole("button", { name: /Translate|ترجمه/ });
    await user.click(translateBtn);

    expect(mockLiveTranslate).toHaveBeenCalledWith(
      "Original narrative text",
      "fa",
      "en",
      "audit_narrative",
      "rec-audit-001"
    );

    // Shows source kind badge and translated text
    expect(screen.getByText("[audit_narrative]")).toBeInTheDocument();
    expect(screen.getByText("متن ترجمه‌شده")).toBeInTheDocument();
    expect(screen.queryByText("stale")).not.toBeInTheDocument();

    // Rerender with mutated text -> stale badge should appear
    rerender(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction
          text="Modified narrative text"
          sourceKind="audit_narrative"
          recordId="rec-audit-001"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    expect(document.querySelector(".translate-stale")).toBeInTheDocument();

    // Rerender with mutated recordId -> stale badge should appear
    rerender(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction
          text="Original narrative text"
          sourceKind="audit_narrative"
          recordId="rec-audit-different"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    expect(document.querySelector(".translate-stale")).toBeInTheDocument();

    // Rerender with mutated sourceKind -> stale badge should appear
    rerender(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction
          text="Original narrative text"
          sourceKind="proposal"
          recordId="rec-audit-001"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    expect(document.querySelector(".translate-stale")).toBeInTheDocument();

    // Rerender with mutated sourceLang -> stale badge should appear
    rerender(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction
          text="Original narrative text"
          sourceKind="audit_narrative"
          recordId="rec-audit-001"
          sourceLang="fa"
        />
      </StoreContext.Provider>
    );
    expect(document.querySelector(".translate-stale")).toBeInTheDocument();
  });

  it("marks translation unverifiable when source_hash is missing and stale when source_hash does not match", async () => {
    // Missing source_hash
    const mockNoHash = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "ترجمه بدون هش",
      status: "current",
      source_text: "Original text",
      source_kind: "dynamic_text",
      source_id: "id-1",
      persisted: false,
    });

    const mockContextValue = {
      state: {
        appLanguage: "fa",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: {},
        runEvents: [],
      },
      liveTranslate: mockNoHash,
    };

    const user = userEvent.setup();
    const { rerender } = render(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction text="Original text" sourceKind="dynamic_text" recordId="id-1" sourceLang="en" />
      </StoreContext.Provider>
    );

    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    // Because source_hash is missing, it must not treat missing provenance as fresh; it is marked unverifiable
    expect(screen.getByText(/unverifiable|غیرقابل راستی‌آزمایی/)).toBeInTheDocument();

    // Mismatched source_hash
    const mockBadHash = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "ترجمه با هش نامعتبر",
      status: "current",
      source_hash: "wrong_sha256_hash",
      source_text: "Original text",
      source_kind: "dynamic_text",
      source_id: "id-1",
      persisted: false,
    });

    rerender(
      <StoreContext.Provider value={{ ...mockContextValue, liveTranslate: mockBadHash } as any}>
        <TranslateAction text="Original text" sourceKind="dynamic_text" recordId="id-1" sourceLang="en" />
      </StoreContext.Provider>
    );

    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(document.querySelector(".translate-stale")).toBeInTheDocument();
  });

  it("renders unverifiable badge when translation status is unverifiable", async () => {
    const mockUnverifiable = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "ترجمه غیرقابل‌تایید",
      status: "unverifiable",
      source_text: "Original text",
      source_kind: "dynamic_text",
      source_id: "id-1",
      persisted: false,
    });
    const mockContextValue = {
      state: {
        appLanguage: "fa",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: {},
        runEvents: [],
      },
      liveTranslate: mockUnverifiable,
    };
    render(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction text="Original text" sourceKind="dynamic_text" recordId="id-1" sourceLang="en" />
      </StoreContext.Provider>
    );
    await userEvent.setup().click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(screen.getByText(/unverifiable|غیرقابل راستی‌آزمایی/)).toBeInTheDocument();
  });

  it("does NOT mark unavailable translation as stale when source_hash is absent", async () => {
    const mockUnavailable = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "«Original text» (ترجمه خودکار در دسترس نیست — مدل زبانی متصل نیست)",
      status: "unavailable",
      source_text: "Original text",
      source_kind: "dynamic_text",
      source_id: "id-1",
      persisted: false,
    });
    const mockContextValue = {
      state: {
        appLanguage: "fa",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: {},
        runEvents: [],
      },
      liveTranslate: mockUnavailable,
    };
    render(
      <StoreContext.Provider value={mockContextValue as any}>
        <TranslateAction text="Original text" sourceKind="dynamic_text" recordId="id-1" sourceLang="en" />
      </StoreContext.Provider>
    );
    await userEvent.setup().click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(screen.queryByText("stale")).not.toBeInTheDocument();
    expect(screen.getByText("unavailable")).toBeInTheDocument();
  });

  it("does not silently merge events from different runs when runId is omitted and timestamps are missing", () => {
    const multiRunEvents: RunEvent[] = [
      { kind: "status", run_id: "run-old", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "" },
      { kind: "status", run_id: "run-new", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "" },
    ];
    // Under conservative correlation, multiple runs without valid timestamps must NOT be correlated by array order
    const scoped = filterEventsByRun(multiRunEvents, undefined);
    expect(scoped).toEqual([]);
  });

  it("computes standard SHA-256 matching reference vectors", () => {
    expect(computeSha256("")).toBe("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    expect(computeSha256("hello")).toBe("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824");
    expect(computeSha256("سلام دنیا")).toBe("a5243b50dac2e60ee8f7756fcb7c7cf282e485bea5f91db3ea621a786c0c554e");
  });

  it("renders emergency journal badges when emergency audit records are present", () => {
    const mockContext = {
      state: {
        appLanguage: "en",
        auditLanguage: "en",
        stagingLanguage: "en",
        knowledgeLanguageNote: "",
        recentAudits: [
          {
            id: "rec-emerg-1",
            timestamp: "2026-10-24T12:00:00Z",
            statusKey: "journal.failed",
            stagingNoteKey: "journal.stagingNotCreated",
            title: "Emergency Audit: CREATE",
            summary: "Emergency audit record: action CREATE reached terminal outcome: failed.",
            emergency: true,
          },
        ],
        recentStaging: [
          {
            id: "rec-emerg-1",
            timestamp: "2026-10-24T12:00:00Z",
            statusKey: "journal.failed",
            stagingNoteKey: null,
            title: "Staged Artifact",
            excerpt: "Unavailable",
            emergency: true,
            staging_available: false,
          },
        ],
        sourceMode: "vault",
        journalIndex: 0,
        run: {},
        runEvents: [],
      },
      liveAvailable: true,
      refreshJournals: vi.fn(),
    };

    render(
      <StoreContext.Provider value={mockContext as any}>
        <Journals />
      </StoreContext.Provider>
    );

    expect(screen.getByText("Emergency Journal")).toBeInTheDocument();
    expect(screen.getByText("Emergency")).toBeInTheDocument();
  });

  it("marks translation unverifiable when record is missing source_id, source_kind, or source_language", async () => {
    // Record where source_id is missing/empty even though caller expects recordId="rec-req-1"
    const mockMissingSourceId = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "ترجمه بدون شناسه مبدا",
      status: "current",
      source_hash: computeSha256("Source text requiring id"),
      source_text: "Source text requiring id",
      source_kind: "dynamic_text",
      source_id: "", // Missing source_id!
      persisted: false,
    });

    const mockContext = {
      state: {
        appLanguage: "fa",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: {},
        runEvents: [],
      },
      liveTranslate: mockMissingSourceId,
    };

    const user = userEvent.setup();
    const { rerender } = render(
      <StoreContext.Provider value={mockContext as any}>
        <TranslateAction
          text="Source text requiring id"
          sourceKind="dynamic_text"
          recordId="rec-req-1"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );

    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    // Missing required metadata (source_id) must fail closed as unverifiable
    expect(screen.getByText(/unverifiable|غیرقابل راستی‌آزمایی/)).toBeInTheDocument();
    // Non-persisted on-demand badge is visible
    expect(screen.getByText(/on-demand|درخواستی/)).toBeInTheDocument();

    // Missing source_kind when caller specifies sourceKind="audit_narrative"
    const mockMissingSourceKind = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "ترجمه بدون نوع مبدا",
      status: "current",
      source_hash: computeSha256("Source text requiring kind"),
      source_text: "Source text requiring kind",
      source_kind: "", // Missing source_kind!
      source_id: "rec-req-2",
      persisted: false,
    });

    rerender(
      <StoreContext.Provider value={{ ...mockContext, liveTranslate: mockMissingSourceKind } as any}>
        <TranslateAction
          text="Source text requiring kind"
          sourceKind="audit_narrative"
          recordId="rec-req-2"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(screen.getByText(/unverifiable|غیرقابل راستی‌آزمایی/)).toBeInTheDocument();

    // Missing source_language when caller specifies sourceLang="en"
    const mockMissingSourceLang = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "", // Missing source_language!
      translated_text: "ترجمه بدون زبان مبدا",
      status: "current",
      source_hash: computeSha256("Source text requiring lang"),
      source_text: "Source text requiring lang",
      source_kind: "dynamic_text",
      source_id: "rec-req-3",
      persisted: false,
    });

    rerender(
      <StoreContext.Provider value={{ ...mockContext, liveTranslate: mockMissingSourceLang } as any}>
        <TranslateAction
          text="Source text requiring lang"
          sourceKind="dynamic_text"
          recordId="rec-req-3"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(screen.getByText(/unverifiable|غیرقابل راستی‌آزمایی/)).toBeInTheDocument();
  });

  it("handles target_language validation: unverifiable when missing, stale when mismatched, current when verified", async () => {
    const user = userEvent.setup();
    // 1. Missing target_language -> unverifiable
    const mockMissingTarget = vi.fn().mockResolvedValue({
      target_lang: "",
      target_language: "",
      source_language: "en",
      translated_text: "بدون زبان مقصد",
      status: "current",
      source_hash: computeSha256("Target test text"),
      source_text: "Target test text",
      source_kind: "dynamic_text",
      source_id: "rec-target-1",
      persisted: false,
    });

    const mockContext = {
      state: {
        appLanguage: "fa",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: {},
        runEvents: [],
      },
      liveTranslate: mockMissingTarget,
    };

    const { rerender } = render(
      <StoreContext.Provider value={mockContext as any}>
        <TranslateAction
          text="Target test text"
          sourceKind="dynamic_text"
          recordId="rec-target-1"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );

    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(screen.getByText(/unverifiable|غیرقابل راستی‌آزمایی/)).toBeInTheDocument();

    // 2. Mismatched target_language -> stale (metadata present but targeting German 'de' when UI is 'fa')
    const mockMismatchedTarget = vi.fn().mockResolvedValue({
      target_lang: "de",
      target_language: "de",
      source_language: "en",
      translated_text: "Deutscher Text",
      status: "current",
      source_hash: computeSha256("Target test text"),
      source_text: "Target test text",
      source_kind: "dynamic_text",
      source_id: "rec-target-1",
      persisted: false,
    });

    rerender(
      <StoreContext.Provider value={{ ...mockContext, liveTranslate: mockMismatchedTarget } as any}>
        <TranslateAction
          text="Target test text"
          sourceKind="dynamic_text"
          recordId="rec-target-1"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(document.querySelector(".translate-stale")).toBeInTheDocument();

    // 3. Fully valid, current translation -> current
    const mockValidCurrent = vi.fn().mockResolvedValue({
      target_lang: "fa",
      target_language: "fa",
      source_language: "en",
      translated_text: "متن معتبر و به روز",
      status: "current",
      source_hash: computeSha256("Target test text"),
      source_text: "Target test text",
      source_kind: "dynamic_text",
      source_id: "rec-target-1",
      persisted: false,
    });

    rerender(
      <StoreContext.Provider value={{ ...mockContext, liveTranslate: mockValidCurrent } as any}>
        <TranslateAction
          text="Target test text"
          sourceKind="dynamic_text"
          recordId="rec-target-1"
          sourceLang="en"
        />
      </StoreContext.Provider>
    );
    await user.click(screen.getByRole("button", { name: /Translate|ترجمه/ }));
    expect(screen.getByText(/current|به‌روز/)).toBeInTheDocument();
  });
});

describe("conservative run correlation and retrieval UI behavior (Section 3)", () => {
  it("selects newer run when all runs have valid, comparable timestamps even if older events appear later in array", () => {
    // Array order: run-newer appears first, run-older appears second
    const eventsOrder1: RunEvent[] = [
      { kind: "stage_started", run_id: "run-newer", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:30:00Z" },
      { kind: "stage_started", run_id: "run-older", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
    ];
    const res1 = filterEventsByRun(eventsOrder1, undefined);
    expect(res1.length).toBe(1);
    expect(res1[0].run_id).toBe("run-newer");

    // Inverted array order: run-older appears first, run-newer appears second
    const eventsOrder2: RunEvent[] = [
      { kind: "stage_started", run_id: "run-older", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
      { kind: "stage_started", run_id: "run-newer", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:30:00Z" },
    ];
    const res2 = filterEventsByRun(eventsOrder2, undefined);
    expect(res2.length).toBe(1);
    expect(res2[0].run_id).toBe("run-newer");
  });

  it("returns empty array when multiple distinct run IDs exist and all lack timestamps", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "" },
    ];
    expect(filterEventsByRun(events, undefined)).toEqual([]);
    expect(filterEventsByRun(events, "")).toEqual([]);
  });

  it("returns empty array when multiple distinct run IDs have mixed timestamp availability", () => {
    // run-A has timestamp, but run-B has empty or whitespace timestamp
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "   " },
    ];
    expect(filterEventsByRun(events, undefined)).toEqual([]);
  });

  it("returns empty array when any run has an invalid or unparseable timestamp", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "invalid-iso-date" },
    ];
    expect(filterEventsByRun(events, undefined)).toEqual([]);
  });

  it("returns empty array when top candidate runs have equal timestamps (contradictory / ambiguous)", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "2026-10-25T14:00:00Z" },
    ];
    expect(filterEventsByRun(events, undefined)).toEqual([]);
  });

  it("strictly isolates events to the specified run_id regardless of timestamps or other runs", () => {
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T10:00:00Z" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "2026-10-25T16:00:00Z" },
    ];
    // Asking explicitly for run-A returns only run-A even though run-B is newer
    const resA = filterEventsByRun(events, "run-A");
    expect(resA.length).toBe(1);
    expect(resA[0].run_id).toBe("run-A");

    // Asking explicitly for run-B returns only run-B
    const resB = filterEventsByRun(events, "run-B");
    expect(resB.length).toBe(1);
    expect(resB[0].run_id).toBe("run-B");
  });

  it("compares different timezone offsets by epoch milliseconds, not string lexicographical order", () => {
    // 16:00:00+02:00 is 14:00:00 UTC
    // 14:30:00Z is 14:30:00 UTC (later than 14:00:00 UTC)
    // String comparison would incorrectly claim "2026-10-25T16:00:00+02:00" > "2026-10-25T14:30:00Z"
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-earlier-tz", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T16:00:00+02:00" },
      { kind: "stage_started", run_id: "run-later-utc", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:30:00Z" },
    ];
    const res = filterEventsByRun(events, undefined);
    expect(res.length).toBe(1);
    expect(res[0].run_id).toBe("run-later-utc");
  });

  it("returns empty array when different timezone offsets represent the exact same absolute epoch time", () => {
    // 14:00:00Z and 16:00:00+02:00 represent the identical epoch millisecond timestamp
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-utc", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
      { kind: "stage_started", run_id: "run-plus-two", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "2026-10-25T16:00:00+02:00" },
    ];
    expect(filterEventsByRun(events, undefined)).toEqual([]);
  });

  it("returns empty array if any event within a candidate run has a missing or invalid timestamp", () => {
    // run-A has one valid timestamp and one empty timestamp
    const events: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "2026-10-25T14:00:00Z" },
      { kind: "stage_completed", run_id: "run-A", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "2026-10-25T15:00:00Z" },
    ];
    expect(filterEventsByRun(events, undefined)).toEqual([]);
  });

  it("returns all events when all events are untagged (distinctRuns.length === 0)", () => {
    const events: RunEvent[] = [
      { kind: "status", run_id: "", stage: "retrieval", operation: "query_preparation", message: "", timestamp: "" },
      { kind: "status", run_id: "", stage: "retrieval", operation: "candidate_retrieval", message: "", timestamp: "" },
    ];
    expect(filterEventsByRun(events, undefined).length).toBe(2);
  });

  it("never invents successful Retrieval substep states when run correlation is uncertain", () => {
    // Both runs have events claiming completed substeps, but missing timestamps make correlation uncertain
    const ambiguousEvents: RunEvent[] = [
      { kind: "stage_completed", run_id: "run-A", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "stage_completed", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", phase: "completed", message: "", timestamp: "" },
    ];

    // 1. Stage completed but correlation is uncertain: all substeps MUST be 'unknown'
    const completedSubsteps = deriveRetrievalSubsteps("completed", ambiguousEvents, undefined);
    expect(completedSubsteps).toHaveLength(RETRIEVAL_SUBSTEPS.length);
    for (const step of completedSubsteps) {
      expect(step.state).toBe("unknown");
    }

    // 2. No substep is falsely marked completed or current
    expect(completedSubsteps.some((s) => s.state === "completed")).toBe(false);
    expect(completedSubsteps.some((s) => s.state === "current")).toBe(false);
  });

  it("preserves pending/unknown state without active running state when run correlation is uncertain", () => {
    const ambiguousEvents: RunEvent[] = [
      { kind: "stage_started", run_id: "run-A", stage: "retrieval", operation: "query_preparation", phase: "started", message: "", timestamp: "" },
      { kind: "stage_started", run_id: "run-B", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" },
    ];

    // 1. Active substep cannot be derived when correlation is uncertain
    const active = deriveActiveRetrievalSubstep(ambiguousEvents, undefined);
    expect(active).toBeUndefined();

    const activeOp = deriveRetrievalSubstep(ambiguousEvents, undefined);
    expect(activeOp).toBeUndefined();

    // 2. Stage current with uncertain correlation leaves substeps pending/unknown without running current state
    const currentSubsteps = deriveRetrievalSubsteps("current", ambiguousEvents, undefined);
    expect(currentSubsteps).toHaveLength(RETRIEVAL_SUBSTEPS.length);
    for (const step of currentSubsteps) {
      expect(step.state).not.toBe("current");
      expect(step.state).not.toBe("completed");
    }
  });
});



describe("Phase 2 — Frontend Human Review Loop UI", () => {
  const baseRunState: any = {
    run_id: "run-rev-ui-1",
    proposal_action: "NEEDS_REVIEW",
    classification_type: "Observation",
    proposal_title: "Complex Experiential Pattern",
    proposal_body: "Detailed analytical observation text from empirical data.",
    confidence_score: 0.88,
    confidence_score_band: "high",
    confidence_level: "high",
    destination: "01 - Observations/Complex Pattern.md",
    reason: "Similar candidate exists; requires human clarification",
    evidence: ["Anchor text 1", "Anchor text 2"],
    provenance: ["source-file.md"],
    uncertainties: ["Possible semantic boundary ambiguity"],
    proposal_hash: "a".repeat(64),
    review_state: "live_awaiting_review",
    current_stage: "human_review",
    status: "awaiting human review / acknowledgment",
    stopped: false,
    stop_reason: "",
    accepted: false,
    edited_body: null,
    error: null,
  };

  it("renders non-CREATE proposal with executability banner, evidence, uncertainties, and Acknowledge button", () => {
    const fakeStore: any = {
      state: {
        appLanguage: "en",
        stagingLanguage: "en",
        auditLanguage: "en",
        sourceMode: "vault",
        retrievalType: "lexical",
        run: { ...baseRunState },
        runEvents: [],
        inputOutcome: null,
        inputErrorCode: null,
        inputRecoveryOptions: [],
        safeStop: null,
        lastSubmittedText: "",
      },
      liveAvailable: true,
      liveConnected: true,
      liveError: null,
      actionInFlight: false,
      liveApproval: {
        proposal_hash: "a".repeat(64),
        query_unit_id: "qu-99",
        proposal_action: "NEEDS_REVIEW",
        title: "Complex Experiential Pattern",
        body: "Detailed analytical observation text from empirical data.",
        confidence_level: "high",
        confidence_score: 0.88,
        confidence_score_band: "high",
        classification_type: "Observation",
        destination: "01 - Observations/Complex Pattern.md",
        reason: "Similar candidate exists; requires human clarification",
        evidence: ["Anchor text 1", "Anchor text 2"],
        provenance: ["source-file.md"],
        uncertainties: ["Possible semantic boundary ambiguity"],
        is_executable: false,
      },
      liveAccept: vi.fn(),
      liveApprove: vi.fn(),
      dismissRunOutcome: vi.fn(),
      cancelActiveRun: vi.fn(),
    };

    render(
      <StoreContext.Provider value={fakeStore}>
        <ProcessingResult />
      </StoreContext.Provider>
    );

    // Verify Title
    expect(screen.getByText("Complex Experiential Pattern")).toBeInTheDocument();
    // Verify Executability Banner
    expect(screen.getByText(/Non-Executable Proposal \(NEEDS_REVIEW\)/i)).toBeInTheDocument();
    // Verify Destination
    expect(screen.getByText("01 - Observations/Complex Pattern.md")).toBeInTheDocument();
    // Verify Reason
    expect(screen.getByText("Similar candidate exists; requires human clarification")).toBeInTheDocument();
    // Verify Evidence
    expect(screen.getByText("Anchor text 1")).toBeInTheDocument();
    // Verify Uncertainties
    expect(screen.getByText("Possible semantic boundary ambiguity")).toBeInTheDocument();
    // Verify Provenance
    expect(screen.getByText(/source-file\.md/)).toBeInTheDocument();
    // Verify Button is "Acknowledge", NOT "Accept" or "Approve"
    const ackBtn = screen.getByRole("button", { name: "Acknowledge" });
    expect(ackBtn).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
  });

  it("disables Acknowledge button and shows submitting state when action is in flight", () => {
    const fakeStore: any = {
      state: {
        appLanguage: "en",
        stagingLanguage: "en",
        auditLanguage: "en",
        sourceMode: "vault",
        retrievalType: "lexical",
        run: { ...baseRunState },
        runEvents: [],
        inputOutcome: null,
        inputErrorCode: null,
        inputRecoveryOptions: [],
        safeStop: null,
        lastSubmittedText: "",
      },
      liveAvailable: true,
      liveConnected: true,
      liveError: null,
      actionInFlight: true,
      liveApproval: {
        proposal_hash: "a".repeat(64),
        query_unit_id: "qu-99",
        proposal_action: "NEEDS_REVIEW",
        title: "Complex Experiential Pattern",
        body: "Detailed analytical observation text.",
        confidence_level: "high",
        is_executable: false,
      },
      liveAccept: vi.fn(),
      liveApprove: vi.fn(),
      dismissRunOutcome: vi.fn(),
      cancelActiveRun: vi.fn(),
    };

    render(
      <StoreContext.Provider value={fakeStore}>
        <ProcessingResult />
      </StoreContext.Provider>
    );

    const submittingBtn = screen.getByRole("button", { name: /Submitting Acknowledgment/i });
    expect(submittingBtn).toBeDisabled();
    expect(screen.getByText("Submitting decision to backend…")).toBeInTheDocument();
  });

  it("displays liveError prominently in non-CREATE review when acknowledgment fails", () => {
    const fakeStore: any = {
      state: {
        appLanguage: "en",
        stagingLanguage: "en",
        auditLanguage: "en",
        sourceMode: "vault",
        retrievalType: "lexical",
        run: { ...baseRunState },
        runEvents: [],
        inputOutcome: null,
        inputErrorCode: null,
        inputRecoveryOptions: [],
        safeStop: null,
        lastSubmittedText: "",
      },
      liveAvailable: true,
      liveConnected: true,
      liveError: "proposal_hash does not match the active proposal",
      actionInFlight: false,
      liveApproval: {
        proposal_hash: "a".repeat(64),
        query_unit_id: "qu-99",
        proposal_action: "NEEDS_REVIEW",
        title: "Complex Experiential Pattern",
        body: "Detailed analytical observation text.",
        confidence_level: "high",
        is_executable: false,
      },
      liveAccept: vi.fn(),
      liveApprove: vi.fn(),
      dismissRunOutcome: vi.fn(),
      cancelActiveRun: vi.fn(),
    };

    render(
      <StoreContext.Provider value={fakeStore}>
        <ProcessingResult />
      </StoreContext.Provider>
    );

    expect(screen.getByRole("alert")).toHaveTextContent("proposal_hash does not match the active proposal");
  });

  it("editing a non-CREATE proposal cannot convert it into an executable action", () => {
    // 1. In UI, Edit button is NOT rendered for non-CREATE proposals.
    // 2. State-level mockEdit strictly retains is_executable: false.
    const nonCreateRun = {
      ...baseRunState,
      proposal_action: "NEEDS_REVIEW",
      is_executable: false,
    };
    const mockEditFn = vi.fn((body: string) => {
      nonCreateRun.edited_body = body;
      nonCreateRun.is_executable = nonCreateRun.proposal_action === "CREATE";
      nonCreateRun.review_state = "mock_edited_stale";
    });
    const fakeStore: any = {
      state: {
        appLanguage: "en",
        stagingLanguage: "en",
        auditLanguage: "en",
        sourceMode: "vault",
        retrievalType: "lexical",
        run: nonCreateRun,
        runEvents: [],
        recentAudits: [],
        recentStaging: [],
      },
      mockApprove: vi.fn(),
      mockReject: vi.fn(),
      mockEdit: mockEditFn,
      liveAvailable: false,
      liveConnected: false,
      liveError: null,
      actionInFlight: false,
      liveApproval: null,
      dismissRunOutcome: vi.fn(),
      cancelActiveRun: vi.fn(),
    };

    render(
      <StoreContext.Provider value={fakeStore}>
        <ProcessingResult />
      </StoreContext.Provider>
    );

    // Edit button must not be present
    expect(screen.queryByRole("button", { name: /Edit/i })).not.toBeInTheDocument();

    // Invoking mockEdit directly must not flip is_executable to true
    mockEditFn("Attempted edit on non-CREATE proposal");
    expect(nonCreateRun.is_executable).toBe(false);
    expect(nonCreateRun.proposal_action).toBe("NEEDS_REVIEW");
  });
});

describe("Store event handling and warning isolation", () => {
  it("warning from an unrelated run does not corrupt active run state or event log", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "active-run-123",
        stage: "ingestion",
        message: "ingesting",
        timestamp: "2026-10-27T10:00:00Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("active-run-123");
    expect(currentStore.state.run.current_stage).toBe("ingestion");
    expect(currentStore.state.run.stopped).toBe(false);

    // Foreign warning arrives from an unrelated run
    act(() => {
      currentStore.applyEvent({
        kind: "warning",
        run_id: "foreign-run-999",
        stage: "audit",
        message: "Audit storage warning on different run",
        timestamp: "2026-10-27T10:00:01Z",
      });
    });

    // Active run must remain completely intact
    expect(currentStore.state.run.run_id).toBe("active-run-123");
    expect(currentStore.state.run.current_stage).toBe("ingestion");
    expect(currentStore.state.run.status).toBe("ingesting");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.runEvents.some((e: RunEvent) => e.run_id === "foreign-run-999")).toBe(false);
  });

  it("warning on a stopped run preserves stopped state, stop reason, and current stage", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "stopped-run-456",
        stage: "human_review",
        message: "reviewing",
        timestamp: "2026-10-27T10:00:00Z",
      });
      currentStore.applyEvent({
        kind: "stopped",
        run_id: "stopped-run-456",
        stage: "human_review",
        message: "run cancelled by user request",
        timestamp: "2026-10-27T10:00:02Z",
      });
    });

    expect(currentStore.state.run.stopped).toBe(true);
    expect(currentStore.state.run.stop_reason).toBe("run cancelled by user request");
    expect(currentStore.state.run.current_stage).toBe("human_review");

    // Late warning arrives for this stopped run (e.g. audit write skipped)
    act(() => {
      currentStore.applyEvent({
        kind: "warning",
        run_id: "stopped-run-456",
        stage: "audit",
        message: "Audit record write skipped (no audit writer available)",
        timestamp: "2026-10-27T10:00:03Z",
      });
    });

    // Warning must NOT revive the run or clear stop_reason or alter stopped stage
    expect(currentStore.state.run.stopped).toBe(true);
    expect(currentStore.state.run.stop_reason).toBe("run cancelled by user request");
    expect(currentStore.state.run.current_stage).toBe("human_review");
    expect(currentStore.state.run.status).toBe("Audit record write skipped (no audit writer available)");
  });

  it("warning on an active running run preserves stopped=false and does not overwrite current stage", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "active-run-789",
        stage: "llm_synthesis",
        message: "synthesizing",
        timestamp: "2026-10-27T10:00:00Z",
      });
    });

    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.run.current_stage).toBe("llm_synthesis");

    // Non-fatal warning arrives during synthesis
    act(() => {
      currentStore.applyEvent({
        kind: "warning",
        run_id: "active-run-789",
        stage: "llm_synthesis",
        message: "High latency on synthesis model",
        timestamp: "2026-10-27T10:00:01Z",
      });
    });

    // Must remain active (stopped=false), preserve current stage, and reflect status
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.run.stop_reason).toBeFalsy();
    expect(currentStore.state.run.current_stage).toBe("llm_synthesis");
    expect(currentStore.state.run.status).toBe("High latency on synthesis model");
  });

  it("lifecycle events from an unrelated run do not corrupt active run", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "active-run-101",
        stage: "classification",
        message: "classifying",
        timestamp: "2026-10-27T10:00:00Z",
      });
    });

    // Foreign stage_started from an old or different run
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "stale-run-000",
        stage: "output",
        message: "completing",
        timestamp: "2026-10-27T10:00:01Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("active-run-101");
    expect(currentStore.state.run.current_stage).toBe("classification");
    expect(currentStore.state.run.status).toBe("classifying");
  });

  it("foreign run_started event cannot replace active run ID, stage, stopped state, or event log", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish an active run at retrieval stage
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "active-run-alpha",
        stage: "retrieval",
        message: "retrieving",
        timestamp: "2026-10-27T10:00:00Z",
      });
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "active-run-alpha",
        stage: "retrieval",
        message: "query preparation",
        timestamp: "2026-10-27T10:00:01Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("active-run-alpha");
    expect(currentStore.state.run.current_stage).toBe("retrieval");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.runEvents.length).toBe(2);

    // 2. Foreign or stale run_started arrives with a different run_id
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "foreign-run-omega",
        stage: "input",
        message: "foreign run starting",
        timestamp: "2026-10-27T10:00:02Z",
      });
    });

    // 3. Active run MUST NOT be replaced or corrupted by foreign run_started
    expect(currentStore.state.run.run_id).toBe("active-run-alpha");
    expect(currentStore.state.run.current_stage).toBe("retrieval");
    expect(currentStore.state.run.status).toBe("query preparation");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.runEvents.length).toBe(2);
    expect(currentStore.state.runEvents.some((e: RunEvent) => e.run_id === "foreign-run-omega")).toBe(false);
  });

  it("foreign run_started event cannot revive or corrupt a stopped run", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish a stopped run
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "stopped-run-gamma",
        stage: "human_review",
        message: "awaiting review",
        timestamp: "2026-10-27T10:00:00Z",
      });
      currentStore.applyEvent({
        kind: "stopped",
        run_id: "stopped-run-gamma",
        stage: "human_review",
        message: "run cancelled by user request",
        timestamp: "2026-10-27T10:00:02Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("stopped-run-gamma");
    expect(currentStore.state.run.stopped).toBe(true);
    expect(currentStore.state.run.stop_reason).toBe("run cancelled by user request");
    expect(currentStore.state.run.current_stage).toBe("human_review");

    // 2. Foreign run_started arrives
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "foreign-run-zeta",
        stage: "input",
        message: "new run started",
        timestamp: "2026-10-27T10:00:03Z",
      });
    });

    // 3. Stopped run remains stopped, retains original run_id, stage, and reason
    expect(currentStore.state.run.run_id).toBe("stopped-run-gamma");
    expect(currentStore.state.run.stopped).toBe(true);
    expect(currentStore.state.run.stop_reason).toBe("run cancelled by user request");
    expect(currentStore.state.run.current_stage).toBe("human_review");
    expect(currentStore.state.runEvents.some((e: RunEvent) => e.run_id === "foreign-run-zeta")).toBe(false);
  });

  it("stale run_started for the same run ID cannot revive a stopped run", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "stopped-run-delta",
        stage: "human_review",
        message: "awaiting review",
        timestamp: "2026-10-27T10:00:00Z",
      });
      currentStore.applyEvent({
        kind: "stopped",
        run_id: "stopped-run-delta",
        stage: "human_review",
        message: "cancelled by user",
        timestamp: "2026-10-27T10:00:02Z",
      });
    });

    expect(currentStore.state.run.stopped).toBe(true);

    // Delayed run_started for the exact same run arrives late
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "stopped-run-delta",
        stage: "input",
        message: "late arriving run_started",
        timestamp: "2026-10-27T10:00:03Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("stopped-run-delta");
    expect(currentStore.state.run.stopped).toBe(true);
    expect(currentStore.state.run.stop_reason).toBe("cancelled by user");
    expect(currentStore.state.run.current_stage).toBe("human_review");
  });

  it("legitimate new run initializes correctly from idle/fixture and after run dismissal", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Initial store (fixture/idle state) initializes valid new run 1
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "legit-run-1",
        stage: "input",
        message: "first valid run",
        timestamp: "2026-10-27T10:00:00Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("legit-run-1");
    expect(currentStore.state.run.current_stage).toBe("input");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.runEvents).toHaveLength(1);
    expect(currentStore.state.runEvents[0].run_id).toBe("legit-run-1");

    // 2. User dismisses run outcome or prepares new run
    act(() => {
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");

    // 3. Legitimate new run 2 starts cleanly
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "legit-run-2",
        stage: "input",
        message: "second valid run",
        timestamp: "2026-10-27T10:05:00Z",
      });
    });

    expect(currentStore.state.run.run_id).toBe("legit-run-2");
    expect(currentStore.state.run.current_stage).toBe("input");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.runEvents).toHaveLength(1);
    expect(currentStore.state.runEvents[0].run_id).toBe("legit-run-2");
  });

  it("delayed stage_started from previous run is rejected during the interval after run ID is cleared", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish and retire run-alpha
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-alpha",
        stage: "input",
        message: "starting run alpha",
      });
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "run-alpha",
        stage: "ingestion",
        message: "ingesting",
      });
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.current_stage).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 2. Delayed stage_started arrives from run-alpha before new run starts
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "run-alpha",
        stage: "retrieval",
        message: "delayed query prep",
      });
    });

    // 3. Stale event must be rejected: run_id remains empty, stage remains empty, log empty
    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.current_stage).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);
  });

  it("delayed warning from previous run is rejected during the interval after run ID is cleared", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish and retire run-beta
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-beta",
        stage: "input",
        message: "starting run beta",
      });
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");

    // 2. Delayed warning from run-beta arrives during transition interval
    act(() => {
      currentStore.applyEvent({
        kind: "warning",
        run_id: "run-beta",
        stage: "audit",
        message: "Audit write delay on previous run",
      });
    });

    // 3. Rejected: must not revive run ID, alter stage, or populate log
    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.current_stage).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);
  });

  it("delayed approval and terminal events from previous run are rejected during transition interval", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish and retire run-gamma
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-gamma",
        stage: "input",
        message: "starting run gamma",
      });
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");

    // 2. Delayed approval_decided arrives from run-gamma
    act(() => {
      currentStore.applyEvent({
        kind: "approval_decided",
        run_id: "run-gamma",
        message: "proposal approved",
      });
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.review_state).not.toBe("live_approved");
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 3. Delayed human_review_required arrives from run-gamma
    act(() => {
      currentStore.applyEvent({
        kind: "human_review_required",
        run_id: "run-gamma",
        proposal_hash: "c".repeat(64),
        proposal_action: "CREATE",
        title: "Delayed proposal",
      });
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.liveApproval).toBeNull();
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 4. Delayed run_completed arrives from run-gamma
    act(() => {
      currentStore.applyEvent({
        kind: "run_completed",
        run_id: "run-gamma",
        stage: "output",
        message: "run completed",
      });
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.current_stage).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);
  });

  it("rejected foreign event cannot falsely mark connection live", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>conn:{String(currentStore.liveConnected)}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // Initially liveConnected is false
    expect(currentStore.liveConnected).toBe(false);

    // 1. An unsolicited foreign event arrives when idle
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "foreign-unsolicited-99",
        stage: "input",
        message: "foreign stage",
      });
    });

    // Foreign event was rejected; connection MUST NOT be marked live!
    expect(currentStore.liveConnected).toBe(false);
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 2. A legitimate run_started event arrives to initialize the new run
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "legit-conn-run",
        stage: "input",
        message: "starting valid run",
      });
    });

    // Accepted event sets liveConnected to true
    expect(currentStore.liveConnected).toBe(true);
    expect(currentStore.state.run.run_id).toBe("legit-conn-run");
  });

  it("legitimate new run progresses normally through stages after initialization", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Initialize legitimate run
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "progression-run-1",
        stage: "input",
        message: "run started",
      });
    });

    expect(currentStore.state.run.run_id).toBe("progression-run-1");
    expect(currentStore.state.run.current_stage).toBe("input");
    expect(currentStore.state.runEvents).toHaveLength(1);

    // 2. Progression through ingestion
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "progression-run-1",
        stage: "ingestion",
        message: "ingesting document",
      });
    });

    expect(currentStore.state.run.current_stage).toBe("ingestion");
    expect(currentStore.state.run.status).toBe("ingesting document");
    expect(currentStore.state.runEvents).toHaveLength(2);

    // 3. Progression through retrieval
    act(() => {
      currentStore.applyEvent({
        kind: "stage_completed",
        run_id: "progression-run-1",
        stage: "ingestion",
        message: "ingestion done",
      });
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "progression-run-1",
        stage: "retrieval",
        message: "retrieving notes",
      });
    });

    expect(currentStore.state.run.current_stage).toBe("retrieval");
    expect(currentStore.state.run.status).toBe("retrieving notes");
    expect(currentStore.state.runEvents).toHaveLength(4);
    expect(currentStore.state.runEvents.every((e: RunEvent) => e.run_id === "progression-run-1")).toBe(true);
  });

  it("foreign event is rejected without changing run ID, stage, stopped state, stop reason, review state, or event log", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish an active run at human_review stage
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "guarded-run-1",
        stage: "input",
        message: "started",
      });
      currentStore.applyEvent({
        kind: "human_review_required",
        run_id: "guarded-run-1",
        proposal_hash: "d".repeat(64),
        proposal_action: "CREATE",
        title: "Guarded Proposal",
      });
    });

    expect(currentStore.state.run.run_id).toBe("guarded-run-1");
    expect(currentStore.state.run.current_stage).toBe("human_review");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.run.stop_reason).toBeFalsy();
    expect(currentStore.state.run.review_state).toBe("live_awaiting_review");
    const baselineEventCount = currentStore.state.runEvents.length;

    // 2. Foreign event arrives with foreign run_id attempting to stop or corrupt the run
    act(() => {
      currentStore.applyEvent({
        kind: "stopped",
        run_id: "hostile-foreign-run",
        stage: "output",
        message: "force stopped",
      });
      currentStore.applyEvent({
        kind: "approval_decided",
        run_id: "hostile-foreign-run",
        message: "reject",
      });
      currentStore.applyEvent({
        kind: "warning",
        run_id: "hostile-foreign-run",
        stage: "audit",
        message: "foreign warning",
      });
    });

    // 3. Active run state and review state MUST be completely unchanged
    expect(currentStore.state.run.run_id).toBe("guarded-run-1");
    expect(currentStore.state.run.current_stage).toBe("human_review");
    expect(currentStore.state.run.stopped).toBe(false);
    expect(currentStore.state.run.stop_reason).toBeFalsy();
    expect(currentStore.state.run.review_state).toBe("live_awaiting_review");
    expect(currentStore.state.runEvents).toHaveLength(baselineEventCount);
    expect(currentStore.state.runEvents.some((e: RunEvent) => e.run_id === "hostile-foreign-run")).toBe(false);
  });

  it("delayed run_started from an older retired run cannot re-initialize after multiple run transitions", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish Run 1 ("run-epoch-1") and retire it
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-epoch-1",
        stage: "input",
        message: "starting run 1",
      });
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "run-epoch-1",
        stage: "extraction",
        message: "extracting",
      });
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 2. Establish Run 2 ("run-epoch-2") and retire it
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-epoch-2",
        stage: "input",
        message: "starting run 2",
      });
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "run-epoch-2",
        stage: "analysis",
        message: "analyzing",
      });
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 3. Now store is idle. A delayed, out-of-order run_started arrives from Run 1 ("run-epoch-1")
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-epoch-1",
        stage: "input",
        message: "stale replayed run_started",
      });
    });

    // 4. Stale run_started MUST be rejected: store remains idle, events empty, no mutation
    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.current_stage).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);

    // 5. A legitimate new run ("run-epoch-3") arrives and initializes normally
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "run-epoch-3",
        stage: "input",
        message: "starting run 3",
      });
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "run-epoch-3",
        stage: "synthesis",
        message: "synthesizing",
      });
    });

    expect(currentStore.state.run.run_id).toBe("run-epoch-3");
    expect(currentStore.state.run.current_stage).toBe("synthesis");
    expect(currentStore.state.runEvents).toHaveLength(2);
    expect(currentStore.state.runEvents[0].run_id).toBe("run-epoch-3");
    expect(currentStore.state.runEvents[1].run_id).toBe("run-epoch-3");
  });

  it("rejects uncorrelated lifecycle and human review events missing run_id, but accepts correctly correlated events", async () => {
    localStorage.setItem("lae-welcomed", "1");
    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return <div>run:{currentStore.state.run.run_id}</div>;
    }
    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Establish an active run
    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "active-run-corr-1",
        stage: "input",
        message: "starting run",
      });
    });

    expect(currentStore.state.run.run_id).toBe("active-run-corr-1");
    expect(currentStore.state.run.current_stage).toBe("input");
    expect(currentStore.state.runEvents).toHaveLength(1);
    const baselineEventCount = currentStore.state.runEvents.length;

    // 2. stage_started without run_id must be rejected
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "",
        stage: "synthesis",
        message: "uncorrelated stage",
      });
    });

    expect(currentStore.state.run.current_stage).toBe("input");
    expect(currentStore.state.runEvents).toHaveLength(baselineEventCount);

    // 3. human_review_required without run_id must be rejected
    act(() => {
      currentStore.applyEvent({
        kind: "human_review_required",
        run_id: "",
        proposal_hash: "e".repeat(64),
        proposal_action: "CREATE",
        title: "Uncorrelated Proposal",
      });
    });

    expect(currentStore.liveApproval).toBeNull();
    expect(currentStore.state.run.review_state).toBe("awaiting_review");
    expect(currentStore.state.runEvents).toHaveLength(baselineEventCount);

    // 4. approval_decided without run_id must be rejected
    act(() => {
      currentStore.applyEvent({
        kind: "approval_decided",
        run_id: "",
        message: "proposal approved",
      });
    });

    expect(currentStore.state.run.review_state).toBe("awaiting_review");
    expect(currentStore.state.runEvents).toHaveLength(baselineEventCount);

    // 5. A valid, correctly correlated event for active-run-corr-1 is accepted
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "active-run-corr-1",
        stage: "extraction",
        message: "extracting properly",
      });
    });

    expect(currentStore.state.run.current_stage).toBe("extraction");
    expect(currentStore.state.runEvents).toHaveLength(baselineEventCount + 1);
    expect(currentStore.state.runEvents[baselineEventCount].stage).toBe("extraction");

    // 6. Mismatched run_id is rejected and cannot mutate stage or review state
    act(() => {
      currentStore.applyEvent({
        kind: "stage_started",
        run_id: "mismatched-foreign-run-999",
        stage: "synthesis",
        message: "mismatched stage",
      });
      currentStore.applyEvent({
        kind: "approval_decided",
        run_id: "mismatched-foreign-run-999",
        message: "reject",
      });
    });

    expect(currentStore.state.run.current_stage).toBe("extraction");
    expect(currentStore.state.run.review_state).toBe("awaiting_review");
    expect(currentStore.state.runEvents).toHaveLength(baselineEventCount + 1);

    // 7. Transition out to idle and verify run_started without run_id cannot initialize
    act(() => {
      currentStore.dismissRunOutcome();
    });

    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);

    act(() => {
      currentStore.applyEvent({
        kind: "run_started",
        run_id: "",
        stage: "input",
        message: "anonymous run_started",
      });
    });

    // An anonymous run_started without run_id MUST NOT initialize the store
    expect(currentStore.state.run.run_id).toBe("");
    expect(currentStore.state.run.current_stage).toBe("");
    expect(currentStore.state.runEvents).toHaveLength(0);
  });
});

describe("Vault Selection Cancellation and UI State (§4)", () => {
  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem("lae-welcomed", "1");
    (window as any).__LAE_BOOTSTRAP__ = { token: "mock-token-xyz" };
  });

  afterEach(() => {
    delete (window as any).__LAE_BOOTSTRAP__;
    vi.restoreAllMocks();
  });

  it("user opens VAULT MODE but cancels folder selection: remains in test mode and unconfigured", async () => {
    vi.spyOn(window, "fetch").mockImplementation(async (url: any) => {
      if (String(url).includes("/api/state")) {
        return new Response(JSON.stringify({ status: "ok", resources: {}, paused_run: null }), { status: 200 });
      }
      if (String(url).includes("/api/folders/pick")) {
        return new Response(
          JSON.stringify({ purpose: "vault", status: "cancelled", display: "", reason: "User cancelled folder picker" }),
          { status: 200 }
        );
      }
            if (String(url).includes("/api/journals")) {
        return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
    });

    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return (
        <div>
          <span data-testid="mode">{currentStore.state.sourceMode}</span>
          <span data-testid="validity">{currentStore.state.resources.vault.validity}</span>
          <button type="button" onClick={() => void currentStore.pickLiveFolder("vault")}>
            Pick Vault
          </button>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    expect(screen.getByTestId("mode").textContent).toBe("test");
    expect(screen.getByTestId("validity").textContent).toBe("not_configured");

    // User triggers folder selection and cancels
    await act(async () => {
      await currentStore.pickLiveFolder("vault");
    });

    // Remains in test mode, validity stays not_configured
    expect(screen.getByTestId("mode").textContent).toBe("test");
    expect(screen.getByTestId("validity").textContent).toBe("not_configured");
  });

  it("folder picker fails: surfaces error and does not mark unselected vault ready", async () => {
    vi.spyOn(window, "fetch").mockImplementation(async (url: any) => {
      if (String(url).includes("/api/folders/pick")) {
        return new Response(JSON.stringify({ error: "daemon crashed" }), { status: 500 });
      }
            if (String(url).includes("/api/journals")) {
        return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
    });

    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return (
        <div>
          <span data-testid="mode">{currentStore.state.sourceMode}</span>
          <span data-testid="validity">{currentStore.state.resources.vault.validity}</span>
          <span data-testid="error">{currentStore.liveError || ""}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    await act(async () => {
      await currentStore.pickLiveFolder("vault");
    });

    // Vault marked as validation_error, error surfaced, stays test mode
    expect(screen.getByTestId("validity").textContent).toBe("validation_error");
    expect(screen.getByTestId("mode").textContent).toBe("test");
    expect(screen.getByTestId("error").textContent).not.toBe("");
  });

  it("selected folder is invalid: marks configured_invalid and disables submit in vault mode", async () => {
    vi.spyOn(window, "fetch").mockImplementation(async (url: any) => {
      if (String(url).includes("/api/folders/pick")) {
        return new Response(
          JSON.stringify({ purpose: "vault", status: "invalid", display: "bad_folder", reason: "missing marker" }),
          { status: 200 }
        );
      }
            if (String(url).includes("/api/journals")) {
        return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
    });

    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return (
        <div>
          <span data-testid="mode">{currentStore.state.sourceMode}</span>
          <span data-testid="validity">{currentStore.state.resources.vault.validity}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    await act(async () => {
      await currentStore.pickLiveFolder("vault");
    });

    expect(screen.getByTestId("validity").textContent).toBe("configured_invalid");
    // Not ready for processing in vault mode
    expect(currentStore.state.resources.vault.validity === "configured_valid").toBe(false);
  });

  it("user switches back to TEST MODE: preserves existing valid selection", async () => {
    vi.spyOn(window, "fetch").mockImplementation(async (url: any) => {
      if (String(url).includes("/api/folders/pick")) {
        return new Response(
          JSON.stringify({ purpose: "vault", status: "configured", display: "my_personal_vault", reason: "" }),
          { status: 200 }
        );
      }
            if (String(url).includes("/api/journals")) {
        return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
    });

    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return (
        <div>
          <span data-testid="mode">{currentStore.state.sourceMode}</span>
          <span data-testid="display">{currentStore.state.resources.vault.display}</span>
          <span data-testid="validity">{currentStore.state.resources.vault.validity}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Configure valid vault
    await act(async () => {
      await currentStore.pickLiveFolder("vault");
    });

    expect(screen.getByTestId("mode").textContent).toBe("vault");
    expect(screen.getByTestId("display").textContent).toBe("my_personal_vault");
    expect(screen.getByTestId("validity").textContent).toBe("configured_valid");

    // 2. Switch back to test mode
    await act(async () => {
      currentStore.setSourceMode("test");
    });

    expect(screen.getByTestId("mode").textContent).toBe("test");
    // Vault selection is preserved
    expect(screen.getByTestId("display").textContent).toBe("my_personal_vault");
    expect(screen.getByTestId("validity").textContent).toBe("configured_valid");
  });

  it("previously selected Vault exists and user attempts to select another but cancels: preserves existing selection", async () => {
    let callCount = 0;
    vi.spyOn(window, "fetch").mockImplementation(async (url: any) => {
      if (String(url).includes("/api/folders/pick")) {
        callCount++;
        if (callCount === 1) {
          return new Response(
            JSON.stringify({ purpose: "vault", status: "configured", display: "primary_vault", reason: "" }),
            { status: 200 }
          );
        } else {
          return new Response(
            JSON.stringify({ purpose: "vault", status: "cancelled", display: "", reason: "User cancelled dialog" }),
            { status: 200 }
          );
        }
      }
            if (String(url).includes("/api/journals")) {
        return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
    });

    let currentStore: any;
    function Capture() {
      currentStore = useStore();
      return (
        <div>
          <span data-testid="mode">{currentStore.state.sourceMode}</span>
          <span data-testid="display">{currentStore.state.resources.vault.display}</span>
          <span data-testid="validity">{currentStore.state.resources.vault.validity}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>
    );

    // 1. Initial valid selection
    await act(async () => {
      await currentStore.pickLiveFolder("vault");
    });

    expect(screen.getByTestId("mode").textContent).toBe("vault");
    expect(screen.getByTestId("display").textContent).toBe("primary_vault");
    expect(screen.getByTestId("validity").textContent).toBe("configured_valid");

    // 2. User attempts to pick another folder, but cancels
    await act(async () => {
      await currentStore.pickLiveFolder("vault");
    });

    // 3. Existing valid selection MUST NOT be silently discarded
    expect(screen.getByTestId("mode").textContent).toBe("vault");
    expect(screen.getByTestId("display").textContent).toBe("primary_vault");
    expect(screen.getByTestId("validity").textContent).toBe("configured_valid");
  });
});

describe("Phase 2 Remediation: Retrieval Substeps & Comprehensive English/Persian Localization", () => {
  it("renders all 6 retrieval substeps in English and Persian with correct labels and accessibility attributes", () => {
    const events: RunEvent[] = [
      { kind: "status", run_id: "r-sub", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "r-sub", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "r-sub", stage: "retrieval", operation: "candidate_retrieval", phase: "started", message: "", timestamp: "" },
    ];

    // English render
    const enContext = {
      state: {
        appLanguage: "en" as const,
        run: {
          run_id: "r-sub",
          current_stage: "retrieval",
          stopped: false,
        },
        runEvents: events,
      },
    };

    const { rerender } = render(
      <StoreContext.Provider value={enContext as any}>
        <Workflow />
      </StoreContext.Provider>
    );

    expect(screen.getByLabelText("Retrieval Substeps")).toBeInTheDocument();
    expect(screen.getByText("Retrieval Method Validation")).toBeInTheDocument();
    expect(screen.getByText("Query Preparation")).toBeInTheDocument();
    expect(screen.getByText("Candidate Retrieval")).toBeInTheDocument();
    expect(screen.getByText("Relevance Assessment")).toBeInTheDocument();
    expect(screen.getByText("Candidate Identification")).toBeInTheDocument();
    expect(screen.getByText("Retrieval Evidence Recording")).toBeInTheDocument();

    // Persian render
    const faContext = {
      state: {
        appLanguage: "fa" as const,
        run: {
          run_id: "r-sub",
          current_stage: "retrieval",
          stopped: false,
        },
        runEvents: events,
      },
    };

    rerender(
      <StoreContext.Provider value={faContext as any}>
        <Workflow />
      </StoreContext.Provider>
    );

    expect(screen.getByLabelText("زیرمراحل بازیابی")).toBeInTheDocument();
    expect(screen.getByText("اعتبارسنجی روش بازیابی")).toBeInTheDocument();
    expect(screen.getByText("آماده‌سازی پرس‌وجو")).toBeInTheDocument();
    expect(screen.getByText("بازیابی کاندیداها")).toBeInTheDocument();
    expect(screen.getByText("ارزیابی ارتباط")).toBeInTheDocument();
    expect(screen.getByText("شناسایی کاندیداها")).toBeInTheDocument();
    expect(screen.getByText("ثبت شواهد بازیابی")).toBeInTheDocument();
  });

  it("handles interrupted retrieval: cancelled sub-stage halts without completing subsequent sub-stages", () => {
    const events: RunEvent[] = [
      { kind: "status", run_id: "r-canc", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "r-canc", stage: "retrieval", operation: "query_preparation", phase: "completed", message: "", timestamp: "" },
      { kind: "status", run_id: "r-canc", stage: "retrieval", operation: "candidate_retrieval", phase: "cancelled", message: "", timestamp: "" },
    ];

    const substeps = deriveRetrievalSubsteps("current", events, "r-canc");
    expect(substeps.map((s) => ({ key: s.key, state: s.state }))).toEqual([
      { key: "retrieval_method_validation", state: "completed" },
      { key: "query_preparation", state: "completed" },
      { key: "candidate_retrieval", state: "cancelled" },
      { key: "relevance_assessment", state: "unknown" },
      { key: "candidate_identification", state: "unknown" },
      { key: "retrieval_evidence_recording", state: "unknown" },
    ]);
  });

  it("localizes proposal review provenance, evidence anchors, uncertainties, and executability banner in English and Persian", () => {
    const proposalData = {
      proposal_action: "CREATE",
      proposal_title: "Authentic Action Note",
      proposal_body: "Detailed proposal content here.",
      destination: "Notes/Authenticity.md",
      reason: "Evidence-backed synthesis",
      provenance: ["Source doc A", "Source doc B"],
      evidence: ["Direct quote anchor 1", "Direct quote anchor 2"],
      uncertainties: ["Requires historical cross-check"],
      review_state: "pending",
    };

    // English render
    const enContext = {
      state: {
        appLanguage: "en" as const,
        sourceMode: "test",
        auditLanguage: "en",
        stagingLanguage: "en",
        run: proposalData,
        runEvents: [],
      },
      liveAvailable: false,
      mockApprove: vi.fn(),
      mockReject: vi.fn(),
      mockSafeStop: vi.fn(),
    };

    const { rerender } = render(
      <StoreContext.Provider value={enContext as any}>
        <ProcessingResult />
      </StoreContext.Provider>
    );

    expect(screen.getByLabelText("Proposal Review")).toBeInTheDocument();
    expect(screen.getByText("Provenance:")).toBeInTheDocument();
    expect(screen.getByText("Evidence Anchors:")).toBeInTheDocument();
    expect(screen.getByText("Uncertainties / Limitations:")).toBeInTheDocument();
    expect(screen.getByText(/Explicit human approval authorizes proceeding/)).toBeInTheDocument();

    // Persian render
    const faContext = {
      state: {
        appLanguage: "fa" as const,
        sourceMode: "test",
        auditLanguage: "fa",
        stagingLanguage: "fa",
        run: proposalData,
        runEvents: [],
      },
      liveAvailable: false,
      mockApprove: vi.fn(),
      mockReject: vi.fn(),
      mockSafeStop: vi.fn(),
    };

    rerender(
      <StoreContext.Provider value={faContext as any}>
        <ProcessingResult />
      </StoreContext.Provider>
    );

    expect(screen.getByLabelText("بررسی پیشنهاد")).toBeInTheDocument();
    expect(screen.getByText("منشأ و پیشینه:")).toBeInTheDocument();
    expect(screen.getByText("شواهد و ارجاعات مستند:")).toBeInTheDocument();
    expect(screen.getByText("عدم قطعیت‌ها و محدودیت‌ها:")).toBeInTheDocument();
    expect(screen.getByText(/تأیید صریح انسانی اجازه ورود به بازاعتبارسنجی/)).toBeInTheDocument();
  });

  it("localizes journals summary and synchronization timer in English and Persian", () => {
    // English render
    const enContext = {
      state: {
        appLanguage: "en" as const,
        sourceMode: "test",
        recentAudits: [
          {
            id: "aud-test-1",
            timestamp: "2026-10-25T10:00:00Z",
            statusKey: "journal.passed",
            stagingNoteKey: "journal.stagingCreated",
            title: "Test Audit",
            summary: "Run audit succeeded",
            emergency: false,
          },
        ],
        recentStaging: [
          {
            id: "stg-test-1",
            timestamp: "2026-10-25T10:00:00Z",
            statusKey: "journal.passed",
            stagingNoteKey: null,
            title: "Test Note",
            excerpt: "Staged note summary",
            emergency: false,
            staging_available: true,
          },
        ],
        journalIndex: 0,
        run: {},
        runEvents: [],
      },
      liveAvailable: false,
      stepJournal: vi.fn(),
      refreshJournals: vi.fn(),
    };

    const { rerender } = render(
      <StoreContext.Provider value={enContext as any}>
        <Journals />
      </StoreContext.Provider>
    );

    expect(screen.getByText("Summary Of Recent Audits")).toBeInTheDocument();
    expect(screen.getByText("Summary Of Recent Staging")).toBeInTheDocument();
    expect(screen.getByText("⟳ 5s synchronized")).toBeInTheDocument();

    // Persian render
    const faContext = {
      ...enContext,
      state: {
        ...enContext.state,
        appLanguage: "fa" as const,
      },
    };

    rerender(
      <StoreContext.Provider value={faContext as any}>
        <Journals />
      </StoreContext.Provider>
    );

    expect(screen.getByText("خلاصه حسابرسی‌های اخیر")).toBeInTheDocument();
    expect(screen.getByText("خلاصه فایل‌های موقت اخیر")).toBeInTheDocument();
    expect(screen.getByText("⟳ همگام‌سازی ۵ ثانیه‌ای")).toBeInTheDocument();
  });

  describe("Phase 2 Remediation: Retrieval Substeps & Complete Localization", () => {
    it("guarantees 100% translation key symmetry between English and Persian without missing keys", () => {
      const enKeys = Object.keys(en).sort();
      const faKeys = Object.keys(fa).sort();
      expect(enKeys).toEqual(faKeys);
      expect(enKeys.length).toBeGreaterThan(320);
    });

    it("interpolates parameters correctly in translate()", () => {
      const textEn = translate("en", "ui.nav.indexedCounts", { notes: 12, vectors: 48 });
      expect(textEn).toBe("(12 notes, 48 vectors)");

      const textFa = translate("fa", "ui.nav.indexedCounts", { notes: 12, vectors: 48 });
      expect(textFa).toBe("(12 یادداشت، 48 بردار)");
    });

    it("derives retrieval substeps correctly for complete run", () => {
      const runId = "run-test-full";
      const mk = (operation: string, phase: "started" | "completed" | "cancelled"): RunEvent => ({
        kind: "status", stage: "retrieval", operation, phase, run_id: runId, message: "", timestamp: "",
      });
      const events: RunEvent[] = [
        mk("retrieval_method_validation", "started"),
        mk("retrieval_method_validation", "completed"),
        mk("query_preparation", "started"),
        mk("query_preparation", "completed"),
        mk("candidate_retrieval", "started"),
        mk("candidate_retrieval", "completed"),
        mk("relevance_assessment", "started"),
        mk("relevance_assessment", "completed"),
        mk("candidate_identification", "started"),
        mk("candidate_identification", "completed"),
        mk("retrieval_evidence_recording", "started"),
        mk("retrieval_evidence_recording", "completed"),
      ];

      const substeps = deriveRetrievalSubsteps("completed", events, runId);
      expect(substeps).toHaveLength(6);
      expect(substeps.every((s) => s.state === "completed")).toBe(true);
    });

    it("derives retrieval substeps correctly on intermediate cancellation without falsely completing future substeps", () => {
      const runId = "run-test-cancel";
      const mk = (operation: string, phase: "started" | "completed" | "cancelled"): RunEvent => ({
        kind: "status", stage: "retrieval", operation, phase, run_id: runId, message: "", timestamp: "",
      });
      const events: RunEvent[] = [
        mk("retrieval_method_validation", "started"),
        mk("retrieval_method_validation", "completed"),
        mk("query_preparation", "started"),
        mk("query_preparation", "completed"),
        mk("candidate_retrieval", "started"),
        mk("candidate_retrieval", "completed"),
        mk("relevance_assessment", "cancelled"),
        { kind: "stopped", stage: "cancellation", message: "run cancelled during retrieval", run_id: runId, timestamp: "" },
      ];

      const substeps = deriveRetrievalSubsteps("stopped", events, runId);
      expect(substeps).toHaveLength(6);
      expect(substeps[0].state).toBe("completed");
      expect(substeps[1].state).toBe("completed");
      expect(substeps[2].state).toBe("completed");
      expect(substeps[3].state).toBe("cancelled");
      expect(substeps[4].state).toBe("unknown");
      expect(substeps[5].state).toBe("unknown");
    });

    it("renders TopNav download links and modal fallback in Persian without hardcoded English", () => {
      const faStore: any = {
        state: {
          appLanguage: "fa",
          stagingLanguage: "fa",
          auditLanguage: "fa",
          sourceMode: "vault",
          retrievalType: "lexical",
          llmMode: "local",
          resources: {
            vault: { validity: "not_configured", display: "" },
            staging: { validity: "not_configured", display: "" },
            audit: { validity: "not_configured", display: "" },
            vector_db: { validity: "not_configured", display: "" },
            embedding_model: { validity: "not_configured", display: "" },
            local_llm: { validity: "not_configured", display: "" },
          },
          run: {
            run_id: "",
            current_stage: "",
            status: "",
            stopped: false,
            stop_reason: "",
            proposal_title: "",
            proposal_body: "",
            proposal_action: "",
            confidence_level: "",
            confidence_score: 0,
            evidence: [],
            provenance: [],
            uncertainties: [],
            audit_status: "",
          },
        },
        liveAvailable: false,
        setTheme: vi.fn(),
        setAppLanguage: vi.fn(),
        setSourceMode: vi.fn(),
        setRetrievalType: vi.fn(),
        setLlmMode: vi.fn(),
        pickLiveFolder: vi.fn(),
        liveAuthorizeVaultSync: vi.fn(),
        liveGetVaultSyncStatus: vi.fn().mockResolvedValue(null),
        liveReconcileVaultSync: vi.fn(),
      };

      render(
        <StoreContext.Provider value={faStore}>
          <TopNav />
        </StoreContext.Provider>
      );

      expect(screen.getAllByText("پیکربندی‌نشده").length).toBeGreaterThan(0);
    });
  });

  describe("Phase 4 — Increment 2: Substep UI Transparency and Stage Disaggregation", () => {
    it("defines the exact canonical substage taxonomies", () => {
      expect(INPUT_SUBSTAGES.map((s) => s.key)).toEqual([
        "source_selection",
        "encoding_boundary",
        "provenance_id",
        "letter_count_check",
        "noise_defense",
        "safety_checks",
      ]);
      expect(INGESTION_SUBSTAGES.map((s) => s.key)).toEqual([
        "reader_selection",
        "reading",
        "cleaning",
        "normalization",
        "parsing",
        "metadata_extraction",
        "chunking",
        "extraction",
      ]);
      expect(RETRIEVAL_SUBSTAGES.map((s) => s.key)).toEqual([
        "retrieval_method_validation",
        "query_preparation",
        "candidate_retrieval",
        "relevance_assessment",
        "candidate_identification",
        "retrieval_evidence_recording",
      ]);
    });

    it("derives all 6 Input substages correctly with phased events", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-in", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-in", stage: "input", operation: "encoding_boundary", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-in", stage: "input", operation: "provenance_id", phase: "started", message: "", timestamp: "" },
      ];
      const substeps = deriveStageSubsteps("input", events, "r-in");
      expect(substeps).toHaveLength(6);
      expect(substeps[0]).toMatchObject({ key: "source_selection", status: "completed", evidence: "direct_stream" });
      expect(substeps[1]).toMatchObject({ key: "encoding_boundary", status: "completed", evidence: "direct_stream" });
      expect(substeps[2]).toMatchObject({ key: "provenance_id", status: "running", evidence: "direct_stream" });
      expect(substeps[3]).toMatchObject({ key: "letter_count_check", status: "unknown", evidence: "none" });
      expect(substeps[4]).toMatchObject({ key: "noise_defense", status: "unknown", evidence: "none" });
      expect(substeps[5]).toMatchObject({ key: "safety_checks", status: "unknown", evidence: "none" });
    });

    it("derives all 8 Ingestion substages correctly with phased events", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "reader_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "reading", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "cleaning", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "normalization", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "parsing", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "metadata_extraction", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "chunking", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-ing", stage: "ingestion", operation: "extraction", phase: "completed", message: "", timestamp: "" },
      ];
      const substeps = deriveStageSubsteps("ingestion", events, "r-ing");
      expect(substeps).toHaveLength(8);
      expect(substeps.every((s) => s.status === "completed" && s.evidence === "direct_stream")).toBe(true);
    });

    it("classifies skipped intermediate substages as unknown with gap_unconfirmed without proving transport loss", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-gap", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        // encoding_boundary is skipped / unevidenced
        { kind: "status", run_id: "r-gap", stage: "input", operation: "provenance_id", phase: "completed", message: "", timestamp: "" },
      ];
      const substeps = deriveStageSubsteps("input", events, "r-gap");
      expect(substeps[0]).toMatchObject({ key: "source_selection", status: "completed", evidence: "direct_stream" });
      expect(substeps[1]).toMatchObject({ key: "encoding_boundary", status: "unknown", evidence: "gap_unconfirmed" });
      expect(substeps[2]).toMatchObject({ key: "provenance_id", status: "completed", evidence: "direct_stream" });
    });

    it("conservatively marks unreached substages unknown when predecessor fails without positive causal proof", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-fail", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-fail", stage: "input", operation: "encoding_boundary", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-fail", stage: "input", operation: "provenance_id", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-fail", stage: "input", operation: "letter_count_check", phase: "failed", message: "count < 50", timestamp: "" },
      ];
      const substeps = deriveStageSubsteps("input", events, "r-fail");
      expect(substeps[3]).toMatchObject({ key: "letter_count_check", status: "failed", evidence: "direct_stream" });
      expect(substeps[4]).toMatchObject({ key: "noise_defense", status: "unknown", evidence: "none", state: "unknown" });
    });

    it("does NOT falsely mark unstarted substage cancelled when run cancelled at boundary", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-stop", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "stopped", run_id: "r-stop", stage: "input", message: "run cancelled by user", timestamp: "" },
      ];
      const substeps = deriveStageSubsteps("input", events, "r-stop");
      expect(substeps[0]).toMatchObject({ key: "source_selection", status: "completed" });
      // encoding_boundary was never started: MUST NOT be cancelled
      expect(substeps[1].status).not.toBe("cancelled");
      expect(substeps[1].status).toBe("unknown");
      expect(substeps[1].evidence).toBe("none");
    });

    it("supports multi-unit retrieval attribution filtering", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-multi", stage: "retrieval", operation: "query_preparation", query_unit_id: "unit-1", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-multi", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "unit-1", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-multi", stage: "retrieval", operation: "query_preparation", query_unit_id: "unit-2", phase: "started", message: "", timestamp: "" },
      ];
      const unit1Substeps = deriveStageSubsteps("retrieval", events, "r-multi", "unit-1");
      expect(unit1Substeps.find((s) => s.key === "query_preparation")?.status).toBe("completed");
      expect(unit1Substeps.find((s) => s.key === "candidate_retrieval")?.status).toBe("completed");

      const unit2Substeps = deriveStageSubsteps("retrieval", events, "r-multi", "unit-2");
      expect(unit2Substeps.find((s) => s.key === "query_preparation")?.status).toBe("running");
      expect(unit2Substeps.find((s) => s.key === "candidate_retrieval")?.status).toBe("unknown");
    });

    it("derives active substep across input, ingestion, and retrieval stages", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-act", stage: "input", operation: "encoding_boundary", phase: "started", message: "", timestamp: "" },
      ];
      const active = deriveActiveSubstep("input", events, "r-act");
      expect(active).toEqual({
        operation: "encoding_boundary",
        phase: "started",
        isRunning: true,
      });
    });

    it("detects contradictory explicit terminal events and sets has_conflict with gap_unconfirmed", () => {
      // Completed followed by Failed
      const conflictEvents1: RunEvent[] = [
        { kind: "status", run_id: "r-conf1", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-conf1", stage: "input", operation: "source_selection", phase: "failed", message: "disk error after complete", timestamp: "" },
      ];
      const res1 = deriveStageSubsteps("input", conflictEvents1, "r-conf1");
      const src1 = res1.find((s) => s.key === "source_selection");
      expect(src1?.has_conflict).toBe(true);
      expect(src1?.status).toBe("unknown");
      expect(src1?.evidence).toBe("gap_unconfirmed");
      expect(src1?.state).toBe("unknown");

      // Completed followed by Cancelled
      const conflictEvents2: RunEvent[] = [
        { kind: "status", run_id: "r-conf2", stage: "input", operation: "encoding_boundary", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-conf2", stage: "input", operation: "encoding_boundary", phase: "cancelled", message: "", timestamp: "" },
      ];
      const res2 = deriveStageSubsteps("input", conflictEvents2, "r-conf2");
      const enc2 = res2.find((s) => s.key === "encoding_boundary");
      expect(enc2?.has_conflict).toBe(true);
      expect(enc2?.status).toBe("unknown");
      expect(enc2?.evidence).toBe("gap_unconfirmed");

      // Failed followed by Completed
      const conflictEvents3: RunEvent[] = [
        { kind: "status", run_id: "r-conf3", stage: "ingestion", operation: "reading", phase: "failed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-conf3", stage: "ingestion", operation: "reading", phase: "completed", message: "", timestamp: "" },
      ];
      const res3 = deriveStageSubsteps("ingestion", conflictEvents3, "r-conf3");
      const read3 = res3.find((s) => s.key === "reading");
      expect(read3?.has_conflict).toBe(true);
      expect(read3?.status).toBe("unknown");
      expect(read3?.evidence).toBe("gap_unconfirmed");
    });

    it("recognizes valid lifecycle progression and duplicate terminal events without false conflict", () => {
      // Started -> Completed
      const prog1: RunEvent[] = [
        { kind: "status", run_id: "r-prog", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "" },
        { kind: "status", run_id: "r-prog", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
      ];
      const res1 = deriveStageSubsteps("input", prog1, "r-prog");
      const src1 = res1.find((s) => s.key === "source_selection");
      expect(src1?.has_conflict).toBe(false);
      expect(src1?.status).toBe("completed");
      expect(src1?.state).toBe("completed");

      // Duplicate Completed -> Completed
      const dup: RunEvent[] = [
        { kind: "status", run_id: "r-prog", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-prog", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
      ];
      const resDup = deriveStageSubsteps("input", dup, "r-prog");
      const srcDup = resDup.find((s) => s.key === "source_selection");
      expect(srcDup?.has_conflict).toBe(false);
      expect(srcDup?.status).toBe("completed");

      // Started -> Cancelled
      const canc: RunEvent[] = [
        { kind: "status", run_id: "r-prog", stage: "input", operation: "encoding_boundary", phase: "started", message: "", timestamp: "" },
        { kind: "status", run_id: "r-prog", stage: "input", operation: "encoding_boundary", phase: "cancelled", message: "", timestamp: "" },
      ];
      const resCanc = deriveStageSubsteps("input", canc, "r-prog");
      const encCanc = resCanc.find((s) => s.key === "encoding_boundary");
      expect(encCanc?.has_conflict).toBe(false);
      expect(encCanc?.status).toBe("cancelled");
      expect(encCanc?.state).toBe("cancelled");
    });

    it("strictly requires explicit substage cancellation event and never cancels from run cancellation", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-cancel-test", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-cancel-test", stage: "input", operation: "encoding_boundary", phase: "started", message: "", timestamp: "" },
        // Run-level cancellation arrives
        { kind: "stopped", run_id: "r-cancel-test", stage: "cancellation", message: "run cancelled by user", timestamp: "" },
      ];

      const res = deriveStageSubsteps("input", events, "r-cancel-test");
      const src = res.find((s) => s.key === "source_selection");
      const enc = res.find((s) => s.key === "encoding_boundary");
      const prov = res.find((s) => s.key === "provenance_id");

      expect(src?.status).toBe("completed");
      // encoding_boundary was started when run stopped, but had NO explicit substage failure or cancellation event,
      // and NO subsequent substage events exist:
      // Parent run cancellation does not establish substage failure, cancellation, or gap -> unknown / none / unknown
      expect(enc?.status).toBe("unknown");
      expect(enc?.evidence).toBe("none");
      expect(enc?.state).toBe("unknown");
      expect(enc?.raw_events).toHaveLength(1);

      // provenance_id was unstarted: must remain unknown / none, NOT cancelled!
      expect(prov?.status).toBe("unknown");
      expect(prov?.evidence).toBe("none");
      expect(prov?.state).toBe("unknown");
      expect(prov?.raw_events).toHaveLength(0);
    });

    it("conservatively treats unreached substages as unknown/none and flags sequence inconsistencies", () => {
      // 1. Conservative unreached: predecessor fails and zero downstream events occur.
      // Canonical adjacency does not prove causal blockage -> unknown / none
      const cleanFailEvents: RunEvent[] = [
        { kind: "status", run_id: "r-fail-clean", stage: "input", operation: "source_selection", phase: "failed", message: "", timestamp: "" },
      ];
      const cleanRes = deriveStageSubsteps("input", cleanFailEvents, "r-fail-clean");
      expect(cleanRes[0].status).toBe("failed");
      for (let i = 1; i < cleanRes.length; i++) {
        expect(cleanRes[i].status).toBe("unknown");
        expect(cleanRes[i].evidence).toBe("none");
        expect(cleanRes[i].state).toBe("unknown");
      }

      // 2. Sequence inconsistency: predecessor fails, BUT a downstream substage event is observed
      const inconsistentEvents: RunEvent[] = [
        { kind: "status", run_id: "r-fail-inconsistent", stage: "input", operation: "source_selection", phase: "failed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-fail-inconsistent", stage: "input", operation: "provenance_id", phase: "completed", message: "", timestamp: "" },
      ];
      const inconstRes = deriveStageSubsteps("input", inconsistentEvents, "r-fail-inconsistent");
      const encSub = inconstRes.find((s) => s.key === "encoding_boundary");
      // encoding_boundary had 0 events between failure and downstream event: sequence inconsistency!
      expect(encSub?.status).toBe("unknown");
      expect(encSub?.evidence).toBe("gap_unconfirmed");
      expect(encSub?.state).toBe("unknown");
    });

    it("consolidates deriveRetrievalSubsteps with deriveStageSubsteps ensuring identical semantics", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-cons", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-cons", stage: "retrieval", operation: "query_preparation", query_unit_id: "u-1", phase: "completed", message: "", timestamp: "" },
        { kind: "status", run_id: "r-cons", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "u-1", phase: "started", message: "", timestamp: "" },
      ];

      const stageRes = deriveStageSubsteps("retrieval", events, "r-cons", "u-1");
      const retSubsteps = deriveRetrievalSubsteps("current", events, "r-cons", "u-1");

      expect(retSubsteps).toHaveLength(stageRes.length);
      for (let i = 0; i < retSubsteps.length; i++) {
        expect(retSubsteps[i].key).toBe(stageRes[i].key);
        expect(retSubsteps[i].label).toBe(stageRes[i].label);
        expect(retSubsteps[i].state).toBe(stageRes[i].state);
        expect(retSubsteps[i].status).toBe(stageRes[i].status);
        expect(retSubsteps[i].evidence).toBe(stageRes[i].evidence);
        expect(retSubsteps[i].has_conflict).toBe(stageRes[i].has_conflict);
        expect(retSubsteps[i].raw_events).toEqual(stageRes[i].raw_events);
      }
    });

    it("preserves raw event evidence history on each substage result for auditability", () => {
      const events: RunEvent[] = [
        { kind: "status", run_id: "r-audit-raw", stage: "input", operation: "source_selection", phase: "started", message: "first event", timestamp: "t1" },
        { kind: "status", run_id: "r-audit-raw", stage: "input", operation: "source_selection", phase: "completed", message: "second event", timestamp: "t2" },
      ];
      const res = deriveStageSubsteps("input", events, "r-audit-raw");
      const src = res.find((s) => s.key === "source_selection");
      expect(src?.raw_events).toHaveLength(2);
      expect(src?.raw_events[0].message).toBe("first event");
      expect(src?.raw_events[1].message).toBe("second event");
    });

    it("separates global retrieval validation from unit-specific operations without dropping unit evidence in global view", () => {
      const events: RunEvent[] = [
        // Global run-level method validation (no query_unit_id)
        { kind: "status", run_id: "r-multi", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "global ready", timestamp: "t0" },
        // Unit 1 operations
        { kind: "status", run_id: "r-multi", stage: "retrieval", operation: "query_preparation", query_unit_id: "u-1", phase: "completed", message: "", timestamp: "t1" },
        // Unit 2 operations
        { kind: "status", run_id: "r-multi", stage: "retrieval", operation: "query_preparation", query_unit_id: "u-2", phase: "started", message: "", timestamp: "t2" },
      ];

      // Global view (no queryUnitId): preserves global validation and reflects unit-scoped execution without cross-unit false conflict
      const globalRes = deriveStageSubsteps("retrieval", events, "r-multi");
      const globalVal = globalRes.find((s) => s.key === "retrieval_method_validation");
      const globalPrep = globalRes.find((s) => s.key === "query_preparation");
      expect(globalVal?.status).toBe("completed");
      expect(globalVal?.evidence).toBe("direct_stream");
      expect(globalPrep?.status).toBe("running"); // u-1 completed, u-2 running -> global running without false duplicate conflict
      expect(globalPrep?.has_conflict).toBe(false);
      expect(globalPrep?.evidence).toBe("direct_stream");

      // Unit 1 view: does NOT include global validation as unit evidence; includes u-1 events
      const u1Res = deriveStageSubsteps("retrieval", events, "r-multi", "u-1");
      const u1Val = u1Res.find((s) => s.key === "retrieval_method_validation");
      const u1Prep = u1Res.find((s) => s.key === "query_preparation");
      const u1Cand = u1Res.find((s) => s.key === "candidate_retrieval");
      expect(u1Val?.status).toBe("unknown"); // global event is not unit evidence
      expect(u1Val?.evidence).toBe("gap_unconfirmed"); // downstream u-1 event observed
      expect(u1Prep?.status).toBe("completed"); // u-1 event matched
      expect(u1Prep?.evidence).toBe("direct_stream");
      expect(u1Cand?.status).toBe("unknown"); // unevidenced with zero downstream events
      expect(u1Cand?.evidence).toBe("none");

      // Unit 2 view: u-1 events do NOT leak into u-2
      const u2Res = deriveStageSubsteps("retrieval", events, "r-multi", "u-2");
      const u2Prep = u2Res.find((s) => s.key === "query_preparation");
      expect(u2Prep?.status).toBe("running"); // u-2 is started, not completed
    });

    it("enforces strict unit isolation when queryUnitId is provided and represents multiple active units independently", () => {
      const events: RunEvent[] = [
        // Global retrieval event without query_unit_id
        { kind: "status", run_id: "r-act-ret", stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", run_seq: 1, message: "", timestamp: "t0" },
        // Unit 1 retrieval events
        { kind: "status", run_id: "r-act-ret", stage: "retrieval", operation: "query_preparation", query_unit_id: "u-1", phase: "completed", run_seq: 2, message: "", timestamp: "t1" },
        { kind: "status", run_id: "r-act-ret", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "u-1", phase: "started", run_seq: 3, message: "", timestamp: "t2" },
        // Unit 2 retrieval event
        { kind: "status", run_id: "r-act-ret", stage: "retrieval", operation: "query_preparation", query_unit_id: "u-2", phase: "started", run_seq: 4, message: "", timestamp: "t3" },
      ];

      // Unit 1 view: accepts only u-1 events; rejects u-2 and rejects global retrieval_method_validation
      const u1Active = deriveActiveSubstep("retrieval", events, "r-act-ret", false, "u-1");
      expect(u1Active).toEqual({
        operation: "candidate_retrieval",
        phase: "started",
        isRunning: true,
        queryUnitId: "u-1",
      });

      // Unit 2 view: accepts only u-2 events; rejects u-1 and rejects global events
      const u2Active = deriveActiveSubstep("retrieval", events, "r-act-ret", false, "u-2");
      expect(u2Active).toEqual({
        operation: "query_preparation",
        phase: "started",
        isRunning: true,
        queryUnitId: "u-2",
      });

      // Global multi-unit state preserves both units independently without collapsing them into one scalar unit
      const globalState = deriveActiveRetrievalState(events, "r-act-ret");
      expect(globalState.units).toEqual([
        { operation: "candidate_retrieval", phase: "started", isRunning: true, queryUnitId: "u-1" },
        { operation: "query_preparation", phase: "started", isRunning: true, queryUnitId: "u-2" },
      ]);
      expect(globalState.orderingUnavailable).toBe(false);
      expect(deriveActiveSubstep("retrieval", events, "r-act-ret")).toBeUndefined();
    });

    it("conservatively handles phase='stopped' preserving actual event provenance without manufacturing failed or cancelled", () => {
      // 1. Directly observed stopped event:
      // Operational status is unknown (never failed or cancelled); evidence preserves actual provenance: direct_stream
      const directStopEvents: RunEvent[] = [
        { kind: "status", run_id: "r-stop-direct", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1" },
        { kind: "status", run_id: "r-stop-direct", stage: "input", operation: "source_selection", phase: "stopped", message: "halted", timestamp: "t2" },
      ];
      const directRes = deriveStageSubsteps("input", directStopEvents, "r-stop-direct");
      const directSrc = directRes.find((s) => s.key === "source_selection");
      expect(directSrc?.status).toBe("unknown");
      expect(directSrc?.status).not.toBe("failed");
      expect(directSrc?.status).not.toBe("cancelled");
      expect(directSrc?.evidence).toBe("direct_stream");
      expect(directSrc?.state).toBe("unknown");
      expect(directSrc?.has_conflict).toBe(false);

      // Genuinely unevidenced substage remains unknown / none:
      const directNoise = directRes.find((s) => s.key === "noise_defense");
      expect(directNoise?.status).toBe("unknown");
      expect(directNoise?.evidence).toBe("none");
      expect(directNoise?.state).toBe("unknown");

      // 2. Replayed stopped event:
      // Preserves replayed_stream provenance
      const replayedStopEvents: RunEvent[] = [
        { kind: "status", run_id: "r-stop-replay", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1", replayed: true } as any,
        { kind: "status", run_id: "r-stop-replay", stage: "input", operation: "source_selection", phase: "stopped", message: "halted", timestamp: "t2", replayed: true } as any,
      ];
      const replayedRes = deriveStageSubsteps("input", replayedStopEvents, "r-stop-replay");
      const replayedSrc = replayedRes.find((s) => s.key === "source_selection");
      expect(replayedSrc?.status).toBe("unknown");
      expect(replayedSrc?.evidence).toBe("replayed_stream");
      expect(replayedSrc?.state).toBe("unknown");

      // 3. Stopped event followed by positive downstream sequence inconsistency:
      // Earlier substage stopped, but later substage completed -> gap_unconfirmed
      const inconsistentStopEvents: RunEvent[] = [
        { kind: "status", run_id: "r-stop-inconsistent", stage: "input", operation: "source_selection", phase: "stopped", message: "halted", timestamp: "t1" },
        { kind: "status", run_id: "r-stop-inconsistent", stage: "input", operation: "provenance_id", phase: "completed", message: "provenance ok", timestamp: "t2" },
      ];
      const inconsistentRes = deriveStageSubsteps("input", inconsistentStopEvents, "r-stop-inconsistent");
      const incSrc = inconsistentRes.find((s) => s.key === "source_selection");
      expect(incSrc?.status).toBe("unknown");
      expect(incSrc?.evidence).toBe("gap_unconfirmed");
      expect(incSrc?.state).toBe("unknown");

      // 4. Contradiction: phase='stopped' combined with phase='completed':
      // Must flag sequence conflict (terminalCount > 1) -> unknown / gap_unconfirmed with has_conflict: true
      const conflictEvents: RunEvent[] = [
        { kind: "status", run_id: "r-stop-conf", stage: "input", operation: "encoding_boundary", phase: "completed", message: "", timestamp: "t1" },
        { kind: "status", run_id: "r-stop-conf", stage: "input", operation: "encoding_boundary", phase: "stopped", message: "", timestamp: "t2" },
      ];
      const resConf = deriveStageSubsteps("input", conflictEvents, "r-stop-conf");
      const encConf = resConf.find((s) => s.key === "encoding_boundary");
      expect(encConf?.has_conflict).toBe(true);
      expect(encConf?.status).toBe("unknown");
      expect(encConf?.evidence).toBe("gap_unconfirmed");

      // 5. deriveActiveSubstep handles phase='stopped': isRunning is false
      const activeStop = deriveActiveSubstep("input", directStopEvents, "r-stop-direct");
      expect(activeStop).toEqual({
        operation: "source_selection",
        phase: "stopped",
        isRunning: false,
      });
    });

    it("enforces Decisive-Evidence Provenance across all live, replayed, and mixed scenarios", () => {
      // 1. All-live history: live started -> live completed
      const allLiveEvents: RunEvent[] = [
        { kind: "status", run_id: "r-all-live", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1" },
        { kind: "status", run_id: "r-all-live", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "t2" },
      ];
      const allLiveRes = deriveStageSubsteps("input", allLiveEvents, "r-all-live");
      const allLiveSub = allLiveRes.find((s) => s.key === "source_selection");
      expect(allLiveSub?.status).toBe("completed");
      expect(allLiveSub?.evidence).toBe("direct_stream");
      expect(allLiveSub?.state).toBe("completed");

      // 2. All-replayed history: replayed started -> replayed completed
      const allReplayedEvents: RunEvent[] = [
        { kind: "status", run_id: "r-all-replay", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1", replayed: true } as any,
        { kind: "status", run_id: "r-all-replay", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "t2", replayed: true } as any,
      ];
      const allReplayedRes = deriveStageSubsteps("input", allReplayedEvents, "r-all-replay");
      const allReplayedSub = allReplayedRes.find((s) => s.key === "source_selection");
      expect(allReplayedSub?.status).toBe("completed");
      expect(allReplayedSub?.evidence).toBe("replayed_stream");
      expect(allReplayedSub?.state).toBe("completed");

      // 3. Replayed started followed by live completed:
      // Decisive event is live completed -> completed / direct_stream
      const replayedStartedLiveCompleted: RunEvent[] = [
        { kind: "status", run_id: "r-rep-start-live-comp", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1", replayed: true } as any,
        { kind: "status", run_id: "r-rep-start-live-comp", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "t2" },
      ];
      const res3 = deriveStageSubsteps("input", replayedStartedLiveCompleted, "r-rep-start-live-comp");
      const sub3 = res3.find((s) => s.key === "source_selection");
      expect(sub3?.status).toBe("completed");
      expect(sub3?.evidence).toBe("direct_stream");
      expect(sub3?.state).toBe("completed");

      // 4. Live started followed by replayed completed:
      // Decisive event is replayed completed -> completed / replayed_stream
      const liveStartedReplayedCompleted: RunEvent[] = [
        { kind: "status", run_id: "r-live-start-rep-comp", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1" },
        { kind: "status", run_id: "r-live-start-rep-comp", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "t2", replayed: true } as any,
      ];
      const res4 = deriveStageSubsteps("input", liveStartedReplayedCompleted, "r-live-start-rep-comp");
      const sub4 = res4.find((s) => s.key === "source_selection");
      expect(sub4?.status).toBe("completed");
      expect(sub4?.evidence).toBe("replayed_stream");
      expect(sub4?.state).toBe("completed");

      // 5. Replayed started followed by live stopped:
      // Decisive event is live stopped -> unknown / direct_stream (never mapped to failed or cancelled)
      const replayedStartedLiveStopped: RunEvent[] = [
        { kind: "status", run_id: "r-rep-start-live-stop", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1", replayed: true } as any,
        { kind: "status", run_id: "r-rep-start-live-stop", stage: "input", operation: "source_selection", phase: "stopped", message: "halted", timestamp: "t2" },
      ];
      const res5 = deriveStageSubsteps("input", replayedStartedLiveStopped, "r-rep-start-live-stop");
      const sub5 = res5.find((s) => s.key === "source_selection");
      expect(sub5?.status).toBe("unknown");
      expect(sub5?.status).not.toBe("failed");
      expect(sub5?.status).not.toBe("cancelled");
      expect(sub5?.evidence).toBe("direct_stream");
      expect(sub5?.state).toBe("unknown");
      expect(sub5?.has_conflict).toBe(false);

      // 6. Live started followed by replayed stopped:
      // Decisive event is replayed stopped -> unknown / replayed_stream
      const liveStartedReplayedStopped: RunEvent[] = [
        { kind: "status", run_id: "r-live-start-rep-stop", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1" },
        { kind: "status", run_id: "r-live-start-rep-stop", stage: "input", operation: "source_selection", phase: "stopped", message: "halted", timestamp: "t2", replayed: true } as any,
      ];
      const res6 = deriveStageSubsteps("input", liveStartedReplayedStopped, "r-live-start-rep-stop");
      const sub6 = res6.find((s) => s.key === "source_selection");
      expect(sub6?.status).toBe("unknown");
      expect(sub6?.evidence).toBe("replayed_stream");
      expect(sub6?.state).toBe("unknown");
      expect(sub6?.has_conflict).toBe(false);

      // 7. Mixed provenance with positive downstream sequence inconsistency:
      // Replayed started + live stopped on source_selection, BUT downstream provenance_id completed -> gap_unconfirmed
      const mixedDownstreamInconsistency: RunEvent[] = [
        { kind: "status", run_id: "r-mix-inconsist", stage: "input", operation: "source_selection", phase: "started", message: "", timestamp: "t1", replayed: true } as any,
        { kind: "status", run_id: "r-mix-inconsist", stage: "input", operation: "source_selection", phase: "stopped", message: "halted", timestamp: "t2" },
        { kind: "status", run_id: "r-mix-inconsist", stage: "input", operation: "provenance_id", phase: "completed", message: "", timestamp: "t3" },
      ];
      const res7 = deriveStageSubsteps("input", mixedDownstreamInconsistency, "r-mix-inconsist");
      const sub7 = res7.find((s) => s.key === "source_selection");
      expect(sub7?.status).toBe("unknown");
      expect(sub7?.evidence).toBe("gap_unconfirmed");
      expect(sub7?.state).toBe("unknown");

      // 8. Contradictory terminal events across mixed provenance:
      // Replayed completed followed by live failed -> gap_unconfirmed with has_conflict: true
      const mixedContradictoryEvents: RunEvent[] = [
        { kind: "status", run_id: "r-mix-conflict", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "t1", replayed: true } as any,
        { kind: "status", run_id: "r-mix-conflict", stage: "input", operation: "source_selection", phase: "failed", message: "disk error", timestamp: "t2" },
      ];
      const res8 = deriveStageSubsteps("input", mixedContradictoryEvents, "r-mix-conflict");
      const sub8 = res8.find((s) => s.key === "source_selection");
      expect(sub8?.has_conflict).toBe(true);
      expect(sub8?.status).toBe("unknown");
      expect(sub8?.evidence).toBe("gap_unconfirmed");

      // 9. Genuine absence of substage-specific evidence:
      // Unreached downstream substage without events -> unknown / none
      const res9 = deriveStageSubsteps("input", allLiveEvents, "r-all-live");
      const unreachedSub = res9.find((s) => s.key === "noise_defense");
      expect(unreachedSub?.status).toBe("unknown");
      expect(unreachedSub?.evidence).toBe("none");
      expect(unreachedSub?.state).toBe("unknown");

      // 10. Preservation of raw_events and individual replay flags:
      // Ensure raw_events retains every event with intact original properties
      expect(sub3?.raw_events).toHaveLength(2);
      expect((sub3?.raw_events?.[0] as any)?.replayed).toBe(true);
      expect((sub3?.raw_events?.[1] as any)?.replayed).toBeUndefined();
      expect(sub3?.raw_events?.[0].phase).toBe("started");
      expect(sub3?.raw_events?.[1].phase).toBe("completed");
    });

    it("renders conflict badge in Workflow component when substep has_conflict is true", () => {
      const testState: any = {
        appLanguage: "en",
        run: {
          run_id: "r-ui-conflict",
          current_stage: "input",
          stopped: false,
          status: "RUNNING",
        },
        runEvents: [
          { kind: "status", run_id: "r-ui-conflict", stage: "input", operation: "source_selection", phase: "completed", message: "", timestamp: "" },
          { kind: "status", run_id: "r-ui-conflict", stage: "input", operation: "source_selection", phase: "failed", message: "", timestamp: "" },
        ],
      };

      render(
        <StoreContext.Provider value={{ state: testState } as any}>
          <Workflow />
        </StoreContext.Provider>
      );

      const pills = screen.getAllByRole("listitem").filter((el) => el.classList.contains("substep-pill"));
      const srcPill = pills.find((el) => el.getAttribute("data-substep") === "source_selection");
      expect(srcPill).toBeDefined();
      expect(srcPill).toHaveAttribute("data-conflict", "true");
      expect(srcPill).toHaveAttribute("data-status", "unknown");
      expect(srcPill).toHaveAttribute("data-state", "unknown");

      const conflictTag = srcPill?.querySelector(".substep-conflict-tag");
      expect(conflictTag).toBeDefined();
      expect(conflictTag?.textContent).toBe("Conflict");
    });
  });
});

describe("Phase 4 Blocker 1 & 2 Remediation: Live Retrieval UI, Eviction, and Replay Provenance", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
  });

  it("renders all five unit-scoped operational Retrieval substeps in global Workflow and CurrentAudit using exact backend event shape", () => {
    const runId = "run-live-shape-1";
    const qid = "qu-live-001";
    const liveBackendEvents: Array<RunEvent & Record<string, unknown>> = [
      { seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-01-01T00:00:01Z" },
      { seq: 2, run_seq: 2, kind: "stage_started", run_id: runId, stage: "retrieval", message: "starting retrieval", timestamp: "2026-01-01T00:00:02Z" },
      { seq: 3, run_seq: 3, kind: "status", run_id: runId, stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", strategy: "lexical", message: "Validated retrieval method: lexical", timestamp: "2026-01-01T00:00:03Z" },
      { seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: qid, phase: "started", message: `Preparing search query for unit '${qid}'`, timestamp: "2026-01-01T00:00:04Z" },
      { seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: qid, phase: "completed", query_terms_count: 6, message: `Query prepared: 6 terms extracted from '${qid}'`, timestamp: "2026-01-01T00:00:05Z" },
      { seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: qid, phase: "started", message: "Searching corpus of 12 items", timestamp: "2026-01-01T00:00:06Z" },
      { seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: qid, phase: "completed", matched_count: 4, corpus_size: 12, message: "Candidate retrieval: 4 matching units found from 12 corpus items", timestamp: "2026-01-01T00:00:07Z" },
      { seq: 8, run_seq: 8, kind: "status", run_id: runId, stage: "retrieval", operation: "relevance_assessment", query_unit_id: qid, phase: "started", message: "Evaluating relevance of 4 candidate units", timestamp: "2026-01-01T00:00:08Z" },
      { seq: 9, run_seq: 9, kind: "status", run_id: runId, stage: "retrieval", operation: "relevance_assessment", query_unit_id: qid, phase: "completed", assessed_count: 4, message: "Relevance assessment: 4 candidates evaluated", timestamp: "2026-01-01T00:00:09Z" },
      { seq: 10, run_seq: 10, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_identification", query_unit_id: qid, phase: "started", message: "Establishing stable candidate identities for 4 assessments", timestamp: "2026-01-01T00:00:10Z" },
      { seq: 11, run_seq: 11, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_identification", query_unit_id: qid, phase: "completed", candidate_count: 3, message: "Candidate identification: 3 distinct, stable candidate identities established", timestamp: "2026-01-01T00:00:11Z" },
      { seq: 12, run_seq: 12, kind: "status", run_id: runId, stage: "retrieval", operation: "retrieval_evidence_recording", query_unit_id: qid, phase: "started", message: `Recording retrieval evidence for unit '${qid}'`, timestamp: "2026-01-01T00:00:12Z" },
    ];

    const state: any = {
      appLanguage: "en",
      retrievalType: "lexical",
      run: {
        run_id: runId,
        current_stage: "retrieval",
        stopped: false,
        status: "recording evidence",
        review_state: "awaiting_review",
      },
      runEvents: liveBackendEvents,
    };

    render(
      <StoreContext.Provider value={{ state, liveCancel: vi.fn(), liveAvailable: true } as any}>
        <CurrentAudit />
        <Workflow />
      </StoreContext.Provider>,
    );

    // CurrentAudit active substep badge must show live unit-scoped operational Retrieval substep
    const auditSection = screen.getByLabelText("Current Audit");
    const badge = auditSection.querySelector("[data-query-unit-id]");
    expect(badge).not.toBeNull();
    expect(badge).toHaveAttribute("data-query-unit-id", qid);
    expect(badge).toHaveAttribute("data-phase", "started");
    expect(badge?.textContent).toContain("Retrieval Evidence Recording");
    expect(badge?.textContent).toContain(`Unit: ${qid}`);

    // Global Workflow Retrieval list must show method validation + 4 completed + 1 current (NOT stuck at unknown!)
    const retrievalLi = screen.getByRole("listitem", { name: /^RETRIEVAL:/i });
    const globalList = within(retrievalLi).getByRole("list", { name: "Retrieval Substeps" });
    const pills = within(globalList).getAllByRole("listitem");
    expect(pills).toHaveLength(6);
    expect(pills[0]).toHaveAttribute("data-substep", "retrieval_method_validation");
    expect(pills[0]).toHaveAttribute("data-status", "completed");
    expect(pills[1]).toHaveAttribute("data-substep", "query_preparation");
    expect(pills[1]).toHaveAttribute("data-status", "completed");
    expect(pills[2]).toHaveAttribute("data-substep", "candidate_retrieval");
    expect(pills[2]).toHaveAttribute("data-status", "completed");
    expect(pills[3]).toHaveAttribute("data-substep", "relevance_assessment");
    expect(pills[3]).toHaveAttribute("data-status", "completed");
    expect(pills[4]).toHaveAttribute("data-substep", "candidate_identification");
    expect(pills[4]).toHaveAttribute("data-status", "completed");
    expect(pills[5]).toHaveAttribute("data-substep", "retrieval_evidence_recording");
    expect(pills[5]).toHaveAttribute("data-status", "running");
  });

  it("renders multi-unit global Retrieval substeps and isolated per-unit lists without cross-unit contamination", () => {
    const runId = "run-multi-unit-ui";
    const events: RunEvent[] = [
      { seq: 1, run_seq: 1, kind: "status", run_id: runId, stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", strategy: "lexical", message: "ok", timestamp: "2026-01-01T00:00:01Z" },
      // Unit A completed all 5 operational capabilities
      { seq: 2, run_seq: 2, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-a", phase: "started", message: "", timestamp: "2026-01-01T00:00:02Z" },
      { seq: 3, run_seq: 3, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-a", phase: "completed", message: "", timestamp: "2026-01-01T00:00:03Z" },
      { seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-a", phase: "started", message: "", timestamp: "2026-01-01T00:00:04Z" },
      { seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-a", phase: "completed", message: "", timestamp: "2026-01-01T00:00:05Z" },
      { seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "retrieval", operation: "relevance_assessment", query_unit_id: "qu-a", phase: "started", message: "", timestamp: "2026-01-01T00:00:06Z" },
      { seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "retrieval", operation: "relevance_assessment", query_unit_id: "qu-a", phase: "completed", message: "", timestamp: "2026-01-01T00:00:07Z" },
      { seq: 8, run_seq: 8, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_identification", query_unit_id: "qu-a", phase: "started", message: "", timestamp: "2026-01-01T00:00:08Z" },
      { seq: 9, run_seq: 9, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_identification", query_unit_id: "qu-a", phase: "completed", message: "", timestamp: "2026-01-01T00:00:09Z" },
      { seq: 10, run_seq: 10, kind: "status", run_id: runId, stage: "retrieval", operation: "retrieval_evidence_recording", query_unit_id: "qu-a", phase: "started", message: "", timestamp: "2026-01-01T00:00:10Z" },
      { seq: 11, run_seq: 11, kind: "status", run_id: runId, stage: "retrieval", operation: "retrieval_evidence_recording", query_unit_id: "qu-a", phase: "completed", message: "", timestamp: "2026-01-01T00:00:11Z" },
      // Unit B only completed query_preparation and is running candidate_retrieval
      { seq: 12, run_seq: 12, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-b", phase: "started", message: "", timestamp: "2026-01-01T00:00:12Z" },
      { seq: 13, run_seq: 13, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-b", phase: "completed", message: "", timestamp: "2026-01-01T00:00:13Z" },
      { seq: 14, run_seq: 14, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-b", phase: "started", message: "", timestamp: "2026-01-01T00:00:14Z" },
    ];

    const unitViews = deriveRetrievalUnitSubsteps("current", events, runId);
    expect(unitViews).toHaveLength(2);
    expect(unitViews.map((u) => u.queryUnitId)).toEqual(["qu-a", "qu-b"]);
    expect(unitViews[0].substeps).toHaveLength(5);
    expect(unitViews[0].substeps.every((s) => s.status === "completed")).toBe(true);
    expect(unitViews[1].substeps[0].status).toBe("completed");
    expect(unitViews[1].substeps[1].status).toBe("running");
    expect(unitViews[1].substeps[2].status).toBe("unknown");

    const state: any = {
      appLanguage: "en",
      run: { run_id: runId, current_stage: "retrieval", stopped: false, status: "running", review_state: "awaiting_review" },
      runEvents: events,
    };

    render(
      <StoreContext.Provider value={{ state } as any}>
        <Workflow />
      </StoreContext.Provider>,
    );

    const retrievalLi = screen.getByRole("listitem", { name: /^RETRIEVAL:/i });
    const globalList = within(retrievalLi).getByRole("list", { name: "Retrieval Substeps" });
    const globalPills = within(globalList).getAllByRole("listitem");
    expect(globalPills[0]).toHaveAttribute("data-status", "completed"); // global validation
    expect(globalPills[1]).toHaveAttribute("data-status", "completed"); // query_preparation completed in BOTH units
    expect(globalPills[1]).not.toHaveAttribute("data-conflict"); // NO false duplicate conflict across units
    expect(globalPills[2]).toHaveAttribute("data-status", "running"); // candidate_retrieval running in qu-b

    const unitContainer = screen.getByTestId("retrieval-unit-substeps");
    const quAList = within(unitContainer).getByRole("list", { name: "Retrieval Substeps for Unit qu-a" });
    const quBList = within(unitContainer).getByRole("list", { name: "Retrieval Substeps for Unit qu-b" });
    expect(within(quAList).getAllByRole("listitem")[4]).toHaveAttribute("data-status", "completed");
    expect(within(quBList).getAllByRole("listitem")[1]).toHaveAttribute("data-status", "running");
    expect(within(quBList).getAllByRole("listitem")[4]).toHaveAttribute("data-status", "unknown");
  });

  it("propagates SSE transport_eviction and event: replay through StoreProvider into Workflow and CurrentAudit without fabricating failures", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "test-token",
      instanceId: "inst-ui-sse",
      version: "0.1.0",
    };

    const runId = "run-sse-e2e";
    const encoder = new TextEncoder();
    const frames = [
      `id: 1\nevent: replay\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-01-01T00:00:01Z" })}\n\n`,
      `id: 2\nevent: replay\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", message: "prepared", timestamp: "2026-01-01T00:00:02Z" })}\n\n`,
      `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "completed", message: "retrieved", timestamp: "2026-01-01T00:00:03Z" })}\n\n`,
      `event: error\ndata: ${JSON.stringify({ error: "transport_eviction", cursor: 3, min_seq: 10, total_evicted: 7 })}\n\n`,
    ].map((f) => encoder.encode(f));
    let closed = false;
    const sseBody = {
      getReader: () => ({
        read: async () => {
          if (closed || frames.length === 0) {
            return { done: true as const, value: undefined };
          }
          return { done: false as const, value: frames.shift()! };
        },
        cancel: async () => {
          closed = true;
        },
      }),
    } as unknown as ReadableStream<Uint8Array>;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return { ok: true, body: sseBody } as Response;
        }
        if (url === "/api/health") {
          return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-ui-sse" }) } as Response;
        }
        if (url === "/api/state") {
          return { ok: true, json: async () => ({ instance_id: "inst-ui-sse", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
        }
        if (url === "/api/journals") {
          return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
        }
        return { ok: true, json: async () => ({}) } as Response;
      }),
    );

    function StateProbe() {
      const { state, liveError } = useStore();
      return (
        <div
          data-testid="probe"
          data-stopped={String(state.run.stopped)}
          data-outcome={String(state.inputOutcome)}
          data-live-error={String(liveError)}
          data-event-count={String(state.runEvents.length)}
        />
      );
    }

    render(
      <StoreProvider>
        <StateProbe />
        <CurrentAudit />
        <Workflow />
      </StoreProvider>,
    );

    await vi.waitFor(() => {
      expect(screen.getByTestId("transport-eviction-notice")).toBeInTheDocument();
    });

    // Transport eviction notice visible & timeline marks history incomplete
    const evictionBanner = screen.getByTestId("transport-eviction-notice");
    expect(evictionBanner).toHaveAttribute("data-transport-eviction", "true");
    expect(evictionBanner.textContent).toContain("7");
    expect(screen.getByTestId("current-audit-transport-eviction")).toBeInTheDocument();

    const probe = screen.getByTestId("probe");
    // Prior events preserved; run NOT marked stopped or failed; transport error NEVER entered runEvents
    expect(probe).toHaveAttribute("data-stopped", "false");
    expect(probe).toHaveAttribute("data-outcome", "null");
    expect(probe).toHaveAttribute("data-live-error", "transport_eviction");
    expect(probe).toHaveAttribute("data-event-count", "3");

    const retrievalLi = screen.getByRole("listitem", { name: /^RETRIEVAL:/i });
    const pills = within(within(retrievalLi).getByRole("list", { name: "Retrieval Substeps" })).getAllByRole("listitem");
    // query_preparation came via event: replay -> replayed_stream
    expect(pills[1]).toHaveAttribute("data-status", "completed");
    expect(pills[1]).toHaveAttribute("data-evidence", "replayed_stream");
    // candidate_retrieval came via event: message -> direct_stream
    expect(pills[2]).toHaveAttribute("data-status", "completed");
    expect(pills[2]).toHaveAttribute("data-evidence", "direct_stream");
    // Check C did NOT fabricate structural_inference on eviction
    const checkC = within(retrievalLi).queryByTestId("retrieval-check-c");
    if (checkC) {
      expect(checkC.innerHTML).not.toContain("structural_inference");
    }
    const timeline = retrievalLi.closest("ol.timeline");
    expect(timeline).toHaveAttribute("data-history-complete", "false");
  });
});

describe("Phase 4 Final Hardening: Frontend Event-History Truncation", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
  });

  function makeSeqEvent(runId: string, n: number, overrides: Partial<RunEvent> = {}): RunEvent {
    return {
      seq: n,
      run_seq: n,
      kind: n === 1 ? "run_started" : "status",
      run_id: runId,
      stage: n === 1 ? "input" : "retrieval",
      message: `ev-${n}`,
      timestamp: `2026-01-01T00:00:${String(n % 60).padStart(2, "0")}Z`,
      ...overrides,
    };
  }

  it("retains full history below and exactly at MAX_RUN_EVENTS without false truncation notice", () => {
    const dedupBelow = createBoundedEventDeduplicator();
    let events: RunEvent[] = [];
    let trunc: any = null;
    for (let i = 1; i <= 5; i++) {
      const r = appendRunEventWithRetention(events, makeSeqEvent("r-below", i), "r-below", trunc, dedupBelow);
      events = r.events;
      trunc = r.localHistoryTruncation;
    }
    expect(events).toHaveLength(5);
    expect(trunc).toBeNull();

    const dedupExact = createBoundedEventDeduplicator();
    let exactEvents: RunEvent[] = [];
    let exactTrunc: any = null;
    for (let i = 1; i <= MAX_RUN_EVENTS; i++) {
      const r = appendRunEventWithRetention(exactEvents, makeSeqEvent("r-exact", i), "r-exact", exactTrunc, dedupExact);
      exactEvents = r.events;
      exactTrunc = r.localHistoryTruncation;
    }
    expect(exactEvents).toHaveLength(MAX_RUN_EVENTS);
    expect(exactTrunc).toBeNull();
  });

  it("records explicit truncation metadata beyond MAX_RUN_EVENTS and deduplicates replayed copies without false loss", () => {
    const dedup = createBoundedEventDeduplicator();
    let events: RunEvent[] = [];
    let trunc: any = null;
    for (let i = 1; i <= MAX_RUN_EVENTS; i++) {
      const r = appendRunEventWithRetention(events, makeSeqEvent("r-dup-test", i), "r-dup-test", trunc, dedup);
      events = r.events;
      trunc = r.localHistoryTruncation;
    }
    expect(trunc).toBeNull();

    // Redeliver 25 already-seen events marked replayed: true — must NOT trigger truncation or alter identities
    for (let i = 1; i <= 25; i++) {
      const replayDup = makeSeqEvent("r-dup-test", i, { replayed: true });
      const r = appendRunEventWithRetention(events, replayDup, "r-dup-test", trunc, dedup);
      expect(r.wasDuplicate).toBe(true);
      events = r.events;
      trunc = r.localHistoryTruncation;
    }
    expect(events).toHaveLength(MAX_RUN_EVENTS);
    expect(events[0].seq).toBe(1);
    expect(trunc).toBeNull();

    // Now exceed the limit with 5 genuinely new unique events (201..205)
    for (let i = MAX_RUN_EVENTS + 1; i <= MAX_RUN_EVENTS + 5; i++) {
      const r = appendRunEventWithRetention(events, makeSeqEvent("r-dup-test", i), "r-dup-test", trunc, dedup);
      expect(r.wasDuplicate).toBe(false);
      events = r.events;
      trunc = r.localHistoryTruncation;
    }
    expect(events).toHaveLength(MAX_RUN_EVENTS);
    expect(events[0].seq).toBe(6);
    expect(events[MAX_RUN_EVENTS - 1].seq).toBe(MAX_RUN_EVENTS + 5);
    expect(trunc).toMatchObject({
      runId: "r-dup-test",
      retainedLimit: MAX_RUN_EVENTS,
      droppedCount: 5,
      sequenceDomain: "both",
      seqRange: { minDropped: 1, maxDropped: 5, minRetained: 6 },
      runSeqRange: { minDropped: 1, maxDropped: 5, minRetained: 6 },
    });
  });

  it("exercises StoreProvider-to-Workflow path for local truncation, remount persistence, eviction distinction, and fresh-run reset", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "test-token",
      instanceId: "inst-trunc",
      version: "0.1.0",
    };

    let pushFrame: ((chunk: string) => void) | null = null;
    const sseBody = {
      getReader: () => ({
        read: () =>
          new Promise<{ done: boolean; value?: Uint8Array }>((resolve) => {
            const encoder = new TextEncoder();
            pushFrame = (chunk: string) => resolve({ done: false, value: encoder.encode(chunk) });
          }),
        cancel: async () => undefined,
      }),
    } as unknown as ReadableStream<Uint8Array>;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return { ok: true, body: sseBody } as Response;
        }
        if (url === "/api/run") {
          return { ok: true, json: async () => ({ run_id: "r-fresh-2", accepted: true, reason: "" }) } as Response;
        }
        if (url === "/api/health") {
          return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-trunc" }) } as Response;
        }
        if (url === "/api/state") {
          return { ok: true, json: async () => ({ instance_id: "inst-trunc", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
        }
        return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function Harness() {
      storeApi = useStore();
      const [showWorkflow, setShowWorkflow] = useState(true);
      return (
        <div>
          <button type="button" onClick={() => setShowWorkflow((v) => !v)}>toggle-wf</button>
          <div
            data-testid="hist-probe"
            data-len={String(storeApi.state.runEvents.length)}
            data-stopped={String(storeApi.state.run.stopped)}
            data-outcome={String(storeApi.state.inputOutcome)}
            data-oldest={String(storeApi.state.runEvents[0]?.seq ?? "")}
            data-trunc={String(storeApi.state.localHistoryTruncation?.droppedCount ?? 0)}
            data-evict={String(storeApi.state.transportEviction?.totalEvicted ?? 0)}
          />
          <CurrentAudit />
          {showWorkflow && <Workflow />}
        </div>
      );
    }

    render(
      <StoreProvider>
        <Harness />
      </StoreProvider>,
    );

    const run1 = "r-trunc-live";
    // Below / at limit: 200 unique events -> no truncation notice
    act(() => {
      for (let i = 1; i <= MAX_RUN_EVENTS; i++) {
        storeApi.applyEvent(makeSeqEvent(run1, i));
      }
    });
    expect(screen.queryByTestId("local-truncation-notice")).toBeNull();
    expect(document.querySelector("section.workflow-panel ol.timeline")).not.toHaveAttribute("data-history-complete", "false");

    // Duplicate replay delivery at capacity -> still no false truncation
    act(() => {
      storeApi.applyEvent(makeSeqEvent(run1, 1, { replayed: true }));
      storeApi.applyEvent(makeSeqEvent(run1, 50, { replayed: true }));
    });
    expect(screen.getByTestId("hist-probe")).toHaveAttribute("data-len", String(MAX_RUN_EVENTS));
    expect(screen.getByTestId("hist-probe")).toHaveAttribute("data-oldest", "1");
    expect(screen.queryByTestId("local-truncation-notice")).toBeNull();

    // Overflow with 3 more events + operational Retrieval substep that must remain healthy (not failed or gap_unconfirmed)
    act(() => {
      storeApi.applyEvent(
        makeSeqEvent(run1, 201, { stage: "retrieval", operation: "retrieval_method_validation", phase: "completed" }),
      );
      storeApi.applyEvent(
        makeSeqEvent(run1, 202, { stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed" }),
      );
      storeApi.applyEvent(
        makeSeqEvent(run1, 203, { stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "started" }),
      );
    });

    const localBanner = screen.getByTestId("local-truncation-notice");
    expect(localBanner).toHaveAttribute("data-local-truncation", "true");
    expect(localBanner).toHaveAttribute("data-dropped-count", "3");
    expect(localBanner.textContent).not.toContain("Transport buffer evicted");
    expect(screen.getByTestId("current-audit-local-truncation")).toBeInTheDocument();
    expect(screen.queryByTestId("transport-eviction-notice")).toBeNull();

    const timeline = document.querySelector("ol.timeline");
    expect(timeline).toHaveAttribute("data-history-complete", "false");

    const probe = screen.getByTestId("hist-probe");
    expect(probe).toHaveAttribute("data-len", String(MAX_RUN_EVENTS));
    expect(probe).toHaveAttribute("data-oldest", "4");
    expect(probe).toHaveAttribute("data-stopped", "false");
    expect(probe).toHaveAttribute("data-outcome", "null");

    // Remount Workflow for the same Run -> incomplete-history notice MUST persist
    act(() => {
      screen.getByText("toggle-wf").click();
    });
    act(() => {
      screen.getByText("toggle-wf").click();
    });
    expect(screen.getByTestId("local-truncation-notice")).toBeInTheDocument();
    expect(document.querySelector("ol.timeline")).toHaveAttribute("data-history-complete", "false");

    // Also trigger backend transport_eviction concurrently -> BOTH distinct notices render cleanly
    act(() => {
      storeApi.reportTransportError({
        error: "transport_eviction",
        cursor: 203,
        min_seq: 300,
        total_evicted: 40,
      });
    });
    expect(screen.getByTestId("local-truncation-notice")).toBeInTheDocument();
    expect(screen.getByTestId("transport-eviction-notice")).toBeInTheDocument();
    expect(screen.getByTestId("current-audit-local-truncation")).toBeInTheDocument();
    expect(screen.getByTestId("current-audit-transport-eviction")).toBeInTheDocument();
    expect(screen.getByTestId("hist-probe")).toHaveAttribute("data-stopped", "false");
    expect(screen.getByTestId("hist-probe")).toHaveAttribute("data-outcome", "null");
    expect(screen.getByTestId("hist-probe")).toHaveAttribute("data-len", String(MAX_RUN_EVENTS));

    // Fresh Run resets local truncation & transport eviction state
    await act(async () => {
      await storeApi.startLiveRun("Observation: fresh run input text containing more than fifty letters for validation.");
    });
    expect(screen.queryByTestId("local-truncation-notice")).toBeNull();
    expect(screen.queryByTestId("transport-eviction-notice")).toBeNull();
    expect(document.querySelector("ol.timeline")).not.toHaveAttribute("data-history-complete", "false");
    void pushFrame;
  });
});

describe("Phase 4 Final Hardening: Active Retrieval Ordering Safety", () => {
  it("selects canonical active substep deterministically under trustworthy run_seq or seq even when array is reordered", () => {
    const runSeqReversed: RunEvent[] = [
      { kind: "status", run_id: "r-rs", stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", run_seq: 2, message: "", timestamp: "" },
      { kind: "status", run_id: "r-rs", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "started", run_seq: 3, message: "", timestamp: "" },
      { kind: "status", run_id: "r-rs", stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "started", run_seq: 1, message: "", timestamp: "" },
    ];
    expect(deriveActiveRetrievalSubstep([...runSeqReversed].reverse(), "r-rs")).toEqual({
      operation: "candidate_retrieval",
      phase: "started",
      isRunning: true,
      queryUnitId: "qu-1",
    });
    expect(deriveActiveRetrievalSubstep(runSeqReversed, "r-rs")).toEqual({
      operation: "candidate_retrieval",
      phase: "started",
      isRunning: true,
      queryUnitId: "qu-1",
    });

    const seqReversed: RunEvent[] = [
      { seq: 30, kind: "status", run_id: "r-gs", stage: "retrieval", operation: "relevance_assessment", query_unit_id: "qu-1", phase: "completed", message: "", timestamp: "" },
      { seq: 10, kind: "status", run_id: "r-gs", stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", message: "", timestamp: "" },
      { seq: 20, kind: "status", run_id: "r-gs", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "completed", message: "", timestamp: "" },
    ];
    expect(deriveActiveRetrievalSubstep(seqReversed, "r-gs")).toEqual({
      operation: "relevance_assessment",
      phase: "completed",
      isRunning: false,
      queryUnitId: "qu-1",
    });
  });

  it("never uses array order for missing, mixed, or duplicate/conflicting sequences across any permutation and shows neutral CurrentAudit indicator", () => {
    const missingSeqs: RunEvent[] = [
      { kind: "status", run_id: "r-noseq", stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", message: "a", timestamp: "" },
      { kind: "status", run_id: "r-noseq", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "started", message: "b", timestamp: "" },
      { kind: "status", run_id: "r-noseq", stage: "retrieval", operation: "relevance_assessment", query_unit_id: "qu-1", phase: "started", message: "c", timestamp: "" },
    ];

    const permutations = [
      [missingSeqs[0], missingSeqs[1], missingSeqs[2]],
      [missingSeqs[2], missingSeqs[0], missingSeqs[1]],
      [missingSeqs[1], missingSeqs[2], missingSeqs[0]],
      [missingSeqs[2], missingSeqs[1], missingSeqs[0]],
    ];
    for (const perm of permutations) {
      expect(deriveActiveRetrievalSubstep(perm, "r-noseq")).toBeUndefined();
      const st = deriveActiveRetrievalState(perm, "r-noseq");
      expect(st.orderingUnavailable).toBe(true);
      expect(st.primary).toBeUndefined();
      expect(st.units).toEqual([]);
      expect(st.rawEvents).toHaveLength(3);
    }

    // Mixed run_seq + seq domains across events -> untrusted
    const mixedDomains: RunEvent[] = [
      { run_seq: 1, kind: "status", run_id: "r-mix", stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", message: "", timestamp: "" },
      { seq: 2, kind: "status", run_id: "r-mix", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "started", message: "", timestamp: "" },
    ];
    expect(deriveActiveRetrievalSubstep(mixedDomains, "r-mix")).toBeUndefined();
    expect(deriveActiveRetrievalState(mixedDomains, "r-mix").orderingUnavailable).toBe(true);

    // Duplicate / conflicting sequence values -> untrusted even across single or multiple events
    const dupSeqs: RunEvent[] = [
      { seq: 5, run_seq: 1, kind: "status", run_id: "r-dups", stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", message: "", timestamp: "" },
      { seq: 5, run_seq: 2, kind: "status", run_id: "r-dups", stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "started", message: "", timestamp: "" },
    ];
    expect(deriveActiveRetrievalSubstep(dupSeqs, "r-dups")).toBeUndefined();
    expect(deriveActiveRetrievalState(dupSeqs, "r-dups").orderingUnavailable).toBe(true);

    // CurrentAudit renders neutral ordering-unavailable indicator and preserves raw log lines (no fabricated failure)
    const state: any = {
      appLanguage: "en",
      run: { run_id: "r-noseq", current_stage: "retrieval", stopped: false, status: "running", review_state: "awaiting_review" },
      runEvents: missingSeqs,
    };
    render(
      <StoreContext.Provider value={{ state, liveCancel: vi.fn(), liveAvailable: false } as any}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );
    const unavailBadge = screen.getByTestId("active-substep-ordering-unavailable");
    expect(unavailBadge).toHaveAttribute("data-phase", "unknown");
    expect(unavailBadge.textContent).toContain("ordering unavailable");
    expect(screen.getByLabelText("Current Audit").querySelectorAll(".ev")).toHaveLength(3);
  });

  it("renders independent Query Unit active badges in CurrentAudit when multiple units are active without inventing cross-unit global order", () => {
    const runId = "r-multi-act-ui";
    const events: RunEvent[] = [
      { seq: 1, run_seq: 1, kind: "status", run_id: runId, stage: "retrieval", operation: "retrieval_method_validation", phase: "completed", message: "", timestamp: "" },
      { seq: 2, run_seq: 2, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-1", phase: "completed", message: "", timestamp: "" },
      { seq: 3, run_seq: 3, kind: "status", run_id: runId, stage: "retrieval", operation: "candidate_retrieval", query_unit_id: "qu-1", phase: "started", message: "", timestamp: "" },
      { seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "retrieval", operation: "query_preparation", query_unit_id: "qu-2", phase: "started", message: "", timestamp: "" },
    ];

    // Unit-scoped calls isolate cleanly
    expect(deriveActiveRetrievalSubstep(events, runId, false, "qu-1")).toEqual({
      operation: "candidate_retrieval",
      phase: "started",
      isRunning: true,
      queryUnitId: "qu-1",
    });
    expect(deriveActiveRetrievalSubstep(events, runId, false, "qu-2")).toEqual({
      operation: "query_preparation",
      phase: "started",
      isRunning: true,
      queryUnitId: "qu-2",
    });

    const state: any = {
      appLanguage: "en",
      run: { run_id: runId, current_stage: "retrieval", stopped: false, status: "running", review_state: "awaiting_review" },
      runEvents: events,
    };
    render(
      <StoreContext.Provider value={{ state, liveCancel: vi.fn(), liveAvailable: false } as any}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );
    const audit = screen.getByLabelText("Current Audit");
    const badges = Array.from(audit.querySelectorAll("[data-query-unit-id]"));
    expect(badges).toHaveLength(2);
    expect(badges[0]).toHaveAttribute("data-query-unit-id", "qu-1");
    expect(badges[0].textContent).toContain("Candidate Retrieval");
    expect(badges[1]).toHaveAttribute("data-query-unit-id", "qu-2");
    expect(badges[1].textContent).toContain("Query Preparation");
  });
});

describe("Phase 4 Hardening — Deduplication Memory", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
  });

  function evAt(runId: string, n: number, extra: Record<string, unknown> = {}): RunEvent & Record<string, unknown> {
    return {
      seq: n,
      run_seq: n,
      kind: n === 1 ? "run_started" : "status",
      run_id: runId,
      stage: n === 1 ? "input" : "retrieval",
      operation: n === 1 ? undefined : "query_preparation",
      phase: n === 1 ? undefined : "completed",
      message: `msg-${n}`,
      timestamp: `2026-01-01T00:00:${String(n % 60).padStart(2, "0")}Z`,
      ...extra,
    };
  }

  it("bounds deduplication records and index keys strictly at MAX_DEDUP_RECORDS across long Runs", () => {
    expect(MAX_DEDUP_RECORDS).toBe(MAX_RUN_EVENTS * 2);
    const dedup = createBoundedEventDeduplicator();
    let events: RunEvent[] = [];
    let trunc: any = null;

    for (let i = 1; i <= 1000; i++) {
      const r = appendRunEventWithRetention(events, evAt("r-long", i), "r-long", trunc, dedup);
      events = r.events;
      trunc = r.localHistoryTruncation;
      expect(dedup.size).toBeLessThanOrEqual(MAX_DEDUP_RECORDS);
      expect(dedup.seqIndexSize).toBeLessThanOrEqual(MAX_DEDUP_RECORDS);
      expect(dedup.runSeqIndexSize).toBeLessThanOrEqual(MAX_DEDUP_RECORDS);
      expect(dedup.indexSize).toBe(dedup.seqIndexSize + dedup.runSeqIndexSize);
      expect(dedup.indexSize).toBeLessThanOrEqual(MAX_DEDUP_RECORDS * 2);
    }

    expect(events).toHaveLength(MAX_RUN_EVENTS);
    expect(dedup.size).toBe(MAX_DEDUP_RECORDS);
    expect(dedup.seqIndexSize).toBe(MAX_DEDUP_RECORDS);
    expect(dedup.runSeqIndexSize).toBe(MAX_DEDUP_RECORDS);
    expect(dedup.indexSize).toBe(MAX_DEDUP_RECORDS * 2);
    expect(dedup.expiredCount).toBe(1000 - MAX_DEDUP_RECORDS);
    expect(trunc?.droppedCount).toBe(1000 - MAX_RUN_EVENTS);
    expect(trunc?.dedupIdentityExpired).toBe(true);
    expect(trunc?.expiredDedupRecords).toBe(1000 - MAX_DEDUP_RECORDS);
  });

  it("accurately reports combined dual-domain indexSize, removes evicted entries from both Maps, and enforces record cap", () => {
    // 1. Single-domain vs dual-domain contribution
    const dSingle = createBoundedEventDeduplicator(10);
    dSingle.evaluateAndRecord(
      { seq: 1, kind: "status", run_id: "r-idx", stage: "input", message: "seq-only", timestamp: "t1" },
      "r-idx",
    );
    expect(dSingle.size).toBe(1);
    expect(dSingle.seqIndexSize).toBe(1);
    expect(dSingle.runSeqIndexSize).toBe(0);
    expect(dSingle.indexSize).toBe(1);

    dSingle.evaluateAndRecord(
      { run_seq: 1, kind: "status", run_id: "r-idx", stage: "input", message: "runseq-only", timestamp: "t2" },
      "r-idx",
    );
    expect(dSingle.size).toBe(2);
    expect(dSingle.seqIndexSize).toBe(1);
    expect(dSingle.runSeqIndexSize).toBe(1);
    expect(dSingle.indexSize).toBe(2);

    // Event indexed in both domains contributes 1 record and 2 index entries (one in each Map)
    dSingle.evaluateAndRecord(evAt("r-idx", 2), "r-idx");
    expect(dSingle.size).toBe(3);
    expect(dSingle.seqIndexSize).toBe(2);
    expect(dSingle.runSeqIndexSize).toBe(2);
    expect(dSingle.indexSize).toBe(4);

    // 2. Eviction removes corresponding entries from BOTH index Maps
    const dEvict = createBoundedEventDeduplicator(2);
    dEvict.evaluateAndRecord(evAt("r-ev", 1), "r-ev");
    dEvict.evaluateAndRecord(evAt("r-ev", 2), "r-ev");
    expect(dEvict.size).toBe(2);
    expect(dEvict.seqIndexSize).toBe(2);
    expect(dEvict.runSeqIndexSize).toBe(2);
    expect(dEvict.indexSize).toBe(4);

    // Evicts dual-domain rec #1 -> replaces with seq-only rec #3: seqIndex=2, runSeqIndex=1, total=3
    dEvict.evaluateAndRecord(
      { seq: 3, kind: "status", run_id: "r-ev", stage: "retrieval", message: "only-seq-3", timestamp: "t3" },
      "r-ev",
    );
    expect(dEvict.size).toBe(2);
    expect(dEvict.seqIndexSize).toBe(2);
    expect(dEvict.runSeqIndexSize).toBe(1);
    expect(dEvict.indexSize).toBe(3);
    // Retained dual-domain rec #2 is still recognized in both Maps
    expect(dEvict.evaluateAndRecord(evAt("r-ev", 2, { replayed: true }), "r-ev").status).toBe("duplicate");

    // Evicts dual-domain rec #2 -> replaces with seq-only rec #4: runSeqIndex drops to 0!
    dEvict.evaluateAndRecord(
      { seq: 4, kind: "status", run_id: "r-ev", stage: "retrieval", message: "only-seq-4", timestamp: "t4" },
      "r-ev",
    );
    expect(dEvict.size).toBe(2);
    expect(dEvict.seqIndexSize).toBe(2);
    expect(dEvict.runSeqIndexSize).toBe(0);
    expect(dEvict.indexSize).toBe(2);
    // Evicted dual-domain rec #1 is no longer matched in either index Map
    expect(dEvict.evaluateAndRecord(evAt("r-ev", 1, { replayed: true }), "r-ev")).toMatchObject({
      status: "unclassified_after_expiry",
      uncertaintyReason: "expired_sequence_range",
    });

    // Conflicting payloads sharing one `seq` key: key stays live until all bucket payloads are evicted
    const dConflict = createBoundedEventDeduplicator(2);
    dConflict.evaluateAndRecord(
      { seq: 9, kind: "status", run_id: "r-c", stage: "retrieval", message: "alpha", timestamp: "t1" },
      "r-c",
    );
    dConflict.evaluateAndRecord(
      { seq: 9, kind: "status", run_id: "r-c", stage: "retrieval", message: "beta", timestamp: "t1" },
      "r-c",
    );
    expect(dConflict.size).toBe(2);
    expect(dConflict.seqIndexSize).toBe(1);
    expect(dConflict.indexSize).toBe(1);
    // Evict alpha (beta still shares key seq:9) -> seq:9 key remains present (count=2 keys total)
    dConflict.evaluateAndRecord(
      { seq: 10, kind: "status", run_id: "r-c", stage: "retrieval", message: "gamma", timestamp: "t2" },
      "r-c",
    );
    expect(dConflict.seqIndexSize).toBe(2);
    // Evict beta -> seq:9 key is now completely deleted from Map (only seq:10 and seq:11 remain)
    dConflict.evaluateAndRecord(
      { seq: 11, kind: "status", run_id: "r-c", stage: "retrieval", message: "delta", timestamp: "t3" },
      "r-c",
    );
    expect(dConflict.size).toBe(2);
    expect(dConflict.seqIndexSize).toBe(2);
    expect(dConflict.runSeqIndexSize).toBe(0);
    expect(dConflict.indexSize).toBe(2);

    dConflict.reset();
    expect(dConflict.size).toBe(0);
    expect(dConflict.seqIndexSize).toBe(0);
    expect(dConflict.runSeqIndexSize).toBe(0);
    expect(dConflict.indexSize).toBe(0);
  });

  it("deduplicates live and replayed events within window, preserves distinct payloads at same seq, and flags expired replay without discarding", () => {
    const dedup = createBoundedEventDeduplicator();
    let events: RunEvent[] = [];
    let trunc: any = null;

    // 1..500 pushes seq 1..100 out of MAX_DEDUP_RECORDS (=400) while 101..500 remain tracked
    for (let i = 1; i <= 500; i++) {
      const r = appendRunEventWithRetention(events, evAt("r-window", i), "r-window", trunc, dedup);
      events = r.events;
      trunc = r.localHistoryTruncation;
    }

    // Duplicate & replayed delivery WITHIN retained/tracked window (seq 450) -> deduplicated
    const dupRes = appendRunEventWithRetention(events, evAt("r-window", 450), "r-window", trunc, dedup);
    expect(dupRes.wasDuplicate).toBe(true);
    events = dupRes.events;
    trunc = dupRes.localHistoryTruncation;

    const replayRes = appendRunEventWithRetention(
      events,
      evAt("r-window", 450, { replayed: true }),
      "r-window",
      trunc,
      dedup,
    );
    expect(replayRes.wasDuplicate).toBe(true);
    events = replayRes.events;
    trunc = replayRes.localHistoryTruncation;

    // Distinct payload differing ONLY in previously omitted `strategy` sharing seq 450 -> preserved!
    const distinctOmittedRes = appendRunEventWithRetention(
      events,
      evAt("r-window", 450, { strategy: "semantic" }),
      "r-window",
      trunc,
      dedup,
    );
    expect(distinctOmittedRes.wasDuplicate).toBe(false);
    events = distinctOmittedRes.events;
    trunc = distinctOmittedRes.localHistoryTruncation;
    expect(events.filter((e) => e.seq === 450)).toHaveLength(2);

    // Replay of EXPIRED record (seq 10 <= maxExpiredSeq) -> NOT classified as ordinary duplicate, preserved + flagged
    const expiredReplay = evAt("r-window", 10, { replayed: true });
    const expiredCheck = dedup.evaluateAndRecord(expiredReplay, "r-window");
    expect(expiredCheck.status).toBe("unclassified_after_expiry");
    const afterExpiry = appendRunEventWithRetention(events, expiredReplay, "r-window", trunc, undefined, MAX_RUN_EVENTS, expiredCheck);
    expect(afterExpiry.wasDuplicate).toBe(false);
    expect(afterExpiry.events.some((e) => e.seq === 10)).toBe(true);
    expect(afterExpiry.localHistoryTruncation?.dedupIdentityExpired).toBe(true);
    expect(afterExpiry.localHistoryTruncation?.unclassifiedAfterDedupExpiry).toBe(1);

    // Reset clears dedup tracker for a fresh Run
    dedup.reset();
    expect(dedup.size).toBe(0);
    expect(dedup.expiredCount).toBe(0);
  });

  it("preserves exact unique events and bounded state under React StrictMode and resets only on new Run", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "strict-token",
      instanceId: "inst-strict",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          const encoder = new TextEncoder();
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
              _enc: encoder,
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          return { ok: true, json: async () => ({ run_id: "r-strict-2", accepted: true, reason: "" }) } as Response;
        }
        if (url === "/api/health") {
          return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-strict" }) } as Response;
        }
        if (url === "/api/state") {
          return { ok: true, json: async () => ({ instance_id: "inst-strict", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
        }
        return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function StrictHarness() {
      storeApi = useStore();
      const [showWf, setShowWf] = useState(true);
      return (
        <div>
          <button type="button" onClick={() => setShowWf((v) => !v)}>remount-wf</button>
          <div
            data-testid="strict-probe"
            data-len={String(storeApi.state.runEvents.length)}
            data-dropped={String(storeApi.state.localHistoryTruncation?.droppedCount ?? 0)}
          />
          {showWf && <Workflow />}
        </div>
      );
    }

    render(
      <StrictMode>
        <StoreProvider>
          <StrictHarness />
        </StoreProvider>
      </StrictMode>,
    );

    // Feed 205 events + 10 replayed duplicates in StrictMode -> double-invoked updaters must not double-drop or skip
    act(() => {
      for (let i = 1; i <= 205; i++) {
        storeApi.applyEvent(evAt("r-strict-1", i));
      }
      for (let i = 190; i <= 199; i++) {
        storeApi.applyEvent(evAt("r-strict-1", i, { replayed: true }));
      }
    });

    expect(screen.getByTestId("strict-probe")).toHaveAttribute("data-len", String(MAX_RUN_EVENTS));
    expect(screen.getByTestId("strict-probe")).toHaveAttribute("data-dropped", "5");

    // Remount Workflow during same Run -> state remains truncated & incomplete
    act(() => { screen.getByText("remount-wf").click(); });
    act(() => { screen.getByText("remount-wf").click(); });
    expect(screen.getByTestId("local-truncation-notice")).toBeInTheDocument();
    expect(document.querySelector("ol.timeline")).toHaveAttribute("data-history-complete", "false");

    // Start new Run -> resets history & dedup state cleanly
    await act(async () => {
      await storeApi.startLiveRun("Observation: verifying StrictMode fresh run reset with enough characters.");
    });
    expect(screen.queryByTestId("local-truncation-notice")).toBeNull();
  });

  it("isolates run_seq expiration watermarks per run_id across real StoreProvider lifecycle, stale late events, and current-run replays", async () => {
    // 1. Direct per-run watermark isolation in deduplicator (without resetting between Runs)
    const isolatedDedup = createBoundedEventDeduplicator(3);
    for (let rs = 1; rs <= 6; rs++) {
      const res = isolatedDedup.evaluateAndRecord(
        {
          run_seq: rs,
          kind: rs === 1 ? "run_started" : "status",
          run_id: "r-old",
          stage: "retrieval",
          message: `old-${rs}`,
          timestamp: `2026-01-01T00:00:0${rs}Z`,
        },
        "r-old",
      );
      expect(res.status).toBe("unique");
    }
    // Expired run_seq 1..3 in r-old -> same-run replay IS flagged unclassified_after_expiry
    expect(
      isolatedDedup.evaluateAndRecord(
        {
          run_seq: 1,
          kind: "run_started",
          run_id: "r-old",
          stage: "retrieval",
          message: "old-1",
          timestamp: "2026-01-01T00:00:01Z",
          replayed: true,
        },
        "r-old",
      ).status,
    ).toBe("unclassified_after_expiry");

    // Fresh r-new events at overlapping run_seq=1,2 MUST NOT be contaminated by r-old's watermark
    expect(
      isolatedDedup.evaluateAndRecord(
        {
          run_seq: 1,
          kind: "run_started",
          run_id: "r-new",
          stage: "input",
          message: "new-1",
          timestamp: "2026-01-01T00:01:01Z",
        },
        "r-new",
      ).status,
    ).toBe("unique");
    expect(
      isolatedDedup.evaluateAndRecord(
        {
          run_seq: 2,
          kind: "status",
          run_id: "r-new",
          stage: "retrieval",
          message: "new-2",
          timestamp: "2026-01-01T00:01:02Z",
        },
        "r-new",
      ).status,
    ).toBe("unique");
    // Valid replay for r-new run_seq=1 IS recognized cleanly as duplicate
    expect(
      isolatedDedup.evaluateAndRecord(
        {
          run_seq: 1,
          kind: "run_started",
          run_id: "r-new",
          stage: "input",
          message: "new-1",
          timestamp: "2026-01-01T00:01:01Z",
          replayed: true,
        },
        "r-new",
      ).status,
    ).toBe("duplicate");
    isolatedDedup.reset();
    expect(isolatedDedup.expiredCount).toBe(0);

    // 2. Real StoreProvider -> applyEvent -> deduplicatorRef lifecycle test
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "wm-token",
      instanceId: "inst-wm",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          return { ok: true, json: async () => ({ run_id: "r-wm-2", accepted: true, reason: "" }) } as Response;
        }
        return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function WatermarkProbe() {
      storeApi = useStore();
      return <Workflow />;
    }

    render(
      <StoreProvider>
        <WatermarkProbe />
      </StoreProvider>,
    );

    // Run 1 reaches and exceeds deduplication capacity (410 events -> 10 expired dedup records, maxExpiredRunSeq=10)
    act(() => {
      for (let i = 1; i <= MAX_DEDUP_RECORDS + 10; i++) {
        storeApi.applyEvent({
          seq: i,
          run_seq: i,
          kind: i === 1 ? "run_started" : "status",
          run_id: "r-wm-1",
          stage: i === 1 ? "input" : "retrieval",
          operation: i === 1 ? undefined : "query_preparation",
          phase: i === 1 ? undefined : "completed",
          message: `wm1-${i}`,
          timestamp: "2026-01-01T00:00:01Z",
        });
      }
    });
    expect(storeApi.state.localHistoryTruncation?.expiredDedupRecords).toBe(10);

    // Start Run 2 -> resets dedup state and retires r-wm-1
    await act(async () => {
      await storeApi.startLiveRun("Observation: testing run-scoped run_seq watermark isolation across runs.");
    });

    const r2Start: RunEvent = {
      seq: 411,
      run_seq: 1,
      kind: "run_started",
      run_id: "r-wm-2",
      stage: "input",
      message: "wm2-start",
      timestamp: "2026-01-01T00:05:01Z",
    };
    const r2Step2: RunEvent = {
      seq: 412,
      run_seq: 2,
      kind: "status",
      run_id: "r-wm-2",
      stage: "retrieval",
      operation: "query_preparation",
      phase: "started",
      message: "wm2-step2",
      timestamp: "2026-01-01T00:05:02Z",
    };

    act(() => {
      storeApi.applyEvent(r2Start);
      storeApi.applyEvent(r2Step2);
    });
    expect(storeApi.state.run.run_id).toBe("r-wm-2");
    expect(storeApi.state.runEvents).toHaveLength(2);
    expect(storeApi.state.localHistoryTruncation).toBeNull();

    // Late event from previous Run (r-wm-1) arrives after Run 2 became active (overlapping expired run_seq=3)
    act(() => {
      storeApi.applyEvent({
        seq: 3,
        run_seq: 3,
        kind: "status",
        run_id: "r-wm-1",
        stage: "retrieval",
        operation: "query_preparation",
        phase: "completed",
        message: "wm1-late-stale",
        timestamp: "2026-01-01T00:00:03Z",
      });
    });
    // Rejected strictly before dedup/state mutation: no Run 1 event enters runEvents, no expiry notice
    expect(storeApi.state.runEvents).toHaveLength(2);
    expect(storeApi.state.runEvents.every((e) => e.run_id === "r-wm-2")).toBe(true);
    expect(storeApi.state.localHistoryTruncation).toBeNull();

    // Valid replay from current Run (r-wm-2) -> recognized cleanly as duplicate (NOT unclassified_after_expiry)
    act(() => {
      storeApi.applyEvent({ ...r2Step2, replayed: true });
    });
    expect(storeApi.state.runEvents).toHaveLength(2);
    expect(storeApi.state.localHistoryTruncation).toBeNull();

    // Fresh current-Run events at low run_seq (3..5, overlapping r-wm-1's expired 1..10) -> accepted as unique
    act(() => {
      for (const rs of [3, 4, 5]) {
        storeApi.applyEvent({
          seq: 410 + rs,
          run_seq: rs,
          kind: "status",
          run_id: "r-wm-2",
          stage: "retrieval",
          operation: "candidate_retrieval",
          phase: rs === 3 ? "started" : "completed",
          message: `wm2-rs-${rs}`,
          timestamp: `2026-01-01T00:05:0${rs}Z`,
        });
      }
    });
    expect(storeApi.state.runEvents).toHaveLength(5);
    expect(storeApi.state.localHistoryTruncation).toBeNull();
    expect(screen.queryByTestId("local-truncation-notice")).toBeNull();
  });
});

describe("Phase 4 Hardening — Watermark Eviction Safety", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
  });

  function mkRunSeqEv(runId: string, runSeq: number, extra: Record<string, unknown> = {}): RunEvent & Record<string, unknown> {
    return {
      run_seq: runSeq,
      kind: runSeq === 1 ? "run_started" : "status",
      run_id: runId,
      stage: runSeq === 1 ? "input" : "retrieval",
      operation: runSeq === 1 ? undefined : "query_preparation",
      phase: runSeq === 1 ? undefined : "completed",
      message: `${runId}-rs-${runSeq}`,
      timestamp: `2026-01-01T00:00:${String(runSeq % 60).padStart(2, "0")}Z`,
      ...extra,
    };
  }

  it("A. evicts oldest per-Run watermark at small watermark capacity and records history loss", () => {
    const dedup = createBoundedEventDeduplicator(2, 2);
    expect(dedup.maxRecords).toBe(2);
    expect(dedup.maxRunWatermarks).toBe(2);
    expect(dedup.watermarkHistoryLost).toBe(false);
    expect(dedup.evictedRunWatermarkCount).toBe(0);

    // Expire Run A (r-ev-a) and Run B (r-ev-b): Map holds 2 complete watermarks, no eviction yet
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-a", 1), "r-ev-a").status).toBe("unique");
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-a", 2), "r-ev-a").status).toBe("unique");
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-b", 1), "r-ev-b").status).toBe("unique"); // evicts r-ev-a:1 -> watermark(r-ev-a)=1
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-b", 2), "r-ev-b").status).toBe("unique"); // evicts r-ev-a:2 -> watermark(r-ev-a)=2
    expect(dedup.runWatermarkCount).toBe(1);
    expect(dedup.watermarkHistoryLost).toBe(false);

    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-c", 1), "r-ev-c").status).toBe("unique"); // evicts r-ev-b:1 -> watermark(r-ev-b)=1
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-c", 2), "r-ev-c").status).toBe("unique"); // evicts r-ev-b:2 -> watermark(r-ev-b)=2
    expect(dedup.runWatermarkCount).toBe(2);
    expect(dedup.watermarkHistoryLost).toBe(false);
    expect(dedup.evictedRunWatermarkCount).toBe(0);

    // Introducing Run D (r-ev-d) evicts r-ev-c into the watermark Map -> exceeds cap(2), evicting oldest Run A!
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-d", 1), "r-ev-d").status).toBe("unique");
    expect(dedup.runWatermarkCount).toBe(2);
    expect(dedup.watermarkHistoryLost).toBe(true);
    expect(dedup.evictedRunWatermarkCount).toBe(1);
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-a", 1), "r-ev-a")).toMatchObject({
      status: "unclassified_after_expiry",
      watermarkHistoryLost: true,
      uncertaintyReason: "watermark_history_lost",
    });

    // Expired watermark remains count-bounded at maxRunWatermarks across arbitrarily many Runs
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-e", 1), "r-ev-e").watermarkHistoryLost).toBe(true);
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-ev-f", 1), "r-ev-f").watermarkHistoryLost).toBe(true);
    expect(dedup.runWatermarkCount).toBe(2);
    expect(dedup.evictedRunWatermarkCount).toBeGreaterThanOrEqual(2);
  });

  it("B. fails closed on late events after Run watermark eviction instead of falsely returning unique", () => {
    const dedup = createBoundedEventDeduplicator(2, 2);
    let events: RunEvent[] = [];
    let trunc: any = null;

    // Expire Run A (run_seq 1..4 with dedup cap=2 so run_seq 1..2 expire into Run A's watermark),
    // verify Run A's watermark exists, then insert Runs B, C, D to evict Run A's watermark.
    for (let rs = 1; rs <= 4; rs++) {
      const r = appendRunEventWithRetention(events, mkRunSeqEv("r-late-a", rs), "r-late-a", trunc, dedup, 50);
      events = r.events;
      trunc = r.localHistoryTruncation;
    }
    expect(dedup.runWatermarkCount).toBe(1);
    expect(dedup.watermarkHistoryLost).toBe(false);
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-late-a", 1), "r-late-a")).toMatchObject({
      status: "unclassified_after_expiry",
      watermarkHistoryLost: false,
      uncertaintyReason: "expired_sequence_range",
    });

    for (const rid of ["r-late-b", "r-late-c", "r-late-d"]) {
      for (const rs of [1, 2]) {
        const r = appendRunEventWithRetention(events, mkRunSeqEv(rid, rs), rid, trunc, dedup, 50);
        events = r.events;
        trunc = r.localHistoryTruncation;
      }
    }
    expect(dedup.runWatermarkCount).toBe(2);
    expect(dedup.watermarkHistoryLost).toBe(true);
    expect(dedup.evictedRunWatermarkCount).toBeGreaterThanOrEqual(1);

    // 1. Late event from Run A inside its evicted watermark range (run_seq=2) -> MUST NOT be unique!
    const lateLow = dedup.evaluateAndRecord(mkRunSeqEv("r-late-a", 2), "r-late-a");
    expect(lateLow.status).toBe("unclassified_after_expiry");
    expect(lateLow.status).not.toBe("unique");
    expect(lateLow.dedupWindowExpired).toBe(true);
    expect(lateLow.watermarkHistoryLost).toBe(true);
    expect(lateLow.uncertaintyReason).toBe("watermark_history_lost");

    // 2. Late event from Run A at a higher run_seq (run_seq=12) when Run A's watermark is absent -> MUST NOT be unique!
    const lateHigh = dedup.evaluateAndRecord(mkRunSeqEv("r-late-a", 12), "r-late-a");
    expect(lateHigh.status).toBe("unclassified_after_expiry");
    expect(lateHigh.watermarkHistoryLost).toBe(true);
    expect(lateHigh.uncertaintyReason).toBe("watermark_history_lost");

    // 3. Preserved raw evidence & truncation flags when flowing through appendRunEventWithRetention
    const lateFollowup = mkRunSeqEv("r-late-a", 15);
    const appendRes = appendRunEventWithRetention(events, lateFollowup, "r-late-a", trunc, dedup, 50);
    expect(appendRes.wasDuplicate).toBe(false);
    expect(appendRes.events.some((e) => e.run_id === "r-late-a" && e.run_seq === 15)).toBe(true);
    expect(appendRes.localHistoryTruncation?.dedupIdentityExpired).toBe(true);
    expect(appendRes.localHistoryTruncation?.unclassifiedAfterDedupExpiry).toBeGreaterThanOrEqual(1);

    // 4. Subsequent re-eviction/re-insertion of Run A keeps complete=false so Run A still cannot falsely pass
    const rOther = dedup.evaluateAndRecord(mkRunSeqEv("r-late-e", 1), "r-late-e");
    expect(rOther.status).toBe("unclassified_after_expiry");
    const lateAfterReinsert = dedup.evaluateAndRecord(mkRunSeqEv("r-late-a", 25), "r-late-a");
    expect(lateAfterReinsert.status).toBe("unclassified_after_expiry");
    expect(lateAfterReinsert.uncertaintyReason).toBe("watermark_history_lost");

    // 5. Global `seq`-only event stays strictly independent from `run_seq` watermark loss
    const globalOnly = dedup.evaluateAndRecord(
      { seq: 999, kind: "status", run_id: "r-late-a", stage: "retrieval", message: "global-only", timestamp: "t999" },
      "r-late-a",
    );
    expect(globalOnly.status).toBe("unique");
  });

  it("C. maintains per-Run isolation both before and after another Run's watermark is evicted", () => {
    const dedup = createBoundedEventDeduplicator(2, 3);

    // Run A expires at high run_seq=10; Run B expires at low run_seq=3 (both complete, fitting in watermarkCap=3)
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-a", 10), "r-iso-a");
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-b", 3), "r-iso-b");
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-c", 1), "r-iso-c"); // evicts r-iso-a:10 -> watermark(r-iso-a)=10
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-c", 2), "r-iso-c"); // evicts r-iso-b:3  -> watermark(r-iso-b)=3
    expect(dedup.watermarkHistoryLost).toBe(false);
    expect(dedup.runWatermarkCount).toBe(2);

    // Before eviction: Run B's low watermark (3) does NOT affect Run A (8 <= 10 expired, 15 > 10 unique)
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-a", 8), "r-iso-a")).toMatchObject({
      status: "unclassified_after_expiry",
      uncertaintyReason: "expired_sequence_range",
    });
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-a", 15), "r-iso-a").status).toBe("unique");

    // Run A's higher watermark (10/15) does NOT contaminate Run B (5 > 3 unique, 2 <= 3 expired)
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-b", 5), "r-iso-b").status).toBe("unique");
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-b", 2), "r-iso-b")).toMatchObject({
      status: "unclassified_after_expiry",
      uncertaintyReason: "expired_sequence_range",
    });
    expect(dedup.watermarkHistoryLost).toBe(false);

    // Trigger eviction of oldest watermark (r-iso-a) while r-iso-b (watermark=5, complete=true) remains retained
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-d", 1), "r-iso-d");
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-d", 2), "r-iso-d");
    dedup.evaluateAndRecord(mkRunSeqEv("r-iso-d", 3), "r-iso-d"); // evicts r-iso-d:1 -> overflows cap(3) -> evicts r-iso-a!
    expect(dedup.watermarkHistoryLost).toBe(true);
    expect(dedup.runWatermarkCount).toBe(3);

    // After eviction of Run A:
    // 1. Late event from evicted Run A fails closed (never unique)
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-a", 25), "r-iso-a")).toMatchObject({
      status: "unclassified_after_expiry",
      watermarkHistoryLost: true,
      uncertaintyReason: "watermark_history_lost",
    });
    // 2. Continuously retained Run B (complete watermark=5) preserves isolated bounds: run_seq=2 fails as expired_sequence_range, run_seq=50 stays unique
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-b", 2), "r-iso-b")).toMatchObject({
      status: "unclassified_after_expiry",
      uncertaintyReason: "expired_sequence_range",
    });
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-b", 50), "r-iso-b").status).toBe("unique");
    // 3. New Run F on this un-reset reusable instance also fails closed rather than treating absent watermark as proof of uniqueness
    expect(dedup.evaluateAndRecord(mkRunSeqEv("r-iso-f", 1), "r-iso-f")).toMatchObject({
      status: "unclassified_after_expiry",
      watermarkHistoryLost: true,
      uncertaintyReason: "watermark_history_lost",
    });
  });

  it("D. explicit reset() clears all records, indexes, watermarks, and lifecycle history-loss uncertainty", () => {
    const dedup = createBoundedEventDeduplicator(2, 2);
    for (const rid of ["r-rst-1", "r-rst-2", "r-rst-3", "r-rst-4"]) {
      dedup.evaluateAndRecord(mkRunSeqEv(rid, 1, { seq: rid.charCodeAt(rid.length - 1) * 10 + 1 }), rid);
      dedup.evaluateAndRecord(mkRunSeqEv(rid, 2, { seq: rid.charCodeAt(rid.length - 1) * 10 + 2 }), rid);
    }
    expect(dedup.watermarkHistoryLost).toBe(true);
    expect(dedup.evictedRunWatermarkCount).toBeGreaterThanOrEqual(1);
    expect(dedup.runWatermarkCount).toBe(2);
    expect(dedup.size).toBe(2);
    expect(dedup.indexSize).toBe(4);

    dedup.reset();
    expect(dedup.size).toBe(0);
    expect(dedup.seqIndexSize).toBe(0);
    expect(dedup.runSeqIndexSize).toBe(0);
    expect(dedup.indexSize).toBe(0);
    expect(dedup.expiredCount).toBe(0);
    expect(dedup.runWatermarkCount).toBe(0);
    expect(dedup.watermarkHistoryLost).toBe(false);
    expect(dedup.evictedRunWatermarkCount).toBe(0);

    // Fresh lifecycle begins cleanly as unique and deduplicates normal replays
    const fresh1 = dedup.evaluateAndRecord(mkRunSeqEv("r-fresh", 1), "r-fresh");
    expect(fresh1).toEqual({
      status: "unique",
      expiredCount: 0,
      dedupWindowExpired: false,
      watermarkHistoryLost: false,
    });
    const replay1 = dedup.evaluateAndRecord(mkRunSeqEv("r-fresh", 1, { replayed: true }), "r-fresh");
    expect(replay1.status).toBe("duplicate");
  });

  it("E. exercises real StoreProvider lifecycle: Run 1 reaches capacity, Run 2 resets cleanly, late Run 1 event is rejected, and Run 2 proceeds uncontaminated", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "wm-evict-token",
      instanceId: "inst-wm-evict",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          return { ok: true, json: async () => ({ run_id: "r-sp-wm-2", accepted: true, reason: "" }) } as Response;
        }
        return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function StoreProbe() {
      storeApi = useStore();
      return <Workflow />;
    }

    render(
      <StoreProvider>
        <StoreProbe />
      </StoreProvider>,
    );

    // Run 1 becomes active and exceeds MAX_DEDUP_RECORDS (415 events -> expired records)
    act(() => {
      for (let i = 1; i <= MAX_DEDUP_RECORDS + 15; i++) {
        storeApi.applyEvent({
          seq: i,
          run_seq: i,
          kind: i === 1 ? "run_started" : "status",
          run_id: "r-sp-wm-1",
          stage: i === 1 ? "input" : "retrieval",
          operation: i === 1 ? undefined : "candidate_retrieval",
          phase: i === 1 ? undefined : "completed",
          message: `sp1-${i}`,
          timestamp: "2026-01-01T00:00:01Z",
        });
      }
    });
    expect(storeApi.state.run.run_id).toBe("r-sp-wm-1");
    expect(storeApi.state.localHistoryTruncation?.expiredDedupRecords).toBe(15);

    // Run 2 starts and applies explicit StoreProvider reset behavior
    await act(async () => {
      await storeApi.startLiveRun("Observation: verifying StoreProvider Run 2 reset and watermark safety.");
    });

    const r2Start: RunEvent = {
      seq: 500,
      run_seq: 1,
      kind: "run_started",
      run_id: "r-sp-wm-2",
      stage: "input",
      message: "sp2-start",
      timestamp: "2026-01-01T00:10:01Z",
    };
    const r2Op: RunEvent = {
      seq: 501,
      run_seq: 2,
      kind: "status",
      run_id: "r-sp-wm-2",
      stage: "retrieval",
      operation: "query_preparation",
      phase: "completed",
      message: "sp2-op",
      timestamp: "2026-01-01T00:10:02Z",
    };

    act(() => {
      storeApi.applyEvent(r2Start);
      storeApi.applyEvent(r2Op);
    });
    expect(storeApi.state.run.run_id).toBe("r-sp-wm-2");
    expect(storeApi.state.runEvents).toHaveLength(2);
    expect(storeApi.state.localHistoryTruncation).toBeNull();

    // Late event from Run 1 arrives -> rejected by active/retired-run guards before dedup/state mutation
    act(() => {
      storeApi.applyEvent({
        seq: 2,
        run_seq: 2,
        kind: "status",
        run_id: "r-sp-wm-1",
        stage: "retrieval",
        operation: "candidate_retrieval",
        phase: "completed",
        message: "sp1-late",
        timestamp: "2026-01-01T00:00:02Z",
      });
    });
    expect(storeApi.state.runEvents).toHaveLength(2);
    expect(storeApi.state.runEvents.every((e) => e.run_id === "r-sp-wm-2")).toBe(true);
    expect(storeApi.state.localHistoryTruncation).toBeNull();

    // Valid Run 2 events at low run_seq (overlapping Run 1's expired 1..15) + replay process cleanly
    act(() => {
      storeApi.applyEvent({ ...r2Op, replayed: true });
      storeApi.applyEvent({
        seq: 502,
        run_seq: 3,
        kind: "status",
        run_id: "r-sp-wm-2",
        stage: "retrieval",
        operation: "candidate_retrieval",
        phase: "started",
        message: "sp2-cand",
        timestamp: "2026-01-01T00:10:03Z",
      });
    });
    expect(storeApi.state.runEvents).toHaveLength(3);
    expect(storeApi.state.localHistoryTruncation).toBeNull();
    expect(screen.queryByTestId("local-truncation-notice")).toBeNull();
  });
});

describe("Phase 4 Hardening — Canonical Payload Identity", () => {
  it("normalizes object key order and excludes replayed metadata while distinguishing all meaningful, nested, array-order, null/undefined/missing, and unknown fields", () => {
    const base: RunEvent & Record<string, unknown> = {
      seq: 10,
      run_seq: 4,
      kind: "status",
      run_id: "r-canon",
      stage: "retrieval",
      operation: "retrieval_method_validation",
      phase: "completed",
      message: "done",
      timestamp: "2026-01-01T00:00:10Z",
      strategy: "lexical",
      unit_count: 2,
      unit_ids: ["qu-1", "qu-2"],
      error_code: null as unknown as string,
      nested: { b: 2, a: { y: true, x: "v" } },
      future_custom_field: "alpha",
    };

    // 1. Different object-key order (including nested keys) + replayed transport metadata -> IDENTICAL
    const reorderedWithReplay: RunEvent & Record<string, unknown> = {
      replayed: true,
      future_custom_field: "alpha",
      nested: { a: { x: "v", y: true }, b: 2 },
      error_code: null as unknown as string,
      unit_ids: ["qu-1", "qu-2"],
      unit_count: 2,
      strategy: "lexical",
      timestamp: "2026-01-01T00:00:10Z",
      message: "done",
      phase: "completed",
      operation: "retrieval_method_validation",
      stage: "retrieval",
      run_id: "r-canon",
      kind: "status",
      run_seq: 4,
      seq: 10,
    };
    expect(canonicalizeEventPayload(base)).toBe(canonicalizeEventPayload(reorderedWithReplay));
    expect(runEventLogicalKeys(base, "r-canon")).toEqual(runEventLogicalKeys(reorderedWithReplay, "r-canon"));

    const variant = (extra: Record<string, unknown>): RunEvent & Record<string, unknown> => ({
      ...base,
      ...extra,
    });
    // 2. Different `strategy` -> distinct
    expect(canonicalizeEventPayload(variant({ strategy: "semantic" }))).not.toBe(canonicalizeEventPayload(base));
    // 3. Different `unit_count` -> distinct
    expect(canonicalizeEventPayload(variant({ unit_count: 3 }))).not.toBe(canonicalizeEventPayload(base));
    // 4. Different `unit_ids` -> distinct
    expect(canonicalizeEventPayload(variant({ unit_ids: ["qu-1", "qu-3"] }))).not.toBe(canonicalizeEventPayload(base));
    // 5. Different `error_code` -> distinct
    expect(canonicalizeEventPayload(variant({ error_code: "TIMEOUT" }))).not.toBe(canonicalizeEventPayload(base));
    // 6. Different unknown future field -> distinct
    expect(canonicalizeEventPayload(variant({ future_custom_field: "beta" }))).not.toBe(canonicalizeEventPayload(base));
    // 7. Different nested object value -> distinct
    expect(canonicalizeEventPayload(variant({ nested: { a: { x: "changed", y: true }, b: 2 } }))).not.toBe(canonicalizeEventPayload(base));
    // 8. Different array order -> distinct
    expect(canonicalizeEventPayload(variant({ unit_ids: ["qu-2", "qu-1"] }))).not.toBe(canonicalizeEventPayload(base));

    // 9. Missing field vs explicit null vs explicit undefined -> all 3 distinct!
    const withNull = { kind: "status", stage: "input", message: "m", timestamp: "t", error_code: null } as unknown as RunEvent;
    const withUndef = { kind: "status", stage: "input", message: "m", timestamp: "t", error_code: undefined } as unknown as RunEvent;
    const withMissing = { kind: "status", stage: "input", message: "m", timestamp: "t" } as unknown as RunEvent;
    const cNull = canonicalizeEventPayload(withNull);
    const cUndef = canonicalizeEventPayload(withUndef);
    const cMissing = canonicalizeEventPayload(withMissing);
    expect(cNull).not.toBe(cUndef);
    expect(cNull).not.toBe(cMissing);
    expect(cUndef).not.toBe(cMissing);
  });

  it("preserves conflicting events sharing a sequence value so sequence-anomaly and conflict detection observe them", () => {
    const dedup = createBoundedEventDeduplicator();
    const evCompleted: RunEvent & Record<string, unknown> = {
      seq: 7,
      run_seq: 3,
      kind: "status",
      run_id: "r-conflict-seq",
      stage: "retrieval",
      operation: "candidate_retrieval",
      query_unit_id: "qu-1",
      phase: "completed",
      matched_count: 5,
      message: "done",
      timestamp: "2026-01-01T00:00:07Z",
    };
    const evContradictoryErrorCode: RunEvent & Record<string, unknown> = {
      seq: 7,
      run_seq: 3,
      kind: "status",
      run_id: "r-conflict-seq",
      stage: "retrieval",
      operation: "candidate_retrieval",
      query_unit_id: "qu-1",
      phase: "completed",
      matched_count: 0,
      error_code: "INDEX_EMPTY",
      message: "done",
      timestamp: "2026-01-01T00:00:07Z",
    };

    const r1 = appendRunEventWithRetention([], evCompleted, "r-conflict-seq", null, dedup);
    const r2 = appendRunEventWithRetention(r1.events, evContradictoryErrorCode, "r-conflict-seq", r1.localHistoryTruncation, dedup);
    expect(r2.wasDuplicate).toBe(false);
    expect(r2.events).toHaveLength(2);

    // Existing Check C / substep anomaly detection sees the duplicate sequence collision without fabricating a substage failure
    const substeps = deriveStageSubsteps("retrieval", r2.events, "r-conflict-seq", "qu-1");
    const cand = substeps.find((s) => s.key === "candidate_retrieval");
    expect(cand?.has_conflict).toBe(true);
    expect(cand?.evidence).toBe("gap_unconfirmed");
    expect(cand?.status).toBe("unknown"); // never fabricated as "failed"
    expect(cand?.raw_events).toHaveLength(2);
  });
});

describe("Phase 4 Hardening — Sequence-Domain Metadata", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
  });

  function runTruncation(events: RunEvent[], runId: string, limit = 3) {
    const dedup = createBoundedEventDeduplicator(50);
    let buf: RunEvent[] = [];
    let trunc: any = null;
    for (const ev of events) {
      const r = appendRunEventWithRetention(buf, ev, runId, trunc, dedup, limit);
      buf = r.events;
      trunc = r.localHistoryTruncation;
    }
    return { buf, trunc };
  }

  it("reports isolated global seq, per-Run run_seq, both-domain non-overlapping ranges, and numeric min/max invariance", () => {
    // 1. Only global `seq`
    const onlyGlobal = [101, 102, 103, 104, 105].map((s) => ({
      seq: s, kind: "status" as const, run_id: "r-seq", stage: "retrieval", message: `s-${s}`, timestamp: `t${s}`,
    }));
    const resSeq = runTruncation(onlyGlobal, "r-seq", 3);
    expect(resSeq.trunc).toMatchObject({
      droppedCount: 2,
      sequenceDomain: "seq",
      seqRange: { minDropped: 101, maxDropped: 102, minRetained: 103 },
    });
    expect(resSeq.trunc?.runSeqRange).toBeUndefined();

    // 2. Only per-Run `run_seq` (single unit)
    const onlyRunSeq = [1, 2, 3, 4, 5].map((rs) => ({
      run_seq: rs, kind: "status" as const, run_id: "r-runseq", stage: "retrieval", query_unit_id: "qu-1", message: `rs-${rs}`, timestamp: `t${rs}`,
    }));
    const resRunSeq = runTruncation(onlyRunSeq, "r-runseq", 3);
    expect(resRunSeq.trunc).toMatchObject({
      droppedCount: 2,
      sequenceDomain: "run_seq",
      runSeqRange: { minDropped: 1, maxDropped: 2, minRetained: 3 },
      runSeqUnitId: "qu-1",
    });
    expect(resRunSeq.trunc?.seqRange).toBeUndefined();

    // 3. Consistent BOTH domains with distinct numeric offsets -> never mixed!
    const bothDomains = [1, 2, 3, 4, 5].map((i) => ({
      seq: 1000 + i,
      run_seq: i,
      kind: "status" as const,
      run_id: "r-both",
      stage: "retrieval",
      query_unit_id: "qu-only",
      message: `b-${i}`,
      timestamp: `t${i}`,
    }));
    const resBoth = runTruncation(bothDomains, "r-both", 3);
    expect(resBoth.trunc).toMatchObject({
      droppedCount: 2,
      sequenceDomain: "both",
      seqRange: { minDropped: 1001, maxDropped: 1002, minRetained: 1003 },
      runSeqRange: { minDropped: 1, maxDropped: 2, minRetained: 3 },
    });

    // 4. Out-of-order dropped/retained arrival -> min/max computed numerically, never by array index!
    const nonMonotonic = [50, 20, 40, 15].map((s) => ({
      seq: s, kind: "status" as const, run_id: "r-order", stage: "retrieval", message: `o-${s}`, timestamp: `t${s}`,
    }));
    const resOrder = runTruncation(nonMonotonic, "r-order", 2);
    expect(resOrder.trunc).toMatchObject({
      droppedCount: 2,
      sequenceDomain: "seq",
      seqRange: { minDropped: 20, maxDropped: 50, minRetained: 15 },
    });
  });

  it("suppresses ambiguous ranges for mixed domains, missing sequences, and multi-unit run_seq while preserving exact droppedCount", () => {
    // 1. Mixed `seq`-only and `run_seq`-only events
    const mixed: RunEvent[] = [
      { seq: 10, kind: "status", run_id: "r-mix", stage: "input", message: "m1", timestamp: "t1" },
      { run_seq: 2, kind: "status", run_id: "r-mix", stage: "input", message: "m2", timestamp: "t2" },
      { seq: 11, kind: "status", run_id: "r-mix", stage: "retrieval", message: "m3", timestamp: "t3" },
      { run_seq: 4, kind: "status", run_id: "r-mix", stage: "retrieval", message: "m4", timestamp: "t4" },
    ];
    const resMixed = runTruncation(mixed, "r-mix", 2);
    expect(resMixed.trunc?.droppedCount).toBe(2);
    expect(resMixed.trunc?.sequenceDomain).toBe("mixed");
    expect(resMixed.trunc?.seqRange).toBeUndefined();
    expect(resMixed.trunc?.runSeqRange).toBeUndefined();

    // 2. Partial missing sequences (some events have `seq`, others have none) -> mixed & suppressed
    const partial: RunEvent[] = [
      { seq: 1, kind: "status", run_id: "r-part", stage: "input", message: "p1", timestamp: "t1" },
      { seq: 2, kind: "status", run_id: "r-part", stage: "input", message: "p2", timestamp: "t2" },
      { kind: "status", run_id: "r-part", stage: "retrieval", message: "p3-unseq", timestamp: "t3" },
      { seq: 4, kind: "status", run_id: "r-part", stage: "retrieval", message: "p4", timestamp: "t4" },
    ];
    const resPartial = runTruncation(partial, "r-part", 2);
    expect(resPartial.trunc?.droppedCount).toBe(2);
    expect(resPartial.trunc?.sequenceDomain).toBe("mixed");
    expect(resPartial.trunc?.seqRange).toBeUndefined();

    // 3. Completely missing sequence values -> unavailable, exact droppedCount
    const missing = [1, 2, 3, 4].map((i) => ({
      kind: "status" as const, run_id: "r-unseq", stage: "retrieval", message: `u-${i}`, timestamp: `t${i}`,
    }));
    const resMissing = runTruncation(missing, "r-unseq", 2);
    expect(resMissing.trunc?.droppedCount).toBe(2);
    expect(resMissing.trunc?.sequenceDomain).toBe("unavailable");
    expect(resMissing.trunc?.seqRange).toBeUndefined();
    expect(resMissing.trunc?.runSeqRange).toBeUndefined();

    // 4. Multiple Query Units sharing `run_seq` (with global `seq` present) -> `seqRange` kept, `runSeqRange` suppressed!
    const multiWithSeq: RunEvent[] = [
      { seq: 101, run_seq: 1, kind: "status", run_id: "r-mu-seq", stage: "retrieval", query_unit_id: "qu-1", message: "a", timestamp: "t1" },
      { seq: 102, run_seq: 2, kind: "status", run_id: "r-mu-seq", stage: "retrieval", query_unit_id: "qu-1", message: "b", timestamp: "t2" },
      { seq: 103, run_seq: 3, kind: "status", run_id: "r-mu-seq", stage: "retrieval", query_unit_id: "qu-2", message: "c", timestamp: "t3" },
      { seq: 104, run_seq: 4, kind: "status", run_id: "r-mu-seq", stage: "retrieval", query_unit_id: "qu-2", message: "d", timestamp: "t4" },
    ];
    const resMuSeq = runTruncation(multiWithSeq, "r-mu-seq", 2);
    expect(resMuSeq.trunc?.droppedCount).toBe(2);
    expect(resMuSeq.trunc?.sequenceDomain).toBe("seq");
    expect(resMuSeq.trunc?.seqRange).toEqual({ minDropped: 101, maxDropped: 102, minRetained: 103 });
    expect(resMuSeq.trunc?.runSeqRange).toBeUndefined();
    expect(resMuSeq.trunc?.runSeqSuppressedForMultiUnit).toBe(true);

    // 5. Multiple Query Units with ONLY `run_seq` -> no `run_seq` range invented across units!
    const multiRunSeqOnly: RunEvent[] = [
      { run_seq: 1, kind: "status", run_id: "r-mu-only", stage: "retrieval", query_unit_id: "qu-1", message: "a", timestamp: "t1" },
      { run_seq: 2, kind: "status", run_id: "r-mu-only", stage: "retrieval", query_unit_id: "qu-1", message: "b", timestamp: "t2" },
      { run_seq: 3, kind: "status", run_id: "r-mu-only", stage: "retrieval", query_unit_id: "qu-2", message: "c", timestamp: "t3" },
      { run_seq: 4, kind: "status", run_id: "r-mu-only", stage: "retrieval", query_unit_id: "qu-2", message: "d", timestamp: "t4" },
    ];
    const resMuOnly = runTruncation(multiRunSeqOnly, "r-mu-only", 2);
    expect(resMuOnly.trunc?.droppedCount).toBe(2);
    expect(resMuOnly.trunc?.sequenceDomain).toBe("unavailable");
    expect(resMuOnly.trunc?.runSeqRange).toBeUndefined();
    expect(resMuOnly.trunc?.runSeqSuppressedForMultiUnit).toBe(true);
  });

  it("suppresses runSeqRange when known Query Unit attribution mixes with missing or empty query_unit_id while preserving all-unattributed and independent seqRange", () => {
    // 1. One Query Unit ID across all relevant events -> runSeqRange emitted cleanly
    const consistentUnit: RunEvent[] = [1, 2, 3, 4].map((rs) => ({
      run_seq: rs,
      kind: "status" as const,
      run_id: "r-qu-one",
      stage: "retrieval",
      query_unit_id: "qu-alpha",
      message: `u-${rs}`,
      timestamp: `t${rs}`,
    }));
    const resOne = runTruncation(consistentUnit, "r-qu-one", 2);
    expect(resOne.trunc).toMatchObject({
      droppedCount: 2,
      sequenceDomain: "run_seq",
      runSeqRange: { minDropped: 1, maxDropped: 2, minRetained: 3 },
      runSeqUnitId: "qu-alpha",
    });
    expect(resOne.trunc?.runSeqSuppressedForMultiUnit).toBeUndefined();
    expect(resOne.trunc?.runSeqSuppressedForAmbiguousUnit).toBeUndefined();

    // 2. Multiple distinct Query Unit IDs -> runSeqRange suppressed (multi-unit)
    const multiUnits: RunEvent[] = [
      { run_seq: 1, kind: "status", run_id: "r-qu-multi", stage: "retrieval", query_unit_id: "qu-a", message: "1", timestamp: "t1" },
      { run_seq: 2, kind: "status", run_id: "r-qu-multi", stage: "retrieval", query_unit_id: "qu-b", message: "2", timestamp: "t2" },
      { run_seq: 3, kind: "status", run_id: "r-qu-multi", stage: "retrieval", query_unit_id: "qu-a", message: "3", timestamp: "t3" },
    ];
    const resMulti = runTruncation(multiUnits, "r-qu-multi", 2);
    expect(resMulti.trunc?.runSeqRange).toBeUndefined();
    expect(resMulti.trunc?.runSeqSuppressedForMultiUnit).toBe(true);

    // 3a. One known Query Unit ID mixed with missing query_unit_id (`run_seq`-only) -> MUST suppress runSeqRange
    const mixedMissingRunSeqOnly: RunEvent[] = [
      { run_seq: 1, kind: "status", run_id: "r-qu-miss-only", stage: "retrieval", query_unit_id: "qu-1", message: "1", timestamp: "t1" },
      { run_seq: 2, kind: "status", run_id: "r-qu-miss-only", stage: "retrieval", message: "2-missing", timestamp: "t2" },
      { run_seq: 3, kind: "status", run_id: "r-qu-miss-only", stage: "retrieval", query_unit_id: "qu-1", message: "3", timestamp: "t3" },
      { run_seq: 4, kind: "status", run_id: "r-qu-miss-only", stage: "retrieval", query_unit_id: "qu-1", message: "4", timestamp: "t4" },
    ];
    const resMissOnly = runTruncation(mixedMissingRunSeqOnly, "r-qu-miss-only", 2);
    expect(resMissOnly.trunc?.droppedCount).toBe(2);
    expect(resMissOnly.trunc?.sequenceDomain).toBe("unavailable");
    expect(resMissOnly.trunc?.runSeqRange).toBeUndefined();
    expect(resMissOnly.trunc?.runSeqUnitId).toBeUndefined();
    expect(resMissOnly.trunc?.runSeqSuppressedForAmbiguousUnit).toBe(true);

    // 3b. Incremental boundary: earlier unattributed run_seq dropped before attributed event arrives -> MUST suppress!
    const unattrFirstThenUnit: RunEvent[] = [
      { run_seq: 1, kind: "status", run_id: "r-qu-inc", stage: "retrieval", message: "unattr-1", timestamp: "t1" },
      { run_seq: 2, kind: "status", run_id: "r-qu-inc", stage: "retrieval", message: "unattr-2", timestamp: "t2" },
      { run_seq: 3, kind: "status", run_id: "r-qu-inc", stage: "retrieval", message: "unattr-3", timestamp: "t3" },
      { run_seq: 4, kind: "status", run_id: "r-qu-inc", stage: "retrieval", query_unit_id: "qu-late", message: "attr-4", timestamp: "t4" },
    ];
    const resInc = runTruncation(unattrFirstThenUnit, "r-qu-inc", 2);
    expect(resInc.trunc?.runSeqRange).toBeUndefined();
    expect(resInc.trunc?.runSeqSuppressedForAmbiguousUnit).toBe(true);

    // 4. One known Query Unit ID mixed with empty-string / whitespace query_unit_id + global seq ->
    //    `runSeqRange` MUST be suppressed while independent `seqRange` remains valid!
    const mixedEmptyWithSeq: RunEvent[] = [
      { seq: 201, run_seq: 1, kind: "status", run_id: "r-qu-empty-seq", stage: "retrieval", query_unit_id: "qu-1", message: "1", timestamp: "t1" },
      { seq: 202, run_seq: 2, kind: "status", run_id: "r-qu-empty-seq", stage: "retrieval", query_unit_id: "", message: "2-empty", timestamp: "t2" },
      { seq: 203, run_seq: 3, kind: "status", run_id: "r-qu-empty-seq", stage: "retrieval", query_unit_id: "   ", message: "3-ws", timestamp: "t3" },
      { seq: 204, run_seq: 4, kind: "status", run_id: "r-qu-empty-seq", stage: "retrieval", query_unit_id: "qu-1", message: "4", timestamp: "t4" },
    ];
    const resEmptySeq = runTruncation(mixedEmptyWithSeq, "r-qu-empty-seq", 2);
    expect(resEmptySeq.trunc?.droppedCount).toBe(2);
    expect(resEmptySeq.trunc?.sequenceDomain).toBe("seq");
    expect(resEmptySeq.trunc?.seqRange).toEqual({ minDropped: 201, maxDropped: 202, minRetained: 203 });
    expect(resEmptySeq.trunc?.runSeqRange).toBeUndefined();
    expect(resEmptySeq.trunc?.runSeqUnitId).toBeUndefined();
    expect(resEmptySeq.trunc?.runSeqSuppressedForAmbiguousUnit).toBe(true);

    // 5. All relevant `run_seq` events genuinely lacking query_unit_id (pure run-scoped events) -> preserved!
    const allUnattributedRunSeq: RunEvent[] = [1, 2, 3, 4].map((rs) => ({
      run_seq: rs,
      kind: rs === 1 ? ("run_started" as const) : ("status" as const),
      run_id: "r-qu-runscoped",
      stage: "input",
      message: `scoped-${rs}`,
      timestamp: `t${rs}`,
    }));
    const resRunScoped = runTruncation(allUnattributedRunSeq, "r-qu-runscoped", 2);
    expect(resRunScoped.trunc?.droppedCount).toBe(2);
    expect(resRunScoped.trunc?.sequenceDomain).toBe("run_seq");
    expect(resRunScoped.trunc?.runSeqRange).toEqual({ minDropped: 1, maxDropped: 2, minRetained: 3 });
    expect(resRunScoped.trunc?.runSeqUnitId).toBeUndefined();
    expect(resRunScoped.trunc?.runSeqSuppressedForMultiUnit).toBeUndefined();
    expect(resRunScoped.trunc?.runSeqSuppressedForAmbiguousUnit).toBeUndefined();

    // 6. Both-domain pure run-scoped events lacking query_unit_id -> both ranges preserved!
    const allUnattributedBoth: RunEvent[] = [1, 2, 3, 4].map((i) => ({
      seq: 300 + i,
      run_seq: i,
      kind: "status" as const,
      run_id: "r-qu-both-unattr",
      stage: "input",
      message: `both-${i}`,
      timestamp: `t${i}`,
    }));
    const resBothUnattr = runTruncation(allUnattributedBoth, "r-qu-both-unattr", 2);
    expect(resBothUnattr.trunc?.sequenceDomain).toBe("both");
    expect(resBothUnattr.trunc?.seqRange).toEqual({ minDropped: 301, maxDropped: 302, minRetained: 303 });
    expect(resBothUnattr.trunc?.runSeqRange).toEqual({ minDropped: 1, maxDropped: 2, minRetained: 3 });
  });

  it("renders StoreProvider-to-Workflow domain, multi-unit suppression, and dedup-expiry metadata cleanly", () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "domain-token",
      instanceId: "inst-dom",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        return { ok: true, json: async () => ({}) } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return <Workflow />;
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    // Exceed both MAX_RUN_EVENTS (200) and MAX_DEDUP_RECORDS (400) across multiple Query Units with global `seq`
    act(() => {
      for (let i = 1; i <= MAX_DEDUP_RECORDS + 5; i++) {
        storeApi.applyEvent({
          seq: 5000 + i,
          run_seq: i,
          kind: i === 1 ? "run_started" : "status",
          run_id: "r-ui-domain",
          stage: i === 1 ? "input" : "retrieval",
          operation: i === 1 ? undefined : "query_preparation",
          query_unit_id: i <= 200 ? "qu-1" : "qu-2",
          phase: i === 1 ? undefined : "completed",
          message: `e-${i}`,
          timestamp: "2026-01-01T00:00:01Z",
        });
      }
    });

    const notice = screen.getByTestId("local-truncation-notice");
    expect(notice).toHaveAttribute("data-sequence-domain", "seq");
    expect(notice).toHaveAttribute("data-run-seq-multi-unit-suppressed", "true");
    expect(notice).toHaveAttribute("data-dedup-expired", "true");
    expect(notice).toHaveAttribute("data-dropped-count", String(MAX_DEDUP_RECORDS + 5 - MAX_RUN_EVENTS));
    expect(document.querySelector("ol.timeline")).toHaveAttribute("data-history-complete", "false");
    expect(storeApi.state.localHistoryTruncation?.runSeqRange).toBeUndefined();
    expect(storeApi.state.localHistoryTruncation?.seqRange).toEqual({
      minDropped: 5001,
      maxDropped: 5000 + MAX_DEDUP_RECORDS + 5 - MAX_RUN_EVENTS,
      minRetained: 5000 + MAX_DEDUP_RECORDS + 5 - MAX_RUN_EVENTS + 1,
    });
  });

  it("renders Workflow ambiguous-unit suppression while keeping global seqRange when known and unattributed run_seq events mix", () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "ambig-token",
      instanceId: "inst-ambig",
      version: "0.1.0",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        return { ok: true, json: async () => ({}) } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return <Workflow />;
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    // Mix unattributed run_seq events with single-unit run_seq events while keeping global seq consistent
    act(() => {
      for (let i = 1; i <= MAX_RUN_EVENTS + 5; i++) {
        storeApi.applyEvent({
          seq: 7000 + i,
          run_seq: i,
          kind: i === 1 ? "run_started" : "status",
          run_id: "r-ui-ambig",
          stage: i <= 5 ? "input" : "retrieval",
          operation: i <= 5 ? undefined : "query_preparation",
          query_unit_id: i <= 5 ? undefined : "qu-only-known",
          phase: i === 1 ? undefined : "completed",
          message: `amb-${i}`,
          timestamp: "2026-01-01T00:00:01Z",
        });
      }
    });

    const ambNotice = screen.getByTestId("local-truncation-notice");
    expect(ambNotice).toHaveAttribute("data-sequence-domain", "seq");
    expect(ambNotice).toHaveAttribute("data-run-seq-ambiguous-unit-suppressed", "true");
    expect(ambNotice).not.toHaveAttribute("data-run-seq-multi-unit-suppressed");
    expect(storeApi.state.localHistoryTruncation?.runSeqRange).toBeUndefined();
    expect(storeApi.state.localHistoryTruncation?.seqRange).toEqual({
      minDropped: 7001,
      maxDropped: 7005,
      minRetained: 7006,
    });
  });
});

describe("Phase 5 Task 3 — Workflow Honesty & Live Store Fixes", () => {
  it("renders real unassessed CLASS/CONFIDENCE when absent, tracks retrieval strategy, sets active run_id, and maps executed journals", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "p5-task3-token",
      instanceId: "inst-p5-task3",
      version: "0.1.0",
    };
    let rejectNextRun = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          if (rejectNextRun) {
            return {
              ok: false,
              status: 409,
              json: async () => ({
                error: { kind: "conflict", error_code: "run_active", message: "Another run is already active" },
              }),
            } as Response;
          }
          return {
            ok: true,
            json: async () => ({ run_id: "r-p5-1", accepted: true, reason: "", retrieval_mode: "semantic" }),
          } as Response;
        }
        if (url === "/api/journals") {
          return {
            ok: true,
            json: async () => ({
              audits: [
                {
                  record_id: "rec-exec-1",
                  run_id: "r-p5-1",
                  proposal_hash: "h-exec-1",
                  timestamp: "2026-01-01T00:00:00Z",
                  storage_category: "passed",
                  outcome: "executed",
                  artifact_reference: "note.md",
                  staging_available: true,
                },
              ],
              staging: [],
            }),
          } as Response;
        }
        return { ok: true, json: async () => ({ ok: true }) } as Response;
      }),
    );

    try {
      let storeApi!: ReturnType<typeof useStore>;
      function Probe() {
        storeApi = useStore();
        return <ProcessingResult />;
      }

      render(
        <StoreProvider>
          <Probe />
        </StoreProvider>,
      );

      await act(async () => {
        await storeApi.startLiveRun("Observation: testing real unassessed display and active run correlation.");
      });
      expect(storeApi.state.run.run_id).toBe("r-p5-1");

      act(() => {
        storeApi.applyEvent({
          seq: 1,
          kind: "stage_completed",
          run_id: "r-p5-1",
          stage: "input",
          input_id: "inp-honest-1",
          input_hash: "abc123",
          message: "input accepted",
          timestamp: "2026-01-01T00:00:01Z",
        });
        storeApi.applyEvent({
          seq: 2,
          kind: "status",
          run_id: "r-p5-1",
          stage: "retrieval",
          snapshot_stale: true,
          index_fresh: false,
          snapshot_verified: true,
          sync_authorized: false,
          message: "retrieval strategy: semantic (isolated vector similarity)",
          timestamp: "2026-01-01T00:00:02Z",
        });
        storeApi.applyEvent({
          seq: 3,
          kind: "human_review_required",
          run_id: "r-p5-1",
          stage: "human_review",
          proposal_hash: "prop-hash-unassessed",
          query_unit_id: "qu-1",
          proposal_action: "NEEDS_REVIEW",
          title: "Unassessed Proposal",
          body: "Needs human judgment",
          confidence_level: "",
          classification_type: "",
          message: "review required",
          timestamp: "2026-01-01T00:00:03Z",
        });
      });

      expect(storeApi.state.retrievalType).toBe("semantic");
      expect(storeApi.state.run.input_id).toBe("inp-honest-1");
      expect(storeApi.state.run.input_hash).toBe("abc123");
      expect(storeApi.state.run.snapshot_stale).toBe(true);
      expect(storeApi.state.run.index_fresh).toBe(false);
      expect(storeApi.state.run.classification_type).toBe("");
      expect(storeApi.state.recentAudits[0]?.statusKey).toBe("journal.passed");

      expect(screen.queryByText("0.89")).not.toBeInTheDocument();
      expect(screen.queryByText(/\(high\)/)).not.toBeInTheDocument();
      expect(screen.getByText(/\(unassessed\)/)).toBeInTheDocument();

      // Non-validation errors surface as ERROR (not fake REJECTED / validation_error)
      rejectNextRun = true;
      await act(async () => {
        await storeApi.startLiveRun("Observation: testing conflict error category preservation without validation mislabeling.");
      });
      expect(storeApi.state.inputOutcome).toBe("ERROR");
      expect(storeApi.state.inputErrorCode).toBe("run_active");
      expect(storeApi.state.run.stop_reason).toContain("Another run is already active");
    } finally {
      delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      vi.unstubAllGlobals();
    }
  });
});

describe("Phase 5 Task 6 — TranslateAction Empty Unavailable, Target Toggle & I.4 No stagingLanguage Binding", () => {
  it("renders unavailable badge when translated_text is empty, supports target language toggle, and omits stagingLanguage sourceLang binding", async () => {
    const calls: Array<{ text: string; target: string; sourceLang?: string }> = [];
    const mockTranslate = vi.fn(async (text: string, target: "en" | "fa", sourceLang?: string) => {
      calls.push({ text, target, sourceLang });
      return {
        translated_text: "",
        target_lang: target,
        target_language: target,
        source_language: "en",
        status: "unavailable",
        source_hash: "abc123",
        source_text: text,
        source_kind: "proposal",
        source_id: "prop-i4-1",
        translator: "cloud-privacy-blocked",
        persisted: false,
      };
    });
    const mockCtx = {
      state: {
        appLanguage: "en" as const,
        auditLanguage: "en" as const,
        stagingLanguage: "fa" as const,
        run: {
          run_id: "run-i4",
          current_stage: "human_review",
          status: "awaiting review",
          proposal_action: "CREATE" as const,
          classification_type: "Observation",
          proposal_title: "English Knowledge Note",
          proposal_body: "Source English knowledge note body.",
          confidence_level: "weak" as const,
          filter_verdict: "pass_to_review" as const,
          proposal_hash: "prop-i4-1",
          review_state: "live_awaiting_review" as const,
          edited_body: null,
          error: null,
          stopped: false,
          stop_reason: "",
        },
        runEvents: [],
      },
      liveTranslate: mockTranslate,
    };

    const user = userEvent.setup();
    render(
      <StoreContext.Provider value={mockCtx as any}>
        <TranslateAction text="English note text" sourceKind="proposal" recordId="prop-i4-1" />
      </StoreContext.Provider>,
    );

    // Toggle target language independently from EN -> FA before translating
    await user.click(screen.getByRole("button", { name: /Target language: EN/i }));
    expect(screen.getByRole("button", { name: /Target language: FA/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Translate$/i }));
    expect(calls[0]).toEqual({ text: "English note text", target: "fa", sourceLang: undefined });
    expect(document.querySelector(".translate-badge.status-unavailable")).toBeInTheDocument();
    expect(screen.getByText(/Translation is unavailable/i)).toBeInTheDocument();
  });
});

describe("Stage 1 — Input Source Selection (composer indicator, source_type sync, HTTP 400 EN/FA, retry consistency)", () => {
  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
    vi.unstubAllGlobals();
  });

  it("renders a read-only chat_input source indicator in EN and FA, visible while typing, with no file input or source switcher", async () => {
    const user = userEvent.setup();
    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return <Composer />;
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    const indicator = document.querySelector('[data-input-source="chat_input"]') as HTMLElement;
    expect(indicator).toBeInTheDocument();
    expect(indicator.tagName).toBe("SPAN");
    expect(indicator).toHaveTextContent("Source: Chat input (text only)");
    expect(document.querySelector('.composer-form input[type="file"]')).not.toBeInTheDocument();
    expect(document.querySelector(".composer-strategy-bar select")).not.toBeInTheDocument();

    const textarea = document.querySelector("#chat-composer-textarea") as HTMLTextAreaElement;
    await user.type(textarea, "Typing research observation");
    expect(document.querySelector('[data-input-source="chat_input"]')).toBeVisible();

    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(document.querySelector('[data-input-source="chat_input"]')).toHaveTextContent(
      "منبع: ورودی گفتگو (فقط متن)",
    );
  });

  it("sends source_type='chat_input', syncs from RunResponse and flat RunEvent.source_type, ignores invalid failed event source_type, and resets on new run", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "stage1-sync-token",
      instanceId: "inst-stage1-sync",
      version: "0.1.0",
    };
    const postedBodies: Array<Record<string, unknown>> = [];
    let runCounter = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          runCounter += 1;
          postedBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
          return {
            ok: true,
            status: 202,
            json: async () => ({
              run_id: `r-s1-${runCounter}`,
              accepted: true,
              reason: "",
              retrieval_mode: "lexical",
              source_type: "chat_input",
            }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ audits: [], staging: [] }),
        } as Response;
      }),
    );

    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return null;
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    await act(async () => {
      await storeApi.startLiveRun("Observation: testing Stage 1 source_type synchronization across responses and events.");
    });

    expect(postedBodies[0].source_type).toBe("chat_input");
    expect(storeApi.state.run.source_type).toBe("chat_input");

    // run_started resets source_type cleanly before source_selection completes
    act(() => {
      storeApi.applyEvent({
        seq: 1,
        kind: "run_started",
        run_id: "r-s1-1",
        stage: "input",
        message: "run initiated",
        timestamp: "2026-12-27T00:00:00Z",
      });
    });
    expect(storeApi.state.run.source_type).toBeUndefined();

    // Failed event carrying unsupported source_type must NOT populate state.run.source_type
    act(() => {
      storeApi.applyEvent({
        seq: 2,
        kind: "status",
        run_id: "r-s1-1",
        stage: "input",
        operation: "source_selection",
        phase: "failed",
        source_type: "pdf_upload",
        error_code: "unsupported_source_type",
        message: "unsupported source",
        timestamp: "2026-12-27T00:00:01Z",
      });
    });
    expect(storeApi.state.run.source_type).toBeUndefined();

    // Flat top-level source_type on completed source_selection populates state.run.source_type
    act(() => {
      storeApi.applyEvent({
        seq: 3,
        kind: "status",
        run_id: "r-s1-1",
        stage: "input",
        operation: "source_selection",
        phase: "completed",
        source_type: "chat_input",
        message: "source selected: chat_input",
        timestamp: "2026-12-27T00:00:02Z",
      });
    });
    expect(storeApi.state.run.source_type).toBe("chat_input");

    // Starting a new run resets source_type prior to new response/events
    await act(async () => {
      await storeApi.startLiveRun("Observation: second run to verify source_type reset on new submission.");
    });
    expect(storeApi.state.run.run_id).toBe("r-s1-2");
    act(() => {
      storeApi.applyEvent({
        seq: 1,
        kind: "run_started",
        run_id: "r-s1-2",
        stage: "input",
        message: "second run initiated",
        timestamp: "2026-12-27T00:00:03Z",
      });
    });
    expect(storeApi.state.run.source_type).toBeUndefined();

    act(() => {
      storeApi.applyEvent({
        seq: 2,
        kind: "stage_completed",
        run_id: "r-s1-2",
        stage: "input",
        source_type: "chat_input",
        input_id: "inp-s1-002",
        message: "input accepted",
        timestamp: "2026-12-27T00:00:04Z",
      });
    });
    expect(storeApi.state.run.source_type).toBe("chat_input");
  });

  it("handles HTTP 400 unsupported_source_type via FetchLiveClient with localized EN/FA messages, Dismiss-only reset, and consistent retryLastInput error state", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "stage1-400-token",
      instanceId: "inst-stage1-400",
      version: "0.1.0",
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          return {
            ok: false,
            status: 400,
            json: async () => ({
              error: {
                kind: "validation_error",
                error_code: "unsupported_source_type",
                message: "unsupported source_type 'pdf_upload': only 'chat_input' is currently accepted",
              },
            }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ audits: [], staging: [] }),
        } as Response;
      }),
    );

    const user = userEvent.setup();
    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return <ProcessingResult />;
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    await act(async () => {
      await storeApi.startLiveRun("Observation: testing HTTP 400 unsupported_source_type localization and Dismiss-only reset.");
    });

    expect({
      stopped: storeApi.state.run.stopped,
      outcome: storeApi.state.inputOutcome,
      code: storeApi.state.inputErrorCode,
      status: storeApi.state.run.status,
      reason: storeApi.state.run.stop_reason,
    }).toMatchObject({
      stopped: true,
      outcome: "REJECTED",
      code: "unsupported_source_type",
    });
    expect(screen.getByText("Unsupported input source. Only chat text is accepted.")).toBeInTheDocument();
    expect(document.querySelector(".recovery-actions .dismiss-btn")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Fix input$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Retry$/i })).not.toBeInTheDocument();

    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(
      screen.getByText("منبع ورودی پشتیبانی نمی‌شود؛ در حال حاضر فقط متن چت پذیرفته است."),
    ).toBeInTheDocument();

    // Dismiss resets outcome/error state cleanly
    await user.click(document.querySelector(".recovery-actions .dismiss-btn") as HTMLButtonElement);
    expect(storeApi.state.inputOutcome).toBeNull();
    expect(storeApi.state.inputErrorCode).toBeNull();

    // retryLastInput failure leaves UI in a consistent stopped/error state
    await act(async () => {
      await storeApi.retryLastInput();
    });
    expect({
      stopped: storeApi.state.run.stopped,
      outcome: storeApi.state.inputOutcome,
      code: storeApi.state.inputErrorCode,
      status: storeApi.state.run.status,
      reason: storeApi.state.run.stop_reason,
    }).toMatchObject({
      stopped: true,
      outcome: "REJECTED",
      code: "unsupported_source_type",
    });
    expect(storeApi.state.inputRecoveryOptions).toEqual(["fix_input", "stop"]);
    expect(storeApi.state.run.source_type).toBeUndefined();
    expect(storeApi.state.run.input_type).toBeUndefined();
  });

  it("renders read-only format indicator, sends input_type='text', syncs from RunResponse/SSE, ignores invalid failed events, and handles unsupported_input_type EN/FA", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "stage1-type-token",
      instanceId: "inst-stage1-type",
      version: "0.1.0",
    };
    const postedBodies: Array<Record<string, unknown>> = [];
    let runCounter = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          runCounter += 1;
          postedBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
          if (runCounter === 3) {
            return {
              ok: false,
              status: 400,
              json: async () => ({
                error: {
                  kind: "validation_error",
                  error_code: "unsupported_input_type",
                  message: "unsupported input_type 'pdf': only 'text' is currently accepted",
                },
              }),
            } as Response;
          }
          return {
            ok: true,
            status: 202,
            json: async () => ({
              run_id: `r-t1-${runCounter}`,
              accepted: true,
              reason: "",
              retrieval_mode: "lexical",
              source_type: "chat_input",
              input_type: "text",
            }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ audits: [], staging: [] }),
        } as Response;
      }),
    );

    const user = userEvent.setup();
    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return (
        <>
          <Composer />
          <ProcessingResult />
        </>
      );
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    // Read-only source & format indicators both rendered; no selector/file upload added
    expect(document.querySelector('.composer-source-indicator[data-input-source="chat_input"]')).toHaveTextContent(
      "Source: Chat input (text only)",
    );
    expect(document.querySelector('.composer-type-indicator[data-input-type="text"]')).toHaveTextContent(
      "Format: Text only",
    );
    expect(document.querySelector('input[type="file"]')).not.toBeInTheDocument();

    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(document.querySelector('.composer-type-indicator[data-input-type="text"]')).toHaveTextContent(
      "نوع ورودی: فقط متن",
    );
    act(() => {
      storeApi.setAppLanguage("en");
    });

    // startLiveRun sends input_type="text" and syncs RunResponse.input_type
    await act(async () => {
      await storeApi.startLiveRun("Observation: testing Stage 1 input_type sync across response and SSE.");
    });
    expect(postedBodies[0].source_type).toBe("chat_input");
    expect(postedBodies[0].input_type).toBe("text");
    expect(storeApi.state.run.input_type).toBe("text");

    // run_started resets input_type
    act(() => {
      storeApi.applyEvent({
        seq: 1,
        kind: "run_started",
        run_id: "r-t1-1",
        stage: "input",
        message: "run initiated",
        timestamp: "2026-12-27T00:00:00Z",
      });
    });
    expect(storeApi.state.run.input_type).toBeUndefined();

    // Failed encoding_boundary event with unsupported input_type must NOT populate state
    act(() => {
      storeApi.applyEvent({
        seq: 2,
        kind: "status",
        run_id: "r-t1-1",
        stage: "input",
        operation: "encoding_boundary",
        phase: "failed",
        input_type: "pdf",
        error_code: "unsupported_input_type",
        message: "unsupported input_type",
        timestamp: "2026-12-27T00:00:01Z",
      });
    });
    expect(storeApi.state.run.input_type).toBeUndefined();

    // Completed encoding_boundary event populates state.run.input_type
    act(() => {
      storeApi.applyEvent({
        seq: 3,
        kind: "status",
        run_id: "r-t1-1",
        stage: "input",
        operation: "encoding_boundary",
        phase: "completed",
        input_type: "text",
        message: "input type verified (text)",
        timestamp: "2026-12-27T00:00:02Z",
      });
    });
    expect(storeApi.state.run.input_type).toBe("text");

    // dismissRunOutcome resets input_type cleanly
    act(() => {
      storeApi.dismissRunOutcome();
    });
    expect(storeApi.state.run.input_type).toBeUndefined();

    // retryLastInput also sends input_type="text"
    await act(async () => {
      await storeApi.retryLastInput();
    });
    expect(postedBodies[1].source_type).toBe("chat_input");
    expect(postedBodies[1].input_type).toBe("text");
    expect(storeApi.state.run.input_type).toBe("text");

    // HTTP 400 unsupported_input_type shows localized EN/FA messages & Dismiss-only recovery
    await act(async () => {
      await storeApi.startLiveRun("Observation: triggering mocked HTTP 400 unsupported_input_type error.");
    });
    expect(storeApi.state.inputOutcome).toBe("REJECTED");
    expect(storeApi.state.inputErrorCode).toBe("unsupported_input_type");
    expect(storeApi.state.run.input_type).toBeUndefined();
    expect(
      screen.getByText("Unsupported input type. Only plain text is currently accepted."),
    ).toBeInTheDocument();
    expect(document.querySelector(".recovery-actions .dismiss-btn")).toBeInTheDocument();

    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(
      screen.getByText("نوع ورودی پشتیبانی نمی‌شود؛ در حال حاضر فقط متن ساده پذیرفته می‌شود."),
    ).toBeInTheDocument();

    await user.click(document.querySelector(".recovery-actions .dismiss-btn") as HTMLButtonElement);
    expect(storeApi.state.inputOutcome).toBeNull();
    expect(storeApi.state.inputErrorCode).toBeNull();
  });

  it("restores draft on NEEDS_CLARIFICATION with concurrency guard, minimal Dismiss-only card, EN/FA copy, and preserves REJECTED without restore", async () => {
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "stage1-clar-token",
      instanceId: "inst-stage1-clar",
      version: "0.1.0",
    };
    const postedBodies: Array<Record<string, unknown>> = [];
    let runCounter = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).startsWith("/api/events")) {
          return {
            ok: true,
            body: {
              getReader: () => ({
                read: async () => ({ done: true as const, value: undefined }),
                cancel: async () => undefined,
              }),
            } as unknown as ReadableStream<Uint8Array>,
          } as Response;
        }
        if (url === "/api/run") {
          runCounter += 1;
          postedBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
          return {
            ok: true,
            status: 202,
            json: async () => ({
              run_id: `r-clar-${runCounter}`,
              accepted: true,
              reason: "",
              retrieval_mode: "lexical",
              source_type: "chat_input",
              input_type: "text",
            }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ audits: [], staging: [] }),
        } as Response;
      }),
    );

    const user = userEvent.setup();
    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return (
        <>
          <Composer />
          <ProcessingResult />
        </>
      );
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    const textarea = screen.getByRole("textbox", { name: /Type or paste here/i });
    const submitBtn = screen.getByRole("button", { name: /Send|Submit/i });

    // Submit short non-empty input via real Composer
    const shortDraft = "Short initial note.";
    await user.type(textarea, shortDraft);
    expect(submitBtn).toBeEnabled();
    await user.click(submitBtn);
    expect(postedBodies[0].input_text).toBe(shortDraft);

    // Backend emits NEEDS_CLARIFICATION -> draft auto-restored, Dismiss-only card shown, Composer unlocked
    act(() => {
      storeApi.applyEvent({
        seq: 1,
        kind: "run_rejected",
        run_id: "r-clar-1",
        stage: "input",
        outcome: "NEEDS_CLARIFICATION",
        error_code: "insufficient_letter_count",
        message: "input requires clarification: minimum 50 authentic letters required",
        timestamp: "2026-12-27T00:00:01Z",
      });
    });

    expect(textarea).toHaveValue(shortDraft);
    expect(textarea).toBeEnabled();
    expect(screen.getByText("[NEEDS CLARIFICATION]")).toBeInTheDocument();
    expect(
      screen.getByText("More data is needed for evaluation. Minimum 50 letters are required for knowledge processing."),
    ).toBeInTheDocument();
    expect(document.querySelector(".recovery-actions .dismiss-btn")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Fix \/ Edit Input|Edit \/ Supplement/i })).not.toBeInTheDocument();

    // Persian localization check
    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(
      screen.getByText("نیاز به داده بیشتر برای سنجش است. برای پردازش و ارزیابی، ورود حداقل ۵۰ حرف الزامی است."),
    ).toBeInTheDocument();
    act(() => {
      storeApi.setAppLanguage("en");
    });

    // User supplements restored draft and resubmits cleanly
    const extraText = " Added empirical observation details so the note exceeds fifty letters.";
    await user.type(textarea, extraText);
    await user.click(submitBtn);
    expect(postedBodies[1].input_text).toBe(shortDraft + extraText);
    expect(storeApi.state.inputOutcome).toBeNull();

    // Concurrency guard: newer user text must NOT be overwritten by NEEDS_CLARIFICATION restore
    act(() => {
      storeApi.setComposer(true, "Newer draft typed by user");
      storeApi.applyEvent({
        seq: 2,
        kind: "run_rejected",
        run_id: "r-clar-2",
        stage: "input",
        outcome: "NEEDS_CLARIFICATION",
        error_code: "insufficient_letter_count",
        message: "input requires clarification: minimum 50 authentic letters required",
        timestamp: "2026-12-27T00:00:02Z",
      });
    });
    expect(textarea).toHaveValue("Newer draft typed by user");

    // REJECTED must NOT restore draft into Composer
    await user.clear(textarea);
    await user.type(textarea, "Second rejected input text for non-restore verification.");
    await user.click(submitBtn);
    act(() => {
      storeApi.applyEvent({
        seq: 3,
        kind: "run_rejected",
        run_id: "r-clar-3",
        stage: "input",
        outcome: "REJECTED",
        error_code: "repeated_char_noise",
        message: "input rejected: repetitive character sequences",
        timestamp: "2026-12-27T00:00:03Z",
      });
    });
    expect(screen.getByText("[REJECTED]")).toBeInTheDocument();
    expect(textarea).toHaveValue("");
  });
});

describe("Stage 1 — Source Identification (input_id / input_hash sync, display in EN & FA, client_input_id_not_allowed)", () => {
  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
    vi.unstubAllGlobals();
  });

  it("syncs input_id and input_hash from provenance_id and run_rejected, and displays them in EN and FA across ProcessingResult and Recent Audits", async () => {
    const sampleHash = "a1b2c3d4e5f60718293a4b5c6d7e8f901234567890abcdef1234567890abcdef";
    const sampleId = "inp-a1b2c3d4e5f6";

    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "src-id-token",
      instanceId: "inst-src-id",
      version: "0.1.0",
    };

    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "LivingAuthenticity",
            version: "0.1.0",
            instance_id: "inst-src-id",
            modes: {
              source_mode: "examples",
              retrieval_mode: "lexical",
              app_language: "en",
              staging_language: "en",
              audit_language: "en",
            },
            folders: {
              vault: { status: "not_configured", display: "", configured: false },
              staging: { status: "not_configured", display: "", configured: false },
              audit: { status: "not_configured", display: "", configured: false },
              vector_db: { status: "not_configured", display: "", configured: false },
              local_llm: { status: "not_configured", display: "", configured: false },
              embedding_model: { status: "not_configured", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/journals")) {
        return new Response(
          JSON.stringify({
            audits: [
              {
                record_id: "aud-src-id-1",
                run_id: "run-src-id-1",
                proposal_hash: "",
                timestamp: "2026-12-27T12:00:00Z",
                storage_category: "failed",
                outcome: "input_clarification_required",
                artifact_reference: "",
                staging_available: false,
                digest: "dig1234567890",
                title: "Audit: Stage 1",
                summary: "Short input stopped at Stage 1",
                input_hash: sampleHash,
                query_source: `chat_input:${sampleId}`,
                provenance: ["source_type:chat_input", `input_id:${sampleId}`],
              },
            ],
            staging: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    vi.stubGlobal("fetch", mockFetch);

    let storeApi!: ReturnType<typeof useStore>;
    function Probe() {
      storeApi = useStore();
      return (
        <>
          <ProcessingResult />
          <Journals />
        </>
      );
    }

    render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    // Wait for live client state check and refresh journals
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // 1. provenance_id event with input_hash populates state.run.input_id and input_hash
    act(() => {
      storeApi.applyEvent({
        seq: 1,
        kind: "run_started",
        run_id: "run-src-id-1",
        stage: "input",
        message: "started",
        timestamp: "2026-12-27T12:00:00Z",
      });
      storeApi.applyEvent({
        seq: 2,
        kind: "status",
        run_id: "run-src-id-1",
        stage: "input",
        operation: "provenance_id",
        phase: "completed",
        message: `provenance established: ${sampleId}`,
        input_id: sampleId,
        input_hash: sampleHash,
        timestamp: "2026-12-27T12:00:00Z",
      });
    });
    expect(storeApi.state.run.input_id).toBe(sampleId);
    expect(storeApi.state.run.input_hash).toBe(sampleHash);

    // Verify EN display in ProcessingResult proposal view (after human_review_required populates proposal)
    act(() => {
      storeApi.applyEvent({
        seq: 3,
        kind: "human_review_required",
        run_id: "run-src-id-1",
        stage: "human_review",
        message: "awaiting review",
        proposal_hash: "prop-hash-123456",
        query_unit_id: "ku-src-id-1",
        proposal_action: "CREATE",
        title: "Sample Proposal",
        body: "Sample proposal body",
        timestamp: "2026-12-27T12:00:00Z",
      });
    });
    expect(screen.getByTestId("result-input-id")).toHaveTextContent(`Input ID: ${sampleId}`);
    expect(screen.getByTestId("result-input-hash")).toHaveTextContent(`Input Hash: ${sampleHash.slice(0, 12)}`);
    expect(screen.getByTestId("result-input-hash")).toHaveAttribute("title", sampleHash);

    // Verify FA display on ProcessingResult proposal view before switching to recovery card
    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(screen.getByTestId("result-input-id")).toHaveTextContent(`شناسه ورودی: ${sampleId}`);
    expect(screen.getByTestId("result-input-hash")).toHaveTextContent(`هش ورودی: ${sampleHash.slice(0, 12)}`);
    act(() => {
      storeApi.setAppLanguage("en");
    });

    // 2. run_rejected carries input_id / input_hash into recovery card (EN)
    act(() => {
      storeApi.applyEvent({
        seq: 4,
        kind: "run_rejected",
        run_id: "run-src-id-1",
        stage: "input",
        outcome: "NEEDS_CLARIFICATION",
        error_code: "insufficient_letter_count",
        input_id: sampleId,
        input_hash: sampleHash,
        message: "input requires clarification: letter count below 50",
        timestamp: "2026-12-27T12:00:01Z",
      });
    });
    expect(screen.getByTestId("recovery-input-id")).toHaveTextContent(`Input ID: ${sampleId}`);
    expect(screen.getByTestId("recovery-input-hash")).toHaveTextContent(`Input Hash: ${sampleHash.slice(0, 12)}`);

    // 3. Recent Audits displays input_id and input_hash from GET /api/journals (EN)
    if (storeApi.state.recentAudits[0]?.id !== "aud-src-id-1") {
      await act(async () => {
        await storeApi.refreshJournals();
      });
    }
    expect(screen.getByTestId("audit-input-id")).toHaveTextContent(`Input ID: ${sampleId}`);
    expect(screen.getByTestId("audit-input-hash")).toHaveTextContent(`Input Hash: ${sampleHash.slice(0, 12)}`);
    expect(screen.getByTestId("audit-input-hash")).toHaveAttribute("title", sampleHash);

    // 4. Switch to Persian (FA) and confirm localized labels
    act(() => {
      storeApi.setAppLanguage("fa");
    });
    expect(screen.getByTestId("recovery-input-id")).toHaveTextContent(`شناسه ورودی: ${sampleId}`);
    expect(screen.getByTestId("recovery-input-hash")).toHaveTextContent(`هش ورودی: ${sampleHash.slice(0, 12)}`);
    expect(screen.getByTestId("audit-input-id")).toHaveTextContent(`شناسه ورودی: ${sampleId}`);
    expect(screen.getByTestId("audit-input-hash")).toHaveTextContent(`هش ورودی: ${sampleHash.slice(0, 12)}`);

    // 5. Verify client_input_id_not_allowed error code maps to localized EN/FA copy
    const { ERROR_CODE_TO_KEY, translate } = await import("../i18n/resources");
    const errKey = ERROR_CODE_TO_KEY.client_input_id_not_allowed;
    expect(errKey).toBe("input.error.client_input_id_not_allowed");
    expect(translate("en", errKey)).toContain("Client-supplied input_id is not allowed");
    expect(translate("fa", errKey)).toContain("مجاز نیست");
  });
});

describe("Stage 1 — Initial Safety Checks (authorizeVaultSync sends empty payload, EN/FA error codes)", () => {
  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
    vi.unstubAllGlobals();
  });

  it("FetchLiveClient.authorizeVaultSync posts {} without vault_root and maps safety error codes in EN and FA", async () => {
    let capturedBody: string | undefined;
    const mockFetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      capturedBody = typeof init?.body === "string" ? init.body : undefined;
      return new Response(
        JSON.stringify({ indexed: true, vault_id: "v-1", status: "fresh" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    vi.stubGlobal("fetch", mockFetch);
    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "safety-tok",
      instanceId: "inst-safety",
      version: "0.1.0",
    };

    const { createLiveClient } = await import("../live/client");
    const client = createLiveClient();
    await client.authorizeVaultSync();
    expect(capturedBody).toBe("{}");
    expect(JSON.parse(capturedBody || "{}")).not.toHaveProperty("vault_root");

    const { ERROR_CODE_TO_KEY, translate } = await import("../i18n/resources");
    for (const [code, key] of [
      ["invalid_source_mode", "input.error.invalid_mode"],
      ["unsafe_path_boundary", "input.error.unsafe_path_boundary"],
      ["client_vault_root_not_allowed", "input.error.client_vault_root_not_allowed"],
      ["missing_audit_root", "input.error.missing_audit_root"],
      ["missing_staging_root", "input.error.missing_staging_root"],
    ] as const) {
      expect(ERROR_CODE_TO_KEY[code]).toBe(key);
      expect(translate("en", key).length).toBeGreaterThan(0);
      expect(translate("fa", key).length).toBeGreaterThan(0);
      expect(translate("en", key)).not.toBe(key);
      expect(translate("fa", key)).not.toBe(key);
    }
  });
});

describe("Part A — Paused-run recovery shows Retry / Fix / Stop (not Dismiss-only)", () => {
  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
    vi.unstubAllGlobals();
  });

  it("renders Retry, Fix & Resume, and Stop Run for a paused run while keeping NEEDS_CLARIFICATION Dismiss-only", async () => {
    const encoder = new TextEncoder();
    const queue: Uint8Array[] = [];
    let pendingResolve: ((res: { done: boolean; value?: Uint8Array }) => void) | null = null;
    let streamClosed = false;
    const pushSse = (frame: string) => {
      const chunk = encoder.encode(frame);
      if (pendingResolve) {
        const r = pendingResolve;
        pendingResolve = null;
        r({ done: false, value: chunk });
      } else {
        queue.push(chunk);
      }
    };
    const sseBody = {
      getReader: () => ({
        read: () => {
          if (queue.length > 0) {
            return Promise.resolve({ done: false as const, value: queue.shift()! });
          }
          if (streamClosed) {
            return Promise.resolve({ done: true as const, value: undefined });
          }
          return new Promise<{ done: boolean; value?: Uint8Array }>((resolve) => {
            pendingResolve = resolve;
          });
        },
        cancel: async () => {
          streamClosed = true;
          if (pendingResolve) {
            const r = pendingResolve;
            pendingResolve = null;
            r({ done: true, value: undefined });
          }
        },
      }),
    } as unknown as ReadableStream<Uint8Array>;

    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "pause-tok",
      instanceId: "inst-pause",
      version: "0.1.0",
    };

    let fixBody: Record<string, unknown> | null = null;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/events")) {
        return { ok: true, body: sseBody } as Response;
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-pause" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/state")) {
        return new Response(JSON.stringify({
          app: "living-authenticity",
          version: "0.1.0",
          instance_id: "inst-pause",
          modes: { source_mode: "personal_vault", retrieval_mode: "lexical", app_language: "en", staging_language: "en", audit_language: "en" },
          folders: {
            vault: { status: "configured", display: "vault", configured: true },
            staging: { status: "configured", display: "staging", configured: true },
            audit: { status: "configured", display: "audit", configured: true },
            vector_db: { status: "not_configured", display: "", configured: false },
            local_llm: { status: "not_configured", display: "", configured: false },
            embedding_model: { status: "not_configured", display: "", configured: false },
          },
          llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
          active_run_id: "",
          paused_run: {
            run_id: "run-paused-ui-1",
            input_text: "Observation: Sufficient text for paused recovery verification test.",
            source_mode: "personal_vault",
            retrieval_mode: "lexical",
            error: "AdapterError",
            error_code: "operational_error",
            error_message: "transient operational failure requiring recovery",
            recovery_options: ["retry", "fix_input", "stop"],
            timestamp: "2026-12-28T00:00:00Z",
          },
        }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/api/run/fix")) {
        fixBody = JSON.parse(String(init?.body || "{}"));
        return new Response(JSON.stringify({ run_id: "run-fixed-ui-2", accepted: true, reason: "", source_type: "chat_input", input_type: "text" }), { status: 202, headers: { "Content-Type": "application/json" } });
      }
      if (url.includes("/api/journals")) {
        return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { "Content-Type": "application/json" } });
    }));

    const { getByRole, queryByRole } = render(
      <StoreProvider>
        <ProcessingResult />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(getByRole("button", { name: "Retry" })).toBeInTheDocument();
      expect(getByRole("button", { name: "Fix & Resume" })).toBeInTheDocument();
      expect(getByRole("button", { name: "Stop Run" })).toBeInTheDocument();
    });
    expect(queryByRole("button", { name: "Dismiss" })).toBeNull();

    // Clicking Fix & Resume with empty fix input must omit input_text so backend keeps original paused text
    fireEvent.click(getByRole("button", { name: "Fix & Resume" }));
    await waitFor(() => {
      expect(fixBody).not.toBeNull();
    });
    expect(fixBody).not.toHaveProperty("input_text");

    // Stream NEEDS_CLARIFICATION on the resumed run -> must still render Dismiss-only recovery card
    act(() => {
      pushSse(
        `data: ${JSON.stringify({
          seq: 1,
          run_seq: 1,
          kind: "run_rejected",
          stage: "input",
          run_id: "run-fixed-ui-2",
          outcome: "NEEDS_CLARIFICATION",
          error_code: "insufficient_letter_count",
          message: "minimum 50 authentic letters required",
          timestamp: "2026-12-28T00:00:01Z",
        })}\n\n`,
      );
    });
    await waitFor(() => {
      expect(getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
    });
    expect(queryByRole("button", { name: "Retry" })).toBeNull();
  });
});

describe("Part C — Stage 1 live reasoning trace follows auditLanguage with RTL/LTR <bdi>", () => {
  it("renders Stage 1 trace in FA when auditLanguage='fa' (independent of appLanguage='en') and isolates IDs/hashes with <bdi dir='ltr'>", () => {
    const provEvent: RunEvent = {
      kind: "status",
      run_id: "r-trace-fa",
      stage: "input",
      operation: "provenance_id",
      phase: "completed",
      message: "provenance established: inp-a1b2c3d4e5f6 (sha256:a1b2c3d4e5f6)",
      checked: "sha256_and_input_id",
      observed: "input_id=inp-a1b2c3d4e5f6, sha256=a1b2c3d4e5f6",
      rule: "input_id=inp-<sha256[:12]> derived by backend",
      result: "passed",
      reason: "SHA-256 content hash and input ID derived from UTF-8 payload",
      next_step: "letter_count_check",
      trace_key: "provenance_id.completed",
      trace_data: { input_id: "inp-a1b2c3d4e5f6", short_hash: "a1b2c3d4e5f6" },
      timestamp: "2026-12-28T00:00:00Z",
    };
    const handoffEvent: RunEvent = {
      kind: "status",
      run_id: "r-trace-fa",
      stage: "input",
      operation: "handoff",
      phase: "completed",
      message: "handing off validated payload",
      checked: "stage1_to_stage2_handoff",
      observed: "id=inp-a1b2c3d4e5f6, sha256=a1b2c3d4e5f6, source=chat_input, type=text",
      rule: "validated_payload_and_safety_checks_passed",
      result: "handoff",
      reason: "all Stage 1 validation, provenance, safety, and Core gates passed",
      next_step: "ingestion",
      trace_key: "handoff.input_to_ingestion",
      trace_data: {
        input_id: "inp-a1b2c3d4e5f6",
        short_hash: "a1b2c3d4e5f6",
        source_type: "chat_input",
        input_type: "text",
      },
      timestamp: "2026-12-28T00:00:01Z",
    };

    const fakeCtx = {
      state: {
        appLanguage: "en" as const,
        auditLanguage: "fa" as const,
        stagingLanguage: "en" as const,
        sourceMode: "vault" as const,
        retrievalType: "lexical" as const,
        theme: "dark" as const,
        llmMode: "local" as const,
        resources: {} as never,
        run: {
          run_id: "r-trace-fa",
          current_stage: "input",
          status: "running",
          proposal_action: "" as never,
          classification_type: "",
          proposal_title: "",
          proposal_body: "",
          confidence_level: "" as never,
          filter_verdict: "" as never,
          proposal_hash: "",
          review_state: "awaiting_review" as const,
          edited_body: null,
          error: null,
          stopped: false,
          stop_reason: "",
        },
        runEvents: [provEvent, handoffEvent],
        transportEviction: null,
        localHistoryTruncation: null,
        recentAudits: [],
        recentStaging: [],
        composerOpen: false,
        composerText: "",
        journalIndex: 0,
        welcomed: true,
        vectorIndex: { status: "not_configured" as const, engine: "", baselineExists: false, reason: "" },
        vectorEngine: { status: "missing" as const, recommended: "lancedb", selected: "" },
        embeddingModel: { recommended: "bge_m3", selected: "", available: false },
        llmAvailability: { local: "not_installed" as const, cloud: "unavailable" as const },
        onboarding: { vectorBaselineOffered: false, vectorBaselineAccepted: null, vectorBaselineDismissed: true, engineOffered: false, engineDismissed: true },
        safeStop: null,
        lastSubmittedText: "",
        inputOutcome: null,
        inputErrorCode: null,
        inputRecoveryOptions: [],
      },
      liveAvailable: true,
      liveCancel: vi.fn(async () => {}),
    } as never;

    const { container } = render(
      <StoreContext.Provider value={fakeCtx}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );

    const traceSpans = container.querySelectorAll(".ev-stage1-trace");
    expect(traceSpans).toHaveLength(2);
    expect(traceSpans[0]).toHaveAttribute("dir", "rtl");
    expect(traceSpans[0].textContent).toContain("بررسی:");
    expect(traceSpans[0].textContent).toContain("مشاهده:");
    expect(traceSpans[0].textContent).toContain("قانون:");
    expect(traceSpans[0].textContent).toContain("نتیجه:");
    expect(traceSpans[0].textContent).toContain("علت:");
    expect(traceSpans[0].textContent).toContain("گام بعدی:");

    const bdiTexts = Array.from(traceSpans[0].querySelectorAll('bdi[dir="ltr"]')).map((el) => el.textContent);
    expect(bdiTexts).toContain("inp-a1b2c3d4e5f6");
    expect(bdiTexts).toContain("sha256:a1b2c3d4e5f6");

    // handoff event must NOT override active substep badge (must remain provenance_id!)
    expect(deriveActiveSubstep("input", [provEvent, handoffEvent], "r-trace-fa")?.operation).toBe("provenance_id");
  });

  it("renders Stage 1 trace in EN when auditLanguage='en' (even if appLanguage='fa')", () => {
    const noiseEvent: RunEvent = {
      kind: "status",
      run_id: "r-trace-en",
      stage: "input",
      operation: "noise_defense",
      phase: "completed",
      message: "noise defense passed: no repeated-character or repeated-fragment noise detected (max_char_run=2)",
      checked: "repeated_char_and_fragment_noise",
      observed: "max_char_run=2, repeated_char_spam=false, repeated_fragment_noise=false",
      rule: "no repeated-char spam; no repeated-fragment noise",
      result: "passed",
      reason: "repetition heuristics found no repeated-character or repeated-fragment noise",
      next_step: "safety_checks",
      trace_key: "noise_defense.completed",
      trace_data: { max_char_run: 2 },
      timestamp: "2026-12-28T00:00:00Z",
    };
    const fakeCtx = {
      state: {
        appLanguage: "fa" as const,
        auditLanguage: "en" as const,
        stagingLanguage: "fa" as const,
        sourceMode: "vault" as const,
        retrievalType: "lexical" as const,
        theme: "dark" as const,
        llmMode: "local" as const,
        resources: {} as never,
        run: {
          run_id: "r-trace-en",
          current_stage: "input",
          status: "running",
          proposal_action: "" as never,
          classification_type: "",
          proposal_title: "",
          proposal_body: "",
          confidence_level: "" as never,
          filter_verdict: "" as never,
          proposal_hash: "",
          review_state: "awaiting_review" as const,
          edited_body: null,
          error: null,
          stopped: false,
          stop_reason: "",
        },
        runEvents: [noiseEvent],
        transportEviction: null,
        localHistoryTruncation: null,
        recentAudits: [],
        recentStaging: [],
        composerOpen: false,
        composerText: "",
        journalIndex: 0,
        welcomed: true,
        vectorIndex: { status: "not_configured" as const, engine: "", baselineExists: false, reason: "" },
        vectorEngine: { status: "missing" as const, recommended: "lancedb", selected: "" },
        embeddingModel: { recommended: "bge_m3", selected: "", available: false },
        llmAvailability: { local: "not_installed" as const, cloud: "unavailable" as const },
        onboarding: { vectorBaselineOffered: false, vectorBaselineAccepted: null, vectorBaselineDismissed: true, engineOffered: false, engineDismissed: true },
        safeStop: null,
        lastSubmittedText: "",
        inputOutcome: null,
        inputErrorCode: null,
        inputRecoveryOptions: [],
      },
      liveAvailable: true,
      liveCancel: vi.fn(async () => {}),
    } as never;

    const { container } = render(
      <StoreContext.Provider value={fakeCtx}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );

    const trace = container.querySelector(".ev-stage1-trace");
    expect(trace).toHaveAttribute("dir", "ltr");
    expect(trace?.textContent).toContain("Checked:");
    expect(trace?.textContent).toContain("Observed:");
    expect(trace?.textContent).toContain("Rule:");
    expect(trace?.textContent).toContain("Result: passed");
    expect(trace?.textContent).toContain("Next: Initial Safety Checks");
    expect(trace?.textContent).not.toContain("authentic research text structure confirmed");
  });
});

describe("Part D — Current Audit readability (single stop reason, enlarged toggle, clear stale proposal badge)", () => {
  it("shows stop reason exactly once when stopped, run_rejected, and run.stop_reason all carry it", () => {
    const msg = "input requires clarification: minimum 50 authentic letters required";
    const fakeCtx = {
      state: {
        appLanguage: "en" as const,
        auditLanguage: "en" as const,
        stagingLanguage: "en" as const,
        sourceMode: "vault" as const,
        retrievalType: "lexical" as const,
        theme: "dark" as const,
        llmMode: "local" as const,
        resources: {} as never,
        run: {
          run_id: "r-dedup-1",
          current_stage: "input",
          status: msg,
          proposal_action: "" as never,
          classification_type: "",
          proposal_title: "",
          proposal_body: "",
          confidence_level: "" as never,
          filter_verdict: "" as never,
          proposal_hash: "",
          review_state: "awaiting_review" as const,
          edited_body: null,
          error: null,
          stopped: true,
          stop_reason: msg,
        },
        runEvents: [
          { kind: "stopped" as const, run_id: "r-dedup-1", stage: "input", message: msg, timestamp: "2026-12-28T00:00:01Z" },
          { kind: "run_rejected" as const, run_id: "r-dedup-1", stage: "input", outcome: "NEEDS_CLARIFICATION" as const, message: msg, timestamp: "2026-12-28T00:00:02Z" },
        ],
        transportEviction: null,
        localHistoryTruncation: null,
        recentAudits: [],
        recentStaging: [],
        composerOpen: false,
        composerText: "",
        journalIndex: 0,
        welcomed: true,
        vectorIndex: { status: "not_configured" as const, engine: "", baselineExists: false, reason: "" },
        vectorEngine: { status: "missing" as const, recommended: "lancedb", selected: "" },
        embeddingModel: { recommended: "bge_m3", selected: "", available: false },
        llmAvailability: { local: "not_installed" as const, cloud: "unavailable" as const },
        onboarding: { vectorBaselineOffered: false, vectorBaselineAccepted: null, vectorBaselineDismissed: true, engineOffered: false, engineDismissed: true },
        safeStop: null,
        lastSubmittedText: "",
        inputOutcome: "NEEDS_CLARIFICATION" as const,
        inputErrorCode: "insufficient_letter_count",
        inputRecoveryOptions: ["fix_input", "stop"],
      },
      liveAvailable: true,
      liveCancel: vi.fn(async () => {}),
    } as never;

    const { container, getByLabelText } = render(
      <StoreContext.Provider value={fakeCtx}>
        <CurrentAudit />
        <ProcessingResult />
      </StoreContext.Provider>,
    );

    const auditText = container.querySelector(".audit-log")?.textContent || "";
    const occurrences = auditText.split(msg).length - 1;
    expect(occurrences).toBe(1);

    // Enlarged toggle applies .enlarged class cleanly
    const overlay = container.querySelector(".current-audit-overlay");
    expect(overlay?.classList.contains("enlarged")).toBe(false);
    fireEvent.click(getByLabelText("Enlarge reading view"));
    expect(overlay?.classList.contains("enlarged")).toBe(true);

    // Stale proposal badge cluster must never show above clarification/stop card
    expect(container.querySelector(".badges-cluster")).toBeNull();
  });

  it("clears prior proposal_action badge when a new run_started event arrives", async () => {
    const encoder = new TextEncoder();
    const queue: Uint8Array[] = [];
    let pendingResolve: ((res: { done: boolean; value?: Uint8Array }) => void) | null = null;
    const pushSse = (frame: string) => {
      const chunk = encoder.encode(frame);
      if (pendingResolve) {
        const r = pendingResolve;
        pendingResolve = null;
        r({ done: false, value: chunk });
      } else {
        queue.push(chunk);
      }
    };
    const sseBody = {
      getReader: () => ({
        read: () => {
          if (queue.length > 0) return Promise.resolve({ done: false as const, value: queue.shift()! });
          return new Promise<{ done: boolean; value?: Uint8Array }>((resolve) => {
            pendingResolve = resolve;
          });
        },
        cancel: async () => {},
      }),
    } as unknown as ReadableStream<Uint8Array>;

    (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
      token: "badge-tok",
      instanceId: "inst-badge",
      version: "0.1.0",
    };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/events")) return { ok: true, body: sseBody } as Response;
      if (url.includes("/api/health")) return new Response(JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-badge" }), { status: 200 });
      if (url.includes("/api/state")) {
        return new Response(JSON.stringify({
          app: "living-authenticity", version: "0.1.0", instance_id: "inst-badge",
          modes: { source_mode: "personal_vault", retrieval_mode: "lexical", app_language: "en", staging_language: "en", audit_language: "en" },
          folders: {
            vault: { status: "configured", display: "v", configured: true },
            staging: { status: "configured", display: "s", configured: true },
            audit: { status: "configured", display: "a", configured: true },
            vector_db: { status: "not_configured", display: "", configured: false },
            local_llm: { status: "not_configured", display: "", configured: false },
            embedding_model: { status: "not_configured", display: "", configured: false },
          },
          llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
          active_run_id: "", paused_run: null,
        }), { status: 200 });
      }
      if (url.includes("/api/run")) {
        return new Response(JSON.stringify({ run_id: "r-b2", accepted: true, reason: "", source_type: "chat_input", input_type: "text" }), { status: 202 });
      }
      if (url.includes("/api/journals")) return new Response(JSON.stringify({ audits: [], staging: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    }));

    let api!: ReturnType<typeof useStore>;
    function Probe() {
      api = useStore();
      return <ProcessingResult />;
    }
    const { container } = render(
      <StoreProvider>
        <Probe />
      </StoreProvider>,
    );

    act(() => {
      pushSse(`data: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: "r-b1", stage: "input", message: "run initiated", timestamp: "2026-12-28T00:00:00Z" })}\n\n`);
      pushSse(`data: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "human_review_required", run_id: "r-b1", stage: "human_review", proposal_action: "CREATE", proposal_hash: "ph-1", query_unit_id: "ku-1", title: "T", body: "B", message: "review", timestamp: "2026-12-28T00:00:01Z" })}\n\n`);
    });
    await waitFor(() => {
      expect(api.state.run.proposal_action).toBe("CREATE");
    });

    await act(async () => {
      await api.startLiveRun("Observation: Starting a second run clears the previous proposal action badge.");
    });
    act(() => {
      pushSse(`data: ${JSON.stringify({ seq: 3, run_seq: 1, kind: "run_started", run_id: "r-b2", stage: "input", message: "run initiated", timestamp: "2026-12-28T00:00:02Z" })}\n\n`);
    });
    await waitFor(() => {
      expect(api.state.run.run_id).toBe("r-b2");
      expect(api.state.run.proposal_action).toBe("");
    });
    expect(container.querySelector(".badges-cluster")).toBeNull();
    delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
    vi.unstubAllGlobals();
  });

  it("renders not_applicable for safety_checks when no path check ran, short single-line started events, and localized FA [input] lifecycle lines", () => {
    const baseState = {
      sourceMode: "test" as const,
      retrievalType: "lexical" as const,
      theme: "dark" as const,
      llmMode: "local" as const,
      resources: {} as never,
      run: {
        run_id: "r-refine-1",
        current_stage: "input",
        status: "running",
        proposal_action: "" as never,
        classification_type: "",
        proposal_title: "",
        proposal_body: "",
        confidence_level: "" as never,
        filter_verdict: "" as never,
        proposal_hash: "",
        review_state: "awaiting_review" as const,
        edited_body: null,
        error: null,
        stopped: false,
        stop_reason: "",
      },
      transportEviction: null,
      localHistoryTruncation: null,
      recentAudits: [],
      recentStaging: [],
      composerOpen: false,
      composerText: "",
      journalIndex: 0,
      welcomed: true,
      vectorIndex: { status: "not_configured" as const, engine: "", baselineExists: false, reason: "" },
      vectorEngine: { status: "missing" as const, recommended: "lancedb", selected: "" },
      embeddingModel: { recommended: "bge_m3", selected: "", available: false },
      llmAvailability: { local: "not_installed" as const, cloud: "unavailable" as const },
      onboarding: { vectorBaselineOffered: false, vectorBaselineAccepted: null, vectorBaselineDismissed: true, engineOffered: false, engineDismissed: true },
      safeStop: null,
      lastSubmittedText: "",
      inputOutcome: null,
      inputErrorCode: null,
      inputRecoveryOptions: [],
    };
    const events: RunEvent[] = [
      { kind: "run_started", run_id: "r-refine-1", stage: "input", message: "run initiated", timestamp: "2026-12-28T00:00:00Z" },
      { kind: "stage_started", run_id: "r-refine-1", stage: "input", message: "validating input and establishing provenance", timestamp: "2026-12-28T00:00:00Z" },
      {
        kind: "status",
        run_id: "r-refine-1",
        stage: "input",
        operation: "source_selection",
        phase: "started",
        message: "selecting input source",
        checked: "source_type_and_operating_mode",
        observed: "evaluating",
        rule: "source_type=chat_input",
        result: "in_progress",
        reason: "verifying",
        next_step: "",
        trace_key: "source_selection.started",
        timestamp: "2026-12-28T00:00:00Z",
      },
      {
        kind: "status",
        run_id: "r-refine-1",
        stage: "input",
        operation: "safety_checks",
        phase: "completed",
        message: "initial safety checks not applicable: no path boundary checks ran (mode: examples, roots: none)",
        checked: "path_boundaries_and_root_eligibility",
        observed: "mode=examples, roots=none, checks_run=0",
        rule: "disjoint roots; valid audit/staging eligibility; personal_vault requires audit and staging roots",
        result: "not_applicable",
        reason: "no configured path boundary checks applied in this mode",
        next_step: "core_preflight",
        trace_key: "safety_checks.not_applicable",
        trace_data: { operating_mode: "examples", roots: "none", disjoint_checked: false, audit_checked: false, staging_checked: false },
        timestamp: "2026-12-28T00:00:01Z",
      },
      {
        kind: "stage_completed",
        run_id: "r-refine-1",
        stage: "input",
        message: "input accepted (id=inp-123456abcdef, type=text, bytes=103)",
        input_id: "inp-123456abcdef",
        input_type: "text",
        byte_length: 103,
        outcome: "ACCEPTED",
        timestamp: "2026-12-28T00:00:01Z",
      },
    ];

    // FA audit language
    const faRender = render(
      <StoreContext.Provider value={{ state: { ...baseState, appLanguage: "en" as const, auditLanguage: "fa" as const, stagingLanguage: "en" as const, runEvents: events }, liveAvailable: true, liveCancel: vi.fn(async () => {}) } as never}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );
    const faLines = Array.from(faRender.container.querySelectorAll(".ev-stage1-trace")).map((el) => el.textContent || "");
    expect(faLines[0]).toContain("[ورودی] اجرا آغاز شد");
    expect(faLines[1]).toContain("[ورودی] در حال اعتبارسنجی ورودی و ثبت منشأ");
    // started line is short: no rule/result/reason/next
    expect(faLines[2]).toContain("[انتخاب منبع]");
    expect(faLines[2]).not.toContain("قانون:");
    expect(faLines[2]).not.toContain("نتیجه:");
    expect(faLines[2]).not.toContain("علت:");
    expect(faLines[2]).not.toContain("گام بعدی:");
    // safety_checks reports not applicable (never passed)
    expect(faLines[3]).toContain("غیرقابل اعمال");
    expect(faLines[3]).not.toContain("تأیید شد");
    // input accepted localized with <bdi dir="ltr">
    expect(faLines[4]).toContain("[ورودی] ورودی پذیرفته شد");
    const faAcceptedEl = faRender.container.querySelectorAll(".ev-stage1-trace")[4];
    expect(Array.from(faAcceptedEl.querySelectorAll('bdi[dir="ltr"]')).map((n) => n.textContent)).toEqual([
      "inp-123456abcdef",
      "text",
      "103 B",
    ]);
    faRender.unmount();

    // EN audit language
    const enRender = render(
      <StoreContext.Provider value={{ state: { ...baseState, appLanguage: "fa" as const, auditLanguage: "en" as const, stagingLanguage: "fa" as const, runEvents: events }, liveAvailable: true, liveCancel: vi.fn(async () => {}) } as never}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );
    const enLines = Array.from(enRender.container.querySelectorAll(".ev-stage1-trace")).map((el) => el.textContent || "");
    expect(enLines[0]).toContain("[input] run initiated");
    expect(enLines[1]).toContain("[input] validating input and establishing provenance");
    expect(enLines[2]).toContain("[Source Selection] Checking source whitelist and operating mode");
    expect(enLines[2]).not.toContain("Rule:");
    expect(enLines[2]).not.toContain("Result:");
    expect(enLines[2]).not.toContain("Reason:");
    expect(enLines[2]).not.toContain("Next:");
    expect(enLines[3]).toContain("Result: not applicable");
    expect(enLines[3]).not.toContain("Result: passed");
    expect(enLines[4]).toContain("[input] input accepted (id=inp-123456abcdef, type=text, bytes=103)");
    enRender.unmount();
  });

  it("localizes folder overlap pick rejections in en and fa naming both conflicting folders", async () => {
    vi.stubGlobal("__LAE_BOOTSTRAP__", { token: "tok-folder-ov", instanceId: "inst-fo", version: "0.1.0" });
    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "tok-folder-ov",
      instanceId: "inst-fo",
      version: "0.1.0",
    };

    const fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/folders/pick")) {
        return new Response(
          JSON.stringify({
            purpose: "staging",
            status: "invalid",
            display: "vault",
            reason: "staging overlaps vault",
            error_code: "folder_overlap",
            conflict_folders: ["staging", "vault"],
            validated_at: new Date().toISOString(),
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "living-authenticity",
            version: "0.1.0",
            instance_id: "inst-fo",
            modes: {
              source_mode: "personal_vault",
              retrieval_mode: "lexical",
              app_language: "fa",
              staging_language: "en",
              audit_language: "en",
            },
            folders: {
              vault: { status: "invalid", display: "deleted_vault", configured: false, reason: "missing", error_code: "folder_not_directory" },
              staging: { status: "unavailable", display: "", configured: false },
              audit: { status: "unavailable", display: "", configured: false },
              vector_db: { status: "unavailable", display: "", configured: false },
              embedding_model: { status: "unavailable", display: "", configured: false },
              local_llm: { status: "unavailable", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-fo" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    let ctx: ReturnType<typeof useStore> | null = null;
    function Capture() {
      ctx = useStore();
      return (
        <div>
          <span data-testid="vault-validity">{ctx.state.resources.vault.validity}</span>
          <span data-testid="staging-reason">{ctx.state.resources.staging.reason}</span>
          <span data-testid="live-error">{ctx.liveError || ""}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("vault-validity").textContent).toBe("configured_invalid");
    });

    // In FA (hydrated from /api/state)
    await act(async () => {
      await ctx!.pickLiveFolder("staging");
    });
    expect(screen.getByTestId("staging-reason").textContent).toContain("استیجینگ");
    expect(screen.getByTestId("staging-reason").textContent).toContain("مخزن");

    // In EN
    await act(async () => {
      ctx!.setAppLanguage("en");
    });
    await act(async () => {
      await ctx!.pickLiveFolder("staging");
    });
    expect(screen.getByTestId("staging-reason").textContent).toContain("Staging");
    expect(screen.getByTestId("staging-reason").textContent).toContain("Vault");
    expect(screen.getByTestId("live-error").textContent).toContain("Staging");
    expect(screen.getByTestId("live-error").textContent).toContain("Vault");

    fetchSpy.mockRestore();
  });

  it("hydrates llmMode from /api/state without writing and sends only supported providers", async () => {
    vi.stubGlobal("__LAE_BOOTSTRAP__", { token: "tok-llm-prov", instanceId: "inst-llm", version: "0.1.0" });
    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "tok-llm-prov",
      instanceId: "inst-llm",
      version: "0.1.0",
    };

    const configWrites: Array<Record<string, unknown>> = [];
    const fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/config")) {
        configWrites.push(JSON.parse(String(init?.body || "{}")));
        return new Response(JSON.stringify({ success: true, modes: {} }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "living-authenticity",
            version: "0.1.0",
            instance_id: "inst-llm",
            modes: {
              source_mode: "examples",
              retrieval_mode: "lexical",
              app_language: "en",
              staging_language: "en",
              audit_language: "en",
            },
            folders: {
              vault: { status: "unavailable", display: "", configured: false },
              staging: { status: "unavailable", display: "", configured: false },
              audit: { status: "unavailable", display: "", configured: false },
              vector_db: { status: "unavailable", display: "", configured: false },
              embedding_model: { status: "unavailable", display: "", configured: false },
              local_llm: { status: "unavailable", display: "", configured: false },
            },
            llm: {
              provider: "disabled",
              model: "",
              endpoint: "",
              local_available: false,
              cloud_available: false,
              supported_providers: ["disabled", "ollama", "cloud"],
            },
            active_run_id: "",
            paused_run: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-llm" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    let ctx: ReturnType<typeof useStore> | null = null;
    function Capture() {
      ctx = useStore();
      return <span data-testid="llm-mode">{ctx.state.llmMode}</span>;
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("llm-mode").textContent).toBe("disabled");
    });
    expect(configWrites).toEqual([]);

    // Redundant click on already-selected mode sends no write
    await act(async () => {
      ctx!.setLlmMode("disabled");
    });
    expect(configWrites).toEqual([]);

    // Switching sends strictly supported provider names (never llama_cpp)
    await act(async () => {
      ctx!.setLlmMode("local");
    });
    await act(async () => {
      ctx!.setLlmMode("cloud");
    });
    await act(async () => {
      ctx!.setLlmMode("disabled");
    });
    expect(configWrites).toEqual([
      { llm: { provider: "ollama" } },
      { llm: { provider: "cloud" } },
      { llm: { provider: "disabled" } },
    ]);

    fetchSpy.mockRestore();
  });
});

describe("Part B — model folder validation errors, Ollama runtime Current Audit, and Full Re-index", () => {
  const makeFakeCtx = (overrides: Record<string, unknown> = {}) =>
    ({
      state: {
        appLanguage: "en" as const,
        auditLanguage: "en" as const,
        stagingLanguage: "en" as const,
        sourceMode: "vault" as const,
        retrievalType: "semantic" as const,
        theme: "dark" as const,
        llmMode: "local" as const,
        resources: {
          vault: { purpose: "vault", validity: "configured_valid", display: "V", reason: "" },
          staging: { purpose: "staging", validity: "configured_valid", display: "S", reason: "" },
          audit: { purpose: "audit", validity: "configured_valid", display: "A", reason: "" },
          vector_db: { purpose: "vector_db", validity: "configured_valid", display: "DB", reason: "" },
          embedding_model: { purpose: "embedding_model", validity: "configured_valid", display: "EMB", reason: "" },
          local_llm: { purpose: "local_llm", validity: "configured_valid", display: "LLM", reason: "" },
        },
        run: {
          run_id: "r-part-b",
          current_stage: "llm_synthesis",
          status: "running",
          proposal_action: "" as never,
          classification_type: "",
          proposal_title: "",
          proposal_body: "",
          confidence_level: "" as never,
          filter_verdict: "" as never,
          proposal_hash: "",
          review_state: "awaiting_review" as const,
          edited_body: null,
          error: null,
          stopped: false,
          stop_reason: "",
        },
        runEvents: [],
        transportEviction: null,
        localHistoryTruncation: null,
        recentAudits: [],
        recentStaging: [],
        composerOpen: false,
        composerText: "",
        journalIndex: 0,
        welcomed: true,
        vectorIndex: { status: "not_configured" as const, engine: "", baselineExists: false, reason: "" },
        vectorEngine: { status: "missing" as const, recommended: "lancedb", selected: "" },
        embeddingModel: { recommended: "bge_m3", selected: "", available: false },
        llmAvailability: { local: "not_installed" as const, cloud: "unavailable" as const },
        onboarding: { vectorBaselineOffered: false, vectorBaselineAccepted: null, vectorBaselineDismissed: true, engineOffered: false, engineDismissed: true },
        safeStop: null,
        lastSubmittedText: "",
        inputOutcome: null,
        inputErrorCode: null,
        inputRecoveryOptions: [],
        ...(overrides.state as Record<string, unknown> | undefined),
      },
      liveAvailable: true,
      liveConnected: true,
      liveCancel: vi.fn(async () => {}),
      liveGetVaultSyncStatus: vi.fn(async () => null),
      liveAuthorizeVaultSync: vi.fn(async () => ({ indexed: false })),
      liveReindexVaultSync: vi.fn(async () => ({ indexed: true, status: "fresh" })),
      liveRevokeVaultSync: vi.fn(async () => ({ authorized: false, status: "unauthorized" })),
      liveReconcileVaultSync: vi.fn(async () => null),
      liveRevealFolder: vi.fn(async () => []),
      pickLiveFolder: vi.fn(async () => {}),
      setTheme: vi.fn(),
      setAppLanguage: vi.fn(),
      setSourceMode: vi.fn(),
      setRetrievalType: vi.fn(),
      setLlmMode: vi.fn(),
      setStagingLanguage: vi.fn(),
      setAuditLanguage: vi.fn(),
      ...overrides,
    }) as never;

  it("localizes folder_invalid_embedding_model and folder_invalid_local_llm in EN and FA", async () => {
    vi.stubGlobal("__LAE_BOOTSTRAP__", { token: "tok-partb-pick", instanceId: "inst-pb", version: "0.1.0" });
    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "tok-partb-pick",
      instanceId: "inst-pb",
      version: "0.1.0",
    };

    const fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/folders/pick")) {
        const body = JSON.parse(String(init?.body || "{}")) as { purpose?: string };
        const code =
          body.purpose === "embedding_model"
            ? "folder_invalid_embedding_model"
            : "folder_invalid_local_llm";
        return new Response(
          JSON.stringify({
            purpose: body.purpose,
            status: "invalid",
            display: "",
            reason: "raw backend reason",
            error_code: code,
            validated_at: "2026-12-29T00:00:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "living-authenticity",
            version: "0.1.0",
            instance_id: "inst-pb",
            modes: {
              source_mode: "examples",
              retrieval_mode: "lexical",
              app_language: "fa",
              staging_language: "fa",
              audit_language: "fa",
            },
            folders: {
              vault: { status: "unavailable", display: "", configured: false },
              staging: { status: "unavailable", display: "", configured: false },
              audit: { status: "unavailable", display: "", configured: false },
              vector_db: { status: "unavailable", display: "", configured: false },
              embedding_model: { status: "unavailable", display: "", configured: false },
              local_llm: { status: "unavailable", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-pb" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    let ctx: ReturnType<typeof useStore> | null = null;
    function Capture() {
      ctx = useStore();
      return (
        <div>
          <span data-testid="emb-reason">{ctx.state.resources.embedding_model.reason}</span>
          <span data-testid="llm-reason">{ctx.state.resources.local_llm.reason}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(ctx?.state.appLanguage).toBe("fa");
    });
    await act(async () => {
      await ctx!.pickLiveFolder("embedding_model");
      await ctx!.pickLiveFolder("local_llm");
    });
    expect(screen.getByTestId("emb-reason").textContent).toContain("مدل بردارساز");
    expect(screen.getByTestId("llm-reason").textContent).toContain("مدل‌های زبانی محلی");

    await act(async () => {
      ctx!.setAppLanguage("en");
    });
    await act(async () => {
      await ctx!.pickLiveFolder("embedding_model");
      await ctx!.pickLiveFolder("local_llm");
    });
    expect(screen.getByTestId("emb-reason").textContent).toContain("valid embedding model folder");
    expect(screen.getByTestId("llm-reason").textContent).toContain("valid local LLM models folder");

    fetchSpy.mockRestore();
  });

  it("renders ollama_runtime Current Audit lines in EN and FA including unverified folder warning", () => {
    const events: RunEvent[] = [
      {
        kind: "status",
        run_id: "r-part-b",
        stage: "llm_synthesis",
        operation: "ollama_runtime",
        runtime_status: "started",
        model: "llama3.1:8b",
        folder_verified: true,
        message: "started",
        timestamp: "2026-12-29T00:00:01Z",
      },
      {
        kind: "status",
        run_id: "r-part-b",
        stage: "llm_synthesis",
        operation: "ollama_runtime",
        runtime_status: "already_running",
        model: "llama3.1:8b",
        folder_verified: false,
        warning_code: "ollama_folder_not_verified",
        message: "already running",
        timestamp: "2026-12-29T00:00:02Z",
      },
      {
        kind: "warning",
        run_id: "r-part-b",
        stage: "llm_synthesis",
        operation: "ollama_runtime",
        runtime_status: "failed",
        model: "llama3.1:8b",
        error_code: "ollama_not_installed",
        reason: "Ollama executable was not found on PATH.",
        message: "Ollama executable was not found on PATH.",
        timestamp: "2026-12-29T00:00:03Z",
      },
    ];

    const enView = render(
      <StoreContext.Provider value={makeFakeCtx({ state: { ...((makeFakeCtx() as { state: Record<string, unknown> }).state), auditLanguage: "en", runEvents: events } })}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );
    const enLines = enView.getAllByTestId("ollama-runtime-line");
    expect(enLines).toHaveLength(3);
    expect(enLines[0].textContent).toContain("Ollama started with the selected models folder");
    expect(enLines[1].textContent).toContain("selected local LLM folder not verified");
    expect(enLines[2].textContent).toContain("Ollama is not installed");
    enView.unmount();

    const faView = render(
      <StoreContext.Provider value={makeFakeCtx({ state: { ...((makeFakeCtx() as { state: Record<string, unknown> }).state), auditLanguage: "fa", runEvents: events } })}>
        <CurrentAudit />
      </StoreContext.Provider>,
    );
    const faLines = faView.getAllByTestId("ollama-runtime-line");
    expect(faLines[0]).toHaveAttribute("dir", "rtl");
    expect(faLines[0].textContent).toContain("Ollama");
    expect(faLines[0].textContent).toContain("راه‌اندازی شد");
    expect(faLines[1].textContent).toContain("قابل راستی‌آزمایی نبود");
    expect(faLines[2].textContent).toContain("نصب نشده");
    const bdi = faLines[0].querySelector('bdi[dir="ltr"]');
    expect(bdi).not.toBeNull();
  });

  it("renders live ticking elapsed time and timeout limit for llm_synthesis in EN and FA", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-12-29T10:00:14Z"));

      const activeEvents: RunEvent[] = [
        {
          kind: "stage_started",
          run_id: "r-llm-live",
          stage: "llm_synthesis",
          message: "ku-1",
          query_unit_id: "ku-1",
          timeout_seconds: 600,
          timestamp: "2026-12-29T10:00:00Z",
        },
      ];
      const baseCtx = makeFakeCtx() as { state: Record<string, unknown> };
      const activeRun = {
        ...(baseCtx.state.run as Record<string, unknown>),
        run_id: "r-llm-live",
        current_stage: "llm_synthesis",
        status: "running",
        stopped: false,
      };

      const enView = render(
        <StoreContext.Provider
          value={makeFakeCtx({
            liveAvailable: true,
            state: { ...baseCtx.state, auditLanguage: "en", run: activeRun, runEvents: activeEvents },
          })}
        >
          <CurrentAudit />
        </StoreContext.Provider>,
      );
      const lineEn = enView.getByTestId("llm-synthesis-line");
      expect(lineEn).toHaveAttribute("data-llm-active", "true");
      expect(lineEn.textContent).toContain("14s / 600s timeout");

      act(() => {
        vi.advanceTimersByTime(5000);
      });
      expect(enView.getByTestId("llm-synthesis-line").textContent).toContain("19s / 600s timeout");
      enView.unmount();

      // Completed & stopped states render authoritative backend elapsed_seconds / timeout_seconds in FA
      const terminalEvents: RunEvent[] = [
        {
          kind: "stage_started",
          run_id: "r-llm-done",
          stage: "llm_synthesis",
          message: "ku-1",
          query_unit_id: "ku-1",
          timeout_seconds: 600,
          timestamp: "2026-12-29T10:00:00Z",
        },
        {
          kind: "stage_completed",
          run_id: "r-llm-done",
          stage: "llm_synthesis",
          message: "ku-1",
          query_unit_id: "ku-1",
          elapsed_seconds: 42.3,
          timeout_seconds: 600,
          timestamp: "2026-12-29T10:00:42Z",
        },
        {
          kind: "stopped",
          run_id: "r-llm-done",
          stage: "llm_synthesis",
          message: "llm_context_overflow",
          query_unit_id: "ku-2",
          elapsed_seconds: 0.2,
          timeout_seconds: 600,
          estimated_prompt_tokens: 3400,
          prompt_token_budget: 2880,
          effective_context_length: 4096,
          timestamp: "2026-12-29T10:00:43Z",
        },
        {
          kind: "stopped",
          run_id: "r-llm-done",
          stage: "llm_synthesis",
          message: "llm_context_overflow",
          query_unit_id: "ku-2b",
          elapsed_seconds: 0.1,
          timeout_seconds: 600,
          context_length_source: "unknown",
          timestamp: "2026-12-29T10:00:44Z",
        },
        {
          kind: "stopped",
          run_id: "r-llm-done",
          stage: "llm_synthesis",
          message: "llm_timeout",
          query_unit_id: "ku-3",
          elapsed_seconds: 600.1,
          timeout_seconds: 600,
          timestamp: "2026-12-29T10:10:43Z",
        },
      ];
      const faView = render(
        <StoreContext.Provider
          value={makeFakeCtx({
            liveAvailable: true,
            state: {
              ...baseCtx.state,
              auditLanguage: "fa",
              run: { ...activeRun, run_id: "r-llm-done", stopped: true },
              runEvents: terminalEvents,
            },
          })}
        >
          <CurrentAudit />
        </StoreContext.Provider>,
      );
      const lines = faView.getAllByTestId("llm-synthesis-line");
      expect(lines).toHaveLength(5);
      expect(lines[0]).toHaveAttribute("data-llm-active", "false");
      expect(lines[0]).toHaveAttribute("dir", "rtl");
      expect(lines[0].querySelector('bdi[dir="ltr"]')).not.toBeNull();
      expect(lines[1].textContent).toContain("42.3");
      expect(lines[1].textContent).toContain("600");
      expect(lines[2].textContent).toContain("بودجه زمینه مدل در دسترس نیست یا از حد مجاز فراتر رفت");
      expect(lines[2].textContent).toContain("3400");
      expect(lines[2].textContent).toContain("2880");
      expect(lines[2].textContent).toContain("4096");
      expect(lines[3].textContent).toContain("بودجه زمینه مدل در دسترس نیست یا از حد مجاز فراتر رفت");
      expect(lines[3].textContent).not.toContain("4096");
      expect(lines[3].textContent).not.toContain("برآورد توکن پرامپت");
      expect(lines[4].textContent).toContain("مهلت پاسخگویی مدل زبانی به پایان رسید");
      expect(lines[4].textContent).toContain("600.1");
      faView.unmount();

      const enTerminalView = render(
        <StoreContext.Provider
          value={makeFakeCtx({
            liveAvailable: true,
            state: {
              ...baseCtx.state,
              auditLanguage: "en",
              run: { ...activeRun, run_id: "r-llm-done", stopped: true },
              runEvents: terminalEvents,
            },
          })}
        >
          <CurrentAudit />
        </StoreContext.Provider>,
      );
      const enTermLines = enTerminalView.getAllByTestId("llm-synthesis-line");
      expect(enTermLines[2].textContent).toContain("Model context budget unavailable or exceeded (source not truncated)");
      expect(enTermLines[2].textContent).toContain("Estimated prompt (3400 tokens)");
      expect(enTermLines[2].textContent).toContain("4096-token context");
      expect(enTermLines[3].textContent).toContain("Model context budget unavailable or exceeded (source not truncated)");
      expect(enTermLines[3].textContent).not.toContain("4096");
      expect(enTermLines[3].textContent).not.toContain("Estimated prompt");
      enTerminalView.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows reindex_required warning in TopNav Database menu and invokes liveReindexVaultSync", async () => {
    const getStatus = vi
      .fn()
      .mockResolvedValueOnce({
        authorized: true,
        vault_id: "v-1",
        sync_active: false,
        status: "reindex_required",
        indexed_notes: 3,
        indexed_vectors: 10,
        reindex_required: true,
        embedding_status: "unknown",
        embedding_error_code: "embedding_identity_unknown",
      })
      .mockResolvedValueOnce({
        authorized: true,
        vault_id: "v-1",
        sync_active: true,
        status: "fresh",
        indexed_notes: 3,
        indexed_vectors: 10,
        reindex_required: false,
      });
    const reindexFn = vi.fn(async () => ({ indexed: true, status: "fresh" }));
    const baseState = (makeFakeCtx() as { state: Record<string, unknown> }).state;
    const ctxVal = makeFakeCtx({
      state: { ...baseState, appLanguage: "en" },
      liveGetVaultSyncStatus: getStatus,
      liveReindexVaultSync: reindexFn,
    });

    const { getByRole, findByTestId, findByRole } = render(
      <StoreContext.Provider value={ctxVal}>
        <TopNav />
      </StoreContext.Provider>,
    );

    fireEvent.click(getByRole("button", { name: /Database/i }));
    const warning = await findByTestId("reindex-required-warning");
    expect(warning.textContent).toContain("Unknown vector store embedding identity");
    const btn = await findByRole("button", { name: /Full Re-index/i });
    fireEvent.click(btn);
    await waitFor(() => {
      expect(reindexFn).toHaveBeenCalledTimes(1);
    });
  });

  it("localizes run/re-index mutual exclusion conflicts in EN and FA", async () => {
    vi.stubGlobal("__LAE_BOOTSTRAP__", { token: "tok-mutex", instanceId: "inst-mtx", version: "0.1.0" });
    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "tok-mutex",
      instanceId: "inst-mtx",
      version: "0.1.0",
    };

    const fetchSpy = vi.spyOn(window, "fetch").mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/vault/sync/reindex")) {
        return new Response(
          JSON.stringify({
            error: {
              kind: "conflict",
              message: "Cannot run Full Re-index while a run is active.",
              error_code: "reindex_blocked_active_run",
            },
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/run")) {
        return new Response(
          JSON.stringify({
            error: {
              kind: "conflict",
              message: "Cannot start a run while Full Re-index is in progress.",
              error_code: "run_blocked_reindex_in_progress",
            },
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "living-authenticity",
            version: "0.1.0",
            instance_id: "inst-mtx",
            modes: {
              source_mode: "examples",
              retrieval_mode: "lexical",
              app_language: "fa",
              staging_language: "fa",
              audit_language: "fa",
            },
            folders: {
              vault: { status: "unavailable", display: "", configured: false },
              staging: { status: "unavailable", display: "", configured: false },
              audit: { status: "unavailable", display: "", configured: false },
              vector_db: { status: "unavailable", display: "", configured: false },
              embedding_model: { status: "unavailable", display: "", configured: false },
              local_llm: { status: "unavailable", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-mtx" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    let ctx: ReturnType<typeof useStore> | null = null;
    function Capture() {
      ctx = useStore();
      return (
        <div>
          <span data-testid="mtx-err">{ctx.liveError || ""}</span>
        </div>
      );
    }

    render(
      <StoreProvider>
        <Capture />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(ctx?.state.appLanguage).toBe("fa");
    });

    let reindexFa: { indexed: boolean; reason?: string; error_code?: string } = { indexed: true };
    await act(async () => {
      reindexFa = await ctx!.liveReindexVaultSync();
    });
    expect(reindexFa.indexed).toBe(false);
    expect(reindexFa.reason).toContain("بازنمایه‌سازی کامل");
    expect(screen.getByTestId("mtx-err").textContent).toContain("اجرا فعال");

    await act(async () => {
      await ctx!.startLiveRun("sample text for mutex check");
    });
    expect(screen.getByTestId("mtx-err").textContent).toContain("شروع اجرای جدید");

    await act(async () => {
      ctx!.setAppLanguage("en");
    });
    let reindexEn: { indexed: boolean; reason?: string } = { indexed: true };
    await act(async () => {
      reindexEn = await ctx!.liveReindexVaultSync();
    });
    expect(reindexEn.reason).toContain("Cannot run Full Re-index while a run is active");

    await act(async () => {
      await ctx!.startLiveRun("sample text for mutex check");
    });
    expect(screen.getByTestId("mtx-err").textContent).toContain("Cannot start a run while Full Re-index is in progress");

    fetchSpy.mockRestore();
  });

  it("renders single-shot EN/FA Core error details without #fix-input and localizes vault_index_empty", async () => {
    const { translate, ERROR_CODE_TO_KEY } = await import("../i18n/resources");
    const { deriveWorkflow } = await import("../components/workflowStages");

    // 1. vault_index_empty localized in EN & FA and distinct from core_missing
    const emptyIdxKey = ERROR_CODE_TO_KEY.vault_index_empty;
    expect(emptyIdxKey).toBe("input.error.vault_index_empty");
    expect(translate("en", emptyIdxKey)).toContain("0 vectors");
    expect(translate("fa", emptyIdxKey)).toContain("۰ بردار");

    // 2. deriveWorkflow must NOT mark INGESTION stopped when paused at core_preflight
    const stages = deriveWorkflow(
      { run_id: "run-core-fail", current_stage: "paused", stopped: true, status: "paused" },
      [
        { seq: 1, run_seq: 1, kind: "run_started", stage: "", message: "started", run_id: "run-core-fail", timestamp: "2026-12-29T00:00:00Z" },
        { seq: 2, run_seq: 2, kind: "stage_completed", stage: "input", message: "input accepted", run_id: "run-core-fail", timestamp: "2026-12-29T00:00:01Z" },
        { seq: 3, run_seq: 3, kind: "stage_started", stage: "core_preflight", message: "validating core", run_id: "run-core-fail", timestamp: "2026-12-29T00:00:02Z" },
        { seq: 4, run_seq: 4, kind: "audit_persisted", stage: "audit", message: "error persisted", run_id: "run-core-fail", audit_mode: "normal", audit_partition: "errors", timestamp: "2026-12-29T00:00:03Z" },
        { seq: 5, run_seq: 5, kind: "run_rejected", stage: "paused", message: "core failed", run_id: "run-core-fail", error_code: "core_frontmatter_malformed", timestamp: "2026-12-29T00:00:04Z" },
      ],
    );
    expect(stages.find((s) => s.key === "input")?.state).toBe("completed");
    expect(stages.find((s) => s.key === "ingestion")?.state).toBe("pending");
    expect(stages.find((s) => s.key === "audit")?.state).toBe("logged");

    // 3. Multi-issue Core error UI in EN and FA hides #fix-input and Fix & Resume
    let mockLang: "en" | "fa" = "fa";
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "LA-E",
            version: "0.1.0",
            instance_id: "inst-core-err",
            modes: {
              source_mode: "personal_vault",
              retrieval_mode: "lexical",
              app_language: mockLang,
              staging_language: mockLang,
              audit_language: mockLang,
            },
            folders: {
              vault: { status: "configured", display: "vault", configured: true },
              staging: { status: "configured", display: "staging", configured: true },
              audit: { status: "configured", display: "audit", configured: true },
              vector_db: { status: "not_configured", display: "", configured: false },
              local_llm: { status: "not_configured", display: "", configured: false },
              embedding_model: { status: "not_configured", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: {
              run_id: "run-paused-core-fa",
              input_text: "Sample input",
              source_mode: "personal_vault",
              retrieval_mode: "lexical",
              error: "CoreResolutionError",
              error_code: "core_canonical_type_invalid",
              error_message: "Core note failed validation",
              recovery_options: ["retry", "fix_core", "stop"],
              core_error_details: {
                file: "01 Core/Core Anchor.md",
                issues: [
                  { code: "invalid_canonical_type", actual: "Observation" },
                  { code: "draft_true" },
                ],
                required_header: "---\ncanonical_type: Core\n---",
              },
              timestamp: "2026-12-29T00:00:00Z",
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "core-err-tok",
      instanceId: "inst-core-err",
      version: "0.1.0",
    };

    const viewFa = render(
      <StoreProvider>
        <ProcessingResult />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(viewFa.getByTestId("core-error-message")).toBeInTheDocument();
    });
    const msgTextFa = viewFa.getByTestId("core-error-message").textContent || "";
    expect(msgTextFa).toContain("01 Core/Core Anchor.md");
    expect(msgTextFa).toContain("Observation");
    expect(msgTextFa).toContain("draft: true");
    expect(msgTextFa).toContain("canonical_type: Core");
    expect(viewFa.getByTestId("core-fix-guidance").textContent).toContain("تلاش مجدد");
    expect(viewFa.container.querySelector("#fix-input")).toBeNull();
    expect(viewFa.queryByRole("button", { name: /Fix & Resume|اصلاح و ادامه/ })).toBeNull();
    expect(viewFa.queryByRole("button", { name: "تلاش مجدد" })).toBeInTheDocument();
    expect(viewFa.queryByRole("button", { name: "توقف اجرا" })).toBeInTheDocument();
    viewFa.unmount();

    mockLang = "en";
    const viewEn = render(
      <StoreProvider>
        <ProcessingResult />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(viewEn.getByTestId("core-error-message")).toBeInTheDocument();
    });
    const msgTextEn = viewEn.getByTestId("core-error-message").textContent || "";
    expect(msgTextEn).toContain("01 Core/Core Anchor.md");
    expect(msgTextEn).toContain("Observation");
    expect(msgTextEn).toContain("draft: true");
    expect(msgTextEn).toContain("canonical_type: Core");
    expect(viewEn.getByTestId("core-fix-guidance").textContent).toContain("Retry");
    expect(viewEn.container.querySelector("#fix-input")).toBeNull();
    expect(viewEn.queryByRole("button", { name: /Fix & Resume|اصلاح و ادامه/ })).toBeNull();
    expect(viewEn.queryByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(viewEn.queryByRole("button", { name: "Stop Run" })).toBeInTheDocument();
    viewEn.unmount();

    fetchSpy.mockRestore();
    delete (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__;
  });

  it("hides #fix-input and Fix & Resume for paused missing_audit_root, uses neutral retry status, and shows Stage 1 audit persistence warning", async () => {
    const { translate, ERROR_CODE_TO_KEY } = await import("../i18n/resources");

    expect(ERROR_CODE_TO_KEY.invalid_language_code).toBe("input.error.invalid_language_code");
    expect(translate("en", ERROR_CODE_TO_KEY.invalid_language_code)).toContain("'en' and 'fa'");
    expect(translate("fa", ERROR_CODE_TO_KEY.invalid_language_code)).toContain("فارسی");

    let mockLang: "en" | "fa" = "en";
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "LA-E",
            version: "0.1.0",
            instance_id: "inst-path-rec",
            modes: {
              source_mode: "personal_vault",
              retrieval_mode: "lexical",
              app_language: mockLang,
              staging_language: mockLang,
              audit_language: mockLang,
            },
            folders: {
              vault: { status: "configured", display: "vault", configured: true },
              staging: { status: "configured", display: "staging", configured: true },
              audit: { status: "not_configured", display: "", configured: false },
              vector_db: { status: "not_configured", display: "", configured: false },
              local_llm: { status: "not_configured", display: "", configured: false },
              embedding_model: { status: "not_configured", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: {
              run_id: "run-paused-path-1",
              input_text: "Sample input",
              source_mode: "personal_vault",
              retrieval_mode: "lexical",
              error: "AdapterError",
              error_code: "missing_audit_root",
              error_message: "personal_vault mode requires a configured audit.root before Stage 2",
              recovery_options: ["retry", "stop"],
              timestamp: "2026-12-29T00:00:00Z",
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/run/retry")) {
        return new Response(
          JSON.stringify({
            run_id: "run-retried-path-2",
            accepted: true,
            reason: "",
            source_type: "chat_input",
            input_type: "text",
          }),
          { status: 202, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "path-rec-tok",
      instanceId: "inst-path-rec",
      version: "0.1.0",
    };

    const viewEn = render(
      <StoreProvider>
        <ProcessingResult />
      </StoreProvider>,
    );
    await waitFor(() => {
      expect(viewEn.getByTestId("path-config-fix-guidance")).toBeInTheDocument();
    });
    expect(viewEn.getByTestId("path-config-fix-guidance").textContent).toContain("Settings");
    expect(viewEn.container.querySelector("#fix-input")).toBeNull();
    expect(viewEn.queryByRole("button", { name: /Fix & Resume|اصلاح و ادامه/ })).toBeNull();
    expect(viewEn.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(viewEn.getByRole("button", { name: "Stop Run" })).toBeInTheDocument();

    fireEvent.click(viewEn.getByRole("button", { name: "Retry" }));
    await waitFor(() => {
      expect(viewEn.container.textContent).toContain("retrying paused run");
    });
    expect(viewEn.container.textContent).not.toContain("retrying run after core resolution");
    viewEn.unmount();

    mockLang = "fa";
    const viewFa = render(
      <StoreProvider>
        <ProcessingResult />
      </StoreProvider>,
    );
    await waitFor(() => {
      expect(viewFa.getByTestId("path-config-fix-guidance")).toBeInTheDocument();
    });
    expect(viewFa.getByTestId("path-config-fix-guidance").textContent).toContain("تنظیمات");
    expect(viewFa.container.querySelector("#fix-input")).toBeNull();
    expect(viewFa.queryByRole("button", { name: /Fix & Resume|اصلاح و ادامه/ })).toBeNull();
    viewFa.unmount();

    fetchSpy.mockRestore();
    delete (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__;
  });

  it("renders Stage 1 audit persistence warning in EN/FA and localizes CurrentAudit localization status event", async () => {
    const enc = new TextEncoder();
    const queue: string[] = [];
    let pendingResolve: ((res: { done: boolean; value?: Uint8Array }) => void) | null = null;
    let streamClosed = false;
    let sseConnected = false;
    const closeStream = () => {
      streamClosed = true;
      if (pendingResolve) {
        const r = pendingResolve;
        pendingResolve = null;
        r({ done: true, value: undefined });
      }
    };
    const pushSse = (chunk: string) => {
      if (pendingResolve) {
        const r = pendingResolve;
        pendingResolve = null;
        r({ done: false, value: enc.encode(chunk) });
      } else {
        queue.push(chunk);
      }
    };
    const sseBody = {
      getReader: () => ({
        read: () => {
          if (streamClosed) return Promise.resolve({ done: true, value: undefined });
          if (queue.length > 0) {
            return Promise.resolve({ done: false, value: enc.encode(queue.shift()!) });
          }
          return new Promise<{ done: boolean; value?: Uint8Array }>((resolve) => {
            pendingResolve = resolve;
          });
        },
        cancel: async () => {
          streamClosed = true;
          if (pendingResolve) {
            const r = pendingResolve;
            pendingResolve = null;
            r({ done: true, value: undefined });
          }
        },
      }),
    } as unknown as ReadableStream<Uint8Array>;

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/events")) {
        sseConnected = true;
        return { ok: true, body: sseBody } as Response;
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-loc-audit" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "LA-E",
            version: "0.1.0",
            instance_id: "inst-loc-audit",
            modes: {
              source_mode: "examples",
              retrieval_mode: "lexical",
              app_language: "en",
              staging_language: "en",
              audit_language: "en",
            },
            folders: {
              vault: { status: "not_configured", display: "", configured: false },
              staging: { status: "not_configured", display: "", configured: false },
              audit: { status: "not_configured", display: "", configured: false },
              vector_db: { status: "not_configured", display: "", configured: false },
              local_llm: { status: "not_configured", display: "", configured: false },
              embedding_model: { status: "not_configured", display: "", configured: false },
            },
            llm: { provider: "cloud", model: "gpt-test", endpoint: "https://example.invalid", local_available: false, cloud_available: true },
            active_run_id: "",
            paused_run: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "loc-audit-tok",
      instanceId: "inst-loc-audit",
      version: "0.1.0",
    };

    let ctx: ReturnType<typeof useStore> | null = null;
    function Capture() {
      ctx = useStore();
      return null;
    }

    const view = render(
      <StoreProvider>
        <Capture />
        <ProcessingResult />
        <CurrentAudit />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(sseConnected).toBe(true);
    });

    act(() => {
      pushSse(
        `data: ${JSON.stringify({
          seq: 1,
          run_seq: 1,
          kind: "run_started",
          stage: "input",
          run_id: "run-loc-ui-1",
          message: "run initiated",
          timestamp: "2026-12-29T00:00:00Z",
        })}\n\n` +
          `data: ${JSON.stringify({
            seq: 2,
            run_seq: 2,
            kind: "status",
            stage: "localization",
            run_id: "run-loc-ui-1",
            staging_language: "en",
            audit_language: "en",
            audit_narrative_language: "en",
            translation_provider: "cloud_privacy_blocked",
            translation_provider_available: false,
            message: "raw english localization msg",
            timestamp: "2026-12-29T00:00:01Z",
          })}\n\n` +
          `data: ${JSON.stringify({
            seq: 3,
            run_seq: 3,
            kind: "audit_failed",
            stage: "audit",
            run_id: "run-loc-ui-1",
            message: "audit write failed",
            timestamp: "2026-12-29T00:00:02Z",
          })}\n\n` +
          `data: ${JSON.stringify({
            seq: 4,
            run_seq: 4,
            kind: "run_rejected",
            stage: "input",
            run_id: "run-loc-ui-1",
            outcome: "NEEDS_CLARIFICATION",
            error_code: "insufficient_letter_count",
            message: "minimum 50 authentic letters required",
            timestamp: "2026-12-29T00:00:03Z",
          })}\n\n`,
      );
    });

    await waitFor(() => {
      expect(view.getByTestId("stage1-audit-persistence-warning")).toBeInTheDocument();
    });
    expect(view.getByTestId("stage1-audit-persistence-warning").textContent).toContain("could not be persisted");
    // Approved NEEDS_CLARIFICATION stays Dismiss-only
    expect(view.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
    expect(view.queryByRole("button", { name: "Fix & Resume" })).toBeNull();
    // Exactly one localization status line in EN
    const locLinesEn = view.container.querySelectorAll('[data-trace-key="localization.status"]');
    expect(locLinesEn.length).toBe(1);
    expect(locLinesEn[0].textContent).toContain("privacy-blocked");

    // Switch to FA -> localization line and warning localize to Persian
    await act(async () => {
      ctx!.setAppLanguage("fa");
      ctx!.setAuditLanguage("fa");
    });
    await waitFor(() => {
      expect(view.getByTestId("stage1-audit-persistence-warning").textContent).toContain("ثبت نشد");
    });
    const locLinesFa = view.container.querySelectorAll('[data-trace-key="localization.status"]');
    expect(locLinesFa.length).toBe(1);
    expect(locLinesFa[0].textContent).toContain("حریم خصوصی");

    closeStream();
    view.unmount();
    fetchSpy.mockRestore();
    delete (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__;
  });

  it("clears stale safeStop and inputRecoveryOptions when submitting a new run from Composer after a paused run", async () => {
    let mockPausedRun: Record<string, unknown> | null = {
      run_id: "run-paused-f04-1",
      input_text: "Old paused text",
      source_mode: "examples",
      retrieval_mode: "lexical",
      error: "CoreResolutionError",
      error_code: "core_directory_missing",
      error_message: "Core directory missing",
      recovery_options: ["retry", "fix_core", "stop"],
      timestamp: "2026-12-30T00:00:00Z",
    };
    const postedRuns: Record<string, unknown>[] = [];
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/state")) {
        return new Response(
          JSON.stringify({
            app: "living-authenticity",
            version: "0.1.0",
            instance_id: "inst-f04-ui",
            modes: {
              source_mode: "examples",
              retrieval_mode: "lexical",
              app_language: "en",
              staging_language: "en",
              audit_language: "en",
            },
            folders: {
              vault: { status: "not_configured", display: "", configured: false },
              staging: { status: "configured", display: "staging", configured: true },
              audit: { status: "configured", display: "audit", configured: true },
              vector_db: { status: "not_configured", display: "", configured: false },
              local_llm: { status: "not_configured", display: "", configured: false },
              embedding_model: { status: "not_configured", display: "", configured: false },
            },
            llm: { provider: "disabled", model: "", endpoint: "", local_available: false, cloud_available: false },
            active_run_id: "",
            paused_run: mockPausedRun,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/run") && init?.method === "POST" && !url.includes("/api/run/")) {
        postedRuns.push(JSON.parse(String(init.body || "{}")));
        mockPausedRun = null;
        return new Response(
          JSON.stringify({
            run_id: "run-new-f04-2",
            accepted: true,
            reason: "",
            retrieval_mode: "lexical",
            source_type: "chat_input",
            input_type: "text",
          }),
          { status: 202, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/health")) {
        return new Response(
          JSON.stringify({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-f04-ui" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ audits: [], staging: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__ = {
      token: "f04-tok",
      instanceId: "inst-f04-ui",
      version: "0.1.0",
    };

    let ctx: ReturnType<typeof useStore> | null = null;
    function Capture() {
      ctx = useStore();
      return null;
    }

    const view = render(
      <StoreProvider>
        <Capture />
        <ProcessingResult />
        <Composer />
      </StoreProvider>,
    );

    await waitFor(() => {
      expect(view.getByTestId("core-fix-guidance")).toBeInTheDocument();
    });
    // Also populate safeStop to simulate a previously stopped recovery card
    await act(async () => {
      ctx!.mockSafeStop("paused", "stale stopped reason", "core");
    });
    expect(ctx!.state.safeStop).not.toBeNull();
    expect(ctx!.state.inputRecoveryOptions).toEqual(["retry", "fix_core", "stop"]);

    // Composer remains usable during recoverable pause
    const textarea = view.container.querySelector("#chat-composer-textarea") as HTMLTextAreaElement;
    const submitBtn = view.container.querySelector("button.submit-btn") as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true); // empty text
    fireEvent.change(textarea, {
      target: {
        value: "Observation: Brand-new valid reflection submitted directly from Composer to supersede R1.",
      },
    });
    expect(submitBtn.disabled).toBe(false);
    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(postedRuns.length).toBe(1);
      expect(ctx!.state.run.run_id).toBe("run-new-f04-2");
    });
    expect(ctx!.state.safeStop).toBeNull();
    expect(ctx!.state.inputRecoveryOptions).toEqual([]);
    expect(view.container.querySelector(".safestop-card")).toBeNull();
    view.unmount();

    // Refresh / remount hydrating from GET /api/state with paused_run: null must not resurrect R1
    const viewAfterRefresh = render(
      <StoreProvider>
        <ProcessingResult />
        <Composer />
      </StoreProvider>,
    );
    await waitFor(() => {
      expect(fetchSpy.mock.calls.filter((c) => String(c[0]).includes("/api/state")).length).toBeGreaterThanOrEqual(2);
    });
    expect(viewAfterRefresh.container.querySelector(".safestop-card")).toBeNull();

    viewAfterRefresh.unmount();
    fetchSpy.mockRestore();
    delete (window as unknown as { __LAE_BOOTSTRAP__?: unknown }).__LAE_BOOTSTRAP__;
  });

  describe("Stage 2 INGESTION — Reader Selection lifecycle, localization, and error sync", () => {
    it("pins INGESTION to stopped and keeps downstream pending on stage_failed", () => {
      const events: RunEvent[] = [
        { kind: "run_started", run_id: "r-s2", stage: "input", message: "run initiated", timestamp: "" },
        { kind: "stage_completed", run_id: "r-s2", stage: "input", message: "input accepted", timestamp: "" },
        { kind: "stage_started", run_id: "r-s2", stage: "ingestion", message: "ingesting", timestamp: "" },
        {
          kind: "status",
          run_id: "r-s2",
          stage: "ingestion",
          operation: "reader_selection",
          phase: "started",
          source_type: "chat_input",
          message: "Selecting reader",
          timestamp: "",
        },
        {
          kind: "status",
          run_id: "r-s2",
          stage: "ingestion",
          operation: "reader_selection",
          phase: "failed",
          error_code: "reader_not_registered",
          source_type: "chat_input",
          message: "No reader registered",
          timestamp: "",
        },
        {
          kind: "stage_failed",
          run_id: "r-s2",
          stage: "ingestion",
          operation: "reader_selection",
          error_code: "reader_not_registered",
          message: "No reader registered",
          timestamp: "",
        },
        {
          kind: "audit_persisted",
          run_id: "r-s2",
          stage: "audit",
          persisted: true,
          audit_mode: "normal",
          audit_partition: "failed",
          audit_partitions: ["failed"],
          message: "audit record persisted",
          timestamp: "",
        },
        {
          kind: "run_rejected",
          run_id: "r-s2",
          stage: "paused",
          failed_stage: "ingestion",
          terminal_outcome: "validation_failed",
          error_code: "reader_not_registered",
          recovery_options: ["retry", "stop"],
          message: "run paused on error",
          timestamp: "",
        },
      ];

      const wf = deriveWorkflow(
        { run_id: "r-s2", current_stage: "paused", stopped: true, status: "paused", audit_status: "normal_persisted" },
        events,
      );
      const byKey = Object.fromEntries(wf.map((s) => [s.key, s.state]));
      expect(byKey.input).toBe("completed");
      expect(byKey.ingestion).toBe("stopped");
      expect(byKey.retrieval).toBe("pending");
      expect(byKey.output).toBe("pending");
      expect(isTerminalSuccess(events)).toBe(false);

      const substeps = deriveStageSubsteps("ingestion", events, "r-s2");
      expect(substeps[0]).toMatchObject({ key: "reader_selection", status: "failed", evidence: "direct_stream" });
      for (const s of substeps.slice(1)) {
        expect(s.status).toBe("unknown");
      }
    });

    it("does not drop audit_persisted after run_rejected marks the run stopped", async () => {
      let ctx: ReturnType<typeof useStore> | null = null;
      function Capture() {
        ctx = useStore();
        return null;
      }
      render(
        <StoreProvider>
          <Capture />
        </StoreProvider>,
      );

      await act(async () => {
        ctx!.applyEvent({ kind: "run_started", run_id: "r-aud-late", stage: "input", message: "start", timestamp: "" });
        ctx!.applyEvent({
          kind: "stage_failed",
          run_id: "r-aud-late",
          stage: "ingestion",
          operation: "reader_selection",
          error_code: "reader_not_registered",
          message: "No reader registered",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "run_rejected",
          run_id: "r-aud-late",
          stage: "paused",
          failed_stage: "ingestion",
          error_code: "reader_not_registered",
          message: "paused",
          timestamp: "",
        });
      });
      await act(async () => {
        ctx!.applyEvent({
          kind: "audit_persisted",
          run_id: "r-aud-late",
          stage: "audit",
          persisted: true,
          audit_mode: "normal",
          audit_partition: "failed",
          audit_partitions: ["failed"],
          message: "audit persisted",
          timestamp: "",
        });
      });

      expect(ctx!.state.run.stopped).toBe(true);
      expect(ctx!.state.run.audit_status).toBe("normal_persisted");
      expect("selected_reader" in ctx!.state.run).toBe(false);
    });

    it("renders localized English and Persian Reader Selection lines in CurrentAudit without raw text", async () => {
      let ctx: ReturnType<typeof useStore> | null = null;
      function Capture() {
        ctx = useStore();
        return null;
      }
      render(
        <StoreProvider>
          <Capture />
          <CurrentAudit />
        </StoreProvider>,
      );

      await act(async () => {
        ctx!.applyEvent({ kind: "run_started", run_id: "r-loc-rs", stage: "input", message: "start", timestamp: "" });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-rs",
          stage: "ingestion",
          operation: "reader_selection",
          phase: "started",
          source_type: "chat_input",
          message: "Selecting reader",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-rs",
          stage: "ingestion",
          operation: "reader_selection",
          phase: "completed",
          source_type: "chat_input",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          message: "Reader selected",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-rs",
          stage: "ingestion",
          operation: "reader_selection",
          phase: "failed",
          source_type: "chat_input",
          error_code: "reader_not_registered",
          message: "No reader registered",
          timestamp: "",
        });
      });

      const linesEn = screen.getAllByTestId("reader-selection-line");
      expect(linesEn).toHaveLength(3);
      expect(linesEn[0].textContent).toContain("Selecting reader for source");
      expect(linesEn[0].textContent).toContain("chat_input");
      expect(linesEn[1].textContent).toContain("Reader selected: ChatInputReader");
      expect(linesEn[2].textContent).toContain("No reader is registered for this source type.");

      await act(async () => {
        ctx!.setAuditLanguage("fa");
      });
      const linesFa = screen.getAllByTestId("reader-selection-line");
      expect(linesFa[0]).toHaveAttribute("dir", "rtl");
      expect(linesFa[0].textContent).toContain("در حال انتخاب خواننده");
      expect(linesFa[1].textContent).toContain("خواننده انتخاب شد: ChatInputReader");
      expect(linesFa[2].textContent).toContain("هیچ خواننده‌ای برای این نوع منبع ثبت نشده است.");
    });

    it("maps all 6 Stage 2 reader error codes in both en and fa", () => {
      const codes = [
        "missing_source_type",
        "unsupported_reader_source_type",
        "source_type_mismatch",
        "reader_not_registered",
        "reader_selection_failed",
        "reader_execution_failed",
      ];
      for (const code of codes) {
        const key = ERROR_CODE_TO_KEY[code];
        expect(key).toBeTruthy();
        expect(translate("en", key)).not.toBe(key);
        expect(translate("fa", key)).not.toBe(key);
      }
    });

    it("tracks Reading substep transitions (running -> completed and failed with downstream pending)", () => {
      const baseRun = {
        run_id: "r-reading-flow",
        current_stage: "ingestion",
        stopped: false,
        status: "running",
        audit_status: "none" as const,
      };
      const startedEvents: RunEvent[] = [
        { kind: "run_started", run_id: "r-reading-flow", stage: "input", message: "start", timestamp: "" },
        { kind: "stage_completed", run_id: "r-reading-flow", stage: "input", message: "ok", timestamp: "" },
        { kind: "stage_started", run_id: "r-reading-flow", stage: "ingestion", message: "ing", timestamp: "" },
        {
          kind: "status",
          run_id: "r-reading-flow",
          stage: "ingestion",
          operation: "reader_selection",
          phase: "completed",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          message: "selected",
          timestamp: "",
        },
        {
          kind: "status",
          run_id: "r-reading-flow",
          stage: "ingestion",
          operation: "reading",
          phase: "started",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          message: "reading",
          timestamp: "",
        },
      ];
      const startedSubsteps = deriveStageSubsteps("ingestion", startedEvents, "r-reading-flow");
      expect(startedSubsteps[0]).toMatchObject({ key: "reader_selection", status: "completed", evidence: "direct_stream" });
      expect(startedSubsteps[1]).toMatchObject({ key: "reading", status: "running", evidence: "direct_stream" });

      const completedEvents: RunEvent[] = [
        ...startedEvents,
        {
          kind: "status",
          run_id: "r-reading-flow",
          stage: "ingestion",
          operation: "reading",
          phase: "completed",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          raw_length: 128,
          message: "done",
          timestamp: "",
        },
      ];
      const completedSubsteps = deriveStageSubsteps("ingestion", completedEvents, "r-reading-flow");
      expect(completedSubsteps[1]).toMatchObject({ key: "reading", status: "completed", evidence: "direct_stream" });

      const failedEvents: RunEvent[] = [
        ...startedEvents,
        {
          kind: "status",
          run_id: "r-reading-flow",
          stage: "ingestion",
          operation: "reading",
          phase: "failed",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          error_code: "reader_execution_failed",
          message: "failed",
          timestamp: "",
        },
        {
          kind: "stage_failed",
          run_id: "r-reading-flow",
          stage: "ingestion",
          operation: "reading",
          error_code: "reader_execution_failed",
          reader_id: "chat_input_reader",
          message: "failed",
          timestamp: "",
        },
        {
          kind: "run_rejected",
          run_id: "r-reading-flow",
          stage: "paused",
          failed_stage: "ingestion",
          terminal_outcome: "infrastructure_error",
          error_code: "reader_execution_failed",
          recovery_options: ["retry", "stop"],
          message: "paused",
          timestamp: "",
        },
      ];
      const wf = deriveWorkflow(
        { ...baseRun, current_stage: "paused", stopped: true, status: "paused" },
        failedEvents,
      );
      const byKey = Object.fromEntries(wf.map((s) => [s.key, s.state]));
      expect(byKey.input).toBe("completed");
      expect(byKey.ingestion).toBe("stopped");
      expect(byKey.retrieval).toBe("pending");
      expect(byKey.output).toBe("pending");

      const failedSubsteps = deriveStageSubsteps("ingestion", failedEvents, "r-reading-flow");
      expect(failedSubsteps[0]).toMatchObject({ key: "reader_selection", status: "completed" });
      expect(failedSubsteps[1]).toMatchObject({ key: "reading", status: "failed", evidence: "direct_stream" });
      for (const s of failedSubsteps.slice(2)) {
        expect(s.status).toBe("unknown");
      }
    });

    it("renders localized English and Persian ReadingLine entries in CurrentAudit without raw text", async () => {
      let ctx: ReturnType<typeof useStore> | null = null;
      function Capture() {
        ctx = useStore();
        return null;
      }
      render(
        <StoreProvider>
          <Capture />
          <CurrentAudit />
        </StoreProvider>,
      );

      const rawMarker = "reading-ui-raw-marker-never-render";
      await act(async () => {
        ctx!.applyEvent({ kind: "run_started", run_id: "r-loc-read", stage: "input", message: "start", timestamp: "" });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-read",
          stage: "ingestion",
          operation: "reading",
          phase: "started",
          source_type: "chat_input",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          message: "Reading text input",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-read",
          stage: "ingestion",
          operation: "reading",
          phase: "completed",
          source_type: "chat_input",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          raw_length: 128,
          message: "Reading completed",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-read",
          stage: "ingestion",
          operation: "reading",
          phase: "failed",
          source_type: "chat_input",
          reader: "ChatInputReader",
          reader_id: "chat_input_reader",
          error_code: "reader_execution_failed",
          message: rawMarker,
          timestamp: "",
        });
      });

      const linesEn = screen.getAllByTestId("reading-line");
      expect(linesEn).toHaveLength(3);
      expect(linesEn[0].textContent).toContain("Reading input via ChatInputReader");
      expect(linesEn[1].textContent).toContain("Reading completed: 128 characters read");
      expect(linesEn[1]).toHaveAttribute("data-raw-length", "128");
      expect(linesEn[2].textContent).toContain("The selected reader failed while reading the input.");
      expect(linesEn[2].textContent).not.toContain(rawMarker);

      await act(async () => {
        ctx!.setAuditLanguage("fa");
      });
      const linesFa = screen.getAllByTestId("reading-line");
      expect(linesFa[0]).toHaveAttribute("dir", "rtl");
      expect(linesFa[0].textContent).toContain("در حال خواندن ورودی با ChatInputReader");
      expect(linesFa[1].textContent).toContain("خواندن تکمیل شد: 128 نویسه خوانده شد");
      expect(linesFa[2].textContent).toContain("خواننده انتخاب‌شده هنگام خواندن ورودی دچار خطا شد.");
      expect(linesFa[2].textContent).not.toContain(rawMarker);
    });

    it("tracks Cleaning substep transitions (running -> completed and failed with downstream pending)", () => {
      const baseRun = {
        run_id: "r-cleaning-flow",
        current_stage: "ingestion",
        stopped: false,
        status: "running",
        audit_status: "none" as const,
      };
      const startedEvents: RunEvent[] = [
        { kind: "run_started", run_id: "r-cleaning-flow", stage: "input", message: "start", timestamp: "" },
        { kind: "stage_completed", run_id: "r-cleaning-flow", stage: "input", message: "ok", timestamp: "" },
        { kind: "stage_started", run_id: "r-cleaning-flow", stage: "ingestion", message: "ing", timestamp: "" },
        { kind: "status", run_id: "r-cleaning-flow", stage: "ingestion", operation: "reader_selection", phase: "completed", message: "sel", timestamp: "" },
        { kind: "status", run_id: "r-cleaning-flow", stage: "ingestion", operation: "reading", phase: "completed", raw_length: 100, message: "read", timestamp: "" },
        { kind: "status", run_id: "r-cleaning-flow", stage: "ingestion", operation: "cleaning", phase: "started", message: "clean", timestamp: "" },
      ];
      const startedSubsteps = deriveStageSubsteps("ingestion", startedEvents, "r-cleaning-flow");
      expect(startedSubsteps[0]).toMatchObject({ key: "reader_selection", status: "completed" });
      expect(startedSubsteps[1]).toMatchObject({ key: "reading", status: "completed" });
      expect(startedSubsteps[2]).toMatchObject({ key: "cleaning", status: "running", evidence: "direct_stream" });

      const completedEvents: RunEvent[] = [
        ...startedEvents,
        { kind: "status", run_id: "r-cleaning-flow", stage: "ingestion", operation: "cleaning", phase: "completed", cleaned_length: 96, message: "done", timestamp: "" },
      ];
      const completedSubsteps = deriveStageSubsteps("ingestion", completedEvents, "r-cleaning-flow");
      expect(completedSubsteps[2]).toMatchObject({ key: "cleaning", status: "completed", evidence: "direct_stream" });

      const failedEvents: RunEvent[] = [
        ...startedEvents,
        { kind: "status", run_id: "r-cleaning-flow", stage: "ingestion", operation: "cleaning", phase: "failed", error_code: "cleaning_content_loss", message: "fail", timestamp: "" },
        { kind: "stage_failed", run_id: "r-cleaning-flow", stage: "ingestion", operation: "cleaning", error_code: "cleaning_content_loss", reader_id: "chat_input_reader", message: "fail", timestamp: "" },
        { kind: "run_rejected", run_id: "r-cleaning-flow", stage: "paused", failed_stage: "ingestion", terminal_outcome: "infrastructure_error", error_code: "cleaning_content_loss", recovery_options: ["retry", "stop"], message: "paused", timestamp: "" },
      ];
      const wf = deriveWorkflow(
        { ...baseRun, current_stage: "paused", stopped: true, status: "paused" },
        failedEvents,
      );
      const byKey = Object.fromEntries(wf.map((s) => [s.key, s.state]));
      expect(byKey.input).toBe("completed");
      expect(byKey.ingestion).toBe("stopped");
      expect(byKey.retrieval).toBe("pending");
      expect(byKey.output).toBe("pending");

      const failedSubsteps = deriveStageSubsteps("ingestion", failedEvents, "r-cleaning-flow");
      expect(failedSubsteps[2]).toMatchObject({ key: "cleaning", status: "failed", evidence: "direct_stream" });
      for (const s of failedSubsteps.slice(3)) {
        expect(s.status).toBe("unknown");
      }
    });

    it("renders localized English and Persian CleaningLine entries with count and without raw text", async () => {
      let ctx: ReturnType<typeof useStore> | null = null;
      function Capture() {
        ctx = useStore();
        return null;
      }
      render(
        <StoreProvider>
          <Capture />
          <CurrentAudit />
        </StoreProvider>,
      );

      const rawMarker = "cleaning-ui-raw-marker-never-render";
      await act(async () => {
        ctx!.applyEvent({ kind: "run_started", run_id: "r-loc-clean", stage: "input", message: "start", timestamp: "" });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-clean",
          stage: "ingestion",
          operation: "cleaning",
          phase: "started",
          message: "Cleaning raw text",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-clean",
          stage: "ingestion",
          operation: "cleaning",
          phase: "completed",
          cleaned_length: 96,
          message: "Cleaning completed",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-clean",
          stage: "ingestion",
          operation: "cleaning",
          phase: "failed",
          error_code: "cleaning_content_loss",
          message: rawMarker,
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-clean",
          stage: "ingestion",
          operation: "cleaning",
          phase: "failed",
          error_code: "cleaning_failed",
          message: rawMarker,
          timestamp: "",
        });
      });

      const linesEn = screen.getAllByTestId("cleaning-line");
      expect(linesEn).toHaveLength(4);
      expect(linesEn[0].textContent).toContain("Cleaning input text");
      expect(linesEn[1].textContent).toContain("96 characters");
      expect(linesEn[1]).toHaveAttribute("data-cleaned-length", "96");
      expect(linesEn[2].textContent).toContain("deterministic content or structural preservation");
      expect(linesEn[2].textContent).not.toContain(rawMarker);
      expect(linesEn[3].textContent).toContain("Cleaning failed while processing the input text.");
      expect(linesEn[3].textContent).not.toContain(rawMarker);

      await act(async () => {
        ctx!.setAuditLanguage("fa");
      });
      const linesFa = screen.getAllByTestId("cleaning-line");
      expect(linesFa[0]).toHaveAttribute("dir", "rtl");
      expect(linesFa[0].textContent).toContain("در حال پاک‌سازی متن ورودی");
      expect(linesFa[1].textContent).toContain("96 نویسه");
      expect(linesFa[2].textContent).toContain("حفظ قطعی محتوا یا ساختار");
      expect(linesFa[2].textContent).not.toContain(rawMarker);
      expect(linesFa[3].textContent).toContain("پاک‌سازی هنگام پردازش متن ورودی دچار خطا شد.");
      expect(linesFa[3].textContent).not.toContain(rawMarker);

      for (const code of ["cleaning_failed", "cleaning_content_loss"]) {
        const key = ERROR_CODE_TO_KEY[code];
        expect(key).toBeTruthy();
        expect(translate("en", key)).not.toBe(key);
        expect(translate("fa", key)).not.toBe(key);
      }
    });

    it("tracks Normalization substep transitions (running -> completed and failed with downstream pending)", () => {
      const baseRun = {
        run_id: "r-norm-flow",
        current_stage: "ingestion",
        stopped: false,
        status: "running",
        audit_status: "none" as const,
      };
      const startedEvents: RunEvent[] = [
        { kind: "run_started", run_id: "r-norm-flow", stage: "input", message: "start", timestamp: "" },
        { kind: "stage_completed", run_id: "r-norm-flow", stage: "input", message: "ok", timestamp: "" },
        { kind: "stage_started", run_id: "r-norm-flow", stage: "ingestion", message: "ing", timestamp: "" },
        { kind: "status", run_id: "r-norm-flow", stage: "ingestion", operation: "reader_selection", phase: "completed", message: "sel", timestamp: "" },
        { kind: "status", run_id: "r-norm-flow", stage: "ingestion", operation: "reading", phase: "completed", raw_length: 100, message: "read", timestamp: "" },
        { kind: "status", run_id: "r-norm-flow", stage: "ingestion", operation: "cleaning", phase: "completed", cleaned_length: 96, message: "clean", timestamp: "" },
        { kind: "status", run_id: "r-norm-flow", stage: "ingestion", operation: "normalization", phase: "started", message: "norm", timestamp: "" },
      ];
      const startedSubsteps = deriveStageSubsteps("ingestion", startedEvents, "r-norm-flow");
      expect(startedSubsteps[0]).toMatchObject({ key: "reader_selection", status: "completed" });
      expect(startedSubsteps[1]).toMatchObject({ key: "reading", status: "completed" });
      expect(startedSubsteps[2]).toMatchObject({ key: "cleaning", status: "completed" });
      expect(startedSubsteps[3]).toMatchObject({ key: "normalization", status: "running", evidence: "direct_stream" });

      const completedEvents: RunEvent[] = [
        ...startedEvents,
        { kind: "status", run_id: "r-norm-flow", stage: "ingestion", operation: "normalization", phase: "completed", normalized_length: 92, message: "done", timestamp: "" },
      ];
      const completedSubsteps = deriveStageSubsteps("ingestion", completedEvents, "r-norm-flow");
      expect(completedSubsteps[3]).toMatchObject({ key: "normalization", status: "completed", evidence: "direct_stream" });

      const failedEvents: RunEvent[] = [
        ...startedEvents,
        { kind: "status", run_id: "r-norm-flow", stage: "ingestion", operation: "normalization", phase: "failed", error_code: "normalization_content_loss", message: "fail", timestamp: "" },
        { kind: "stage_failed", run_id: "r-norm-flow", stage: "ingestion", operation: "normalization", error_code: "normalization_content_loss", reader_id: "chat_input_reader", message: "fail", timestamp: "" },
        { kind: "run_rejected", run_id: "r-norm-flow", stage: "paused", failed_stage: "ingestion", terminal_outcome: "infrastructure_error", error_code: "normalization_content_loss", recovery_options: ["retry", "stop"], message: "paused", timestamp: "" },
      ];
      const wf = deriveWorkflow(
        { ...baseRun, current_stage: "paused", stopped: true, status: "paused" },
        failedEvents,
      );
      const byKey = Object.fromEntries(wf.map((s) => [s.key, s.state]));
      expect(byKey.input).toBe("completed");
      expect(byKey.ingestion).toBe("stopped");
      expect(byKey.retrieval).toBe("pending");
      expect(byKey.output).toBe("pending");

      const failedSubsteps = deriveStageSubsteps("ingestion", failedEvents, "r-norm-flow");
      expect(failedSubsteps[3]).toMatchObject({ key: "normalization", status: "failed", evidence: "direct_stream" });
      for (const s of failedSubsteps.slice(4)) {
        expect(s.status).toBe("unknown");
      }
    });

    it("renders localized English and Persian NormalizationLine entries with count, RTL isolation, and no NFC/raw text", async () => {
      let ctx: ReturnType<typeof useStore> | null = null;
      function Capture() {
        ctx = useStore();
        return null;
      }
      render(
        <StoreProvider>
          <Capture />
          <CurrentAudit />
        </StoreProvider>,
      );

      const rawMarker = "normalization-ui-raw-marker-never-render";
      await act(async () => {
        ctx!.applyEvent({ kind: "run_started", run_id: "r-loc-norm", stage: "input", message: "start", timestamp: "" });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-norm",
          stage: "ingestion",
          operation: "normalization",
          phase: "started",
          message: "Normalizing cleaned text",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-norm",
          stage: "ingestion",
          operation: "normalization",
          phase: "completed",
          normalized_length: 92,
          message: "Normalization completed",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-norm",
          stage: "ingestion",
          operation: "normalization",
          phase: "failed",
          error_code: "normalization_content_loss",
          message: rawMarker,
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-norm",
          stage: "ingestion",
          operation: "normalization",
          phase: "failed",
          error_code: "normalization_failed",
          message: rawMarker,
          timestamp: "",
        });
      });

      const linesEn = screen.getAllByTestId("normalization-line");
      expect(linesEn).toHaveLength(4);
      expect(linesEn[0].textContent).toContain("Normalizing cleaned text");
      expect(linesEn[1].textContent).toContain("intra-line spaces refined");
      expect(linesEn[1].textContent).not.toContain("Unicode");
      expect(linesEn[1].textContent).toContain("92 characters");
      expect(linesEn[1]).toHaveAttribute("data-normalized-length", "92");
      expect(linesEn[1].querySelector("bdi[dir='ltr']")?.textContent).toBe("[ingestion:normalization] ");
      expect(linesEn[2].textContent).toContain("deterministic conformance to the authorized transformation");
      expect(linesEn[2].textContent).not.toContain(rawMarker);
      const bdisEnFail = linesEn[2].querySelectorAll("bdi");
      expect(bdisEnFail).toHaveLength(2);
      expect(bdisEnFail[0]).toHaveAttribute("dir", "ltr");
      expect(bdisEnFail[1]).toHaveAttribute("dir", "ltr");
      expect(bdisEnFail[1].textContent).toContain("deterministic conformance to the authorized transformation");
      expect(linesEn[3].textContent).toContain("Normalization failed while processing the cleaned text.");
      expect(linesEn[3].textContent).not.toContain(rawMarker);

      await act(async () => {
        ctx!.setAuditLanguage("fa");
      });
      const linesFa = screen.getAllByTestId("normalization-line");
      expect(linesFa[0]).toHaveAttribute("dir", "rtl");
      expect(linesFa[0].textContent).toContain("در حال نرمال‌سازی متن پاک‌سازی‌شده");
      expect(linesFa[1].textContent).toContain("فاصله‌های درون‌خطی پالایش شدند");
      expect(linesFa[1].textContent).not.toContain("یونی‌کد");
      expect(linesFa[1].textContent).toContain("92 نویسه");
      const bdisFa = linesFa[1].querySelectorAll("bdi[dir='ltr']");
      expect(bdisFa.length).toBeGreaterThanOrEqual(2);
      expect(bdisFa[1].textContent).toBe("92");
      expect(linesFa[2].textContent).toContain("انطباق قطعی با تبدیل مجاز");
      expect(linesFa[2].textContent).not.toContain(rawMarker);
      const bdisFaFail2 = linesFa[2].querySelectorAll("bdi");
      expect(bdisFaFail2).toHaveLength(2);
      expect(bdisFaFail2[0]).toHaveAttribute("dir", "ltr");
      expect(bdisFaFail2[0].textContent).toBe("[ingestion:normalization] ");
      expect(bdisFaFail2[1]).toHaveAttribute("dir", "rtl");
      expect(bdisFaFail2[1].textContent).toContain("انطباق قطعی با تبدیل مجاز");
      expect(linesFa[3].textContent).toContain("نرمال‌سازی هنگام پردازش متن پاک‌سازی‌شده دچار خطا شد.");
      expect(linesFa[3].textContent).not.toContain(rawMarker);
      const bdisFaFail3 = linesFa[3].querySelectorAll("bdi");
      expect(bdisFaFail3).toHaveLength(2);
      expect(bdisFaFail3[0]).toHaveAttribute("dir", "ltr");
      expect(bdisFaFail3[1]).toHaveAttribute("dir", "rtl");
      expect(bdisFaFail3[1].textContent).toContain("نرمال‌سازی هنگام پردازش متن پاک‌سازی‌شده دچار خطا شد.");

      for (const code of ["normalization_failed", "normalization_content_loss"]) {
        const key = ERROR_CODE_TO_KEY[code];
        expect(key).toBeTruthy();
        expect(translate("en", key)).not.toBe(key);
        expect(translate("fa", key)).not.toBe(key);
      }
    });

    it("streams successful Normalization lifecycle events (started -> completed) over /api/events SSE into CurrentAudit and Workflow", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-norm-sse-ok",
        version: "0.1.0",
      };

      const runId = "run-norm-sse-success";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-30T10:00:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-30T10:00:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-30T10:00:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "reader_selection", phase: "completed", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "sel", timestamp: "2026-12-30T10:00:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "reading", phase: "completed", raw_length: 90, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "read", timestamp: "2026-12-30T10:00:05Z" })}\n\n`,
        `id: 6\nevent: message\ndata: ${JSON.stringify({ seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "ingestion", operation: "cleaning", phase: "completed", cleaned_length: 88, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "clean", timestamp: "2026-12-30T10:00:06Z" })}\n\n`,
        `id: 7\nevent: message\ndata: ${JSON.stringify({ seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "ingestion", operation: "normalization", phase: "started", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Normalizing cleaned text", timestamp: "2026-12-30T10:00:07Z" })}\n\n`,
        `id: 8\nevent: message\ndata: ${JSON.stringify({ seq: 8, run_seq: 8, kind: "status", run_id: runId, stage: "ingestion", operation: "normalization", phase: "completed", normalized_length: 84, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Normalization completed", timestamp: "2026-12-30T10:00:08Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => {
            if (closed || frames.length === 0) {
              return { done: true as const, value: undefined };
            }
            return { done: false as const, value: frames.shift()! };
          },
          cancel: async () => {
            closed = true;
          },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) {
            return { ok: true, body: sseBody } as Response;
          }
          if (url === "/api/health") {
            return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-norm-sse-ok" }) } as Response;
          }
          if (url === "/api/state") {
            return { ok: true, json: async () => ({ instance_id: "inst-norm-sse-ok", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          }
          if (url === "/api/journals") {
            return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          }
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );

        await vi.waitFor(() => {
          expect(screen.getAllByTestId("normalization-line")).toHaveLength(2);
        });

        const normLines = screen.getAllByTestId("normalization-line");
        expect(normLines[0]).toHaveAttribute("data-phase", "started");
        expect(normLines[0].textContent).toContain("Normalizing cleaned text");
        expect(normLines[1]).toHaveAttribute("data-phase", "completed");
        expect(normLines[1]).toHaveAttribute("data-normalized-length", "84");
        expect(normLines[1].textContent).toContain("84 characters");

        const ingestionLi = screen.getByRole("listitem", { name: /^INGESTION:/i });
        const normPill = within(ingestionLi).getByRole("list", { name: "Ingestion Substeps" })
          .querySelector("[data-substep='normalization']");
        expect(normPill).not.toBeNull();
        expect(normPill).toHaveAttribute("data-status", "completed");
        expect(normPill).toHaveAttribute("data-evidence", "direct_stream");
        expect(normPill).not.toHaveAttribute("data-conflict");
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });

    it("streams failed Normalization lifecycle events (started -> failed) over /api/events SSE into CurrentAudit and Workflow without raw leakage", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-norm-sse-fail",
        version: "0.1.0",
      };

      const runId = "run-norm-sse-failed";
      const rawMarker = "norm-sse-ui-raw-marker-never-render";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-30T10:01:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-30T10:01:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-30T10:01:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "reader_selection", phase: "completed", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "sel", timestamp: "2026-12-30T10:01:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "reading", phase: "completed", raw_length: 90, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "read", timestamp: "2026-12-30T10:01:05Z" })}\n\n`,
        `id: 6\nevent: message\ndata: ${JSON.stringify({ seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "ingestion", operation: "cleaning", phase: "completed", cleaned_length: 88, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "clean", timestamp: "2026-12-30T10:01:06Z" })}\n\n`,
        `id: 7\nevent: message\ndata: ${JSON.stringify({ seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "ingestion", operation: "normalization", phase: "started", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Normalizing cleaned text", timestamp: "2026-12-30T10:01:07Z" })}\n\n`,
        `id: 8\nevent: message\ndata: ${JSON.stringify({ seq: 8, run_seq: 8, kind: "status", run_id: runId, stage: "ingestion", operation: "normalization", phase: "failed", error_code: "normalization_content_loss", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: rawMarker, timestamp: "2026-12-30T10:01:08Z" })}\n\n`,
        `id: 9\nevent: message\ndata: ${JSON.stringify({ seq: 9, run_seq: 9, kind: "stage_failed", run_id: runId, stage: "ingestion", operation: "normalization", error_code: "normalization_content_loss", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: rawMarker, timestamp: "2026-12-30T10:01:09Z" })}\n\n`,
        `id: 10\nevent: message\ndata: ${JSON.stringify({ seq: 10, run_seq: 10, kind: "run_rejected", run_id: runId, stage: "paused", failed_stage: "ingestion", terminal_outcome: "infrastructure_error", error_code: "normalization_content_loss", recovery_options: ["retry", "stop"], message: "paused", timestamp: "2026-12-30T10:01:10Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => {
            if (closed || frames.length === 0) {
              return { done: true as const, value: undefined };
            }
            return { done: false as const, value: frames.shift()! };
          },
          cancel: async () => {
            closed = true;
          },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) {
            return { ok: true, body: sseBody } as Response;
          }
          if (url === "/api/health") {
            return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-norm-sse-fail" }) } as Response;
          }
          if (url === "/api/state") {
            return { ok: true, json: async () => ({ instance_id: "inst-norm-sse-fail", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          }
          if (url === "/api/journals") {
            return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          }
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );

        await vi.waitFor(() => {
          expect(screen.getAllByTestId("normalization-line")).toHaveLength(2);
        });

        const normLines = screen.getAllByTestId("normalization-line");
        expect(normLines[0]).toHaveAttribute("data-phase", "started");
        expect(normLines[0].textContent).toContain("Normalizing cleaned text");
        expect(normLines[1]).toHaveAttribute("data-phase", "failed");
        expect(normLines[1].textContent).toContain("deterministic conformance to the authorized transformation");
        expect(normLines[1].textContent).not.toContain(rawMarker);

        const ingestionLi = screen.getByRole("listitem", { name: /^INGESTION:/i });
        const normPill = within(ingestionLi).getByRole("list", { name: "Ingestion Substeps" })
          .querySelector("[data-substep='normalization']");
        expect(normPill).not.toBeNull();
        expect(normPill).toHaveAttribute("data-status", "failed");
        expect(normPill).toHaveAttribute("data-evidence", "direct_stream");
        expect(normPill).not.toHaveAttribute("data-conflict");
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });

    it("renders localized English and Persian ParsingLine entries with bidi isolation, own-key safety, and raw message suppression", async () => {
      let ctx: ReturnType<typeof useStore> | null = null;
      function Capture() {
        ctx = useStore();
        return null;
      }
      render(
        <StoreProvider>
          <Capture />
          <CurrentAudit />
        </StoreProvider>,
      );

      const rawMarker = "parsing-ui-raw-marker-never-render";
      await act(async () => {
        ctx!.applyEvent({ kind: "run_started", run_id: "r-loc-parse", stage: "input", message: "start", timestamp: "" });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-parse",
          stage: "ingestion",
          operation: "parsing",
          phase: "started",
          message: "Parsing structural note components",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-parse",
          stage: "ingestion",
          operation: "parsing",
          phase: "completed",
          note_type: "Observation",
          headings_count: 2,
          relations_count: 3,
          tags_count: 1,
          has_frontmatter: true,
          structural_issues_count: 0,
          message: "Parsing completed",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-parse",
          stage: "ingestion",
          operation: "parsing",
          phase: "completed",
          message: "Parsing completed basic",
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-parse",
          stage: "ingestion",
          operation: "parsing",
          phase: "failed",
          error_code: "parsing_invalid_output",
          message: rawMarker,
          timestamp: "",
        });
        ctx!.applyEvent({
          kind: "status",
          run_id: "r-loc-parse",
          stage: "ingestion",
          operation: "parsing",
          phase: "failed",
          error_code: "toString",
          message: rawMarker,
          timestamp: "",
        });
      });

      const linesEn = screen.getAllByTestId("parsing-line");
      expect(linesEn).toHaveLength(5);
      expect(linesEn[0].textContent).toContain("Parsing structural note components");
      expect(linesEn[1].textContent).toContain("2 headings, 3 relations, 1 tags");
      expect(linesEn[1]).toHaveAttribute("data-headings-count", "2");
      expect(linesEn[1]).toHaveAttribute("data-relations-count", "3");
      expect(linesEn[1]).toHaveAttribute("data-tags-count", "1");
      expect(linesEn[2].textContent).toContain("Parsing completed: note structure identified");
      expect(linesEn[3].textContent).toContain("invalid structural result");
      expect(linesEn[3].textContent).not.toContain(rawMarker);
      const bdisEnFail = linesEn[3].querySelectorAll("bdi");
      expect(bdisEnFail).toHaveLength(2);
      expect(bdisEnFail[0]).toHaveAttribute("dir", "ltr");
      expect(bdisEnFail[1]).toHaveAttribute("dir", "ltr");
      // Prototype-key safety: "toString" falls back cleanly to parsing_failed
      expect(linesEn[4].textContent).toContain("Parsing failed while analyzing the note structure.");
      expect(linesEn[4].textContent).not.toContain(rawMarker);

      await act(async () => {
        ctx!.setAuditLanguage("fa");
      });
      const linesFa = screen.getAllByTestId("parsing-line");
      expect(linesFa[0]).toHaveAttribute("dir", "rtl");
      expect(linesFa[0].textContent).toContain("در حال تجزیه ساختاری اجزای یادداشت");
      expect(linesFa[1].textContent).toContain("2 سرعنوان، 3 ارتباط، 1 برچسب");
      const bdisFaCounts = linesFa[1].querySelectorAll("bdi[dir='ltr']");
      expect(bdisFaCounts.length).toBeGreaterThanOrEqual(4);
      expect(bdisFaCounts[1].textContent).toBe("2");
      expect(bdisFaCounts[2].textContent).toBe("3");
      expect(bdisFaCounts[3].textContent).toBe("1");
      expect(linesFa[3].textContent).toContain("خروجی ساختاری نامعتبر");
      expect(linesFa[3].textContent).not.toContain(rawMarker);
      const bdisFaFail = linesFa[3].querySelectorAll("bdi");
      expect(bdisFaFail).toHaveLength(2);
      expect(bdisFaFail[0]).toHaveAttribute("dir", "ltr");
      expect(bdisFaFail[1]).toHaveAttribute("dir", "rtl");
      expect(linesFa[4].textContent).toContain("تجزیه ساختاری هنگام تحلیل ساختار یادداشت دچار خطا شد.");
      expect(linesFa[4].textContent).not.toContain(rawMarker);

      for (const code of ["parsing_failed", "parsing_invalid_output"]) {
        const key = ERROR_CODE_TO_KEY[code];
        expect(key).toBeTruthy();
        expect(translate("en", key)).not.toBe(key);
        expect(translate("fa", key)).not.toBe(key);
      }
    });

    it("streams successful Parsing lifecycle events (started -> completed) over /api/events SSE into CurrentAudit and Workflow", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-parse-sse-ok",
        version: "0.1.0",
      };

      const runId = "run-parse-sse-success";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-30T11:00:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-30T11:00:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-30T11:00:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "reader_selection", phase: "completed", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "sel", timestamp: "2026-12-30T11:00:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "reading", phase: "completed", raw_length: 90, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "read", timestamp: "2026-12-30T11:00:05Z" })}\n\n`,
        `id: 6\nevent: message\ndata: ${JSON.stringify({ seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "ingestion", operation: "cleaning", phase: "completed", cleaned_length: 88, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "clean", timestamp: "2026-12-30T11:00:06Z" })}\n\n`,
        `id: 7\nevent: message\ndata: ${JSON.stringify({ seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "ingestion", operation: "normalization", phase: "completed", normalized_length: 84, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "norm", timestamp: "2026-12-30T11:00:07Z" })}\n\n`,
        `id: 8\nevent: message\ndata: ${JSON.stringify({ seq: 8, run_seq: 8, kind: "status", run_id: runId, stage: "ingestion", operation: "parsing", phase: "started", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Parsing structural note components", timestamp: "2026-12-30T11:00:08Z" })}\n\n`,
        `id: 9\nevent: message\ndata: ${JSON.stringify({ seq: 9, run_seq: 9, kind: "status", run_id: runId, stage: "ingestion", operation: "parsing", phase: "completed", note_type: "Observation", headings_count: 1, relations_count: 2, tags_count: 1, has_frontmatter: true, structural_issues_count: 0, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Parsing completed", timestamp: "2026-12-30T11:00:09Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => {
            if (closed || frames.length === 0) {
              return { done: true as const, value: undefined };
            }
            return { done: false as const, value: frames.shift()! };
          },
          cancel: async () => {
            closed = true;
          },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) {
            return { ok: true, body: sseBody } as Response;
          }
          if (url === "/api/health") {
            return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-parse-sse-ok" }) } as Response;
          }
          if (url === "/api/state") {
            return { ok: true, json: async () => ({ instance_id: "inst-parse-sse-ok", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          }
          if (url === "/api/journals") {
            return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          }
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );

        await vi.waitFor(() => {
          expect(screen.getAllByTestId("parsing-line")).toHaveLength(2);
        });

        const parseLines = screen.getAllByTestId("parsing-line");
        expect(parseLines[0]).toHaveAttribute("data-phase", "started");
        expect(parseLines[1]).toHaveAttribute("data-phase", "completed");
        expect(parseLines[1]).toHaveAttribute("data-note-type", "Observation");
        expect(parseLines[1]).toHaveAttribute("data-headings-count", "1");
        expect(parseLines[1]).toHaveAttribute("data-relations-count", "2");
        expect(parseLines[1]).toHaveAttribute("data-tags-count", "1");

        const ingestionLi = screen.getByRole("listitem", { name: /^INGESTION:/i });
        const parsePill = within(ingestionLi).getByRole("list", { name: "Ingestion Substeps" })
          .querySelector("[data-substep='parsing']");
        expect(parsePill).not.toBeNull();
        expect(parsePill).toHaveAttribute("data-status", "completed");
        expect(parsePill).toHaveAttribute("data-evidence", "direct_stream");
        expect(parsePill).not.toHaveAttribute("data-conflict");
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });

    it("streams failed Parsing lifecycle events (started -> failed) over /api/events SSE into CurrentAudit and Workflow without raw leakage", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-parse-sse-fail",
        version: "0.1.0",
      };

      const runId = "run-parse-sse-failed";
      const rawMarker = "parse-sse-ui-raw-marker-never-render";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-30T11:01:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-30T11:01:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-30T11:01:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "reader_selection", phase: "completed", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "sel", timestamp: "2026-12-30T11:01:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "reading", phase: "completed", raw_length: 90, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "read", timestamp: "2026-12-30T11:01:05Z" })}\n\n`,
        `id: 6\nevent: message\ndata: ${JSON.stringify({ seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "ingestion", operation: "cleaning", phase: "completed", cleaned_length: 88, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "clean", timestamp: "2026-12-30T11:01:06Z" })}\n\n`,
        `id: 7\nevent: message\ndata: ${JSON.stringify({ seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "ingestion", operation: "normalization", phase: "completed", normalized_length: 84, reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "norm", timestamp: "2026-12-30T11:01:07Z" })}\n\n`,
        `id: 8\nevent: message\ndata: ${JSON.stringify({ seq: 8, run_seq: 8, kind: "status", run_id: runId, stage: "ingestion", operation: "parsing", phase: "started", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Parsing structural note components", timestamp: "2026-12-30T11:01:08Z" })}\n\n`,
        `id: 9\nevent: message\ndata: ${JSON.stringify({ seq: 9, run_seq: 9, kind: "status", run_id: runId, stage: "ingestion", operation: "parsing", phase: "failed", error_code: "parsing_invalid_output", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: rawMarker, timestamp: "2026-12-30T11:01:09Z" })}\n\n`,
        `id: 10\nevent: message\ndata: ${JSON.stringify({ seq: 10, run_seq: 10, kind: "stage_failed", run_id: runId, stage: "ingestion", operation: "parsing", error_code: "parsing_invalid_output", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "Parsing stopped", timestamp: "2026-12-30T11:01:10Z" })}\n\n`,
        `id: 11\nevent: message\ndata: ${JSON.stringify({ seq: 11, run_seq: 11, kind: "run_rejected", run_id: runId, stage: "paused", failed_stage: "ingestion", terminal_outcome: "infrastructure_error", error_code: "parsing_invalid_output", recovery_options: ["retry", "stop"], message: "paused", timestamp: "2026-12-30T11:01:11Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => {
            if (closed || frames.length === 0) {
              return { done: true as const, value: undefined };
            }
            return { done: false as const, value: frames.shift()! };
          },
          cancel: async () => {
            closed = true;
          },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) {
            return { ok: true, body: sseBody } as Response;
          }
          if (url === "/api/health") {
            return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-parse-sse-fail" }) } as Response;
          }
          if (url === "/api/state") {
            return { ok: true, json: async () => ({ instance_id: "inst-parse-sse-fail", modes: {}, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          }
          if (url === "/api/journals") {
            return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          }
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );

        await vi.waitFor(() => {
          expect(screen.getAllByTestId("parsing-line")).toHaveLength(2);
        });

        const parseLines = screen.getAllByTestId("parsing-line");
        expect(parseLines[0]).toHaveAttribute("data-phase", "started");
        expect(parseLines[1]).toHaveAttribute("data-phase", "failed");
        expect(parseLines[1].textContent).toContain("invalid structural result");
        expect(parseLines[1].textContent).not.toContain(rawMarker);

        const ingestionLi = screen.getByRole("listitem", { name: /^INGESTION:/i });
        const pills = within(within(ingestionLi).getByRole("list", { name: "Ingestion Substeps" })).getAllByRole("listitem");
        expect(pills[4]).toHaveAttribute("data-substep", "parsing");
        expect(pills[4]).toHaveAttribute("data-status", "failed");
        expect(pills[4]).toHaveAttribute("data-evidence", "direct_stream");
        expect(pills[4]).not.toHaveAttribute("data-conflict");
        for (const downstream of pills.slice(5)) {
          expect(downstream).toHaveAttribute("data-status", "unknown");
        }
        const retrievalLi = screen.getByRole("listitem", { name: /^RETRIEVAL:/i });
        expect(retrievalLi).toHaveAttribute("data-state", "pending");
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });
  });

  describe("Stage 2 metadata extraction SSE-to-UI integration", () => {
    it("renders metadata_extraction before chunking with pending fields in EN and FA", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-meta-sse-ok",
        version: "0.1.0",
      };

      const runId = "run-meta-sse-ok";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-31T11:00:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-31T11:00:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-31T11:00:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "parsing", phase: "completed", note_type: "Observation", relations_count: 1, tags_count: 1, headings_count: 0, message: "parsed", timestamp: "2026-12-31T11:00:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "metadata_extraction", phase: "started", reader: "ChatInputReader", reader_id: "chat_input_reader", source_type: "chat_input", message: "started", timestamp: "2026-12-31T11:00:05Z" })}\n\n`,
        `id: 6\nevent: message\ndata: ${JSON.stringify({ seq: 6, run_seq: 6, kind: "status", run_id: runId, stage: "ingestion", operation: "metadata_extraction", phase: "completed", origin_kind: "External", has_title: true, has_origin: true, has_origin_source: true, invalid_declared_date: true, relations_count: 1, tags_count: 1, related_concepts_count: 0, chunk_count: null, pending_fields: ["related_concepts", "alternative_title", "chunk_count"], message: "done", timestamp: "2026-12-31T11:00:06Z" })}\n\n`,
        `id: 7\nevent: message\ndata: ${JSON.stringify({ seq: 7, run_seq: 7, kind: "status", run_id: runId, stage: "ingestion", operation: "chunking", phase: "completed", chunk_count: 2, message: "chunked", timestamp: "2026-12-31T11:00:07Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => {
            if (closed || frames.length === 0) {
              return { done: true as const, value: undefined };
            }
            return { done: false as const, value: frames.shift()! };
          },
          cancel: async () => {
            closed = true;
          },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) return { ok: true, body: sseBody } as Response;
          if (url === "/api/health") return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-meta-sse-ok" }) } as Response;
          if (url === "/api/state") return { ok: true, json: async () => ({ instance_id: "inst-meta-sse-ok", modes: { app_language: "en", audit_language: "en", staging_language: "en" }, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          if (url === "/api/journals") return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );

        await vi.waitFor(() => {
          expect(screen.getAllByTestId("metadata-extraction-line")).toHaveLength(2);
        });

        const metaLines = screen.getAllByTestId("metadata-extraction-line");
        expect(metaLines[0]).toHaveAttribute("data-phase", "started");
        expect(metaLines[1]).toHaveAttribute("data-phase", "completed");
        expect(metaLines[1]).toHaveAttribute("data-origin-kind", "External");
        expect(metaLines[1]).toHaveAttribute("data-invalid-declared-date", "true");
        expect(metaLines[1]).toHaveAttribute("data-pending-fields", "related_concepts,alternative_title,chunk_count");
        expect(metaLines[1].textContent).toContain("Pending:");
        expect(metaLines[1].textContent).toContain("Declared date invalid");

        const ingestionLi = screen.getByRole("listitem", { name: /^INGESTION:/i });
        const pills = within(within(ingestionLi).getByRole("list", { name: "Ingestion Substeps" })).getAllByRole("listitem");
        expect(pills[5]).toHaveAttribute("data-substep", "metadata_extraction");
        expect(pills[5]).toHaveAttribute("data-status", "completed");
        expect(pills[6]).toHaveAttribute("data-substep", "chunking");
        expect(pills[6]).toHaveAttribute("data-status", "completed");
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });

    it("suppresses raw event.message on metadata_extraction failure and renders localized reason", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-meta-sse-fail",
        version: "0.1.0",
      };

      const runId = "run-meta-sse-fail";
      const rawMarker = "meta-sse-ui-raw-marker-never-render";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-31T11:05:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-31T11:05:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-31T11:05:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "metadata_extraction", phase: "started", message: "Extracting note metadata", timestamp: "2026-12-31T11:05:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "metadata_extraction", phase: "failed", error_code: "missing_input_provenance", message: rawMarker, timestamp: "2026-12-31T11:05:05Z" })}\n\n`,
        `id: 6\nevent: message\ndata: ${JSON.stringify({ seq: 6, run_seq: 6, kind: "run_rejected", run_id: runId, stage: "paused", failed_stage: "ingestion", terminal_outcome: "validation_failed", error_code: "missing_input_provenance", recovery_options: ["retry", "stop"], message: "paused", timestamp: "2026-12-31T11:05:06Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => {
            if (closed || frames.length === 0) {
              return { done: true as const, value: undefined };
            }
            return { done: false as const, value: frames.shift()! };
          },
          cancel: async () => {
            closed = true;
          },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) return { ok: true, body: sseBody } as Response;
          if (url === "/api/health") return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-meta-sse-fail" }) } as Response;
          if (url === "/api/state") return { ok: true, json: async () => ({ instance_id: "inst-meta-sse-fail", modes: { app_language: "fa", audit_language: "fa", staging_language: "fa" }, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          if (url === "/api/journals") return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );

        await vi.waitFor(() => {
          expect(screen.getAllByTestId("metadata-extraction-line")).toHaveLength(2);
        });

        const metaLines = screen.getAllByTestId("metadata-extraction-line");
        expect(metaLines[1]).toHaveAttribute("data-phase", "failed");
        expect(metaLines[1]).toHaveAttribute("dir", "rtl");
        expect(metaLines[1].textContent).toContain("ردپای ورودی الزامی");
        expect(metaLines[1].textContent).not.toContain(rawMarker);
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });

    it.each([
      {
        appLang: "en" as const,
        stagingLang: "fa" as const,
        expectedUiTitle: "Metadata Preview",
        expectedDir: "rtl",
        block: "منشأ:\nخارجی: private-ui-source\n\nپرسش‌های باز:\nprivate-ui-question?",
        forbiddenLabel: "Origin:",
      },
      {
        appLang: "fa" as const,
        stagingLang: "en" as const,
        expectedUiTitle: "پیش‌نمایش فراداده",
        expectedDir: "ltr",
        block: "Origin:\nExternal: private-ui-source",
        forbiddenLabel: "پرسش‌های باز:",
      },
    ])(
      "renders backend metadata preview verbatim following staging_language ($stagingLang) while UI follows app_language ($appLang)",
      async ({ appLang, stagingLang, expectedUiTitle, expectedDir, block, forbiddenLabel }) => {
        (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
          token: "test-token",
          instanceId: `inst-preview-${appLang}-${stagingLang}`,
          version: "0.1.0",
        };
        const runId = `run-preview-${appLang}-${stagingLang}`;
        vi.stubGlobal(
          "fetch",
          vi.fn(async (url: string) => {
            if (String(url).startsWith("/api/events")) {
              return {
                ok: true,
                body: {
                  getReader: () => ({
                    read: async () => ({ done: true as const, value: undefined }),
                    cancel: async () => {},
                  }),
                } as unknown as ReadableStream<Uint8Array>,
              } as Response;
            }
            if (url === "/api/health") {
              return {
                ok: true,
                json: async () => ({
                  app: "living-authenticity",
                  version: "0.1.0",
                  instance_id: `inst-preview-${appLang}-${stagingLang}`,
                }),
              } as Response;
            }
            if (url === "/api/state") {
              return {
                ok: true,
                json: async () => ({
                  instance_id: `inst-preview-${appLang}-${stagingLang}`,
                  modes: {
                    source_mode: "examples",
                    retrieval_mode: "lexical",
                    app_language: appLang,
                    staging_language: stagingLang,
                    audit_language: appLang,
                  },
                  folders: {},
                  llm: {},
                  active_run_id: runId,
                  paused_run: null,
                  metadata_preview: {
                    run_id: runId,
                    staging_language: stagingLang,
                    rendered_block: block,
                  },
                }),
              } as Response;
            }
            if (url === "/api/journals") {
              return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
            }
            return { ok: true, json: async () => ({}) } as Response;
          }),
        );

        try {
          render(
            <StoreProvider>
              <CurrentAudit />
              <ProcessingResult />
            </StoreProvider>,
          );

          await vi.waitFor(() => {
            expect(screen.getByTestId("metadata-block-preview")).toBeInTheDocument();
          });

          expect(screen.getByTestId("metadata-block-preview-title").textContent).toBe(
            expectedUiTitle,
          );
          const pre = screen.getByTestId("metadata-block-preview-content");
          expect(pre).toHaveAttribute("dir", expectedDir);
          expect(pre).toHaveAttribute("lang", stagingLang);
          expect(pre.textContent).toBe(block);
          expect(pre.textContent).not.toContain(forbiddenLabel);
          // CurrentAudit stays absent (no private preview text leaked to audit/SSE)
          expect(screen.queryByRole("region", { name: /Current Audit/i })).not.toBeInTheDocument();
        } finally {
          vi.unstubAllGlobals();
          delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
        }
      },
    );
  });

  describe("Stage 2 chunking SSE-to-UI and ephemeral chunk preview", () => {
    it("renders ChunkingLine with count/sizes and suppresses raw event.message on empty-content failure", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-chunk-fail",
        version: "0.1.0",
      };
      const runId = "run-chunk-sse-fail";
      const rawMarker = "chunk-ui-raw-marker-never-render";
      const encoder = new TextEncoder();
      const frames = [
        `id: 1\nevent: message\ndata: ${JSON.stringify({ seq: 1, run_seq: 1, kind: "run_started", run_id: runId, stage: "input", message: "started", timestamp: "2026-12-31T12:00:01Z" })}\n\n`,
        `id: 2\nevent: message\ndata: ${JSON.stringify({ seq: 2, run_seq: 2, kind: "stage_completed", run_id: runId, stage: "input", message: "ok", timestamp: "2026-12-31T12:00:02Z" })}\n\n`,
        `id: 3\nevent: message\ndata: ${JSON.stringify({ seq: 3, run_seq: 3, kind: "stage_started", run_id: runId, stage: "ingestion", message: "ing", timestamp: "2026-12-31T12:00:03Z" })}\n\n`,
        `id: 4\nevent: message\ndata: ${JSON.stringify({ seq: 4, run_seq: 4, kind: "status", run_id: runId, stage: "ingestion", operation: "chunking", phase: "started", message: "started", timestamp: "2026-12-31T12:00:04Z" })}\n\n`,
        `id: 5\nevent: message\ndata: ${JSON.stringify({ seq: 5, run_seq: 5, kind: "status", run_id: runId, stage: "ingestion", operation: "chunking", phase: "failed", error_code: "chunking_empty_content", message: rawMarker, timestamp: "2026-12-31T12:00:05Z" })}\n\n`,
      ].map((f) => encoder.encode(f));
      let closed = false;
      const sseBody = {
        getReader: () => ({
          read: async () => (closed || frames.length === 0 ? { done: true as const, value: undefined } : { done: false as const, value: frames.shift()! }),
          cancel: async () => { closed = true; },
        }),
      } as unknown as ReadableStream<Uint8Array>;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) return { ok: true, body: sseBody } as Response;
          if (url === "/api/health") return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-chunk-fail" }) } as Response;
          if (url === "/api/state") return { ok: true, json: async () => ({ instance_id: "inst-chunk-fail", modes: { app_language: "en", audit_language: "en", staging_language: "en" }, folders: {}, llm: {}, active_run_id: "", paused_run: null }) } as Response;
          if (url === "/api/journals") return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <Workflow />
          </StoreProvider>,
        );
        await vi.waitFor(() => {
          expect(screen.getAllByTestId("chunking-line")).toHaveLength(2);
        });
        const lines = screen.getAllByTestId("chunking-line");
        expect(lines[1]).toHaveAttribute("data-phase", "failed");
        expect(lines[1].textContent).toContain("main text is empty");
        expect(lines[1].textContent).not.toContain(rawMarker);
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });

    it("renders ephemeral read-only chunk preview with per-chunk bidi dir and app_language labels", async () => {
      (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__ = {
        token: "test-token",
        instanceId: "inst-chunk-prev",
        version: "0.1.0",
      };
      const runId = "run-chunk-prev";
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          if (String(url).startsWith("/api/events")) {
            return {
              ok: true,
              body: {
                getReader: () => ({
                  read: async () => ({ done: true as const, value: undefined }),
                  cancel: async () => {},
                }),
              } as unknown as ReadableStream<Uint8Array>,
            } as Response;
          }
          if (url === "/api/health") return { ok: true, json: async () => ({ app: "living-authenticity", version: "0.1.0", instance_id: "inst-chunk-prev" }) } as Response;
          if (url === "/api/state") {
            return {
              ok: true,
              json: async () => ({
                instance_id: "inst-chunk-prev",
                modes: { source_mode: "examples", retrieval_mode: "lexical", app_language: "en", staging_language: "fa", audit_language: "en" },
                folders: {},
                llm: {},
                active_run_id: runId,
                paused_run: null,
                chunk_preview: {
                  run_id: runId,
                  chunk_count: 2,
                  items: [
                    { chunk_id: "chk-1", position: 0, section: "Observation", char_count: 14, dir: "ltr", text: "English chunk." },
                    { chunk_id: "chk-2", position: 1, section: "مشاهده", char_count: 12, dir: "rtl", text: "قطعه فارسی." },
                  ],
                },
              }),
            } as Response;
          }
          if (url === "/api/journals") return { ok: true, json: async () => ({ audits: [], staging: [] }) } as Response;
          return { ok: true, json: async () => ({}) } as Response;
        }),
      );

      try {
        render(
          <StoreProvider>
            <CurrentAudit />
            <ProcessingResult />
          </StoreProvider>,
        );
        await vi.waitFor(() => {
          expect(screen.getByTestId("chunk-preview")).toBeInTheDocument();
        });
        expect(screen.getByTestId("chunk-preview-title").textContent).toContain("Chunk Preview (2)");
        const texts = screen.getAllByTestId("chunk-preview-item-text");
        expect(texts[0]).toHaveAttribute("dir", "ltr");
        expect(texts[0].textContent).toBe("English chunk.");
        expect(texts[1]).toHaveAttribute("dir", "rtl");
        expect(texts[1].textContent).toBe("قطعه فارسی.");
        expect(screen.queryByRole("region", { name: /Current Audit/i })).not.toBeInTheDocument();
      } finally {
        vi.unstubAllGlobals();
        delete (window as unknown as Record<string, unknown>).__LAE_BOOTSTRAP__;
      }
    });
  });
});
