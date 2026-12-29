import type { ReactNode } from "react";
import type { RunEvent } from "../contracts/transport";

type Lang = "en" | "fa";

const OP_LABEL: Record<Lang, Record<string, string>> = {
  en: {
    source_selection: "Source Selection",
    encoding_boundary: "Encoding Boundary",
    provenance_id: "Provenance ID",
    letter_count_check: "Letter Count Check",
    noise_defense: "Noise Defense",
    safety_checks: "Initial Safety Checks",
    handoff: "Handoff",
  },
  fa: {
    source_selection: "انتخاب منبع",
    encoding_boundary: "مرز کدگذاری",
    provenance_id: "شناسه منشأ",
    letter_count_check: "بررسی تعداد حروف",
    noise_defense: "دفاع در برابر نویز",
    safety_checks: "بررسی‌های ایمنی اولیه",
    handoff: "تحویل مرحله",
  },
};

const NEXT_LABEL: Record<Lang, Record<string, string>> = {
  en: {
    source_selection: "Source Selection",
    encoding_boundary: "Encoding Boundary",
    provenance_id: "Provenance ID",
    letter_count_check: "Letter Count Check",
    noise_defense: "Noise Defense",
    safety_checks: "Initial Safety Checks",
    core_preflight: "Core Pre-flight",
    ingestion: "INGESTION",
    stop_rejected: "Stop (REJECTED)",
    stop_for_clarification: "Stop (NEEDS_CLARIFICATION)",
    pause_for_recovery: "Pause for Recovery",
  },
  fa: {
    source_selection: "انتخاب منبع",
    encoding_boundary: "مرز کدگذاری",
    provenance_id: "شناسه منشأ",
    letter_count_check: "بررسی تعداد حروف",
    noise_defense: "دفاع در برابر نویز",
    safety_checks: "بررسی‌های ایمنی اولیه",
    core_preflight: "بررسی هسته",
    ingestion: "INGESTION (ورود به مرحله ۲)",
    stop_rejected: "توقف (ردشده)",
    stop_for_clarification: "توقف (نیاز به شفاف‌سازی)",
    pause_for_recovery: "توقف موقت برای بازیابی",
  },
};

const RESULT_LABEL: Record<Lang, Record<string, string>> = {
  en: {
    in_progress: "in progress",
    passed: "passed",
    not_applicable: "not applicable",
    failed: "failed",
    clarification_required: "clarification required",
    stopped: "stopped",
    handoff: "handed off",
  },
  fa: {
    in_progress: "در حال بررسی",
    passed: "تأیید شد",
    not_applicable: "غیرقابل اعمال",
    failed: "رد شد",
    clarification_required: "نیاز به شفاف‌سازی",
    stopped: "متوقف شد",
    handoff: "تحویل داده شد",
  },
};

const STARTED_SUMMARY: Record<Lang, Record<string, ReactNode>> = {
  en: {
    source_selection: "Checking source whitelist and operating mode",
    encoding_boundary: "Checking input type, UTF-8 encoding, control characters, and size limit",
    provenance_id: "Computing SHA-256 content hash and input ID",
    letter_count_check: "Counting Unicode letters against minimum threshold",
    noise_defense: "Scanning for repeated-character and repeated-fragment noise",
    safety_checks: "Checking configured path boundaries and root eligibility",
  },
  fa: {
    source_selection: "در حال بررسی مجاز بودن منبع ورودی و حالت اجرا",
    encoding_boundary: <>در حال بررسی نوع ورودی، کدگذاری <bdi dir="ltr">UTF-8</bdi>، نویسه‌های کنترلی و سقف حجم</>,
    provenance_id: <>در حال محاسبه هش <bdi dir="ltr">SHA-256</bdi> و شناسه منشأ</>,
    letter_count_check: "در حال شمارش حروف یونیکد در برابر حداقل آستانه",
    noise_defense: "در حال بررسی الگوی تکرار نویسه و تکرار قطعه متن",
    safety_checks: "در حال بررسی مرزهای مسیر و صلاحیت پوشه‌های پیکربندی‌شده",
  },
};

