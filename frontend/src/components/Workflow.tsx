import { useEffect, useRef, useState, type ReactElement } from "react";
import { useStore } from "../state/store";
import { hasUiKey, ERROR_CODE_TO_KEY, translate, type UiKey } from "../i18n/resources";
import type { RunEvent } from "../contracts/transport";
import type { AppLanguage } from "../contracts/ui";
import { Stage1TraceLine, isStage1TraceEvent } from "./stage1Trace";
import {
  deriveWorkflow,
  isTerminalSuccess,
  deriveActiveSubstep,
  deriveActiveRetrievalState,
  deriveRetrievalSubsteps,
  deriveRetrievalUnitSubsteps,
  deriveStageSubsteps,
  deriveWorkflowRetrievalCheckC,
  type ActiveSubstepState,
  type RetrievalSubstepStatus,
  type SubstageStateResult,
} from "./workflowStages";

function renderActiveSubstepBadge(
  sub: ActiveSubstepState,
  t: (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) => string,
  key?: string,
) {
  return (
    <span
      key={key}
      className={`badge info ${sub.isRunning ? "running" : sub.phase === "completed" ? "completed" : "unknown"}`}
      data-phase={sub.phase}
      data-query-unit-id={sub.queryUnitId ?? undefined}
    >
      {sub.isRunning ? "▶ " : sub.phase === "completed" ? "✓ " : "• "}
      {t((`ui.substep.${sub.operation}`) as Parameters<typeof translate>[1]) || sub.operation.replace(/_/g, " ")} {sub.isRunning ? `(${t("ui.substep.running")})` : sub.phase === "completed" ? `(${t("ui.substep.completed")})` : `(${t((`ui.substep.${sub.phase}`) as Parameters<typeof translate>[1]) || sub.phase})`}
      {sub.queryUnitId ? ` · ${t("ui.workflow.queryUnitLabel", { id: sub.queryUnitId })}` : ""}
    </span>
  );
}

function eventLine(kind: string, stage: string, message: string, operation?: string): string {
  const where = stage ? (operation ? ` [${stage}:${operation}]` : ` [${stage}]`) : "";
  return `${where} ${message || kind}`.trim();
}

function isReaderSelectionEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "reader_selection" &&
    e.kind === "status"
  );
}

function ReaderSelectionLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:reader_selection] ";
  const renderTokenized = (template: string, token: string, value: string) => {
    const parts = template.split(token);
    return (
      <>
        {parts.map((part, idx) => (
          <span key={idx}>
            {part}
            {idx < parts.length - 1 && <bdi dir="ltr">{value}</bdi>}
          </span>
        ))}
      </>
    );
  };

  let content: ReactElement;
  if (event.phase === "started") {
    const src = event.source_type || "—";
    const tmpl = translate(auditLanguage, "ui.ingestion.readerSelectionStarted");
    content = renderTokenized(tmpl, "{source}", src);
  } else if (event.phase === "completed") {
    const readerLabel = event.reader || event.reader_id || "—";
    const tmpl = translate(auditLanguage, "ui.ingestion.readerSelected");
    content = renderTokenized(tmpl, "{reader}", readerLabel);
  } else if (event.phase === "failed") {
    const codeKey = event.error_code ? ERROR_CODE_TO_KEY[event.error_code] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : (event.reason || event.message || event.error_code || "unknown error");
    const tmpl = translate(auditLanguage, "ui.ingestion.readerSelectionFailed");
    content = renderTokenized(tmpl, "{reason}", reason);
  } else {
    content = <>{event.message || event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="reader-selection-line"
      data-phase={event.phase || undefined}
      data-reader-id={event.reader_id || undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function isReadingEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "reading" &&
    e.kind === "status"
  );
}

function ReadingLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:reading] ";
  const renderTokenized = (template: string, token: string, value: string) => {
    const parts = template.split(token);
    return (
      <>
        {parts.map((part, idx) => (
          <span key={idx}>
            {part}
            {idx < parts.length - 1 && <bdi dir="ltr">{value}</bdi>}
          </span>
        ))}
      </>
    );
  };

  let content: ReactElement;
  if (event.phase === "started") {
    const readerLabel = event.reader || event.reader_id || "—";
    const tmpl = translate(auditLanguage, "ui.ingestion.readingStarted");
    content = renderTokenized(tmpl, "{reader}", readerLabel);
  } else if (event.phase === "completed") {
    if (typeof event.raw_length === "number" && Number.isFinite(event.raw_length)) {
      const tmpl = translate(auditLanguage, "ui.ingestion.readingCompleted");
      content = renderTokenized(tmpl, "{count}", String(event.raw_length));
    } else {
      content = <>{translate(auditLanguage, "ui.substep.completed")}</>;
    }
  } else if (event.phase === "failed") {
    const codeKey = event.error_code ? ERROR_CODE_TO_KEY[event.error_code] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : translate(auditLanguage, "ingestion.error.reader_execution_failed");
    const tmpl = translate(auditLanguage, "ui.ingestion.readingFailed");
    content = renderTokenized(tmpl, "{reason}", reason);
  } else {
    content = <>{event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="reading-line"
      data-phase={event.phase || undefined}
      data-reader-id={event.reader_id || undefined}
      data-raw-length={typeof event.raw_length === "number" ? String(event.raw_length) : undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function isCleaningEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "cleaning" &&
    e.kind === "status"
  );
}

function CleaningLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:cleaning] ";
  const renderTokenized = (template: string, token: string, value: string) => {
    const parts = template.split(token);
    return (
      <>
        {parts.map((part, idx) => (
          <span key={idx}>
            {part}
            {idx < parts.length - 1 && <bdi dir="ltr">{value}</bdi>}
          </span>
        ))}
      </>
    );
  };

  let content: ReactElement;
  if (event.phase === "started") {
    content = <>{translate(auditLanguage, "ui.ingestion.cleaningStarted")}</>;
  } else if (event.phase === "completed") {
    if (typeof event.cleaned_length === "number" && Number.isFinite(event.cleaned_length)) {
      const tmpl = translate(auditLanguage, "ui.ingestion.cleaningCompleted");
      content = renderTokenized(tmpl, "{count}", String(event.cleaned_length));
    } else {
      content = <>{translate(auditLanguage, "ui.substep.completed")}</>;
    }
  } else if (event.phase === "failed") {
    const codeKey = event.error_code ? ERROR_CODE_TO_KEY[event.error_code] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : translate(auditLanguage, "ingestion.error.cleaning_failed");
    const tmpl = translate(auditLanguage, "ui.ingestion.cleaningFailed");
    content = renderTokenized(tmpl, "{reason}", reason);
  } else {
    content = <>{event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="cleaning-line"
      data-phase={event.phase || undefined}
      data-cleaned-length={typeof event.cleaned_length === "number" ? String(event.cleaned_length) : undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function isNormalizationEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "normalization" &&
    e.kind === "status"
  );
}

function NormalizationLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:normalization] ";
  const renderTokenized = (
    template: string,
    token: string,
    value: string,
    tokenDir: "ltr" | "rtl" = "ltr",
  ) => {
    const parts = template.split(token);
    return (
      <>
        {parts.map((part, idx) => (
          <span key={idx}>
            {part}
            {idx < parts.length - 1 && <bdi dir={tokenDir}>{value}</bdi>}
          </span>
        ))}
      </>
    );
  };

  let content: ReactElement;
  if (event.phase === "started") {
    content = <>{translate(auditLanguage, "ui.ingestion.normalizationStarted")}</>;
  } else if (event.phase === "completed") {
    if (typeof event.normalized_length === "number" && Number.isFinite(event.normalized_length)) {
      const tmpl = translate(auditLanguage, "ui.ingestion.normalizationCompleted");
      content = renderTokenized(tmpl, "{count}", String(event.normalized_length), "ltr");
    } else {
      content = <>{translate(auditLanguage, "ui.substep.completed")}</>;
    }
  } else if (event.phase === "failed") {
    const codeKey = event.error_code ? ERROR_CODE_TO_KEY[event.error_code] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : translate(auditLanguage, "ingestion.error.normalization_failed");
    const tmpl = translate(auditLanguage, "ui.ingestion.normalizationFailed");
    content = renderTokenized(tmpl, "{reason}", reason, isRtl ? "rtl" : "ltr");
  } else {
    content = <>{event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="normalization-line"
      data-phase={event.phase || undefined}
      data-normalized-length={typeof event.normalized_length === "number" ? String(event.normalized_length) : undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function isParsingEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "parsing" &&
    e.kind === "status"
  );
}

function ParsingLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:parsing] ";
  const renderMulti = (
    template: string,
    tokens: ReadonlyArray<{ token: string; value: string; dir: "ltr" | "rtl" }>,
  ) => {
    const nodes: Array<ReactElement | string> = [];
    let rest = template;
    let keyIdx = 0;
    while (rest.length > 0) {
      let earliestPos = -1;
      let matched: { token: string; value: string; dir: "ltr" | "rtl" } | null = null;
      for (const entry of tokens) {
        const pos = rest.indexOf(entry.token);
        if (pos !== -1 && (earliestPos === -1 || pos < earliestPos)) {
          earliestPos = pos;
          matched = entry;
        }
      }
      if (!matched || earliestPos === -1) {
        nodes.push(rest);
        break;
      }
      if (earliestPos > 0) {
        nodes.push(rest.slice(0, earliestPos));
      }
      nodes.push(
        <bdi key={keyIdx++} dir={matched.dir}>
          {matched.value}
        </bdi>,
      );
      rest = rest.slice(earliestPos + matched.token.length);
    }
    return <>{nodes}</>;
  };

  let content: ReactElement;
  if (event.phase === "started") {
    content = <>{translate(auditLanguage, "ui.ingestion.parsingStarted")}</>;
  } else if (event.phase === "completed") {
    const hasCounts =
      typeof event.headings_count === "number" &&
      Number.isFinite(event.headings_count) &&
      typeof event.relations_count === "number" &&
      Number.isFinite(event.relations_count) &&
      typeof event.tags_count === "number" &&
      Number.isFinite(event.tags_count);
    if (hasCounts) {
      const tmpl = translate(auditLanguage, "ui.ingestion.parsingCompletedDetailed");
      content = renderMulti(tmpl, [
        { token: "{headings}", value: String(event.headings_count), dir: "ltr" },
        { token: "{relations}", value: String(event.relations_count), dir: "ltr" },
        { token: "{tags}", value: String(event.tags_count), dir: "ltr" },
      ]);
    } else {
      content = <>{translate(auditLanguage, "ui.ingestion.parsingCompleted")}</>;
    }
  } else if (event.phase === "failed") {
    const hasCode = Boolean(
      event.error_code &&
        Object.prototype.hasOwnProperty.call(ERROR_CODE_TO_KEY, event.error_code),
    );
    const codeKey = hasCode ? ERROR_CODE_TO_KEY[event.error_code!] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : translate(auditLanguage, "ingestion.error.parsing_failed");
    const tmpl = translate(auditLanguage, "ui.ingestion.parsingFailed");
    content = renderMulti(tmpl, [
      { token: "{reason}", value: reason, dir: isRtl ? "rtl" : "ltr" },
    ]);
  } else {
    content = <>{event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="parsing-line"
      data-phase={event.phase || undefined}
      data-note-type={event.note_type || undefined}
      data-headings-count={typeof event.headings_count === "number" ? String(event.headings_count) : undefined}
      data-relations-count={typeof event.relations_count === "number" ? String(event.relations_count) : undefined}
      data-tags-count={typeof event.tags_count === "number" ? String(event.tags_count) : undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

const ORIGIN_KIND_KEYS: Record<string, UiKey> = {
  Personal: "ui.ingestion.origin.Personal",
  External: "ui.ingestion.origin.External",
  Unknown: "ui.ingestion.origin.Unknown",
};

const METADATA_PENDING_FIELD_KEYS: Record<string, UiKey> = {
  relations: "ui.metadata.field.relations",
  tags: "ui.metadata.field.tags",
  related_concepts: "ui.metadata.field.related_concepts",
  alternative_title: "ui.metadata.field.alternative_title",
  open_questions: "ui.metadata.field.open_questions",
  chunk_count: "ui.metadata.field.chunk_count",
};

function isMetadataExtractionEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "metadata_extraction" &&
    e.kind === "status"
  );
}

function MetadataExtractionLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:metadata_extraction] ";
  const renderMulti = (
    template: string,
    tokens: ReadonlyArray<{ token: string; value: string; dir: "ltr" | "rtl" }>,
  ) => {
    const nodes: Array<ReactElement | string> = [];
    let rest = template;
    let keyIdx = 0;
    while (rest.length > 0) {
      let earliestPos = -1;
      let matched: { token: string; value: string; dir: "ltr" | "rtl" } | null = null;
      for (const entry of tokens) {
        const pos = rest.indexOf(entry.token);
        if (pos !== -1 && (earliestPos === -1 || pos < earliestPos)) {
          earliestPos = pos;
          matched = entry;
        }
      }
      if (!matched || earliestPos === -1) {
        nodes.push(rest);
        break;
      }
      if (earliestPos > 0) {
        nodes.push(rest.slice(0, earliestPos));
      }
      nodes.push(
        <bdi key={keyIdx++} dir={matched.dir}>
          {matched.value}
        </bdi>,
      );
      rest = rest.slice(earliestPos + matched.token.length);
    }
    return <>{nodes}</>;
  };

  let content: ReactElement;
  let pendingList: string[] = [];
  if (Array.isArray(event.pending_fields)) {
    pendingList = event.pending_fields.filter(
      (f): f is string =>
        typeof f === "string" &&
        Object.prototype.hasOwnProperty.call(METADATA_PENDING_FIELD_KEYS, f),
    );
  }

  if (event.phase === "started") {
    content = <>{translate(auditLanguage, "ui.ingestion.metadataStarted")}</>;
  } else if (event.phase === "completed") {
    const hasOrigin =
      typeof event.origin_kind === "string" &&
      Object.prototype.hasOwnProperty.call(ORIGIN_KIND_KEYS, event.origin_kind);
    const hasCounts =
      typeof event.relations_count === "number" &&
      Number.isFinite(event.relations_count) &&
      typeof event.tags_count === "number" &&
      Number.isFinite(event.tags_count) &&
      typeof event.related_concepts_count === "number" &&
      Number.isFinite(event.related_concepts_count);
    const mainNode =
      hasOrigin && hasCounts
        ? renderMulti(
            translate(auditLanguage, "ui.ingestion.metadataCompletedDetailed"),
            [
              {
                token: "{origin}",
                value: translate(auditLanguage, ORIGIN_KIND_KEYS[event.origin_kind!]),
                dir: isRtl ? "rtl" : "ltr",
              },
              { token: "{relations}", value: String(event.relations_count), dir: "ltr" },
              { token: "{tags}", value: String(event.tags_count), dir: "ltr" },
              { token: "{concepts}", value: String(event.related_concepts_count), dir: "ltr" },
            ],
          )
        : translate(auditLanguage, "ui.ingestion.metadataCompleted");
    const invalidDateNotice =
      event.invalid_declared_date === true
        ? ` · ${translate(auditLanguage, "ui.ingestion.invalidDeclaredDate")}`
        : "";
    const pendingNode =
      pendingList.length > 0
        ? (
          <>
            {" · "}
            {renderMulti(
              translate(auditLanguage, "ui.ingestion.metadataPending"),
              [
                {
                  token: "{fields}",
                  value: pendingList
                    .map((f) => translate(auditLanguage, METADATA_PENDING_FIELD_KEYS[f]))
                    .join(isRtl ? "، " : ", "),
                  dir: isRtl ? "rtl" : "ltr",
                },
              ],
            )}
          </>
        )
        : null;
    content = (
      <>
        {mainNode}
        {invalidDateNotice}
        {pendingNode}
      </>
    );
  } else if (event.phase === "failed") {
    const hasCode = Boolean(
      event.error_code &&
        Object.prototype.hasOwnProperty.call(ERROR_CODE_TO_KEY, event.error_code),
    );
    const codeKey = hasCode ? ERROR_CODE_TO_KEY[event.error_code!] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : translate(auditLanguage, "ingestion.error.metadata_extraction_failed");
    const tmpl = translate(auditLanguage, "ui.ingestion.metadataFailed");
    content = renderMulti(tmpl, [
      { token: "{reason}", value: reason, dir: isRtl ? "rtl" : "ltr" },
    ]);
  } else {
    content = <>{event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="metadata-extraction-line"
      data-phase={event.phase || undefined}
      data-origin-kind={
        event.origin_kind &&
        Object.prototype.hasOwnProperty.call(ORIGIN_KIND_KEYS, event.origin_kind)
          ? event.origin_kind
          : undefined
      }
      data-pending-fields={pendingList.length > 0 ? pendingList.join(",") : undefined}
      data-invalid-declared-date={event.invalid_declared_date === true ? "true" : undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function isChunkingEvent(e: RunEvent): boolean {
  return (
    e.stage === "ingestion" &&
    e.operation === "chunking" &&
    e.kind === "status"
  );
}

function ChunkingLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
}) {
  const isRtl = auditLanguage === "fa";
  const prefix = "[ingestion:chunking] ";
  const renderMulti = (
    template: string,
    tokens: ReadonlyArray<{ token: string; value: string; dir: "ltr" | "rtl" }>,
  ) => {
    const nodes: Array<ReactElement | string> = [];
    let rest = template;
    let keyIdx = 0;
    while (rest.length > 0) {
      let earliestPos = -1;
      let matched: { token: string; value: string; dir: "ltr" | "rtl" } | null = null;
      for (const entry of tokens) {
        const pos = rest.indexOf(entry.token);
        if (pos !== -1 && (earliestPos === -1 || pos < earliestPos)) {
          earliestPos = pos;
          matched = entry;
        }
      }
      if (!matched || earliestPos === -1) {
        nodes.push(rest);
        break;
      }
      if (earliestPos > 0) {
        nodes.push(rest.slice(0, earliestPos));
      }
      nodes.push(
        <bdi key={keyIdx++} dir={matched.dir}>
          {matched.value}
        </bdi>,
      );
      rest = rest.slice(earliestPos + matched.token.length);
    }
    return <>{nodes}</>;
  };

  let content: ReactElement;
  const sizes = Array.isArray(event.chunk_sizes)
    ? event.chunk_sizes.filter((n): n is number => typeof n === "number" && Number.isFinite(n))
    : [];
  if (event.phase === "started") {
    content = <>{translate(auditLanguage, "ui.ingestion.chunkingStarted")}</>;
  } else if (event.phase === "completed") {
    const hasCount = typeof event.chunk_count === "number" && Number.isFinite(event.chunk_count);
    const hasTotal =
      typeof event.total_chunk_chars === "number" && Number.isFinite(event.total_chunk_chars);
    if (hasCount && sizes.length > 0 && hasTotal) {
      content = renderMulti(
        translate(auditLanguage, "ui.ingestion.chunkingCompletedDetailed"),
        [
          { token: "{count}", value: String(event.chunk_count), dir: "ltr" },
          { token: "{sizes}", value: sizes.join(", "), dir: "ltr" },
          { token: "{total}", value: String(event.total_chunk_chars), dir: "ltr" },
        ],
      );
    } else if (hasCount) {
      content = renderMulti(
        translate(auditLanguage, "ui.ingestion.chunkingCompleted"),
        [{ token: "{count}", value: String(event.chunk_count), dir: "ltr" }],
      );
    } else {
      content = <>{translate(auditLanguage, "ui.substep.chunking")}</>;
    }
  } else if (event.phase === "failed") {
    const hasCode = Boolean(
      event.error_code &&
        Object.prototype.hasOwnProperty.call(ERROR_CODE_TO_KEY, event.error_code),
    );
    const codeKey = hasCode ? ERROR_CODE_TO_KEY[event.error_code!] : undefined;
    const reason = codeKey
      ? translate(auditLanguage, codeKey)
      : translate(auditLanguage, "ingestion.error.chunking_failed");
    content = renderMulti(
      translate(auditLanguage, "ui.ingestion.chunkingFailed"),
      [{ token: "{reason}", value: reason, dir: isRtl ? "rtl" : "ltr" }],
    );
  } else {
    content = <>{event.phase || event.kind}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="chunking-line"
      data-phase={event.phase || undefined}
      data-chunk-count={typeof event.chunk_count === "number" ? String(event.chunk_count) : undefined}
      data-chunk-sizes={sizes.length > 0 ? sizes.join(",") : undefined}
      dir={isRtl ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function OllamaRuntimeLine({ event, auditLanguage }: { event: RunEvent; auditLanguage: AppLanguage }) {
  const status = event.runtime_status || "";
  const model = event.model || "—";
  const prefix = "[llm_synthesis:ollama_runtime] ";
  const renderWithModel = (template: string) => {
    const parts = template.split("{model}");
    return (
      <>
        {parts.map((part, idx) => (
          <span key={idx}>
            {part}
            {idx < parts.length - 1 && <bdi dir="ltr">{model}</bdi>}
          </span>
        ))}
      </>
    );
  };

  let content: ReactElement;
  if (status === "started") {
    content = renderWithModel(translate(auditLanguage, "ui.ollama.started"));
  } else if (status === "already_running" && event.folder_verified === true) {
    content = renderWithModel(translate(auditLanguage, "ui.ollama.alreadyRunningVerified"));
  } else if (status === "already_running") {
    content = renderWithModel(translate(auditLanguage, "ui.ollama.alreadyRunningUnverified"));
  } else if (status === "failed") {
    const reasonKey = event.error_code ? `ui.ollama.reason.${event.error_code}` : "";
    const reason = reasonKey && hasUiKey(reasonKey)
      ? translate(auditLanguage, reasonKey as UiKey)
      : (event.reason || event.message || event.error_code || "unknown error");
    const tmpl = translate(auditLanguage, "ui.ollama.failed", { reason });
    content = renderWithModel(tmpl);
  } else {
    content = <>{event.message || status}</>;
  }

  return (
    <span
      className="ev-body"
      data-testid="ollama-runtime-line"
      data-runtime-status={status}
      data-folder-verified={event.folder_verified === undefined ? undefined : String(event.folder_verified)}
      dir={auditLanguage === "fa" ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {content}
    </span>
  );
}

function isLlmSynthesisLifecycleEvent(e: RunEvent): boolean {
  return (
    e.stage === "llm_synthesis" &&
    !e.operation &&
    (e.kind === "stage_started" || e.kind === "stage_completed" || e.kind === "stopped")
  );
}

function LlmSynthesisLine({
  event,
  auditLanguage,
  isActive,
}: {
  event: RunEvent;
  auditLanguage: AppLanguage;
  isActive: boolean;
}) {
  const parsedStart = event.timestamp ? Date.parse(event.timestamp) : Number.NaN;
  const fallbackStartRef = useRef<number>(Date.now());
  const startMs = Number.isFinite(parsedStart) ? parsedStart : fallbackStartRef.current;
  const [elapsedTick, setElapsedTick] = useState<number>(() =>
    Math.max(0, Math.floor((Date.now() - startMs) / 1000)),
  );

  useEffect(() => {
    if (event.kind !== "stage_started" || !isActive) {
      return;
    }
    const update = () => {
      setElapsedTick(Math.max(0, Math.floor((Date.now() - startMs) / 1000)));
    };
    update();
    const id = window.setInterval(update, 1000);
    return () => {
      window.clearInterval(id);
    };
  }, [event.kind, isActive, startMs]);

  const prefix = "[llm_synthesis] ";
  const hasTimeout = typeof event.timeout_seconds === "number" && Number.isFinite(event.timeout_seconds);
  const hasElapsed = typeof event.elapsed_seconds === "number" && Number.isFinite(event.elapsed_seconds);

  let text = "";
  let detail = "";
  if (event.kind === "stage_started") {
    if (isActive) {
      text = hasTimeout
        ? translate(auditLanguage, "ui.llmSynthesis.running", {
            elapsed: elapsedTick,
            timeout: event.timeout_seconds as number,
          })
        : translate(auditLanguage, "ui.llmSynthesis.runningNoLimit", {
            elapsed: elapsedTick,
          });
    } else {
      text = hasTimeout
        ? translate(auditLanguage, "ui.llmSynthesis.started", {
            timeout: event.timeout_seconds as number,
          })
        : translate(auditLanguage, "ui.llmSynthesis.startedNoLimit");
    }
  } else if (event.kind === "stage_completed") {
    if (hasElapsed && hasTimeout) {
      text = translate(auditLanguage, "ui.llmSynthesis.completed", {
        elapsed: event.elapsed_seconds as number,
        timeout: event.timeout_seconds as number,
      });
    } else if (hasElapsed) {
      text = translate(auditLanguage, "ui.llmSynthesis.completedNoLimit", {
        elapsed: event.elapsed_seconds as number,
      });
    } else {
      text = translate(auditLanguage, "ui.llmSynthesis.completedSimple");
    }
  } else if (event.kind === "stopped") {
    const rawReason = event.message || event.reason || "stopped";
    const reasonKey = `ui.llmSynthesis.reason.${rawReason}`;
    const reasonLabel = hasUiKey(reasonKey)
      ? translate(auditLanguage, reasonKey as UiKey)
      : rawReason;
    if (hasElapsed && hasTimeout) {
      text = translate(auditLanguage, "ui.llmSynthesis.stopped", {
        reason: reasonLabel,
        elapsed: event.elapsed_seconds as number,
        timeout: event.timeout_seconds as number,
      });
    } else if (hasElapsed) {
      text = translate(auditLanguage, "ui.llmSynthesis.stoppedNoLimit", {
        reason: reasonLabel,
        elapsed: event.elapsed_seconds as number,
      });
    } else {
      text = translate(auditLanguage, "ui.llmSynthesis.stoppedSimple", {
        reason: reasonLabel,
      });
    }
    if (
      rawReason === "llm_context_overflow" &&
      typeof event.estimated_prompt_tokens === "number" &&
      typeof event.prompt_token_budget === "number" &&
      typeof event.effective_context_length === "number"
    ) {
      detail = translate(auditLanguage, "ui.llmSynthesis.overflowDetail", {
        estimated: event.estimated_prompt_tokens,
        budget: event.prompt_token_budget,
        context: event.effective_context_length,
      });
    }
  }

  return (
    <span
      className="ev-body"
      data-testid="llm-synthesis-line"
      data-llm-kind={event.kind}
      data-llm-active={event.kind === "stage_started" && isActive ? "true" : "false"}
      dir={auditLanguage === "fa" ? "rtl" : "ltr"}
    >
      <bdi dir="ltr">{prefix}</bdi>
      {text}
      {detail ? ` ${detail}` : ""}
    </span>
  );
}

function renderSubstepPill(
  sub: RetrievalSubstepStatus | SubstageStateResult,
  t: (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) => string,
) {
  const subKey = `ui.substep.${sub.key}` as Parameters<typeof translate>[1];
  const subLabel = t(subKey) || sub.label;
  const statusVal = sub.status || sub.state;
  const statusKey = (`ui.substep.${statusVal}`) as Parameters<typeof translate>[1];
  const statusLabel = t(statusKey) || statusVal;
  const evVal = sub.evidence;
  const evidenceKey = evVal && evVal !== "none"
    ? ((`ui.substep.evidence.${evVal}`) as Parameters<typeof translate>[1])
    : undefined;
  const evidenceLabel = evidenceKey ? t(evidenceKey) : undefined;
  const hasConflict = Boolean(sub.has_conflict);
  return (
    <li
      key={sub.key}
      className={`substep-pill substep-${sub.state} substep-status-${statusVal}${hasConflict ? " substep-conflict" : ""}`}
      data-substep={sub.key}
      data-state={sub.state}
      data-status={statusVal}
      data-evidence={evVal || "none"}
      data-conflict={hasConflict ? "true" : undefined}
      data-query-unit-id={sub.queryUnitId ?? undefined}
      aria-label={`${subLabel}: ${statusLabel}`}
      title={evidenceLabel ? t("ui.workflow.evidenceTag", { evidence: evidenceLabel }) : undefined}
    >
      <span className="substep-dot" aria-hidden="true" />
      <span className="substep-label">{subLabel}</span>
      {hasConflict && (
        <span
          className="substep-conflict-tag"
          data-conflict="true"
          title={t("ui.substep.conflictTooltip")}
        >
          {t("ui.substep.conflict")}
        </span>
      )}
      {evidenceLabel && (
        <span className="substep-evidence-tag" data-evidence={evVal}>
          {evidenceLabel}
        </span>
      )}
    </li>
  );
}

export function CurrentAudit() {
  const { state, liveCancel, liveAvailable } = useStore();
  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);
  const [collapsed, setCollapsed] = useState(false);
  const [enlarged, setEnlarged] = useState(false);
  const logRef = useRef<HTMLDivElement>(null);
  const events = state.runEvents;
  const isRetrievalStage = state.run.current_stage === "retrieval";
  const activeInputSubstep = deriveActiveSubstep("input", events, state.run.run_id, Boolean(state.run.stopped));
  const activeIngestionSubstep = deriveActiveSubstep("ingestion", events, state.run.run_id, Boolean(state.run.stopped));
  const activeRetrievalState = isRetrievalStage
    ? deriveActiveRetrievalState(events, state.run.run_id, Boolean(state.run.stopped))
    : undefined;
  const activeSubstep =
    state.run.current_stage === "input"
      ? activeInputSubstep
      : state.run.current_stage === "ingestion"
        ? activeIngestionSubstep
        : undefined;

  const runActive =
    liveAvailable &&
    Boolean(state.run.run_id) &&
    !state.run.stopped &&
    Boolean(state.run.status) &&
    !state.run.status.toLowerCase().includes("finished") &&
    !state.run.status.toLowerCase().includes("terminal") &&
    !state.run.status.toLowerCase().includes("completed") &&
    !state.run.status.toLowerCase().includes("already completed") &&
    state.run.current_stage !== "completed";

  useEffect(() => {
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [events.length, state.run.status, state.run.stop_reason]);

  // §9/§13: Current Audit exists ONLY while a run is producing events or recorded incomplete history.
  // When idle (no events and no incomplete-history notices), it is hidden entirely and the 13 stars show.
  if (events.length === 0 && !state.transportEviction && !state.localHistoryTruncation) return null;

  const hasRunRejected = events.some((e) => e.kind === "run_rejected");
  const visibleEvents = hasRunRejected
    ? events.filter((e) => e.kind !== "stopped")
    : events;
  const hasTerminalStopEvent = visibleEvents.some(
    (e) => e.kind === "run_rejected" || e.kind === "stopped" || e.kind === "error",
  );

  return (
    <section
      aria-label={t("ui.current.title")}
      className={`panel current-audit-overlay${enlarged ? " enlarged" : ""}${collapsed ? " collapsed" : ""}`}
    >
      <div className="panel-head">
        <div className="title-cluster">
          <span className="pulsing-radar" aria-hidden="true" />
          <h2>{t("ui.current.title")}</h2>
          <span className="badge ok">{state.run.current_stage || t("ui.status.active")}</span>
          {(state.run.current_stage === "input" ||
            state.run.current_stage === "ingestion") &&
            activeSubstep &&
            renderActiveSubstepBadge(activeSubstep, t)}
          {isRetrievalStage &&
            activeRetrievalState &&
            (activeRetrievalState.units.length > 1 ? (
              activeRetrievalState.units.map((u) =>
                renderActiveSubstepBadge(u, t, u.queryUnitId),
              )
            ) : activeRetrievalState.primary ? (
              renderActiveSubstepBadge(activeRetrievalState.primary, t)
            ) : activeRetrievalState.orderingUnavailable ? (
              <span
                className="badge info unknown"
                data-testid="active-substep-ordering-unavailable"
                data-phase="unknown"
              >
                • {t("ui.current.retrievalOrderingUnavailable")}
              </span>
            ) : null)}
        </div>
        <div className="head-controls">
          {runActive && (
            <button
              type="button"
              className="btn small danger cancel-run-btn"
              title={t("ui.run.cancelTitle")}
              onClick={() => void liveCancel()}
            >
              ⏹ {t("ui.run.cancel")}
            </button>
          )}
          <button
            type="button"
            className="btn ghost small"
            aria-expanded={enlarged}
            aria-label={t("ui.current.expandLarge")}
            onClick={() => setEnlarged((v) => !v)}
          >
            {enlarged ? "▲" : "▼"}
          </button>
          <button
            type="button"
            className="btn ghost small"
            aria-expanded={!collapsed}
            aria-label={t("ui.current.collapse")}
            onClick={() => setCollapsed((v) => !v)}
          >
            {collapsed ? "▲" : "▼"}
          </button>
        </div>
      </div>

      {!collapsed && (
        <div className="audit-log" aria-live="polite" ref={logRef}>
          {events.length === 0 && (
            <div className="log-line empty">
              [{state.run.run_id}] stage={state.run.current_stage || "—"} status={state.run.status || "—"}
            </div>
          )}
          {visibleEvents.map((e, i) => {
            const isLlmActive =
              e.stage === "llm_synthesis" &&
              !e.operation &&
              e.kind === "stage_started" &&
              runActive &&
              !state.run.stopped &&
              !visibleEvents.slice(i + 1).some((later) => {
                if (later.run_id && e.run_id && later.run_id !== e.run_id) {
                  return false;
                }
                if (
                  later.kind === "run_completed" ||
                  later.kind === "run_rejected" ||
                  (later.kind === "stopped" && !later.stage)
                ) {
                  return true;
                }
                if (later.stage === "llm_synthesis" && !later.operation) {
                  if (
                    e.query_unit_id &&
                    later.query_unit_id &&
                    later.query_unit_id !== e.query_unit_id
                  ) {
                    return false;
                  }
                  return (
                    later.kind === "stage_completed" ||
                    later.kind === "stopped" ||
                    later.kind === "error" ||
                    later.kind === "stage_failed"
                  );
                }
                return false;
              });
            return (
              <div key={i} className={`ev ev-${e.kind}`}>
                <span className="ev-time">{e.timestamp ? e.timestamp.slice(11, 19) : ""}</span>
                {isStage1TraceEvent(e) ? (
                  <Stage1TraceLine event={e} auditLanguage={state.auditLanguage} />
                ) : isReaderSelectionEvent(e) ? (
                  <ReaderSelectionLine event={e} auditLanguage={state.auditLanguage} />
                ) : isReadingEvent(e) ? (
                  <ReadingLine event={e} auditLanguage={state.auditLanguage} />
                ) : isCleaningEvent(e) ? (
                  <CleaningLine event={e} auditLanguage={state.auditLanguage} />
                ) : isNormalizationEvent(e) ? (
                  <NormalizationLine event={e} auditLanguage={state.auditLanguage} />
                ) : isParsingEvent(e) ? (
                  <ParsingLine event={e} auditLanguage={state.auditLanguage} />
                ) : isMetadataExtractionEvent(e) ? (
                  <MetadataExtractionLine event={e} auditLanguage={state.auditLanguage} />
                ) : isChunkingEvent(e) ? (
                  <ChunkingLine event={e} auditLanguage={state.auditLanguage} />
                ) : e.operation === "ollama_runtime" ? (
                  <OllamaRuntimeLine event={e} auditLanguage={state.auditLanguage} />
                ) : isLlmSynthesisLifecycleEvent(e) ? (
                  <LlmSynthesisLine
                    event={e}
                    auditLanguage={state.auditLanguage}
                    isActive={isLlmActive}
                  />
                ) : (
                  <span className="ev-body">{eventLine(e.kind, e.stage, e.message, e.operation)}</span>
                )}
              </div>
            );
          })}
          {state.transportEviction && (
            <div
              className="ev ev-transport-eviction"
              data-testid="current-audit-transport-eviction"
            >
              <span className="ev-body">
                [transport_eviction]{" "}
                {t("ui.workflow.transportEvictionNotice", {
                  cursor: state.transportEviction.cursor,
                  minSeq: state.transportEviction.minSeq,
                  totalEvicted: state.transportEviction.totalEvicted,
                })}
              </span>
            </div>
          )}
          {state.localHistoryTruncation && (
            <div
              className="ev ev-local-truncation"
              data-testid="current-audit-local-truncation"
            >
              <span className="ev-body">
                [local_truncation]{" "}
                {t("ui.workflow.localTruncationNotice", {
                  retainedLimit: state.localHistoryTruncation.retainedLimit,
                  droppedCount: state.localHistoryTruncation.droppedCount,
                })}
              </span>
            </div>
          )}
          {state.run.stop_reason && !hasTerminalStopEvent && (
            <div className="ev ev-stopped">
              <span className="ev-body">[stopped] {state.run.stop_reason}</span>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export function Workflow() {
  const { state } = useStore();
  const t = (k: Parameters<typeof translate>[1], params?: Record<string, string | number>) =>
    translate(state.appLanguage, k, params);
  const stages = deriveWorkflow(state.run, state.runEvents);
  const success = isTerminalSuccess(state.runEvents);
  const isRejected = state.run.stopped || state.run.review_state === "live_rejected" || state.run.review_state === "mock_rejected";
  const retrievalStage = stages.find((s) => s.key === "retrieval");
  const inputSubsteps = deriveStageSubsteps("input", state.runEvents, state.run.run_id);
  const ingestionSubsteps = deriveStageSubsteps("ingestion", state.runEvents, state.run.run_id);
  const retrievalSubsteps = deriveRetrievalSubsteps(
    retrievalStage?.state ?? "pending",
    state.runEvents,
    state.run.run_id,
  );
  const retrievalUnitViews = deriveRetrievalUnitSubsteps(
    retrievalStage?.state ?? "pending",
    state.runEvents,
    state.run.run_id,
  );
  const retrievalCheckC = deriveWorkflowRetrievalCheckC(
    state.run.run_id,
    state.runEvents,
    state.retrievalType,
  );

  return (
    <section aria-label={t("ui.workflow.title")} className="panel workflow-panel">
      <div className="panel-head">
        <h2>{t("ui.workflow.title")}</h2>
      </div>
      {state.transportEviction && (
        <div
          role="status"
          className="transport-eviction-banner"
          data-testid="transport-eviction-notice"
          data-transport-eviction="true"
        >
          <strong>{t("ui.workflow.transportEvictionTitle")}: </strong>
          <span>
            {t("ui.workflow.transportEvictionNotice", {
              cursor: state.transportEviction.cursor,
              minSeq: state.transportEviction.minSeq,
              totalEvicted: state.transportEviction.totalEvicted,
            })}
          </span>
        </div>
      )}
      {state.localHistoryTruncation && (
        <div
          role="status"
          className="local-truncation-banner"
          data-testid="local-truncation-notice"
          data-local-truncation="true"
          data-dropped-count={String(state.localHistoryTruncation.droppedCount)}
          data-retained-limit={String(state.localHistoryTruncation.retainedLimit)}
          data-sequence-domain={state.localHistoryTruncation.sequenceDomain}
          data-run-seq-multi-unit-suppressed={
            state.localHistoryTruncation.runSeqSuppressedForMultiUnit ? "true" : undefined
          }
          data-run-seq-ambiguous-unit-suppressed={
            state.localHistoryTruncation.runSeqSuppressedForAmbiguousUnit ? "true" : undefined
          }
          data-dedup-expired={
            state.localHistoryTruncation.dedupIdentityExpired ? "true" : undefined
          }
        >
          <strong>{t("ui.workflow.localTruncationTitle")}: </strong>
          <span>
            {t("ui.workflow.localTruncationNotice", {
              retainedLimit: state.localHistoryTruncation.retainedLimit,
              droppedCount: state.localHistoryTruncation.droppedCount,
            })}
          </span>
        </div>
      )}
      <div className="workflow-scroll">
        <ol
          className="timeline"
          data-terminal={success ? "success" : isRejected ? "rejected" : undefined}
          data-history-complete={
            state.transportEviction || state.localHistoryTruncation ? "false" : undefined
          }
        >
          {stages.map((s) => {
            const isInput = s.key === "input";
            const isIngestion = s.key === "ingestion";
            const isRetrieval = s.key === "retrieval";

            const showInputSubsteps =
              isInput &&
              (s.state === "current" ||
               s.state === "stopped" ||
               inputSubsteps.some((sub) => sub.status !== "unknown" || sub.evidence !== "none"));

            const showIngestionSubsteps =
              isIngestion &&
              (s.state === "current" ||
               s.state === "stopped" ||
               ingestionSubsteps.some((sub) => sub.status !== "unknown" || sub.evidence !== "none"));

            const showRetrievalSubsteps =
              isRetrieval &&
              (s.state === "current" ||
               s.state === "stopped" ||
               retrievalSubsteps.some((sub) => sub.status !== "unknown" || sub.evidence !== "none") ||
               retrievalUnitViews.length > 0);

            const hasSubsteps = showInputSubsteps || showIngestionSubsteps || showRetrievalSubsteps;
            const currentSubsteps = isInput
              ? inputSubsteps
              : isIngestion
                ? ingestionSubsteps
                : isRetrieval
                  ? retrievalSubsteps
                  : [];

            const substepsAria = isInput
              ? t("ui.workflow.inputSubstepsAria")
              : isIngestion
                ? t("ui.workflow.ingestionSubstepsAria")
                : t("ui.workflow.retrievalSubstepsAria") || t("ui.workflow.substepsAria");

            return (
              <li
                key={s.key}
                data-state={s.state}
                className={hasSubsteps ? "has-substeps" : undefined}
                aria-label={`${s.label}: ${t(
                  (s.state === "completed"
                    ? "ui.stage.completed"
                    : s.state === "logged"
                      ? "ui.stage.logged"
                      : s.state === "failed"
                        ? "ui.stage.failed"
                        : s.state === "current"
                          ? "ui.stage.current"
                          : s.state === "stopped"
                            ? "ui.stage.stopped"
                            : "ui.stage.pending") as Parameters<typeof translate>[1]
                )}`}
              >
                <span className="node" aria-hidden="true" />
                <div className="timeline-content">
                  <span className="grp">{s.label}</span>
                  {hasSubsteps && (
                    <ol className="timeline-substeps" aria-label={substepsAria}>
                      {currentSubsteps.map((sub) => renderSubstepPill(sub, t))}
                    </ol>
                  )}
                  {isRetrieval && retrievalUnitViews.length > 0 && (
                    <div
                      className="retrieval-unit-substeps"
                      data-testid="retrieval-unit-substeps"
                    >
                      {retrievalUnitViews.map((unitView) => (
                        <div
                          key={unitView.queryUnitId}
                          className="retrieval-unit-group"
                          data-retrieval-unit={unitView.queryUnitId}
                        >
                          <span className="retrieval-unit-heading">
                            {t("ui.workflow.queryUnitLabel", { id: unitView.queryUnitId })}
                          </span>
                          <ol
                            className="timeline-substeps retrieval-unit-list"
                            aria-label={t("ui.workflow.retrievalUnitSubstepsAria", {
                              id: unitView.queryUnitId,
                            })}
                          >
                            {unitView.substeps.map((sub) => renderSubstepPill(sub, t))}
                          </ol>
                        </div>
                      ))}
                    </div>
                  )}
                  {isRetrieval && retrievalCheckC.length > 0 && (
                    <div
                      className="retrieval-check-c"
                      data-testid="retrieval-check-c"
                      aria-label={t("ui.workflow.checkCAria")}
                    >
                      {retrievalCheckC.map((entry) => {
                        const statusKey = (`ui.substep.${entry.result.status}`) as Parameters<typeof translate>[1];
                        const statusLabel = t(statusKey) || entry.result.status;
                        const evidenceKey = (`ui.substep.evidence.${entry.result.evidence}`) as Parameters<typeof translate>[1];
                        const evidenceLabel = t(evidenceKey) || entry.result.evidence;
                        return (
                          <div
                            key={entry.queryUnitId}
                            className={`check-c-entry check-c-status-${entry.result.status}${entry.result.hasConflict ? " check-c-conflict" : ""}`}
                            data-check-c-unit={entry.queryUnitId}
                            data-status={entry.result.status}
                            data-evidence={entry.result.evidence}
                            data-conflict={entry.result.hasConflict ? "true" : "false"}
                            data-structural-gap={entry.result.structuralGap ? "true" : "false"}
                            data-unavailable-reason={entry.result.unavailableReason ?? undefined}
                          >
                            <span className="check-c-unit">{t("ui.workflow.queryUnitLabel", { id: entry.queryUnitId })}</span>
                            <span className="check-c-status">{statusLabel}</span>
                            {entry.result.hasConflict && (
                              <span
                                className="substep-conflict-tag"
                                data-conflict="true"
                                title={t("ui.substep.conflictTooltip")}
                              >
                                {t("ui.substep.conflict")}
                              </span>
                            )}
                            <span className="substep-evidence-tag" data-evidence={entry.result.evidence}>
                              {evidenceLabel}
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      </div>
    </section>
  );
}
