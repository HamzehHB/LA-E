import { useState, useEffect, useRef, useMemo, startTransition } from "react";
import { useStore } from "../state/store";
import { translate, hasUiKey, ERROR_CODE_TO_KEY, type UiKey } from "../i18n/resources";
import type { TranslateResponse } from "../contracts/transport";
import { computeSha256 } from "../contracts/crypto";

/**
 * Translate affordance calling live backend translation endpoint (/api/translate).
 */
export function TranslateAction({
  text,
  sourceKind = "dynamic_text",
  recordId,
  sourceLang,
}: {
  text?: string;
  sourceKind?: string;
  recordId?: string;
  sourceLang?: string;
}) {
  const { state, liveTranslate } = useStore();
  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);
  const [loading, setLoading] = useState(false);
  const [record, setRecord] = useState<TranslateResponse | null>(null);
  const [open, setOpen] = useState(false);
  const [targetOverride, setTargetOverride] = useState<"en" | "fa" | null>(null);

  const currentTarget: "en" | "fa" = targetOverride ?? (state.appLanguage === "fa" ? "fa" : "en");

  const runTranslate = async (target: "en" | "fa") => {
    if (!text) {
      setOpen((v) => !v);
      return;
    }
    setLoading(true);
    const res = await liveTranslate(text, target, sourceLang, sourceKind, recordId);
    setLoading(false);
    setRecord(res);
    setOpen(true);
  };

  const handleTranslate = async () => {
    await runTranslate(currentTarget);
  };

  const handleToggleTarget = async () => {
    const nextTarget: "en" | "fa" = currentTarget === "fa" ? "en" : "fa";
    setTargetOverride(nextTarget);
    if (open && text) {
      await runTranslate(nextTarget);
    }
  };

  const expectedHash = text ? computeSha256(text) : "";

  // 1. Unavailable: status is unavailable/failed or no translated text exists
  const isUnavailable = Boolean(
    record &&
    (record.status === "unavailable" ||
     record.status === "failed" ||
     !record.translated_text ||
     !record.translated_text.trim())
  );

  // 2. Unverifiable: missing required language, hash, identity, or provenance metadata
  const hasMissingRequiredMetadata = Boolean(
    record &&
    (
      !record.target_language ||
      !record.target_language.trim() ||
      (sourceLang && (!record.source_language || !record.source_language.trim())) ||
      !record.source_hash ||
      !record.source_hash.trim() ||
      !record.source_kind ||
      !record.source_kind.trim() ||
      (recordId && (!record.source_id || !record.source_id.trim()))
    )
  );

  const isUnverifiable = Boolean(
    record &&
    !isUnavailable &&
    (record.status === "unverifiable" ||
     record.status === "invalid" ||
     record.status === "missing" ||
     hasMissingRequiredMetadata)
  );

  // 3. Stale: metadata is verifiable, but outdated or mismatched against current expectations
  const isStale = Boolean(
    record &&
    !isUnavailable &&
    !isUnverifiable &&
    (
      record.status === "stale" ||
      record.target_language !== currentTarget ||
      (expectedHash && record.source_hash !== expectedHash) ||
      (text && record.source_text && record.source_text !== text) ||
      (recordId && record.source_id !== recordId) ||
      (sourceKind && record.source_kind !== sourceKind) ||
      (sourceLang && record.source_language && record.source_language !== sourceLang)
    )
  );

  // 4. Current: all required metadata verified, matches target language & content hash, and status is "current"
  const isCurrent = Boolean(
    record &&
    !isUnavailable &&
    !isUnverifiable &&
    !isStale &&
    record.status === "current"
  );

  return (
    <div className="translate-row">
      <button
        type="button"
        className="translate-btn"
        aria-expanded={open}
        disabled={loading}
        onClick={() => void handleTranslate()}
      >
        {loading ? t("ui.translate.translating") : t("ui.translate.action")}
      </button>
      <button
        type="button"
        className="translate-target-btn"
        aria-label={`Target language: ${currentTarget.toUpperCase()}`}
        disabled={loading}
        onClick={() => void handleToggleTarget()}
      >
        {currentTarget.toUpperCase()}
      </button>
      {open && record && (record.translated_text || isUnavailable) && (
        <div role="note" className="translate-result">
          <div className="translate-meta">
            {isUnavailable && <span className="translate-badge status-unavailable">{record.status || t("ui.status.unavailable")}</span>}
            {isUnverifiable && <span className="translate-badge translate-unverifiable">{t("ui.status.unverifiable")}</span>}
            {isStale && <span className="translate-badge translate-stale">{t("ui.status.stale")}</span>}
            {isCurrent && <span className="translate-badge status-current">{t("ui.status.current")}</span>}
            {record.source_kind && <span className="translate-kind">[{record.source_kind}]</span>}
            {record.translator && <span className="translate-translator">via {record.translator}</span>}
            {record.source_hash && (
              <span className="translate-hash" title={record.source_hash}>
                hash: {record.source_hash.slice(0, 8)}
              </span>
            )}
            {record.persisted === false && (
              <span className="translate-badge on-demand">{t("ui.status.onDemand")}</span>
            )}
          </div>
          <p>{record.translated_text && record.translated_text.trim() ? record.translated_text : t("ui.translate.unavailable")}</p>
        </div>
      )}
    </div>
  );
}