function ltr(val: string | number | boolean | undefined): ReactNode {
  return <bdi dir="ltr">{String(val ?? "")}</bdi>;
}

function kvText(e: RunEvent, key: string): string {
  const v = e.trace_data?.[key];
  return v !== undefined && v !== null ? String(v) : "";
}

function isStage1LifecycleEvent(e: RunEvent): boolean {
  return (
    e.stage === "input" &&
    (e.kind === "run_started" || e.kind === "stage_started" || e.kind === "stage_completed")
  );
}

export function isLocalizationStatusEvent(e: RunEvent): boolean {
  return e.kind === "status" && e.stage === "localization";
}

export function isStage1TraceEvent(e: RunEvent): boolean {
  if (isStage1LifecycleEvent(e) || isLocalizationStatusEvent(e)) return true;
  return (
    e.stage === "input" &&
    e.kind === "status" &&
    Boolean(e.trace_key || (e.checked && e.result))
  );
}

function renderChecked(e: RunEvent, lang: Lang): ReactNode {
  const k = e.trace_key || "";
  if (lang === "en") return ltr(e.checked || "");
  if (k === "source_selection.failed.unsupported_source") return "نوع منبع ورودی";
  if (k === "source_selection.failed.invalid_mode") return "حالت اجرا";
  if (k.startsWith("source_selection.")) return "منبع ورودی و حالت اجرا";
  if (k === "encoding_boundary.failed.unsupported_input_type") return "نوع ورودی اعلام‌شده";
  if (k === "encoding_boundary.failed.invalid_input_type") return "نوع داده‌ای متن ورودی";
  if (k === "encoding_boundary.failed.empty_input") return "خالی نبودن متن";
  if (k === "encoding_boundary.failed.encoding_error") return "کدگذاری UTF-8";
  if (k === "encoding_boundary.failed.unsupported_control_chars") return "نویسه‌های کنترلی";
  if (k === "encoding_boundary.failed.size_limit_exceeded") return "حد مجاز حجم";
  if (k.startsWith("encoding_boundary.")) return "نوع ورودی، UTF-8، نویسه‌های کنترلی و حجم";
  if (k.startsWith("provenance_id.")) return "چکیده SHA-256 و شناسه منشأ";
  if (k === "letter_count_check.failed.punctuation_only") return "وجود نویسه الفبایی/عددی";
  if (k === "letter_count_check.failed.clarification_needed") return "ابهام تک‌نویسه‌ای";
  if (k.startsWith("letter_count_check.")) return "شمارش حروف یونیکد";
  if (k === "noise_defense.failed.repeated_char_noise") return "تکرار بیش از حد یک نویسه";
  if (k === "noise_defense.failed.repeated_fragment_noise") return "تکرار الگوی تکه متن";
  if (k.startsWith("noise_defense.")) return "تکرار نویسه و تکرار قطعه";
  if (k.startsWith("safety_checks.")) return "مرزهای مسیر و صلاحیت پوشه‌ها";
  if (k === "handoff.input_to_ingestion") return "تحویل بسته معتبر از مرحله ۱ به ۲";
  return ltr(e.checked || "");
}

function renderObserved(e: RunEvent, lang: Lang): ReactNode {
  const k = e.trace_key || "";
  if (lang === "en") return ltr(e.observed || "");
  if (k === "source_selection.completed") {
    return <>منبع={ltr(kvText(e, "source_type"))}، حالت={ltr(kvText(e, "operating_mode"))}</>;
  }
  if (k === "source_selection.failed.unsupported_source") {
    return <>منبع={ltr(kvText(e, "source_type"))}</>;
  }
  if (k === "source_selection.failed.invalid_mode") {
    return <>منبع={ltr(kvText(e, "source_type"))}، حالت={ltr(kvText(e, "operating_mode"))}</>;
  }
  if (k === "encoding_boundary.completed") {
    return <>نوع={ltr(kvText(e, "input_type"))}، {ltr("UTF-8=valid")}، کنترلی={ltr(0)}، حجم={ltr(`${kvText(e, "bytes")} B`)}</>;
  }
  if (k === "encoding_boundary.failed.empty_input") return "متن خالی یا فقط فاصله";
  if (k === "encoding_boundary.failed.size_limit_exceeded") return <>حجم={ltr(`${kvText(e, "bytes")} B`)}</>;
  if (k === "encoding_boundary.failed.unsupported_input_type") return <>نوع={ltr(kvText(e, "input_type"))}</>;
  if (k === "encoding_boundary.failed.invalid_input_type") return <>نوع={ltr(kvText(e, "payload_type"))}</>;
  if (k === "encoding_boundary.failed.encoding_error") return "کدگذاری نامعتبر";
  if (k === "encoding_boundary.failed.unsupported_control_chars") return "نویسه کنترلی غیرمجاز";
  if (k === "provenance_id.completed") {
    return <>شناسه={ltr(kvText(e, "input_id"))}، هش={ltr(`sha256:${kvText(e, "short_hash")}`)}</>;
  }
  if (k === "letter_count_check.completed" || k === "letter_count_check.failed.insufficient_letter_count" || k === "letter_count_check.failed.clarification_needed") {
    return <>حروف={ltr(kvText(e, "letters"))}، کلمات={ltr(kvText(e, "tokens"))}</>;
  }
  if (k === "letter_count_check.failed.punctuation_only") return "حروف=0 (فقط علائم/نماد)";
  if (k === "noise_defense.completed") {
    return <>بیشینه تکرار پیاپی={ltr(kvText(e, "max_char_run"))}، نویز تکراری={ltr("false")}</>;
  }
  if (k.startsWith("noise_defense.failed.")) {
    return <>بیشینه تکرار پیاپی={ltr(kvText(e, "max_char_run"))}</>;
  }
  if (k === "safety_checks.completed") {
    return <>حالت={ltr(kvText(e, "operating_mode"))}، ریشه‌ها={ltr(kvText(e, "roots") || "none")}</>;
  }
  if (k === "safety_checks.not_applicable") {
    return <>حالت={ltr(kvText(e, "operating_mode"))}، ریشه‌ها={ltr(kvText(e, "roots") || "none")}، بررسی اجراشده={ltr(0)}</>;
  }
  if (k === "safety_checks.failed") {
    return <>حالت={ltr(kvText(e, "operating_mode"))}، کد={ltr(kvText(e, "error_code"))}</>;
  }
  if (k === "handoff.input_to_ingestion") {
    return <>شناسه={ltr(kvText(e, "input_id"))}، هش={ltr(`sha256:${kvText(e, "short_hash")}`)}، منبع={ltr(kvText(e, "source_type"))}، نوع={ltr(kvText(e, "input_type"))}</>;
  }
  return ltr(e.observed || "");
}