export function ProcessingResult() {
  const {
    state,
    mockApprove,
    mockReject,
    mockEdit,
    mockSafeStop,
    mockFix,
    mockStopProcess,
    liveAvailable,
    liveApproval,
    actionInFlight,
    liveApprove,
    liveEditProposal,
    liveAccept,
    liveFix,
    liveRetry,
    liveStop,
    liveError,
    dismissRunOutcome,
    cancelActiveRun,
    pendingSyncApproval,
    liveDecideVaultSync,
    liveMetadataPreview,
    liveChunkPreview,
  } = useStore();

  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(state.run.proposal_body);
  const [draftTitle, setDraftTitle] = useState(state.run.proposal_title);
  const [showNoteModal, setShowNoteModal] = useState(false);
  const [fixQueryInput, setFixQueryInput] = useState("");

  const executable = state.run.proposal_action === "CREATE" && state.run.is_executable !== false;
  const isReviewAction = state.run.proposal_action === "NEEDS_REVIEW" || state.run.proposal_action === "DO_NOT_IMPORT";
  const livePending = liveAvailable && liveApproval !== null;

  const isFixtureRun = !state.run.run_id || state.run.run_id.startsWith("run-fixture");
  const showFixture = state.sourceMode === "test" && !liveAvailable && isFixtureRun;
  const mockProposalActive = Boolean(state.run.proposal_body && (state.run.review_state.startsWith("mock") || state.run.review_state === "awaiting_review") && !isFixtureRun);
  const mockAllowed = showFixture || mockProposalActive;
  const liveReview = state.run.review_state.startsWith("live");
  const showProposal = showFixture || livePending || liveReview || mockProposalActive;

  const hasInputOutcome = Boolean(state.inputOutcome);
  const isClarification = state.inputOutcome === "NEEDS_CLARIFICATION";
  const hasSyncApproval = Boolean(pendingSyncApproval);
  const safeStop = !hasInputOutcome && !hasSyncApproval && (state.safeStop || (state.run.stopped && state.run.stop_reason));
  const isCoreError = Boolean(
    (state.inputErrorCode && state.inputErrorCode.startsWith("core_")) ||
    (state.inputRecoveryOptions && state.inputRecoveryOptions.includes("fix_core"))
  );
  const isPathConfigError = Boolean(
    state.inputErrorCode &&
    ["missing_audit_root", "missing_staging_root", "unsafe_path_boundary"].includes(state.inputErrorCode)
  );
  const allowFixInput =
    !isCoreError &&
    !isPathConfigError &&
    (!state.inputRecoveryOptions ||
      state.inputRecoveryOptions.length === 0 ||
      state.inputRecoveryOptions.includes("fix_input"));
  const coreDetails = state.coreErrorDetails ?? null;
  const fallbackCoreHeader =
    isCoreError &&
    !coreDetails &&
    state.inputErrorCode &&
    [
      "core_frontmatter_malformed",
      "core_canonical_type_invalid",
      "core_directory_missing",
      "core_directory_empty",
      "core_note_missing",
      "core_note_empty",
    ].includes(state.inputErrorCode)
      ? "---\ncanonical_type: Core\n---"
      : "";

  const isRunning =
    liveAvailable &&
    !isFixtureRun &&
    !state.run.stopped &&
    !safeStop &&
    !hasInputOutcome &&
    !hasSyncApproval &&
    !state.run.error &&
    state.run.current_stage !== "completed" &&
    !state.run.status.toLowerCase().includes("finished") &&
    !state.run.status.toLowerCase().includes("terminal") &&
    !state.run.status.toLowerCase().includes("completed") &&
    !state.run.status.toLowerCase().includes("already completed") &&
    !livePending &&
    !showFixture &&
    !liveReview;

  const stateKind =
    safeStop || state.run.error || (hasInputOutcome && !isClarification)
      ? "err"
      : isClarification || hasSyncApproval
      ? "processing"
      : livePending || showFixture
      ? "ok"
      : isRunning
      ? "processing"
      : "idle";

  const stateLabel =
    state.inputOutcome === "STOPPED" || (state.run.stopped && !hasInputOutcome && safeStop)
      ? t("ui.stage.stopped")
      : hasSyncApproval
      ? (state.appLanguage === "fa" ? "همگام‌سازی Vault لازم است" : "Vault Sync Approval Required")
      : isClarification
      ? t("ui.recovery.clarificationTitle")
      : stateKind === "err"
      ? t("ui.result.stateError")
      : stateKind === "ok"
      ? t("ui.result.stateReview")
      : stateKind === "processing"
      ? t("ui.result.stateProcessing")
      : t("ui.result.stateIdle");

  const recoveryTitle =
    state.inputOutcome === "REJECTED"
      ? t("ui.recovery.rejectedTitle")
      : state.inputOutcome === "NEEDS_CLARIFICATION"
      ? t("ui.recovery.clarificationTitle")
      : state.inputOutcome === "STOPPED"
      ? t("ui.recovery.stoppedTitle")
      : t("ui.safestop.title");

  const badgeLabel =
    state.inputOutcome === "REJECTED"
      ? "REJECTED"
      : state.inputOutcome === "NEEDS_CLARIFICATION"
      ? "NEEDS CLARIFICATION"
      : state.inputOutcome === "STOPPED"
      ? "STOPPED"
      : "ERROR";

  const localizedErrorMessage = useMemo(() => {
    if (state.inputErrorCode) {
      const mapped = ERROR_CODE_TO_KEY[state.inputErrorCode];
      if (mapped) return t(mapped);
      const rawKey = `input.error.${state.inputErrorCode}` as UiKey;
      if (hasUiKey(rawKey)) return t(rawKey);
    }
    return state.run.stop_reason || state.run.status || t("ui.safestop.title");
  }, [state.inputErrorCode, state.run.stop_reason, state.run.status, state.appLanguage]);

  const confScore = state.run.confidence_score !== undefined
    ? state.run.confidence_score.toFixed(2)
    : "—";
  const confBand = state.run.confidence_score_band || state.run.confidence_level || "unassessed";

  return (
    <section aria-label={t("ui.result.title")} className="panel result-panel">
      <div className="panel-head">
        <div className="head-left">
          <h2>{t("ui.result.title")}</h2>
          <span className={`state-pill ${stateKind === "err" ? "err" : stateKind === "ok" ? "ok" : stateKind === "processing" ? "processing" : ""}`} aria-live="polite">
            {stateLabel}
          </span>
        </div>
        {showProposal && !hasInputOutcome && !safeStop && (
          <div className="badges-cluster">
            <span className="badge-chip class-chip">
              CLASS: <strong>{state.run.classification_type || "—"}</strong>
            </span>
            <span className="badge-chip action-chip">
              PROPOSAL TYPE: <strong>{state.run.proposal_action || "—"}</strong>
            </span>
            <span className="badge-chip conf-chip">
              CONFIDENCE: <strong>{confScore}</strong> ({confBand})
            </span>
          </div>
        )}
      </div>

      <div className="result-panel-body">
        {hasInputOutcome ? (
          /* Actionable Recovery Panel for backend-authoritative evaluation outcomes */
          <div className="safestop-card recovery-card" role="alert" aria-live="polite">
            <div className="safestop-header">
              <span className="error-icon" aria-hidden="true">
                {state.inputOutcome === "NEEDS_CLARIFICATION" ? "ℹ" : "⚠"}
              </span>
              <div>
                <p className="err-title">{recoveryTitle}</p>
                <div className="recovery-badges" style={{ display: "flex", gap: "0.5rem", alignItems: "center", margin: "0.25rem 0", flexWrap: "wrap" }}>
                  <span className={`badge-chip outcome-chip ${state.inputOutcome ? state.inputOutcome.toLowerCase() : ""}`}>
                    [{badgeLabel}]
                  </span>
                  {state.inputErrorCode && (
                    <span className="badge-chip code-chip">
                      <code>{state.inputErrorCode}</code>
                    </span>
                  )}
                  {state.run.run_id && (
                    <span className="muted" style={{ fontSize: "0.75rem" }}>
                      run: <code>{state.run.run_id}</code>
                    </span>
                  )}
                  {state.run.input_id && (
                    <span className="muted input-id-label" data-testid="recovery-input-id" style={{ fontSize: "0.75rem" }}>
                      {t("ui.provenance.inputId")}: <code dir="ltr">{state.run.input_id}</code>
                    </span>
                  )}
                  {state.run.input_hash && (
                    <span
                      className="muted input-hash-label"
                      data-testid="recovery-input-hash"
                      title={state.run.input_hash}
                      style={{ fontSize: "0.75rem" }}
                    >
                      {t("ui.provenance.inputHash")}: <code dir="ltr">{state.run.input_hash.slice(0, 12)}</code>
                    </span>
                  )}
                </div>
                <p className="err-desc">{localizedErrorMessage}</p>
                {state.run.audit_status === "persistence_failed" && (
                  <p
                    className="err-text stage1-audit-warning"
                    data-testid="stage1-audit-persistence-warning"
                    role="alert"
                    style={{ marginTop: "0.35rem", fontSize: "0.85rem" }}
                  >
                    {t("ui.recovery.auditPersistenceFailed")}
                  </p>
                )}
              </div>
            </div>

            {Boolean(state.lastSubmittedText) && (
              <div className="recovery-draft-box" style={{ margin: "0.75rem 0", padding: "0.5rem 0.75rem", background: "var(--card-bg, rgba(255,255,255,0.05))", borderRadius: "4px", border: "1px solid var(--border-color, #444)" }}>
                <span className="muted draft-label" style={{ fontSize: "0.75rem", display: "block", marginBottom: "0.25rem" }}>
                  {t("ui.recovery.previousDraft")}:
                </span>
                <blockquote className="recovery-draft-quote" style={{ margin: 0, fontStyle: "italic", whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
                  {state.lastSubmittedText}
                </blockquote>
              </div>
            )}

            <div className="safestop-actions recovery-actions">
              <button
                type="button"
                className="btn ghost dismiss-btn"
                onClick={dismissRunOutcome}
              >
                {t("ui.recovery.dismiss")}
              </button>
            </div>
          </div>
        ) : hasSyncApproval && pendingSyncApproval ? (
          /* Vault Synchronization Human Approval Card */
          <div className="safestop-card vault-sync-card" role="region" aria-label={t("ui.vaultSync.modalAria")}>
            <div className="safestop-header">
              <span className="error-icon" aria-hidden="true" style={{ color: "var(--accent-color, #e5a50a)" }}>
                ⚡
              </span>
              <div>
                <p className="err-title" style={{ color: "var(--accent-color, #e5a50a)" }}>
                  {state.appLanguage === "fa"
                    ? "تأیید همگام‌سازی یادداشت‌های Vault الزامی است"
                    : "Obsidian Vault Synchronization Approval Required"}
                </p>
                <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", margin: "0.25rem 0", flexWrap: "wrap" }}>
                  <span className="badge-chip outcome-chip" style={{ background: "rgba(229,165,10,0.15)", color: "#e5a50a", borderColor: "#e5a50a" }}>
                    [SYNC APPROVAL GATE]
                  </span>
                  {pendingSyncApproval.vault_id && (
                    <span className="muted" style={{ fontSize: "0.75rem" }}>
                      vault: <code>{pendingSyncApproval.vault_id}</code>
                    </span>
                  )}
                  {pendingSyncApproval.run_id && (
                    <span className="muted" style={{ fontSize: "0.75rem" }}>
                      run: <code>{pendingSyncApproval.run_id}</code>
                    </span>
                  )}
                </div>
                <p className="err-desc">
                  {state.appLanguage === "fa"
                    ? "تغییراتی در یادداشت‌های Vault شناسایی شد. با تأیید، ایندکس برداری پایدار پیش از بازیابی به‌روزرسانی می‌شود. در صورت رد، اگر تغییر فقط در یادداشت‌های عادی باشد بازیابی به صورت فقط‌خواندنی روی تصویر قبلی تأییدشده ادامه می‌یابد (بدون نوشتن در پایگاه داده)، اما خطای هسته یا یکپارچگی متوقف می‌شود."
                    : "Changes were detected in the Obsidian Vault. Approving updates the persistent vector index before candidate retrieval proceeds. If rejected, ordinary-note drift falls back to strictly read-only retrieval on the verified prior snapshot (no DB writes), while Core or integrity failures fail closed."}
                </p>
              </div>
            </div>

            {/* Changes Breakdown */}
            <div className="sync-diff-summary" style={{ margin: "0.75rem 0", padding: "0.75rem", background: "var(--card-bg, rgba(255,255,255,0.03))", borderRadius: "6px", border: "1px solid var(--border-color, #333)" }}>
              <div style={{ display: "flex", gap: "1.5rem", marginBottom: "0.5rem", flexWrap: "wrap", fontSize: "0.85rem" }}>
                <span>
                  🟢 <strong>{pendingSyncApproval.diff.added.length}</strong> {state.appLanguage === "fa" ? "افزوده شده" : "Added"}
                </span>
                <span>
                  🟡 <strong>{pendingSyncApproval.diff.modified.length}</strong> {state.appLanguage === "fa" ? "ویرایش شده" : "Modified"}
                </span>
                <span>
                  🔴 <strong>{pendingSyncApproval.diff.removed.length}</strong> {state.appLanguage === "fa" ? "حذف شده" : "Removed"}
                </span>
              </div>
              <div style={{ maxHeight: "120px", overflowY: "auto", fontSize: "0.75rem", fontFamily: "var(--font-mono, monospace)" }}>
                {pendingSyncApproval.diff.added.map((path) => (
                  <div key={`add-${path}`} style={{ color: "#4ade80" }}>+ {path}</div>
                ))}
                {pendingSyncApproval.diff.modified.map((path) => (
                  <div key={`mod-${path}`} style={{ color: "#facc15" }}>~ {path}</div>
                ))}
                {pendingSyncApproval.diff.removed.map((path) => (
                  <div key={`del-${path}`} style={{ color: "#f87171" }}>- {path}</div>
                ))}
              </div>
            </div>

            <div className="safestop-actions" style={{ display: "flex", gap: "0.75rem", flexWrap: "wrap", marginTop: "0.75rem" }}>
              <button
                type="button"
                className="btn approve"
                onClick={() => void liveDecideVaultSync("approve")}
              >
                {state.appLanguage === "fa" ? "تأیید و همگام‌سازی" : "Approve & Synchronize"}
              </button>
              <button
                type="button"
                className="btn reject"
                onClick={() => void liveDecideVaultSync("reject")}
              >
                {state.appLanguage === "fa" ? "رد و استفاده از تصویر قبلی" : "Reject & Use Prior Snapshot"}
              </button>
              <button
                type="button"
                className="btn ghost"
                onClick={() => void cancelActiveRun()}
              >
                {state.appLanguage === "fa" ? "لغو درخواست" : "Cancel Run"}
              </button>
            </div>
          </div>
        ) : safeStop ? (
        /* Recoverable Safe-Stop / Paused Run recovery view */
        <div className="safestop-card" role="alert">
          <div className="safestop-header">
            <span className="error-icon" aria-hidden="true">⚠</span>
            <div>
              <p className="err-title">{t("ui.safestop.title")}</p>
              {isCoreError ? (
                <div className="err-desc core-error-message" data-testid="core-error-message">
                  <p style={{ margin: "0 0 0.35rem 0" }}>
                    {state.inputErrorCode && (
                      <code dir="ltr">{state.inputErrorCode}</code>
                    )}
                  </p>
                  {coreDetails ? (
                    <>
                      {coreDetails.file && (
                        <p style={{ margin: "0 0 0.25rem 0" }}>
                          {t("ui.core.errorFile", { file: "" }).trim()}{" "}
                          <code dir="ltr">{coreDetails.file}</code>
                        </p>
                      )}
                      {coreDetails.issues && coreDetails.issues.length > 0 && (
                        <div style={{ margin: "0.25rem 0" }}>
                          <strong>{t("ui.core.errorIssues")}</strong>
                          <ul style={{ margin: "0.25rem 0 0.35rem 1.25rem", padding: 0 }}>
                            {coreDetails.issues.map((issue, idx) => {
                              const issueKey = `ui.core.issue.${issue.code}`;
                              const issueText = hasUiKey(issueKey)
                                ? t(issueKey as UiKey, {
                                    actual: issue.actual ?? "",
                                    folder: issue.folder ?? "01 Core",
                                    files: (issue.files ?? []).join(", "),
                                    entries: (issue.entries ?? []).join(", "),
                                  })
                                : issue.code;
                              return <li key={`${issue.code}-${idx}`}>{issueText}</li>;
                            })}
                          </ul>
                        </div>
                      )}
                      {coreDetails.required_header && (
                        <div style={{ marginTop: "0.35rem" }}>
                          <span>{t("ui.core.requiredHeader")}</span>
                          <pre
                            dir="ltr"
                            className="core-required-header"
                            style={{
                              margin: "0.25rem 0 0 0",
                              padding: "0.4rem 0.6rem",
                              borderRadius: "4px",
                              background: "rgba(255,255,255,0.06)",
                              border: "1px solid var(--border-color, #444)",
                              fontSize: "0.8rem",
                              overflowX: "auto",
                            }}
                          >
                            {coreDetails.required_header}
                          </pre>
                        </div>
                      )}
                    </>
                  ) : (
                    <>
                      <p style={{ margin: "0.25rem 0" }}>{localizedErrorMessage}</p>
                      {fallbackCoreHeader && (
                        <div style={{ marginTop: "0.35rem" }}>
                          <span>{t("ui.core.requiredHeader")}</span>
                          <pre
                            dir="ltr"
                            className="core-required-header"
                            style={{
                              margin: "0.25rem 0 0 0",
                              padding: "0.4rem 0.6rem",
                              borderRadius: "4px",
                              background: "rgba(255,255,255,0.06)",
                              border: "1px solid var(--border-color, #444)",
                              fontSize: "0.8rem",
                              overflowX: "auto",
                            }}
                          >
                            {fallbackCoreHeader}
                          </pre>
                        </div>
                      )}
                    </>
                  )}
                </div>
              ) : (
                <p className="err-desc">
                  stage: <strong>{state.run.current_stage || "pipeline"}</strong>
                  {state.inputErrorCode && (
                    <> · <code>{state.inputErrorCode}</code></>
                  )}
                  {" · "}reason: {localizedErrorMessage}
                </p>
              )}
            </div>
          </div>
          {state.safeStop && state.safeStop.userChoice !== "undecided" ? (
            <p role="note" className="muted safestop-feedback">
              {state.safeStop.userChoice === "fix"
                ? `Fix applied: dependency recovered. Note: the system cannot resume an interrupted run; submit a fresh input to process through the pipeline. (run: ${state.safeStop.runId})`
                : `Process stopped cleanly. No writes occurred. (run: ${state.safeStop.runId})`}
            </p>
          ) : (
            <>
              {isCoreError ? (
                <p className="safestop-core-guidance" data-testid="core-fix-guidance" style={{ margin: "0.5rem 0" }}>
                  {t("ui.core.fixGuidance")}
                </p>
              ) : !allowFixInput ? (
                <p className="safestop-path-guidance" data-testid="path-config-fix-guidance" style={{ margin: "0.5rem 0" }}>
                  {t("ui.recovery.pathConfigGuidance")}
                </p>
              ) : (
                <div className="safestop-fix-box">
                  <label htmlFor="fix-input">{t("ui.recovery.correctInputHeading")}</label>
                  <input
                    id="fix-input"
                    type="text"
                    className="input-field"
                    value={fixQueryInput}
                    onChange={(e) => setFixQueryInput(e.target.value)}
                    placeholder={t("ui.recovery.correctInputPlaceholder")}
                  />
                </div>
              )}
              <div className="safestop-actions">
                {liveAvailable ? (
                  <>
                    <button type="button" className="btn approve" onClick={() => void liveRetry()}>
                      {t("ui.recovery.retry")}
                    </button>
                    {allowFixInput && (
                      <button type="button" className="btn approve" onClick={() => void liveFix(fixQueryInput)}>
                        {t("ui.recovery.fixResume")}
                      </button>
                    )}
                    <button type="button" className="btn reject" onClick={() => void liveStop()}>
                      {t("ui.recovery.stopRun")}
                    </button>
                  </>
                ) : (
                  <>
                    <button type="button" className="btn approve" onClick={mockFix}>
                      {t("ui.safestop.fix")}
                    </button>
                    <button type="button" className="btn reject" onClick={mockStopProcess}>
                      {t("ui.safestop.stop")}
                    </button>
                  </>
                )}
              </div>
            </>
          )}
        </div>
      ) : showProposal ? (
        <div className="proposal-content" role="region" aria-label={t("ui.review.proposalReviewAria")}>
          {showFixture && (
            <p role="note" className="demo-banner">
              {t("ui.demo.banner")}
            </p>
          )}

          {/* Executability & Governance Boundary Explanatory Banner */}
          <div
            className={`proposal-executability-banner ${executable ? "exec-create" : "non-exec-review"}`}
            role="note"
            style={{
              padding: "0.6rem 0.8rem",
              borderRadius: "4px",
              marginBottom: "0.75rem",
              fontSize: "0.85rem",
              lineHeight: "1.4",
              background: executable ? "rgba(34, 197, 94, 0.1)" : "rgba(234, 179, 8, 0.12)",
              border: `1px solid ${executable ? "rgba(34, 197, 94, 0.3)" : "rgba(234, 179, 8, 0.35)"}`,
              color: executable ? "var(--text-color, #fff)" : "var(--accent-color, #e5a50a)",
            }}
          >
            {executable ? (
              <span>
                ⚡ <strong>Executable Action ({state.run.proposal_action || "CREATE"}):</strong> {t("ui.review.execBanner")}
              </span>
            ) : (
              <span>
                🛡️ <strong>Non-Executable Proposal ({state.run.proposal_action || "NEEDS_REVIEW"}):</strong> {t("ui.review.nonExecBanner")}
              </span>
            )}
          </div>

          <div className="proposal-header-box" style={{ marginBottom: "0.5rem" }}>
            <h3 className="proposal-title" style={{ margin: "0.25rem 0 0.5rem 0", fontSize: "1.1rem" }}>
              {state.run.proposal_title || liveApproval?.title || t("ui.review.proposedTitle")}
            </h3>
            {(state.run.destination || liveApproval?.destination) && (
              <p className="proposal-destination" style={{ fontSize: "0.8rem", color: "var(--muted-color, #888)", margin: "0.2rem 0" }}>
                {t("ui.review.targetDestination")} <code style={{ color: "var(--accent-color, #38bdf8)" }}>{state.run.destination || liveApproval?.destination}</code>
              </p>
            )}
            {(state.run.reason || liveApproval?.reason) && (
              <p className="proposal-reason" style={{ fontSize: "0.85rem", fontStyle: "italic", margin: "0.3rem 0" }}>
                {t("ui.review.analyticalJustification")} <span>{state.run.reason || liveApproval?.reason}</span>
              </p>
            )}
          </div>

          <div className="output-box">
            <p className="output-text">{state.run.edited_body ?? state.run.proposal_body}</p>
          </div>

          {/* Evidence, Provenance & Uncertainties Callouts */}
          {Boolean(
            (state.run.evidence && state.run.evidence.length > 0) ||
            (liveApproval?.evidence && liveApproval.evidence.length > 0) ||
            (state.run.uncertainties && state.run.uncertainties.length > 0) ||
            (liveApproval?.uncertainties && liveApproval.uncertainties.length > 0) ||
            (state.run.provenance && state.run.provenance.length > 0) ||
            (liveApproval?.provenance && liveApproval.provenance.length > 0)
          ) && (
            <div className="proposal-details-box" style={{ margin: "0.75rem 0", padding: "0.6rem 0.8rem", background: "var(--card-bg, rgba(255,255,255,0.02))", borderRadius: "4px", border: "1px solid var(--border-color, #333)", fontSize: "0.8rem" }}>
              {((state.run.provenance && state.run.provenance.length > 0) || (liveApproval?.provenance && liveApproval.provenance.length > 0)) && (
                <div style={{ marginBottom: "0.4rem" }}>
                  <strong>{t("ui.review.provenance")}</strong> {(state.run.provenance || liveApproval?.provenance || []).join(", ")}
                </div>
              )}
              {((state.run.evidence && state.run.evidence.length > 0) || (liveApproval?.evidence && liveApproval.evidence.length > 0)) && (
                <div style={{ marginBottom: "0.4rem" }}>
                  <strong>{t("ui.review.evidenceAnchors")}</strong>
                  <ul style={{ margin: "0.25rem 0 0 1.25rem", padding: 0 }}>
                    {(state.run.evidence || liveApproval?.evidence || []).map((evItem, idx) => (
                      <li key={`ev-${idx}`}>{evItem}</li>
                    ))}
                  </ul>
                </div>
              )}
              {((state.run.uncertainties && state.run.uncertainties.length > 0) || (liveApproval?.uncertainties && liveApproval.uncertainties.length > 0)) && (
                <div>
                  <strong>{t("ui.review.uncertainties")}</strong>
                  <ul style={{ margin: "0.25rem 0 0 1.25rem", padding: 0, color: "#facc15" }}>
                    {(state.run.uncertainties || liveApproval?.uncertainties || []).map((uncItem, idx) => (
                      <li key={`unc-${idx}`}>{uncItem}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          <div className="proposal-footer" style={{ display: "flex", justifyContent: "space-between", flexWrap: "wrap", alignItems: "center", gap: "0.5rem" }}>
            <TranslateAction
              text={state.run.edited_body ?? state.run.proposal_body}
              sourceKind="proposal"
              recordId={state.run.proposal_hash}
            />
            <div className="identity-labels" style={{ fontSize: "0.75rem", fontFamily: "var(--font-mono, monospace)" }}>
              {state.run.run_id && (
                <span className="run-id-label" style={{ marginRight: "1rem" }}>
                  run: <code>{state.run.run_id}</code>
                </span>
              )}
              {state.run.input_id && (
                <span className="input-id-label" data-testid="result-input-id" style={{ marginRight: "1rem" }}>
                  {t("ui.provenance.inputId")}: <code dir="ltr">{state.run.input_id}</code>
                </span>
              )}
              {state.run.input_hash && (
                <span
                  className="input-hash-label"
                  data-testid="result-input-hash"
                  title={state.run.input_hash}
                  style={{ marginRight: "1rem" }}
                >
                  {t("ui.provenance.inputHash")}: <code dir="ltr">{state.run.input_hash.slice(0, 12)}</code>
                </span>
              )}
              <span className="hash-label">
                proposal_hash: <code>{state.run.proposal_hash || "hash-pending"}</code>
              </span>
            </div>
          </div>

          {/* Action Seams */}
          <div className="action-row" role="group" aria-label={t("ui.review.humanReviewAria")}>
            {executable ? (
              <>
                {livePending ? (
                  <>
                    <button
                      type="button"
                      className="btn approve"
                      disabled={actionInFlight}
                      onClick={() => void liveApprove("approve")}
                    >
                      {actionInFlight ? t("ui.review.submitting") : t("ui.review.approve")}
                    </button>
                    <button
                      type="button"
                      className="btn ghost"
                      disabled={actionInFlight}
                      onClick={() => {
                        setDraft(state.run.edited_body ?? state.run.proposal_body);
                        setDraftTitle(state.run.proposal_title);
                        setEditing((v) => !v);
                      }}
                    >
                      {t("ui.review.edit")}
                    </button>
                    <button
                      type="button"
                      className="btn reject"
                      disabled={actionInFlight}
                      onClick={() => void liveApprove("reject")}
                    >
                      {actionInFlight ? t("ui.review.submitting") : t("ui.review.reject")}
                    </button>
                    <button
                      type="button"
                      className="btn ghost note-btn"
                      disabled={actionInFlight}
                      onClick={() => setShowNoteModal(true)}
                    >
                      {t("ui.review.readGeneratedNote")}
                    </button>
                    {liveError && <p role="alert" className="err-text">{liveError}</p>}
                  </>
                ) : mockAllowed ? (
                  <>
                    <button type="button" className="btn approve" onClick={mockApprove}>
                      {t("ui.review.approve")}
                    </button>
                    <button
                      type="button"
                      className="btn ghost"
                      onClick={() => {
                        setDraft(state.run.edited_body ?? state.run.proposal_body);
                        setDraftTitle(state.run.proposal_title);
                        setEditing((v) => !v);
                      }}
                    >
                      {t("ui.review.edit")}
                    </button>
                    <button type="button" className="btn reject" onClick={mockReject}>
                      {t("ui.review.reject")}
                    </button>
                    <button type="button" className="btn ghost note-btn" onClick={() => setShowNoteModal(true)}>
                      {t("ui.review.readGeneratedNote")}
                    </button>
                    <button
                      type="button"
                      className="btn ghost test-affordance"
                      onClick={() => mockSafeStop(state.run.current_stage, "test dependency unavailable", "embedding-model")}
                    >
                      {t("ui.demo.safeStop")}
                    </button>
                    <span aria-live="polite" className="muted review-state-badge">
                      mock state: {state.run.review_state}
                    </span>
                    {state.run.review_state === "mock_edited_stale" && (
                      <p role="note" className="muted">
                        Display only; no authoritative re-hash was performed in test mode.
                      </p>
                    )}
                  </>
                ) : (
                  <span className="muted">review state: {state.run.review_state}</span>
                )}
              </>
            ) : isReviewAction ? (
              <div className="review-acknowledge">
                <p className="review-hint">
                  {t("ui.review.flaggedHint").replace("{action}", state.run.proposal_action || "")}
                </p>
                {state.run.accepted ? (
                  <p aria-live="polite" className="ok-text">✓ {t("ui.review.acknowledged")}</p>
                ) : (
                  <div style={{ display: "flex", gap: "0.75rem", alignItems: "center", flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="btn acknowledge"
                      disabled={actionInFlight}
                      onClick={() => {
                        if (liveAvailable) void liveAccept();
                      }}
                    >
                      {actionInFlight ? t("ui.review.submittingAck") : t("ui.review.acknowledge")}
                    </button>
                    {actionInFlight && <span className="muted" style={{ fontSize: "0.8rem" }}>{t("ui.review.submittingDecision")}</span>}
                  </div>
                )}
                {liveError && <p role="alert" className="err-text" style={{ marginTop: "0.5rem" }}>{liveError}</p>}
              </div>
            ) : (
              <div className="non-executable-row">
                <span className="muted">{t("ui.review.nonExecutable")}</span>
                {state.run.accepted ? (
                  <span className="ok-text">✓ {t("ui.review.acknowledged")}</span>
                ) : (
                  <button
                    type="button"
                    className="btn ghost"
                    disabled={actionInFlight}
                    onClick={() => void liveAccept()}
                  >
                    {actionInFlight ? t("ui.review.submitting") : t("ui.review.acknowledge")}
                  </button>
                )}
                {liveError && <p role="alert" className="err-text">{liveError}</p>}
              </div>
            )}
          </div>

          {/* Inline Edit Form */}
          {editing && (
            <div className="edit-modal-box">
              <h4>{t("ui.review.editProposal")}</h4>
              <label htmlFor="edit-title">{t("ui.review.editTitle")}</label>
              <input
                id="edit-title"
                className="input-field"
                value={draftTitle}
                onChange={(e) => setDraftTitle(e.target.value)}
              />
              <label htmlFor="edit">{liveAvailable ? t("ui.review.editLiveBody") : t("ui.review.editSample")}</label>
              <textarea
                id="edit"
                className="textarea-field"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                rows={5}
              />
              <div className="edit-actions">
                <button
                  type="button"
                  className="btn approve"
                  onClick={() => {
                    if (liveAvailable) {
                      void liveEditProposal(draftTitle, draft, "User edit via UI");
                    } else {
                      mockEdit(draft);
                    }
                    setEditing(false);
                  }}
                >
                  {liveAvailable ? t("ui.review.saveEditLive") : t("ui.review.saveEdit")}
                </button>
                <button type="button" className="btn ghost" onClick={() => setEditing(false)}>
                  Cancel
                </button>
              </div>
            </div>
          )}
        </div>
      ) : isRunning ? (
        <div className="processing-card" role="status" aria-live="polite">
          <div className="processing-indicator">
            <span className="processing-spinner" aria-hidden="true" />
          </div>
          <div className="processing-info">
            <p className="processing-stage-label">
              {t("ui.result.processingStage")}: <strong className="stage-highlight">{state.run.current_stage ? state.run.current_stage.toUpperCase() : "INPUT"}</strong>
            </p>
            <p className="processing-status-text">
              {state.run.status || t("ui.result.processingDesc")}
            </p>
            <p className="muted processing-meta">
              run: <code>{state.run.run_id}</code>
            </p>
            <div className="processing-actions" style={{ marginTop: "0.5rem" }}>
              <button
                type="button"
                className="btn reject small"
                onClick={() => void cancelActiveRun()}
              >
                {t("ui.recovery.stop")}
              </button>
            </div>
          </div>
        </div>
      ) : (
        <div className="idle-state">
          <p className="muted">
            {state.sourceMode === "vault"
              ? t("ui.result.vaultIdle")
              : t("ui.result.testIdle")}
          </p>
        </div>
      )}
      {liveMetadataPreview &&
        liveMetadataPreview.rendered_block &&
        (!state.run.run_id || liveMetadataPreview.run_id === state.run.run_id) && (
          <div
            className="metadata-preview-card"
            data-testid="metadata-block-preview"
            aria-label={t("ui.metadataPreview.title")}
            style={{
              marginTop: "0.75rem",
              padding: "0.75rem",
              borderRadius: "6px",
              border: "1px solid var(--border-color, #444)",
              background: "var(--card-bg, rgba(255,255,255,0.03))",
            }}
          >
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                gap: "0.5rem",
                marginBottom: "0.5rem",
                flexWrap: "wrap",
              }}
            >
              <strong data-testid="metadata-block-preview-title">
                {t("ui.metadataPreview.title")}
              </strong>
              <span className="badge-chip" data-testid="metadata-block-preview-badge">
                {t("ui.metadataPreview.readOnlyBadge")}
              </span>
            </div>
            <pre
              data-testid="metadata-block-preview-content"
              dir={liveMetadataPreview.staging_language === "fa" ? "rtl" : "ltr"}
              lang={liveMetadataPreview.staging_language}
              style={{
                margin: 0,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                fontFamily: "inherit",
              }}
            >
              {liveMetadataPreview.rendered_block}
            </pre>
          </div>
        )}
      {liveChunkPreview &&
        liveChunkPreview.items.length > 0 &&
        (!state.run.run_id || liveChunkPreview.run_id === state.run.run_id) && (
          <div
            className="chunk-preview-card"
            data-testid="chunk-preview"
            aria-label={t("ui.chunkPreview.title")}
            style={{
              marginTop: "0.75rem",
              padding: "0.75rem",
              borderRadius: "6px",
              border: "1px solid var(--border-color, #444)",
              background: "var(--card-bg, rgba(255,255,255,0.03))",
            }}
          >
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                gap: "0.5rem",
                marginBottom: "0.5rem",
                flexWrap: "wrap",
              }}
            >
              <strong data-testid="chunk-preview-title">
                {t("ui.chunkPreview.title")} ({liveChunkPreview.chunk_count})
              </strong>
              <span className="badge-chip" data-testid="chunk-preview-badge">
                {t("ui.chunkPreview.readOnlyBadge")}
              </span>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem" }}>
              {liveChunkPreview.items.map((item) => (
                <div
                  key={item.chunk_id || item.position}
                  data-testid="chunk-preview-item"
                  style={{
                    padding: "0.5rem",
                    borderRadius: "4px",
                    border: "1px solid var(--border-color, #333)",
                  }}
                >
                  <div
                    className="muted"
                    style={{ fontSize: "0.75rem", marginBottom: "0.25rem" }}
                  >
                    {t("ui.chunkPreview.chunkMeta", {
                      index: item.position + 1,
                      chars: item.char_count,
                    })}
                    {item.section ? ` · ${item.section}` : ""}
                  </div>
                  <pre
                    data-testid="chunk-preview-item-text"
                    dir={item.dir}
                    style={{
                      margin: 0,
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-word",
                      fontFamily: "inherit",
                    }}
                  >
                    {item.text}
                  </pre>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Generated Note Reader Modal */}
      {showNoteModal && (
        <div className="modal-overlay" role="dialog" aria-modal="true" aria-labelledby="note-reader-title">
          <div className="modal-card reader-card">
            <div className="modal-header">
              <h3 id="note-reader-title">{state.run.proposal_title || t("ui.review.defaultNoteTitle")}</h3>
              <button type="button" className="close-btn" onClick={() => setShowNoteModal(false)}>✕</button>
            </div>
            <div className="modal-body note-markdown">
              <pre>{state.run.edited_body ?? state.run.proposal_body}</pre>
            </div>
            <div className="modal-footer">
              <button type="button" className="btn ghost" onClick={() => setShowNoteModal(false)}>{t("ui.common.close")}</button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}

export function Journals() {
  const { state, liveAvailable, stepJournal, refreshJournals } = useStore();
  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);

  const [viewAllOpen, setViewAllOpen] = useState(false);

  const showFixtures = !liveAvailable && state.sourceMode === "test";
  const vaultNoLive = state.sourceMode === "vault" && !liveAvailable;
  const audits = liveAvailable ? state.recentAudits : (showFixtures ? state.recentAudits : []);
  const staging = liveAvailable ? state.recentStaging : (showFixtures ? state.recentStaging : []);

  const totalSlots = Math.max(audits.length, staging.length);
  const activeIdx = totalSlots > 0 ? (state.journalIndex % totalSlots) : 0;

  const currentAudit = audits[activeIdx];
  const currentStaging = staging[activeIdx];

  return (
    <div className="stacked-journals">
      {/* 1. Upper Journal: Summary Of Recent Audits */}
      <section aria-label={t("ui.journals.audit")} className="panel journal-panel audit-journal">
        <div className="panel-head">
          <div className="journal-title-row">
            <h2>{t("ui.journals.recentAuditsSummary")}</h2>
            <span className="pager-indicator">
              [{totalSlots > 0 ? activeIdx + 1 : 0} {t("ui.journals.pager")} {totalSlots}]
            </span>
          </div>
          <div className="pager-nav">
            <button type="button" className="btn ghost small" aria-label={t("ui.journals.prev")} onClick={() => stepJournal(-1)}>‹</button>
            <button type="button" className="btn ghost small" aria-label={t("ui.journals.next")} onClick={() => stepJournal(1)}>›</button>
          </div>
        </div>

        <div className="journal-newspaper-card">
          {vaultNoLive ? (
            <p className="muted">{t("ui.journals.vaultNoLive")}</p>
          ) : currentAudit ? (
            <div className="newspaper-content">
              <div className="newspaper-meta">
                <span className="news-time">{currentAudit.timestamp ? currentAudit.timestamp.slice(0, 19).replace("T", " ") : "Recent"}</span>
                <span className="news-digest">digest: {currentAudit.digest || currentAudit.id.slice(0, 12)}</span>
                <span className={`status-badge ${currentAudit.statusKey === "journal.passed" ? "ok" : "failed"}`}>
                  {t(currentAudit.statusKey as Parameters<typeof translate>[1])}
                </span>
                {currentAudit.emergency && (
                  <span className="status-badge failed emergency-badge">
                    {t("ui.status.emergencyJournal")}
                  </span>
                )}
              </div>
              {(currentAudit.inputId || currentAudit.inputHash) && (
                <div
                  className="newspaper-provenance"
                  style={{ display: "flex", gap: "0.75rem", flexWrap: "wrap", fontSize: "0.75rem", margin: "0.25rem 0" }}
                >
                  {currentAudit.inputId && (
                    <span className="news-input-id" data-testid="audit-input-id">
                      {t("ui.provenance.inputId")}: <code dir="ltr">{currentAudit.inputId}</code>
                    </span>
                  )}
                  {currentAudit.inputHash && (
                    <span
                      className="news-input-hash"
                      data-testid="audit-input-hash"
                      title={currentAudit.inputHash}
                    >
                      {t("ui.provenance.inputHash")}: <code dir="ltr">{currentAudit.inputHash.slice(0, 12)}</code>
                    </span>
                  )}
                </div>
              )}
              <h4 className="news-title">{currentAudit.title || `Audit Record: ${currentAudit.id}`}</h4>
              <p className="news-summary">{currentAudit.summary || `Audit record registered in category ${currentAudit.statusKey}.`}</p>
              {currentAudit.narrative && (
                <div className="news-narrative">
                  <div className="narrative-badge">
                    <span>{t("ui.journals.continuousAuditNarrative")}</span>
                  </div>
                  <pre className="narrative-body">{currentAudit.narrative}</pre>
                </div>
              )}
              <TranslateAction
                text={currentAudit.narrative || currentAudit.summary || currentAudit.title}
                sourceKind="audit_narrative"
                recordId={currentAudit.id || currentAudit.record_id}
                sourceLang={currentAudit.narrative_language || state.auditLanguage}
              />
            </div>
          ) : (
            <p className="muted">{t("ui.empty.journals")}</p>
          )}
        </div>

        <div className="journal-foot">
          <span className="sync-timer">{t("ui.journals.synchronized")}</span>
          <button
            type="button"
            className="btn ghost small"
            title={t(state.sourceMode === "test" ? "ui.journals.viewAllOffline" : "ui.journals.viewAllUnsupported")}
            onClick={() => setViewAllOpen(true)}
          >
            {t("ui.journals.viewAll")}
          </button>
        </div>
      </section>

      {/* 2. Lower Journal: Summary Of Recent Staging */}
      <section aria-label={t("ui.journals.staging")} className="panel journal-panel staging-journal">
        <div className="panel-head">
          <div className="journal-title-row">
            <h2>{t("ui.journals.recentStagingSummary")}</h2>
            <span className="pager-indicator">
              [{totalSlots > 0 ? activeIdx + 1 : 0} {t("ui.journals.pager")} {totalSlots}]
            </span>
          </div>
          <div className="pager-nav">
            <button type="button" className="btn ghost small" aria-label={t("ui.journals.prev")} onClick={() => stepJournal(-1)}>‹</button>
            <button type="button" className="btn ghost small" aria-label={t("ui.journals.next")} onClick={() => stepJournal(1)}>›</button>
          </div>
        </div>

        <div className="journal-newspaper-card">
          {vaultNoLive ? (
            <p className="muted">{t("ui.journals.vaultNoLive")}</p>
          ) : currentStaging ? (
            <div className="newspaper-content">
              <div className="newspaper-meta">
                <span className="news-time">{currentStaging.timestamp ? currentStaging.timestamp.slice(0, 19).replace("T", " ") : "Recent"}</span>
                <span className={`status-badge ${currentStaging.staging_available ? "ok" : "unavailable"}`}>
                  {currentStaging.staging_available ? "Staged" : "Unavailable"}
                </span>
                {currentStaging.emergency && (
                  <span className="status-badge failed emergency-badge">
                    {t("ui.status.emergency")}
                  </span>
                )}
              </div>
              <h4 className="news-title">{currentStaging.title || t("ui.journals.defaultStagingTitle")}</h4>
              <p className="news-summary excerpt">
                {currentStaging.excerpt || (currentStaging.staging_available ? t("ui.journals.stagingReadyExcerpt") : t("ui.journals.stagingUnavailableExcerpt"))}
              </p>
              <TranslateAction
                text={currentStaging.excerpt || currentStaging.title}
                sourceKind="staging_note"
                recordId={currentStaging.id || currentStaging.proposalHash || currentStaging.record_id || currentStaging.proposal_hash}
              />
            </div>
          ) : (
            <p className="muted">{t("ui.empty.journals")}</p>
          )}
        </div>

        <div className="journal-foot">
          <button type="button" className="btn ghost small" onClick={() => void refreshJournals()}>
            {t("ui.journals.refresh")}
          </button>
          <button
            type="button"
            className="btn ghost small"
            title={t(state.sourceMode === "test" ? "ui.journals.viewAllOffline" : "ui.journals.viewAllUnsupported")}
            onClick={() => setViewAllOpen(true)}
          >
            {t("ui.journals.viewAll")}
          </button>
        </div>
      </section>

      {/* View All Journals Modal */}
      {viewAllOpen && (
        <div className="modal-overlay" role="dialog" aria-modal="true" aria-labelledby="viewall-title">
          <div className="modal-card wide-card">
            <div className="modal-header">
              <h3 id="viewall-title">{t("ui.journals.allHistoricalRecords")}</h3>
              <button type="button" className="close-btn" onClick={() => setViewAllOpen(false)}>✕</button>
            </div>
            <div className="modal-body">
              <h4>{t("ui.journals.auditsTrail")}</h4>
              <table className="journal-table">
                <thead>
                  <tr>
                    <th>{t("ui.table.timestamp")}</th>
                    <th>{t("ui.table.digest")}</th>
                    <th>{t("ui.table.outcome")}</th>
                    <th>{t("ui.table.reference")}</th>
                  </tr>
                </thead>
                <tbody>
                  {audits.map((a) => (
                    <tr key={a.id}>
                      <td><time>{a.timestamp}</time></td>
                      <td>{a.digest || a.id}</td>
                      <td>{t(a.statusKey as Parameters<typeof translate>[1])}</td>
                      <td>{a.artifactReference || "—"}</td>
                    </tr>
                  ))}
                  {audits.length === 0 && (
                    <tr><td colSpan={4}>{t("ui.journals.noAudits")}</td></tr>
                  )}
                </tbody>
              </table>

              <h4 style={{ marginTop: "1.5rem" }}>{t("ui.journals.stagingArtifacts")}</h4>
              <table className="journal-table">
                <thead>
                  <tr>
                    <th>{t("ui.table.timestamp")}</th>
                    <th>{t("ui.table.titleRef")}</th>
                    <th>{t("ui.table.status")}</th>
                  </tr>
                </thead>
                <tbody>
                  {staging.map((s) => (
                    <tr key={s.id}>
                      <td><time>{s.timestamp}</time></td>
                      <td>{s.title || s.artifactReference || s.id}</td>
                      <td>{s.staging_available ? t("ui.status.staged") : t("ui.status.unavailable")}</td>
                    </tr>
                  ))}
                  {staging.length === 0 && (
                    <tr><td colSpan={3}>{t("ui.journals.noStaging")}</td></tr>
                  )}
                </tbody>
              </table>
            </div>
            <div className="modal-footer">
              <button type="button" className="btn ghost" onClick={() => setViewAllOpen(false)}>{t("ui.common.close")}</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export function Welcome() {
  const { state, setAppLanguage, setWelcomed } = useStore();
  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);
  if (state.welcomed) return null;

  interface GuideItem {
    id: string;
    titleKey: Parameters<typeof translate>[1];
    descKey: Parameters<typeof translate>[1];
  }

  interface GuideGroup {
    id: string;
    titleKey: Parameters<typeof translate>[1];
    items: GuideItem[];
  }

  const groups: GuideGroup[] = [
    {
      id: "modes",
      titleKey: "ui.welcome.group.modes",
      items: [
        { id: "test", titleKey: "ui.welcome.modeTest.title", descKey: "ui.welcome.modeTest.desc" },
        { id: "vault", titleKey: "ui.welcome.modeVault.title", descKey: "ui.welcome.modeVault.desc" },
      ],
    },
    {
      id: "config",
      titleKey: "ui.welcome.group.config",
      items: [
        { id: "staging", titleKey: "ui.welcome.staging.title", descKey: "ui.welcome.staging.desc" },
        { id: "audit", titleKey: "ui.welcome.audit.title", descKey: "ui.welcome.audit.desc" },
        { id: "database", titleKey: "ui.welcome.database.title", descKey: "ui.welcome.database.desc" },
        { id: "ai", titleKey: "ui.welcome.ai.title", descKey: "ui.welcome.ai.desc" },
        { id: "knowledgeLanguage", titleKey: "ui.welcome.knowledgeLanguage.title", descKey: "ui.welcome.knowledgeLanguage.desc" },
      ],
    },
  ];

  return (
    <div className="welcome-overlay" role="dialog" aria-modal="true" aria-label={t("ui.welcome.title")}>
      <div className="panel welcome-card">
        <div className="brand-row">
          <span className="logo" aria-label="LA-E">
            <span className="logo-l" aria-hidden="true">L</span>
            <span className="logo-a" aria-hidden="true">A</span>
            <span className="logo-sep" aria-hidden="true">-</span>
            <span className="logo-e" aria-hidden="true">E</span>
          </span>
          <span className="ver">v0.1</span>
        </div>
        <h2>{t("ui.welcome.title")}</h2>
        <p className="welcome-intro">{t("ui.welcome.intro")}</p>

        <div className="welcome-lang-box">
          <span className="note">{t("ui.settings.appLanguage")}:</span>
          <div role="radiogroup" aria-label={t("ui.settings.appLanguage")} className="button-group">
            <button
              type="button"
              role="radio"
              className={state.appLanguage === "en" ? "selected" : ""}
              aria-checked={state.appLanguage === "en"}
              aria-label="English"
              onClick={() => setAppLanguage("en")}
            >
              English
            </button>
            <button
              type="button"
              role="radio"
              className={state.appLanguage === "fa" ? "selected" : ""}
              aria-checked={state.appLanguage === "fa"}
              aria-label="فارسی"
              onClick={() => setAppLanguage("fa")}
            >
              فارسی
            </button>
          </div>
        </div>

        <div className="welcome-sections" tabIndex={0} role="region" aria-label={t("ui.welcome.title")}>
          {groups.map((grp) => (
            <section key={grp.id} className="welcome-group" aria-labelledby={`welcome-grp-${grp.id}`}>
              <h3 id={`welcome-grp-${grp.id}`} className="welcome-group-title">
                {t(grp.titleKey)}
              </h3>
              <dl className="welcome-group-grid">
                {grp.items.map((item) => (
                  <div key={item.id} className="welcome-item">
                    <dt>{t(item.titleKey)}</dt>
                    <dd>{t(item.descKey)}</dd>
                  </div>
                ))}
              </dl>
            </section>
          ))}
        </div>

        <button type="button" className="btn approve enter-btn" onClick={setWelcomed}>
          {t("ui.welcome.enter")}
        </button>
      </div>
    </div>
  );
}

export function Composer() {
  const {
    state,
    setComposer,
    liveAvailable,
    startLiveRun,
    liveError,
    setRetrievalType,
  } = useStore();
  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);
  const semanticReady =
    state.resources.vector_db.validity === "configured_valid" &&
    state.resources.embedding_model.validity === "configured_valid";

  const [text, setText] = useState(state.composerText);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // Sync external changes (e.g. if store clears text on submit or external reset)
  useEffect(() => {
    setText(state.composerText);
    if (!state.composerText && textareaRef.current) {
      textareaRef.current.style.height = "auto";
    }
  }, [state.composerText]);

  // Pure client-side UTF-8 byte calculation: 0ms, zero lag, no backend needed
  const byteCount = useMemo(() => {
    return new TextEncoder().encode(text).length;
  }, [text]);

  const MIN_LETTERS = 50;
  const { letterCount, tokenCount } = useMemo(() => {
    const normalized = text.normalize("NFC");
    const letters = normalized.match(/\p{L}/gu);
    const filteredLetters = letters
      ? letters.filter((ch) => ch !== "\u0640").length
      : 0;
    const tokens = normalized.match(/[\p{L}\p{N}_\u200c]+/gu);
    return {
      letterCount: filteredLetters,
      tokenCount: tokens ? tokens.length : 0,
    };
  }, [text]);
  const hasMinLetters = letterCount >= MIN_LETTERS;

  const isOversized = byteCount > 1_000_000;
  const isFixtureRun = !state.run.run_id || state.run.run_id.startsWith("run-fixture");

  const runActive =
    liveAvailable &&
    !isFixtureRun &&
    !state.run.stopped &&
    Boolean(state.run.status) &&
    !state.run.status.toLowerCase().includes("finished") &&
    !state.run.status.toLowerCase().includes("terminal") &&
    !state.run.status.toLowerCase().includes("completed") &&
    !state.run.status.toLowerCase().includes("already completed") &&
    state.run.current_stage !== "completed";

  const vaultReady = state.sourceMode !== "vault" || state.resources.vault.validity === "configured_valid";
  const hasContent = text.trim().length > 0;
  const canSubmit = !runActive && hasContent && !isOversized && vaultReady;

  const handleChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const val = e.target.value;
    // Immediate local state update: absolutely zero input lag
    setText(val);

    // Auto-grow textarea smoothly without jumping
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 120)}px`;
    }

    // Non-blocking sync to global store so background listeners remain updated
    startTransition(() => {
      setComposer(true, val);
    });
  };

  const handleSubmit = (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    const trimmed = text.trim();
    if (!trimmed || isOversized || runActive || !vaultReady) return;

    if (liveAvailable) {
      setText("");
      if (textareaRef.current) {
        textareaRef.current.style.height = "auto";
      }
      setComposer(true, "");
      void startLiveRun(trimmed);
    } else {
      // Backend is unavailable: retain draft in composer, do not clear
      void startLiveRun(trimmed);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (canSubmit) {
        handleSubmit();
      }
    }
  };

  return (
    <div className="composer-inplace">
      <form
        className="composer-form"
        onSubmit={handleSubmit}
        role="region"
        aria-label={t("ui.welcome.composer.title")}
      >
        <div className="composer-strategy-bar">
          <span className="strategy-label">{t("ui.strategy.title")}:</span>
          <button
            type="button"
            className={`strategy-chip ${state.retrievalType === "lexical" ? "active" : ""}`}
            onClick={() => setRetrievalType("lexical")}
            disabled={runActive}
            aria-pressed={state.retrievalType === "lexical"}
          >
            ● {t("ui.strategy.lexical")}
          </button>
          <button
            type="button"
            className={`strategy-chip ${state.retrievalType === "semantic" ? "active" : ""}`}
            onClick={() => setRetrievalType("semantic")}
            disabled={runActive}
            aria-pressed={state.retrievalType === "semantic"}
            title={semanticReady ? undefined : t("ui.nav.semanticNeedsSetup")}
          >
            ● {t("ui.strategy.semantic")} {semanticReady ? "" : "⚠"}
          </button>
          <button
            type="button"
            className="strategy-chip disabled"
            disabled={true}
            title={t("ui.strategy.hybridDisabled")}
          >
            ○ {t("ui.strategy.hybrid")}
          </button>
          <span
            className="strategy-label composer-source-indicator"
            data-input-source="chat_input"
          >
            {t("ui.composer.sourceLabel")}: {t("ui.composer.sourceChatTextOnly")}
          </span>
          <span
            className="strategy-label composer-type-indicator"
            data-input-type="text"
          >
            {t("ui.composer.typeLabel")}: {t("ui.composer.typeTextOnly")}
          </span>
        </div>
        <div className="composer-input-row">
          <textarea
            ref={textareaRef}
            id="chat-composer-textarea"
            className="composer-inplace-textarea"
            rows={1}
            value={text}
            onChange={handleChange}
            onKeyDown={handleKeyDown}
            placeholder={t("ui.composer.placeholder")}
            disabled={runActive}
            aria-label={t("ui.composer.placeholder")}
            autoComplete="off"
            spellCheck="false"
          />
          <div className="composer-actions">
            <button
              type="submit"
              className="btn approve submit-btn"
              disabled={!canSubmit}
              title={
                runActive
                  ? t("ui.composer.runningHint")
                  : !vaultReady
                  ? (state.appLanguage === "fa"
                    ? "برای ارسال در حالت مخزن، انتخاب یک پوشه معتبر الزامی است"
                    : "A valid Obsidian Vault must be selected before processing in Vault Mode")
                  : !hasMinLetters && text.length > 0
                  ? state.appLanguage === "fa"
                    ? `حداقل ۵۰ حرف برای پردازش لازم است (فعلی: ${letterCount} حرف) — ارسال برای دریافت راهنمای شفاف‌سازی از پس‌اند`
                    : `Minimum 50 letters required for processing (current: ${letterCount} letters) — backend will request clarification`
                  : liveAvailable
                  ? t("ui.composer.submitLive")
                  : t("ui.composer.submitTestHint")
              }
            >
              {runActive
                ? t("ui.composer.running")
                : liveAvailable
                ? t("ui.composer.submitLive")
                : t("ui.composer.submit")}
            </button>
          </div>
        </div>
        {text.length > 0 && (
          <div className="composer-meta-row" aria-live="polite">
            {isOversized ? (
              <span className="composer-oversized-badge" role="alert">
                ⚠️ {t("ui.composer.oversized")} ({(byteCount / 1024).toFixed(1)} KB)
              </span>
            ) : (
              <>
                <span className={`composer-word-badge ${hasMinLetters ? "word-count-ok" : "word-count-needed"}`}>
                  {state.appLanguage === "fa"
                    ? `${letterCount} / ۵۰ حرف (${tokenCount} توکن)${hasMinLetters ? " — آماده ارسال" : " — نیاز به داده بیشتر"}`
                    : `${letterCount} / 50 letters (${tokenCount} tokens)${hasMinLetters ? " — ready to send" : " — more data needed"}`}
                </span>
                <span className="composer-char-badge">
                  {text.length} {state.appLanguage === "fa" ? "نویسه" : "chars"} ({byteCount} B)
                </span>
              </>
            )}
          </div>
        )}
        {liveError && (
          <p role="alert" className="err-text composer-err">
            {liveError === "connection_unavailable"
              ? t("input.error.connection_unavailable")
              : liveError === "transport_eviction"
                ? t("input.error.transport_eviction")
                : liveError === "transport_error"
                  ? t("input.error.transport_error")
                  : liveError}
          </p>
        )}
      </form>
      <p className="responsibility">{t("ui.responsibility")}</p>
    </div>
  );
}