function renderRule(e: RunEvent, lang: Lang): ReactNode {
  const k = e.trace_key || "";
  if (lang === "en") return ltr(e.rule || "");
  if (k === "source_selection.failed.unsupported_source") return <>فقط {ltr("chat_input")} مجاز است</>;
  if (k === "source_selection.failed.invalid_mode") return <>فقط {ltr("personal_vault")} یا {ltr("examples")}</>;
  if (k.startsWith("source_selection.")) return <>منبع={ltr("chat_input")}؛ حالت در {ltr("{personal_vault, examples}")}</>;
  if (k === "encoding_boundary.failed.empty_input") return "متن نباید خالی باشد";
  if (k === "encoding_boundary.failed.unsupported_input_type") return <>فقط {ltr("text")} برای {ltr("chat_input")}</>;
  if (k === "encoding_boundary.failed.invalid_input_type") return <>ورودی باید رشته {ltr("str")} باشد</>;
  if (k === "encoding_boundary.failed.encoding_error") return <>کدگذاری معتبر {ltr("UTF-8")}</>;
  if (k === "encoding_boundary.failed.unsupported_control_chars") return "بدون نویسه کنترلی غیرمجاز";
  if (k === "encoding_boundary.failed.size_limit_exceeded") return <>حجم &lt;= {ltr(`${kvText(e, "max_bytes")} B`)}</>;
  if (k.startsWith("encoding_boundary.")) return <>نوع={ltr("text")}؛ {ltr("UTF-8")} معتبر؛ بدون نویسه کنترلی؛ حجم &lt;= {ltr(`${kvText(e, "max_bytes") || "1048576"} B`)}</>;
  if (k.startsWith("provenance_id.")) return <>{ltr("input_id = inp-<sha256[:12]>")}</>;
  if (k === "letter_count_check.failed.punctuation_only") return "وجود حداقل یک حرف یا عدد";
  if (k === "letter_count_check.failed.clarification_needed") return "نباید تک‌نویسه مبهم باشد";
  if (k.startsWith("letter_count_check.")) return <>حداقل {ltr(kvText(e, "min_letters") || "50")} حرف واقعی</>;
  if (k === "noise_defense.failed.repeated_fragment_noise") return "بدون تکرار قطعه ۲ تا ۸ نویسه‌ای";
  if (k.startsWith("noise_defense.")) return "بدون نویز تکرار نویسه یا تکرار قطعه";
  if (k.startsWith("safety_checks.")) return "جداسازی مسیرها و وجود مسیرهای حسابرسی/موقت در حالت گنجینه";
  if (k === "handoff.input_to_ingestion") return "تأیید کامل مرحله ۱ و بررسی‌های ایمنی";
  return ltr(e.rule || "");
}

function renderReason(e: RunEvent, lang: Lang): ReactNode {
  const k = e.trace_key || "";
  if (lang === "en") return e.reason || e.message;
  if (k === "source_selection.completed") return "منبع در فهرست مجاز است و حالت اجرا معتبر است";
  if (k === "source_selection.failed.unsupported_source") return <>منبع {ltr(kvText(e, "source_type"))} پشتیبانی نمی‌شود</>;
  if (k === "source_selection.failed.invalid_mode") return <>حالت {ltr(kvText(e, "operating_mode"))} نامعتبر است</>;
  if (k === "encoding_boundary.completed") return "نوع اعلام‌شده، کدگذاری UTF-8، نویسه‌های کنترلی و سقف حجم تأیید شدند";
  if (k === "encoding_boundary.failed.empty_input") return "متن ورودی خالی یا فقط شامل فاصله است";
  if (k === "encoding_boundary.failed.unsupported_input_type") return <>نوع {ltr(kvText(e, "input_type"))} پشتیبانی نمی‌شود</>;
  if (k === "encoding_boundary.failed.invalid_input_type") return <>ورودی از نوع رشته نیست ({ltr(kvText(e, "payload_type"))})</>;
  if (k === "encoding_boundary.failed.encoding_error") return "خطا در رمزگذاری UTF-8";
  if (k === "encoding_boundary.failed.unsupported_control_chars") return "نویسه کنترلی غیرمجاز یا بایت صفر یافت شد";
  if (k === "encoding_boundary.failed.size_limit_exceeded") return <>حجم از سقف {ltr(`${kvText(e, "max_bytes")} B`)} بیشتر است</>;
  if (k === "provenance_id.completed") return "هش SHA-256 و شناسه منشأ از متن UTF-8 ساخته شدند";
  if (k === "letter_count_check.completed") return "تعداد حروف به حداقل آستانه می‌رسد";
  if (k === "letter_count_check.failed.punctuation_only") return "ورودی فقط شامل علائم نگارشی یا نماد است";
  if (k === "letter_count_check.failed.clarification_needed") return "ورودی مبهم یا بسیار کوتاه است";
  if (k === "letter_count_check.failed.insufficient_letter_count") return <>تعداد حروف کمتر از حداقل {ltr(kvText(e, "min_letters"))} است</>;
  if (k === "noise_defense.completed") return "هیچ الگوی نویز تکرار نویسه یا تکرار قطعه تشخیص داده نشد";
  if (k === "noise_defense.failed.repeated_char_noise") return "تکرار غیرعادی نویسه تشخیص داده شد";
  if (k === "noise_defense.failed.repeated_fragment_noise") return "تکرار غیرعادی قطعه متن تشخیص داده شد";
  if (k === "safety_checks.completed") return "بررسی‌های ایمنی مرز مسیرها موفق بودند";
  if (k === "safety_checks.not_applicable") return "هیچ بررسی مرز مسیری در این حالت و پیکربندی اجرا نشد";
  if (k === "safety_checks.failed") return <>خطای مرز مسیر ({ltr(kvText(e, "error_code"))}): {ltr(e.reason || e.message)}</>;
  if (k === "handoff.input_to_ingestion") return "تمام دروازه‌های اعتبارسنجی، منشأ، ایمنی و هسته تأیید شدند";
  return e.reason || e.message;
}

function renderLifecycleLine(event: RunEvent, auditLanguage: Lang): ReactNode {
  const isRtl = auditLanguage === "fa";
  const stageLabel = isRtl ? "ورودی" : "input";

  if (event.kind === "run_started") {
    return (
      <span className="ev-body ev-stage1-trace" dir={isRtl ? "rtl" : "ltr"}>
        <span className="trace-op">[{stageLabel}]</span>{" "}
        {isRtl ? "اجرا آغاز شد" : (event.message || "run initiated")}
      </span>
    );
  }
  if (event.kind === "stage_started") {
    return (
      <span className="ev-body ev-stage1-trace" dir={isRtl ? "rtl" : "ltr"}>
        <span className="trace-op">[{stageLabel}]</span>{" "}
        {isRtl ? "در حال اعتبارسنجی ورودی و ثبت منشأ" : (event.message || "validating input and establishing provenance")}
      </span>
    );
  }
  if (!isRtl) {
    return (
      <span className="ev-body ev-stage1-trace" dir="ltr">
        <span className="trace-op">[input]</span> {event.message || "input accepted"}
      </span>
    );
  }
  const bytesFromMsg = /bytes=(\d+)/.exec(event.message || "")?.[1];
  const bytesVal = event.byte_length !== undefined ? String(event.byte_length) : (bytesFromMsg || "");
  return (
    <span className="ev-body ev-stage1-trace" dir="rtl">
      <span className="trace-op">[ورودی]</span>{" "}
      ورودی پذیرفته شد (شناسه={ltr(event.input_id || "")}، نوع={ltr(event.input_type || "")}
      {bytesVal ? <>، حجم={ltr(`${bytesVal} B`)}</> : null})
    </span>
  );
}

function renderLocalizationLine(event: RunEvent, auditLanguage: Lang): ReactNode {
  const isRtl = auditLanguage === "fa";
  const stagingLang = event.staging_language || "";
  const auditLang = event.audit_narrative_language || event.audit_language || auditLanguage;
  const providerKey = event.translation_provider || "none";
  const providerText = isRtl
    ? providerKey === "ollama"
      ? <>مترجم درخواستی <bdi dir="ltr">Ollama</bdi> پیکربندی شده است (بدون ترجمه خودکار دانش مبدأ)</>
      : providerKey === "ollama_incomplete"
      ? <>مترجم <bdi dir="ltr">Ollama</bdi> بدون مدل پیکربندی شده است (بومی‌سازی قطعی گزارش حسابرسی فعال است؛ بدون ترجمه خودکار)</>
      : providerKey === "cloud_privacy_blocked"
      ? "ارائه‌دهنده ابری برای ترجمه درخواستی به‌دلیل حریم خصوصی مسدود است (بومی‌سازی قطعی گزارش حسابرسی فعال است؛ بدون ترجمه خودکار)"
      : "مترجم زبانی درخواستی پیکربندی نشده است (بومی‌سازی قطعی گزارش حسابرسی فعال است؛ بدون ترجمه خودکار)"
    : providerKey === "ollama"
      ? <>on-demand translation provider configured (<bdi dir="ltr">ollama</bdi>); automatic translation of source knowledge is disabled</>
      : providerKey === "ollama_incomplete"
      ? <>ollama provider configured without a model (deterministic audit narrative localization remains available; no auto-translation)</>
      : providerKey === "cloud_privacy_blocked"
      ? <>cloud provider is privacy-blocked for on-demand translation (deterministic audit narrative localization remains available; no auto-translation)</>
      : <>no LLM translation provider is configured (deterministic audit narrative localization remains available; no auto-translation)</>;

  return (
    <span className="ev-body ev-stage1-trace ev-localization-status" dir={isRtl ? "rtl" : "ltr"} data-trace-key="localization.status">
      <span className="trace-op">[{isRtl ? "زبان دانش" : "localization"}]</span>{" "}
      {isRtl ? (
        <>
          {stagingLang ? <>ترجیح پیش‌نویس: {ltr(stagingLang)} (حفظ زبان مبدأ) · </> : null}
          زبان گزارش حسابرسی: {ltr(auditLang)} · {providerText}
        </>
      ) : (
        <>
          {stagingLang ? <>staging preference: {ltr(stagingLang)} (source language preserved) · </> : null}
          audit narrative: {ltr(auditLang)} · {providerText}
        </>
      )}
    </span>
  );
}

export function Stage1TraceLine({
  event,
  auditLanguage,
}: {
  event: RunEvent;
  auditLanguage: Lang;
}) {
  if (isLocalizationStatusEvent(event)) {
    return renderLocalizationLine(event, auditLanguage);
  }
  if (isStage1LifecycleEvent(event)) {
    return renderLifecycleLine(event, auditLanguage);
  }

  const op = event.operation || "";
  const opLabel = OP_LABEL[auditLanguage][op] || op;
  const isRtl = auditLanguage === "fa";

  // Started events render ONE short line (what is being checked) without rule/result/reason/next.
  if (event.phase === "started") {
    const summary = STARTED_SUMMARY[auditLanguage][op] || (isRtl ? "در حال بررسی" : `Checking ${op}`);
    return (
      <span className="ev-body ev-stage1-trace" dir={isRtl ? "rtl" : "ltr"} data-trace-key={event.trace_key || undefined}>
        <span className="trace-op">[{opLabel}]</span> {summary}
      </span>
    );
  }

  const resKey = event.result || "";
  const resLabel = RESULT_LABEL[auditLanguage][resKey] || resKey;
  const nextKey = event.next_step || "";
  const nextLabel = NEXT_LABEL[auditLanguage][nextKey] || nextKey;

  const labels = isRtl
    ? { checked: "بررسی", observed: "مشاهده", rule: "قانون", result: "نتیجه", reason: "علت", next: "گام بعدی" }
    : { checked: "Checked", observed: "Observed", rule: "Rule", result: "Result", reason: "Reason", next: "Next" };

  return (
    <span className="ev-body ev-stage1-trace" dir={isRtl ? "rtl" : "ltr"} data-trace-key={event.trace_key || undefined}>
      <span className="trace-op">[{opLabel}]</span>{" "}
      {labels.checked}: {renderChecked(event, auditLanguage)}
      {" · "}
      {labels.observed}: {renderObserved(event, auditLanguage)}
      {" · "}
      {labels.rule}: {renderRule(event, auditLanguage)}
      {" · "}
      {labels.result}: {resLabel}
      {" · "}
      {labels.reason}: {renderReason(event, auditLanguage)}
      {nextLabel ? (
        <>
          {" · "}
          {labels.next}: {nextLabel}
        </>
      ) : null}
    </span>
  );
}
