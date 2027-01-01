# Input & Ingestion Pipeline Architecture, Live Reporting, and Recovery Workflow

**Modules:** `src.living_authenticity.knowledge.input.processor`, `src.living_authenticity.knowledge.ingestion.pipeline`, `src.living_authenticity.knowledge.ingestion.readers`<br/>
**UI Components:** `Composer`, `ProcessingResult`, `CurrentAudit` (`frontend/src/components/Panels.tsx`)<br/>
**Adapter:** `src.living_authenticity.adapter.app`<br/>
**Status:** Authoritative Foundation

---

## 1. Overview and Responsibility

The Input stage is the single authoritative entry gate of the LivingAuthenticity Knowledge Management loop. It provides an ergonomic, zero-latency in-UI chat composer for the researcher, backed by rigorous backend validation, noise detection, privacy guards, and an interactive recovery workflow.

```text
[Composer UI] (In-place, UTF-8 byte & >=50-letter check, draft preservation)
     │
     ▼ POST /api/run
[Adapter Layer] (Synchronous schema validation, token check)
     │
     ▼ process_input()
[Input Processor — 5 Canonical Sub-Stages]
     ├── 1. Input Source Selection ('chat_input' active; extensible foundation)
     ├── 2. Input Type Detection ('text' active; extensible foundation for Word/PDF/YAML/audio/image)
     ├── 3. Input Validation (UTF-8, <= 1MB, no control chars, >= 50 authentic letters, noise filter)
     ├── 4. Source Identification (stable input_id 'inp-<hash[:12]>' & SHA-256 input_hash)
     └── 5. Initial Safety Checks ('personal_vault' / 'examples' mode & path boundaries)
     │
     ├─► ACCEPTED ────────────► Hand-off to Ingestion & Retrieval
     ├─► NEEDS_CLARIFICATION ─► Halt (< 50 letters / insufficient substance), Partition to failed/ audit, Surface Clarification in UI
     ├─► REJECTED ────────────► Halt, Partition to failed/ audit, Surface Error in UI
     └─► STOPPED ─────────────► Halt, Partition to failed/ audit, Surface Stopped in UI
```

---

## 2. In-UI Chat Composer

* **Positioning:** Full-width and bottom-anchored, staying firmly in place without jumping or transforming into a detached floating modal on focus.
* **Typing Experience:** In-place multiline editing with standard `Enter` (submit) and `Shift+Enter` (new line) shortcuts. Auto-grows up to 120px with smooth scrolling.
* **Exact Placeholder:**
  * English: `Type or paste here (text only — no uploads yet)`
  * Persian: `متن را اینجا بنویسید یا بچسبانید (فقط متن — بدون بارگذاری فایل)`
* **Immediate Local Feedback:** Pure client-side UTF-8 byte calculation and letter/character count badges without latency. Submissions exceeding 1,000,000 bytes, containing only whitespace, or having fewer than 50 authentic letters (`DEFAULT_MIN_LETTERS = 50`) are flagged client-side while keeping backend validation authoritative.
* **Offline Draft Retention:** If the backend launcher is disconnected, the composer retains the typed text intact (no wiping) and surfaces an actionable connection banner and recovery panel.

---

## 3. Backend-Authoritative Evaluation Boundary

Client-side checks never substitute for backend authority. Every input submitted to `/api/run` is independently evaluated by `process_input()` across the **5 canonical Input sub-stages**:

### The 5 Input Sub-Stages & Evaluation Attributes
1. **Input Source Selection:** Specifies whether input comes from an approved source to prevent unintended processing of unrelated sources. Currently rejects any interactive source other than `chat_input`, while laying the foundation for future authorized sources.
2. **Input Type Detection:** Identifies the input format/modality (`content_type = "text"`). Currently only `text` in the chat composer is permitted, while establishing the extensible foundation for future Word (`.docx`), `.pdf`, `.yaml`, voice/audio, and image inputs.
3. **Input Validation (`DEFAULT_MIN_LETTERS = 50`):** Enforces UTF-8 compliance, rejects null bytes / unescaped ASCII control codes, caps size at `MAX_TEXT_BYTES = 1_000_000`, filters repetition noise, and enforces a minimum substantive threshold of **at least 50 authentic letters (`min_letters = 50`, counted via `count_letters` after Unicode NFC normalization over category `L`, excluding `U+0640` ARABIC TATWEEL while retaining valid modifier letters in other languages)** .
4. **Source Identification:** Computes deterministic SHA-256 hash (`content_hash` / `input_hash`) and assigns a stable `input_id` (`inp-<hash[:12]>`) recorded in `InputProvenance` so outputs remain traceable to their origin and future authorized sources remain strictly identified.
5. **Initial Safety Checks (`TEST MODE` vs. `VAULT MODE`):** Ensures operating mode is strictly `examples` (**TEST MODE**, operating exclusively on synthetic repository fixtures and failing closed against personal Vault paths) or `personal_vault` (**VAULT MODE**, processing user-selected folders configured via the frontend UI under fail-closed `PathBoundary` validation) before any ingestion begins.

### Structured Evaluation Outcomes (`InputOutcome`)
1. `ACCEPTED`: Valid research note text ($\ge 50$ authentic letters) with assigned provenance. Downstream ingestion proceeds (`can_proceed=True`).
2. `REJECTED`: Structural invalidity, unsupported source/mode, encoding/control-char error, punctuation/symbol-only input (`punctuation_only`), repeated character spam (`repeated_char_noise`), or repeated fragment noise (`repeated_fragment_noise`). Downstream processing halted; audited into `failed/`.
3. `NEEDS_CLARIFICATION`: Inputs containing fewer than **50 authentic letters (`insufficient_letter_count`)** or ambiguous minimal tokens (`clarification_needed`) requiring additional researcher substance before evaluation. Downstream processing halted safely; audited into `failed/` with `input_clarification_required`.
4. `STOPPED`: Cooperative cancellation requested by researcher; stops pipeline cleanly and audits `stopped_by_user`.
5. `ERROR`: Unexpected execution error or backend unavailability.

---

## 4. Deterministic Noise Boundaries & 50-Letter Substance Gate

To protect against accidental input corruption while respecting multilingual research syntax:

1. **Minimum 50-Letter Substance Gate (`count_letters` / `DEFAULT_MIN_LETTERS = 50`):**
   * Normalizes text to Unicode NFC before counting, then counts authentic letters (`unicodedata.category(ch).startswith("L")`) across Persian, English, and all Unicode alphabets while excluding ONLY `U+0640` (ARABIC TATWEEL), ZWNJ (`\u200c`), combining marks (`Mn`/`Mc`/`Me`), numbers, punctuation, and whitespace. Valid modifier letters (`Lm`) in other languages remain counted.
   * Any input with `letter_count < 50` returns `InputOutcome.NEEDS_CLARIFICATION` (`error_code="insufficient_letter_count"`), prompting the researcher to provide at least 50 letters of substantive content.
2. **Punctuation & Symbol Noise (`_is_punctuation_or_symbol_only`):**
   * Rejects inputs containing exclusively punctuation, Tatweel, whitespace, or symbols without letters or numbers (`error_code="punctuation_only"`).
3. **Repeated Character Spam (`_is_repeated_char_spam`):**
   * Rejects sequences dominated by single or dual repeating characters (e.g., `aaaaaaaaaa`, `سسسسسسسسسسس`, `111111111111`) even if they exceed 50 letters (`error_code="repeated_char_noise"`).
4. **Repeated Fragment Noise (`_is_repeated_fragment_noise`):**
   * Rejects repeated keyboard-mashing patterns of length 2 to 8 repeating $\ge 3$ times and covering $\ge 80\%$ of text (e.g., `qwertyqwertyqwerty`, `asdfasdfasdfasdf`) with `error_code="repeated_fragment_noise"`.
5. **Multilingual Script Parity:**
   * Because letter counting and token analysis leverage NFC-normalized Unicode category testing (`unicodedata.category(ch)` and `re.UNICODE` with Persian ZWNJ `\u200c`), Persian, English, and mixed bilingual research notes (containing $\ge 50$ authentic letters) receive identical first-class validation.

---

## 5. In-UI Actionable Recovery Workflow

When an input is rejected, stopped, requires clarification, or fails connection:

* **Location:** Rendered prominently inside `ProcessingResult`.
* **Status Badges:** Outcome (`[REJECTED]`, `[NEEDS CLARIFICATION]`, `[STOPPED]`, `[ERROR]`), error code (`<code>`), and `run_id`.
* **Draft Display:** Renders a blockquote preview of the submitted draft (`state.lastSubmittedText`).
* **Recovery Actions:**
  * **Fix / Edit Input (`fixInput`):** Transfers the preserved draft back into the composer and focuses the textarea for immediate editing without terminal use.
  * **Retry (`retryLastInput`):** Re-submits the preserved draft to the backend.
  * **Stop / Dismiss (`dismissRunOutcome`):** Resets the run state cleanly back to idle.
* **In-Flight Cancellation:** Active runs can be stopped cooperatively at any point from `ProcessingResult` and `TopNav`, triggering backend cancellation and recording `stopped_by_user`.

---

## 6. Privacy & Audit Governance

* **Zero Raw Text Leakage:** Raw private input text is strictly excluded from persistent audit logs (`failed/audit.jsonl`).
* **Audit Metadata:** Audit entries persist only non-sensitive provenance:
  * `input_id`, `input_hash`, `outcome`, `error_code`, `byte_length`, `char_length`, `timestamp`, and `terminal_outcome` (`input_validation_failed`, `input_clarification_required`, or `stopped_by_user`).
* **Storage Isolation:** All validation failures and stopped runs are partitioned into the `failed/` storage root and never touch staging or vault storage.

---

## 7. Separation of Input Type Detection vs. Reader Selection

A strict architectural boundary separates **Input Type Detection** (Input stage) from **Reader Selection** (Ingestion stage):

```text
[Input Stage: InputProcessor]
  │  Evaluates interactive source ("chat_input"), validates payload size, UTF-8 bounds,
  │  authenticity, and noise rules. Produces InputProvenance(source="chat_input", input_id, input_hash).
  ▼
[Handoff Boundary: IngestionPipeline]
  │  Receives validated payload and InputProvenance.
  ▼
[Ingestion Stage: ReaderRegistry]
  │  Selects appropriate BaseReader implementation by format/extension ("chat_input", ".txt", ".md").
  │  Strictly fails fast (ValueError) if no reader is registered.
```

* **Input Stage Responsibility:** Focuses purely on protocol, structural boundaries, researcher intent verification, and security guarantees. It does not parse or extract note structure.
* **Ingestion Stage Responsibility:** Focuses on converting validated text/files into structured, chunked, cleaned, normalized, and parsed `KnowledgeUnit`s with full metadata and bidirectional links.

---

## 8. Ingestion Pipeline Discrete Sub-Stages

`IngestionPipeline` executes 8 discrete sub-stages in strict conceptual order, reporting granular process updates at each step:

```mermaid
flowchart TD
    S1["1. Reader Selection<br/><code>reader_selection</code>"] --> S2["2. Reading<br/><code>reading</code>"]
    S2 --> S3["3. Cleaning<br/><code>cleaning</code>"]
    S3 --> S4["4. Normalization<br/><code>normalization</code>"]
    S4 --> S5["5. Parsing<br/><code>parsing</code>"]
    S5 --> S6["6. Metadata Extraction<br/><code>metadata_extraction</code>"]
    S6 --> S7["7. Chunking<br/><code>chunking</code>"]
    S7 --> S8["8. Knowledge Unit Extraction<br/><code>extraction</code>"]
```

1. **Reader Selection (`reader_selection`):**
   * Selects registered reader from `ReaderRegistry` using file extension or source format (`chat_input`).
   * Emits `status` event: `format`, `reader_name`, `run_id`.
2. **Reading (`reading`):**
   * Reads raw content without mutation (via `read_text()` or `read()`).
   * Emits `status` event: `raw_length`, `run_id`.
3. **Cleaning (`cleaning`):**
   * Unicode NFC normalization (`unicodedata.normalize("NFC", ...)`), line ending normalization (`\r\n` / `\r` -> `\n`), trailing whitespace removal per line, and blank line collapsing (3+ -> 2).
   * **Zero Substantive Loss Invariant:** Cleaning removes only technical formatting noise; substantive or important content must never be deleted under any circumstances.
   * Emits `status` event: `cleaned_length`, `run_id`.
4. **Normalization (`normalization`):**
   * Refines cleaned representation by collapsing runs of multiple spaces within lines (`(?<=\S) {2,}` -> ` `) while strictly preserving leading indentation and line boundaries, ensuring canonical NFC precomposition.
   * Emits `status` event: `normalized_length`, `run_id`.
5. **Parsing (`parsing`):**
   * Parses frontmatter YAML, markdown headings, wiki-links (`[[...]]`), and tags (`#...`).
   * Emits `status` event: `note_type`, `relations_count`, `tags_count`, `run_id`.
6. **Metadata Extraction (`metadata_extraction`):**
   * Extracts structured source and note metadata (`NoteMetadata`: `input_id`, `input_hash`, `source_type`, `reader_id`, `title`, `relations`, `tags`, `origin_kind`, `origin_source`, `registration_date`, `related_concepts`, `alternative_title`, `open_questions`, with `chunk_count=None` until Chunking completes).
   * Emits privacy-safe `status` event (presence booleans, counts, `origin_kind`, `pending_fields` — never raw text or titles).
7. **Chunking (`chunking`):**
   * Runs after Metadata Extraction on cleaned/normalized content (`text_for_analysis`), excluding YAML frontmatter, metadata sections, and open questions.
   * Splits structurally (headings/labeled sections -> paragraphs -> lines/list items -> EN/FA sentences -> whitespace) while keeping words, `[[links]]`, fenced code blocks, and ZWNJ intact, with overlap `0` and single configured `max_chunk_chars` (`Config/models.yaml`).
   * Updates `NoteMetadata.chunk_count` strictly through `complete_metadata(note_metadata, "chunking", {"chunk_count": len(chunk_records)})`.
   * Emits privacy-safe `status` event: `chunk_count`, `chunk_sizes`, `min_chunk_chars`, `max_chunk_chars`, `total_chunk_chars`, `oversized_chunk_count`, `chunker`, `run_id`.
8. **Knowledge Unit Extraction & Provenance Recording (`extraction`):**
   * Constructs structured, non-authoritative analytical `KnowledgeUnit` instances (analytical representation only; never authoritative knowledge or state mutation).
   * Preserves `input_id` and `input_hash` provenance directly on each unit and within `IngestionResult.metadata` without conflating input-level hashes with unit-level content hashes.
   * Emits `status` event: `unit_count`, `unit_ids`, `run_id`.

---

## 9. Multi-Format Readiness & Fail-Fast Registry Contract

The ingestion subsystem is architecturally structured around extensible registry patterns so future formats can be added cleanly without redesigning the pipeline:
* `ReaderRegistry`: Maps extensions (`.txt`, `.md`) and source identifiers (`chat_input`, `text`) to `BaseReader` implementations (laying the architectural foundation for future `.yaml`, `.pdf`, `.docx`/Word, voice/audio, and image readers).
* `ChunkerRegistry`: Maps format identifiers to chunkers (`TextChunker`, `MarkdownChunker`).
* `ExtractorRegistry`: Maps format identifiers to parser/extractors (`TextExtractor`, `MarkdownExtractor`).

### Fail-Fast Contract
* **Currently Active Interactive Scope:** In-memory interactive text from the user's chat field (`chat_input`), plus plain text (`.txt`) and markdown notes (`.md`) for bounded corpus/vault reading.
* **Future-Ready Foundation (Intentionally Unregistered in Current Version):** Binary and rich media formats (PDF, Word `.docx`, YAML, audio/voice, images) are architectural extensions for future phases.
* **No Premature Stubs:** If an unregistered format or file extension (e.g. `document.pdf`) is presented, `ReaderRegistry.get()` immediately raises `ValueError("No reader registered for ...")`. The pipeline never simulates unsupported formats or pretends they succeeded.

---

## 10. Granular Process Reporting, DeepThink-Style Live `Current Audit`, and SSE Observation

Real-time pipeline transparency is provided through Server-Sent Events (SSE) streaming over the launcher transport to both the `Workflow` timeline and the live `Current Audit` panel:

### Event Schema (`status` event)
```json
{
  "kind": "status",
  "stage": "ingestion",
  "operation": "cleaning",
  "message": "Cleaning completed: line endings and whitespace normalized (240 characters)",
  "cleaned_length": 240,
  "run_id": "run-001"
}
```

* **Cross-Cutting Verification Triad Across All 16 Unified Stages (`STAGE 1: INPUT` to `STAGE 16: OUTPUT`):**
  1. **`Continuous Cognitive Audit Hook (DeepThink Stream)`:** Rather than acting as a bare status indicator, the event stream acts as the internal connector across all sub-stages within `STAGE 1: INPUT`, `STAGE 2: INGESTION`, `STAGE 3: RETRIEVAL`, and downstream stages (`STAGE 4` through `STAGE 16`), streaming credible, evidence-grounded analytical reasoning steps live to `Current Audit` while persisting to `Audit` (and pausing/resuming in sync with `STAGE 12 [MERGED 12 & 13]: HUMAN REVIEW & EXPLICIT APPROVAL`).
  2. **`Knowledge Language Alignment & Translation Layer`:** `Audit` narratives (`language.audit`) follow the selected Audit language while `language.staging` is recorded as a preference without auto-translating or rewriting Staging knowledge content/headings; all source knowledge preserves its original language end-to-end, while an interactive on-demand `Translate` layer (`POST /api/translate`) overlays UI surfaces without altering provenance.
  3. **`Frontend State & UI Sync Verification`:** Sub-stage keys (`ui.substep.cleaning`, `ui.substep.extraction`, etc.) are localized symmetrically in English and Persian in `frontend/src/i18n/resources.ts` and synchronized in real time with the `Workflow.tsx` timeline pills and `Panels.tsx` recovery controls.
* **Selective Observation:** Corpus background ingestion (`_load_knowledge_corpus`) remains quiet (`stage_observer=None`), preventing background library indexing from flooding the active run's event stream.

### 10.1 Canonical Substage Lifecycle Model, Event Attribution, and Evidence-Safe Reducer Semantics

To prevent state ambiguity and avoid overclaiming beyond observed evidence, the runtime and frontend reducer distinguish **directly implemented behavior**, **tested behavior**, **architectural limitations**, and **deferred capabilities** across the 19 canonical substages:

1. **Execution Identity Scope (Directly Implemented):**
   - **Run-Scoped Canonical Substages (14):**
     - **Input (5):** `source_selection`, `encoding_boundary`, `provenance_id`, `letter_count_check`, and `noise_defense` (emitted with `kind="status"`, `stage="input"`, `phase` in `{"started", "completed", "failed"}` by `process_input()`).
     - **Ingestion (8):** `reader_selection`, `reading`, `cleaning`, `normalization`, `parsing`, `chunking`, `metadata_extraction`, and `extraction` (emitted with `kind="status"`, `stage="ingestion"`; `phase="started"` and `phase="failed"` are emitted when `phased=True`, as configured by `Launcher._execute_run()`).
     - **Retrieval Method Validation (1):** `retrieval_method_validation` (emitted once per run by `Launcher._execute_run()` with `kind="status"`, `stage="retrieval"`, `phase` in `{"started", "completed", "failed"}`, and `strategy` on completion; lacks `query_unit_id`).
   - **Query-Unit-Scoped Canonical Substages (5):**
     - `query_preparation`, `candidate_retrieval`, `relevance_assessment`, `candidate_identification`, and `retrieval_evidence_recording` (emitted with `kind="status"`, `stage="retrieval"`, `phase` in `{"started", "completed", "failed", "cancelled"}` by `RetrievalCoordinator` in `knowledge/analysis/retrieval/pipeline.py` and `LanceDBVectorRetriever` in `knowledge/analysis/retrieval/lancedb_retriever.py`, with `query_unit_id` attached by the adapter retrieval wrapper in `adapter/app.py`).
     - When `should_cancel` triggers before a Retrieval capability starts, the producer emits `phase="cancelled"` without a preceding `phase="started"`.
     - When Ingestion chunking decomposes an input into multiple `KnowledgeUnit`s, a single run executes these five Retrieval capabilities independently for each `query_unit_id`. Post-Retrieval analytical stages in `EvidenceFirstPipeline.run_unit()` (`orchestrator.py`) and `llm_synthesis` in `unit_loop.py` attach structured `query_unit_id` to their events.

2. **Event Field Semantics — `kind` vs. `phase` (Directly Implemented & Tested):**
   - Backend substage lifecycle status updates use `kind="status"` with a `phase` field (`"started"`, `"completed"`, `"failed"`, or `"cancelled"`).
   - Run/stage stop halts (e.g., cooperative cancellation, synchronization rejection, and `llm_synthesis` safe-stop in `app.py` and `unit_loop.py`) emit top-level `kind="stopped"` events without a `"phase"` field. Backend producers do not emit `phase="stopped"`.
   - `kind="stopped"` and `phase` are treated as distinct fields in the frontend reducer (`deriveStageSubsteps` defensively maps an explicit `phase="stopped"` to operational `status="unknown"` if ever encountered in synthetic or external events, while Check C strictly distinguishes `kind="stopped"` on analytical stages from `kind="status"` capability `phase` values).

3. **Control-Flow Behavior vs. Transport Enforcements (Directly Implemented vs. Architectural Limitations):**
   - **Directly implemented behavior:** Under standard single-pass sequential execution of `process_input()`, `IngestionPipeline`, `EvidenceFirstPipeline`, `RetrievalCoordinator`, and `LanceDBVectorRetriever` (when `observer` is connected), each substage emits its progress events along a single forward pass per run or `(run_id, query_unit_id)`.
   - **Architectural limitations & transport behavior:**
     - `RunEventLog` (`adapter/events.py`) maintains a **global** in-memory ring buffer (`max_events = 2000` across all runs), assigns monotonic global `seq` and per-run `run_seq` (for run-scoped `RUN_SCOPED_EVENT_KINDS`), and rejects appends to explicitly sealed runs (`seq = 0`), but does **not** enforce transport-level at-most-once deduplication per `(run_id, query_unit_id, operation, phase)`. When a client's cursor falls behind `min_seq - 1` (either at initial connection snapshot or during `wait_since`), `adapter/server.py` emits SSE `event: error` with `{"error": "transport_eviction", "cursor", "min_seq", "total_evicted"}` and closes the stream.
     - For SSE replay provenance, `adapter/server.py` frames buffered snapshot events as `event: replay` and newly appended live events as `event: message` without altering stored events in `RunEventLog` or modifying the JSON payload (`seq`, `run_seq`, `timestamp`, and semantic fields stay intact). `frontend/src/live/client.ts` uses a stateful SSE frame splitter (`createSseFrameSplitter`) that handles LF, CR, and CRLF delimiters across arbitrary network chunk boundaries without dispatching incomplete trailing frames at EOF, attaches `replayed: true` strictly from validated `event: replay` framing (stripping any untrusted payload-supplied `replayed` key on `event: message`), rejects `event: error` frames before `RunEvent` reducers, and surfaces `transport_eviction` through explicit UI state (`state.transportEviction` / `Workflow.tsx` banner) without fabricating run or substage failures.
     - Custom retrievers injected via `Launcher(..., pipeline_factory=...)` are not contract-verified at runtime to emit all five Retrieval capabilities or maintain an active observer.
     - Observer exceptions in Retrieval are recorded in `RetrievalResult.metadata["telemetry_delivery_failures"]` rather than guaranteed on the SSE stream.
     - While backend `RunEventLog` retains up to `2000` global events, the frontend store (`store.tsx`) independently caps retained live events per active run at `MAX_RUN_EVENTS = 200` in memory and bounds duplicate identity tracking via `createBoundedEventDeduplicator` at `MAX_DEDUP_RECORDS = 400` (`2 × MAX_RUN_EVENTS`, FIFO eviction). This is a strict **count-bounded** retention guarantee (not a strict byte-level memory bound, because serialized event payloads vary in byte length): stored records never exceed `MAX_DEDUP_RECORDS`, each per-domain index Map is bounded by retained records (`seqIndexSize <= size <= MAX_DEDUP_RECORDS` and `runSeqIndexSize <= size <= MAX_DEDUP_RECORDS`), combined `indexSize = seqIndexSize + runSeqIndexSize` never exceeds `2 × MAX_DEDUP_RECORDS`, and FIFO eviction removes corresponding entries from both index Maps. Logical event identity (`canonicalizeEventPayload`) uses a lossless canonical serialization of all complete payload fields (known fields, nested objects/arrays in original array order, explicit `null` vs `undefined` vs missing keys, and unknown future fields, normalizing object key order and excluding only top-level `replayed` transport-delivery metadata), while keeping `seq` and `run_seq` strictly separated (`unsequenced` events are never deduplicated, and distinct payloads sharing a sequence value are both preserved for conflict/anomaly detection). Per-Run `run_seq` expiration watermarks (`maxExpiredRunSeqByRun`, count-bounded by `maxRunWatermarks` which defaults to `MAX_DEDUP_RECORDS`) are scoped by `run_id` alongside `StoreProvider.applyEvent()` active-run and retired-run guards that reject stale previous-Run events before deduplication evaluation. If the watermark Map reaches capacity on a reusable instance and evicts the oldest Run's watermark, the deduplicator sets sticky lifecycle state (`watermarkHistoryLost`, incrementing `evictedRunWatermarkCount`) until explicit `reset()`. Continuously retained complete per-Run watermarks keep exact non-contaminating `run_seq` bounds, whereas any `run_seq` event whose `run_id` no longer has a continuously retained watermark after eviction (including late events from an evicted Run or newly introduced Runs on an un-reset reusable instance — historical evicted Runs do **not** retain exact duplicate-detection guarantees) fails closed as `unclassified_after_expiry` (`uncertaintyReason: "watermark_history_lost"`) rather than `unique`, while global `seq` remains independent. Unlike watermark eviction, explicit `reset()` (invoked by `StoreProvider` on Run transitions) clears all retained records, indexes, watermarks, and `watermarkHistoryLost` for a clean Run lifecycle. If an incoming event's sequence falls at or below an expired deduplication watermark in its own domain (or lacks a provably complete per-Run watermark after eviction), it cannot be safely classified as unique or an ordinary duplicate: it is preserved as raw evidence, flagged via `dedupIdentityExpired` and `unclassifiedAfterDedupExpiry`, and keeps `data-history-complete="false"`. Local truncation metadata (`LocalHistoryTruncationNotice`) reports `sequenceDomain` (`"seq" | "run_seq" | "both" | "mixed" | "unavailable"`), stores numeric bounds strictly in separate `seqRange` / `runSeqRange` objects computed by `Math.min`/`Math.max` (never array position), suppresses `runSeqRange` both when `run_seq` spans multiple distinct Query Units (`runSeqSuppressedForMultiUnit`) and when known Query Unit attribution is mixed with missing or empty `query_unit_id` values (`runSeqSuppressedForAmbiguousUnit`), preserves valid `runSeqRange` when all relevant `run_seq` events share one Query Unit ID or all genuinely lack Query Unit IDs (run-scoped), keeps global `seqRange` independent of Query Unit attribution, and suppresses numeric ranges on mixed or missing sequences while preserving exact `droppedCount`. Local truncation state renders distinctly from backend `transport_eviction` in `Workflow.tsx` / `CurrentAudit`, never fabricates Run/Substage failures or `gap_unconfirmed`, persists across same-Run remounts/reconnects, and resets only when a fresh Run begins.

4. **Retry and Recovery Behavior (Directly Implemented & Tested):**
   - `retry_paused_run()` (`app.py`) revalidates Core (`validate_and_load_core`) first; `fix_paused_run()` (`app.py`) validates `input_text`, `source_mode`, and `RetrievalStrategyRegistry().validate(ret_mode)` first.
   - **Only if that revalidation/pre-validation succeeds** does the launcher atomically call `seal_run(prev_run_id)`, clear `_paused_run`, allocate a new `run-<uuid12>` identity, and dispatch the resumed run (`resumed_from_run_id`, starting at `run_seq = 1`).
   - If revalidation or pre-validation fails, `prev_run_id` remains **unsealed** and paused (for `retry_paused_run`, failure also emits `audit_failed` / `run_rejected` under `prev_run_id`).

5. **Frontend Reducer & Check C Fail-Closed Behavior (Directly Implemented, Tested, & Deferred):**
   - `deriveStageSubsteps` isolates run-scoped substages by `run_id` and evaluates unit-scoped operational Retrieval capabilities per `query_unit_id` without cross-unit contamination. In global view (`queryUnitId` omitted), `deriveStageSubsteps` keeps `retrieval_method_validation` strictly global and aggregates per-unit operational Retrieval states conservatively (`Workflow.tsx` renders both the global summary and per-unit operational groups via `deriveRetrievalUnitSubsteps`). In unit-scoped view (`queryUnitId` provided), only that unit's operational events are included.
   - `deriveActiveRetrievalState` and `deriveActiveRetrievalSubstep` require a trustworthy single sequence domain (`run_seq` or `seq`) before selecting a latest active Retrieval event across multiple events: when event ordering is untrustworthy (missing sequence values, mixed domains, or duplicate/conflicting sequences), array position is never used as temporal evidence, active scalar selection returns `undefined`, and `CurrentAudit` surfaces a neutral `ordering unavailable` badge while preserving raw events. When multiple Query Units are concurrently active under trustworthy ordering, `CurrentAudit` renders each active unit independently with explicit `query_unit_id` attribution without inventing a cross-unit global order.
   - `Workflow.tsx` invokes `deriveWorkflowRetrievalCheckC()` and `evaluateRetrievalCheckC()`, which preserve strict sequence-domain separation (comparing `run_seq` only with `run_seq` and `seq` only with `seq`, flagging malformed/duplicate/conflicting sequences as `unknown / gap_unconfirmed`), validate full capability lifecycles, and detect explicit contradictions (`unknown / gap_unconfirmed` with `hasConflict: true`).
   - **Operational vs. Evidence-Gap Distinction (`unknown / none`, `unknown / gap_unconfirmed`, `not_reached`, `failed` / `error`):** `unknown / none` represents absent or incomplete evidence without proven sequence inconsistency or contradiction; `unknown / gap_unconfirmed` represents an observed sequence anomaly or explicit contradiction; `not_reached` is assigned only when defensible structural workflow-position evidence shows an earlier stage or substage halted or failed before reaching later substages (never inferred from event absence alone); and explicit `failed` requires substage-specific failure evidence (`phase="failed"`), distinct from run-level `kind="error"` halts or SSE `event: error` transport errors (`transport_eviction` / `transport_error`).
   - **Deferred capabilities & fail-closed rule:** Because no authoritative Run-finalization report API or stream-closure contract exists in the current architecture—and no runtime instrumentation contract proves five-capability emission for an active run—Check C fails closed to `unknown / none` (without emitting `structural_inference` as a confirmed missing-event conclusion) whenever Retrieval events are absent or incomplete without a positive observed sequence inconsistency or explicit contradiction.

6. **Architectural Evolution Gate:**
   Any future change introducing authoritative Run finalization, durable report persistence, runtime instrumentation guarantees, in-place retries, or event transport changes MUST trigger an explicit review of this contract and the frontend reducers.

---

## 11. End-to-End Provenance Continuity & Audit Integration

Every knowledge unit processed through the pipeline carries complete provenance through its entire lifecycle:

```text
[Input Stage]
  InputProvenance(input_id="inp-abc...", input_hash="hash...", source_type="chat_input", run_id="run-001")
      │
      ▼
[Ingestion Stage]
  KnowledgeUnit(
    id="ku-xyz...",
    source="chat_input:inp-abc...",
    original_text="...",
    meaning="...",
    cleaned_text="...",
    normalized_text="..."
  )
  IngestionResult.metadata = {
    "source": "chat_input:inp-abc...",
    "reader": "ChatInputReader",
    "chunk_count": 2,
    "input_id": "inp-abc...",
    "input_hash": "hash..."
  }
      │
      ▼
[Downstream Pipeline (Classification, Retrieval, Proposal Generation)]
  Proposal(
    query_unit_id="ku-xyz...",
    query_source="chat_input:inp-abc...",
    query_position=0,
    action="CREATE",
    title="...",
    destination="staging/...",
    provenance=("query:ku-xyz...@chat_input:inp-abc...#0", ...)
  )
      │
      ▼
[Audit Persistence]
  AuditRecord(
    run_id="run-001",
    query_source="chat_input:inp-abc...",
    query_unit_id="ku-xyz...",
    input_hash="hash...",
    provenance=["query:ku-xyz...@chat_input:inp-abc...#0", ...]
  )
```

* **Storage Partitions:**
  * `passed/audit.jsonl`: Approved and executed `CREATE` proposals that successfully generated a staging artifact (`execution_executed=True`).
  * `errors/audit.jsonl`: Managed operational halts (e.g., mandatory LLM gate safe stop, audit persistence failures before execution, cooperative cancellations).
  * `failed/audit.jsonl`: Input validation rejections, clarifying questions, researcher rejections, non-`CREATE` held proposals (`NEEDS_REVIEW`, `DO_NOT_IMPORT`), and execution rejections.

---

## 12. Cryptographic Hash Distinctions & Provenance Contracts

The governance architecture avoids mixing type markers into cryptographic digests and clearly separates different hash types into dedicated fields:

| Hash Field | Schema / Location | Calculation Basis | Purpose |
|:---|:---|:---|:---|
| `input_hash` | `AuditRecord`, `KnowledgeUnit`, `InputProvenance` | SHA-256 over raw input text bytes (pure 64-hex chars) | Verifies complete source input integrity |
| `input_hash_source` | `AuditRecord`, `_trace_for_audit` | `"input_provenance"` or `"unit_content_fallback"` | Disambiguates full input hash from unit content fallback |
| `proposal_hash` | `AuditRecord`, `ApprovalRequest`, `Proposal` | Canonical SHA-256 over canonical JSON payload (`proposal_payload()`) | Binds human approval strictly to immutable proposal & note |
| `evidence_hash` | `AuditRecord`, `_trace_for_audit` | SHA-256 over pipe-separated evidence unit IDs (`ku-...`) | Records exact evidence units cited in the proposal |
| `artifact_sha256` | `AuditRecord`, `IntegrationUnitEntry` | SHA-256 over staged note markdown text bytes | Cryptographically verifies written staging file integrity |

---

## 13. Editable Proposal Hash Lifecycle & Human Approval Loop

The proposal approval loop allows the human researcher to supervise and edit `CREATE` proposals while strictly maintaining cryptographic integrity:

```mermaid
sequenceDiagram
    participant UI as Human Researcher / UI
    participant Gate as PublishingGate
    participant Launcher as Launcher
    participant Loop as _govern_candidate
    participant Val as Revalidator
    participant Exec as ControlledExecutor
    participant Audit as AuditWriter

    Loop->>Gate: request_approval(query, proposal_H0, note_H0)
    Gate->>Launcher: register_approval(request_H0)
    UI->>Launcher: edit_proposal(title, body, reason)
    Note over Launcher: apply_proposal_edit() generates proposal_H1<br/>provenance += 'supersedes:H0'<br/>computes canonical hash H1
    Launcher-->>Gate: consume_pending_edit(H0) -> (proposal_H1, note_H1)
    Note over Gate: Stale approval of H0 invalidated.<br/>Rebuilds request_H1; loops.
    Gate->>Launcher: register_approval(request_H1)
    UI->>Gate: approve(request_H1) -> outcome_H1
    Gate-->>Loop: return request_H1, outcome_H1, proposal_H1, note_H1
    Loop->>Val: revalidate(request_H1, outcome_H1, proposal_H1, note_H1)
    Val-->>Loop: valid=True
    Loop->>Exec: execute(request_H1, outcome_H1, proposal_H1, note_H1)
    Exec->>Exec: Write <H1>.md to staging
    Exec-->>Loop: ExecutionResult(artifact_path='<H1>.md')
    Loop->>Audit: record_audit_for_execution(...)
    Note over Audit: Links H1, artifact_sha256, and 'supersedes:H0' to audit.jsonl
```

* **Upstream Confidence & 4-Gate Filter Enforcement (`STAGE 9: CONFIDENCE` & `STAGE 10: KNOWLEDGE FILTER`):** Before reaching human review, each proposal is scored by the 3-layer multiplicative confidence formula ($C_{\text{final}} = E_{\text{base}} \times P_{\text{conflict}} \times D_{\text{uncert}} \in [0.00, 1.00]$) and evaluated by the **4-Gate Algorithmic Knowledge Filter Engine**. Any substantive conflict with the active `Core` note ($D_{\text{core}} \ge 0.45$) or existing candidate notes ($D_{\text{cand}} \ge 0.60$) vetoes direct `CREATE` and automatically routes the proposal to `NEEDS_REVIEW` (`FILTER_CONFLICT_OVERRIDE`) with **latent evolution tags** (`LATENT_CONFLICT_CORE`, `LATENT_CONFLICT_CANDIDATE` / `CONTRADICTION`, `LATENT_UPDATE`, `LATENT_MERGE`), preserving conflict-bearing items for human inspection and establishing the direct foundation for future `UPDATE`, `MERGE`, and `CONFLICT_RESOLUTION` (`CONTRADICTION`) categories.
* **Unified Human Review & Explicit Approval (`STAGE 12 [MERGED 12 & 13]: HUMAN REVIEW & EXPLICIT APPROVAL`):** Every processed unit is presented to the human in the unified review stage (`human_review_required`), regardless of whether its proposed action is `CREATE`, `NEEDS_REVIEW`, or `DO_NOT_IMPORT`. Non-executable proposals (`NEEDS_REVIEW`, `DO_NOT_IMPORT`) expose an explicit `Acknowledge` (`POST /api/run/accept` bound to mandatory `run_id` and 64-hex `proposal_hash`) or `Reject` action, whereas `CREATE` proposals expose `Approve` (`POST /api/approve` bound to mandatory `run_id`, `proposal_hash`, and `query_unit_id`), `Edit Proposal`, or `Reject`. Throughout the human review wait state, the live `Current Audit` stream stays synchronized and resumes continuously once the decision (`approval_decided`) is recorded.
* **Authoritative Recomputation & Verbatim Body Preservation:** Edits are recomputed server-side in `apply_proposal_edit()`; client-supplied hashes are strictly ignored. The human-edited body (`new_body`) is stored verbatim (`body=new_body`, `markdown=new_body`) without rewriting prose, altering meaning, or injecting frontmatter into the body. Server-side `frontmatter`, `provenance` (`supersedes:<previous_hash>`), `action`, and `destination` remain authoritative; any client-supplied leading YAML frontmatter block inside an edited body is never trusted (`client_frontmatter_ignored` recorded in server provenance).
* **Stale Approval Invalidation:** Because approval is bound to `proposal_hash`, any edit produces $H_1 \ne H_0$ (`supersedes:H0`) without corrupting files, invalidating prior approvals and requiring fresh approval of $H_1$.
* **Fail-Closed 7-Check Revalidation & Tamper Protection (`STAGE 13 [FORMERLY 14]: REVALIDATION`):** Immediately prior to `ControlledExecutor.execute()` (`STAGE 14`), `Revalidator.revalidate()` verifies proposal identity, content/hash parity, single-target / no-duplicate output enforcement, destination eligibility, provenance integrity, approval binding, and current state.

---

## 14. Retrieval Strategies, Temporary Input Embedding Cache, and Corpus Immutability

### 14.1 Persistent Corpus Embeddings vs. Temporary Input Embeddings
* **Persistent Vector Index (Corpus Data):**
  * Persistent embeddings represent previously ingested, indexed, and synchronized corpus/vault knowledge stored in the configured vector store (e.g. LanceDB).
  * The persistent vector store is strictly derived data, never authoritative knowledge, and is updated only via explicit operator synchronization (`synchronize_index`).
  * In-flight retrieval candidate evaluation NEVER mutates, inserts into, re-indexes, or modifies the persistent vector store.
* **Temporary Input Embeddings (Current Run Only):**
  * Current-input chunks generate temporary vectors solely to perform semantic similarity candidate lookup against the persistent index.
  * Stored exclusively in an isolated, in-memory, run-scoped cache (`TemporaryEmbeddingCache`) keyed by `scope_id`.
  * Temporary vectors are NEVER saved to disk, NEVER inserted into the persistent vector store, and NEVER treated as authoritative corpus knowledge.

### 14.2 Temporary Cache Lifecycle and Guaranteed Cleanup
```text
[Input Ingestion]
       │ (Chunks produced)
       ▼
[Retrieval Step] ──(Strategy = Semantic)──► [Allocate TemporaryEmbeddingCache(scope_id)]
       │                                                 │
       │                                       Generate temporary vectors
       │                                                 │
       ▼                                                 ▼
[Query Vector Candidate Search] ◄────────────── [Vectors in Temporary Cache]
       │
       ▼ (Search complete)
[Cache Cleanup] ──► temporary_cache.cleanup() ──► Vectors wiped from memory
       │
       ▼ (Guaranteed execution via try...finally on success, error, cancellation, or safe-stop)
[Receipt Emitted] ──► CacheReceipt(scope_id, generated, failed, cleaned_up, cleanup_error)
```
* **Run-Scoped Isolation:** Each run generates a unique `scope_id` (e.g. `cache-run-001`). Vectors cannot collide or leak across runs.
* **Deterministic Cleanup:** `cleanup()` is invoked as soon as chunk candidate retrieval completes, with an idempotent outer `finally:` block in `adapter/app.py` guaranteeing cleanup on unexpected exceptions, user cancellation, or safe-stops.
* **Zero Residual Vectors:** Upon `cleanup()`, all vector lists and embeddings are cleared from memory.
* **Observable Failure Handling:** If a cache fails to clean up, `cleaned_up` is set to `False`, the error is recorded in `cleanup_error`, and an observable event (`retrieval_cache_cleanup_failed`) is emitted to the audit trail. The system never claims simulated success.

### 14.3 User-Selectable Retrieval Strategies
Researchers can select the retrieval strategy directly from the UI composer or via API (`retrieval_mode` in `RunRequest`):
* **`lexical` (Default / Baseline):**
  * Pure deterministic token-overlap candidate retrieval.
  * **Zero-Embedding Purity:** Completely bypasses the embedding model and allocates ZERO temporary embeddings. Does not require or touch vector database infrastructure.
* **`semantic`:**
  * Dense vector similarity retrieval using temporary input embeddings compared against the persistent index.
  * **Strict Fail-Closed Availability:** Requires both vector database and embedding model to be configured and valid. If either is missing, misconfigured, or has dimensional mismatch, the system fails closed with a structured `validation_error` and halts safely. It **never** silently falls back to lexical retrieval.
* **`hybrid` (Future-Ready Contract):**
  * Formally defined in `RetrievalStrategy.HYBRID` and registered in `RetrievalStrategyRegistry`.
  * **Strictly Non-Operational:** Marked as planned (`is_operational = False`). Selecting hybrid in `/api/run` raises `UnsupportedStrategyError` (`validation_error`), and the UI chip is permanently disabled. This prevents premature pseudo-hybrid heuristics before contractual reciprocal rank fusion and score normalization are formally verified.

### 14.4 Audit Traceability Fields
Every evaluated candidate records complete retrieval cache metadata in `AuditRecord` and `audit.jsonl`:
* `retrieval_strategy`: Selected strategy (`"lexical"` or `"semantic"`).
* `retrieval_cache_scope_id`: Unique run cache identifier (`"cache-<run_id>"` or `"none"` for lexical).
* `retrieval_embeddings_generated`: Number of vectors generated in temporary cache (0 for lexical).
* `retrieval_embeddings_failed`: Number of failed chunk embedding attempts.
* `retrieval_cache_cleaned_up`: Boolean confirming memory cleanup.
* `retrieval_cache_cleanup_error`: Diagnostic error string if cleanup failed, else `None`.
* `embedding_provider`, `embedding_model`, `embedding_dimension`: Metadata of the active embedding provider (`None` for lexical).
* `retrieval_chunk_count`: Number of input chunks evaluated during retrieval.
* **Zero Leakage:** Raw vector floats and private input texts are strictly excluded from audit records.

### 14.5 Discrete Retrieval Pipeline Lifecycle, Candidate Identity, and Deduplication

The retrieval stage executes through five discrete observable sub-stages (`src.living_authenticity.knowledge.analysis.retrieval.pipeline`), streaming truthful real-time progress events over SSE without simulated or pre-computed progress:

```mermaid
flowchart TD
    R1["1. Query Preparation<br/><code>operation='query_preparation'</code>"] --> R2["2. Candidate Retrieval<br/><code>operation='candidate_retrieval'</code>"]
    R2 --> R3["3. Relevance Assessment<br/><code>operation='relevance_assessment'</code>"]
    R3 --> R4["4. Candidate Identification<br/><code>operation='candidate_identification'</code>"]
    R4 --> R5["5. Evidence Recording<br/><code>operation='retrieval_evidence_recording'</code>"]
```

Every retrieval capability emits lifecycle events with `kind="status"`, `stage="retrieval"`, and explicit `phase` values in `{"started", "completed", "failed", "cancelled"}` (pre-execution cancellation emits `phase="cancelled"` without a preceding `phase="started"`):
1. **`query_preparation`**: Normalizes text and extracts content tokens from the query `KnowledgeUnit`. Emits `phase="started"`, and on success `phase="completed"` with `query_terms_count`.
2. **`candidate_retrieval`**: Retrieves potential matches from the candidate corpus (or persistent vector index) based on configured strategy. Emits `phase="started"` (lexical logs corpus count in `message`), and on success `phase="completed"` with `matched_count` and `corpus_size` (or `"unknown"` in semantic mode if corpus size is unavailable).
3. **`relevance_assessment`**: Evaluates overlap or cosine vector distance for each retrieved candidate. Emits `phase="started"`, and on success `phase="completed"` with `assessed_count`.
4. **`candidate_identification`**: Applies canonical candidate identity deduplication and bounds ranking. Emits `phase="started"`, and on success `phase="completed"` with `candidate_count`.
5. **`retrieval_evidence_recording`**: Constructs the final immutable `RetrievalResult` before downstream hand-off. Emits `phase="started"`, and ONLY after successful construction/validation emits `phase="completed"`.

If an unhandled exception occurs in any capability, `phase="failed"` is immediately emitted with diagnostic details before the exception is propagated. Observer/telemetry failures are captured without crashing core retrieval or fabricating simulated success.

#### Canonical Candidate Identity & Deterministic Deduplication
- **Identity Key Contract:** `candidate_identity_key(candidate: RetrievalAssessment) -> str` establishes the canonical, stable candidate key format:
  $$\text{key} = \langle\text{candidate.source}\rangle : \langle\text{candidate.position}\rangle : \langle\text{candidate.unit\_id}\rangle$$
- **Deterministic Deduplication (`identify_candidates`):**
  - When candidate assessments contain multiple entries for the same physical chunk or note unit, deduplication groups by canonical `candidate_identity_key`.
  - For each group, it selects the entry with the highest similarity score (or earliest position on tie).
  - The deduplicated result is deterministically sorted by score descending, position ascending, and unit ID ascending, and capped at `limit`.
- **Vector Distance Evidence:**
  - For semantic retrieval, the pipeline captures and preserves exact vector distance / similarity evidence (`evidence_distance`, `similarity_score`, `vector_metric`) without inflating confidence or inventing precision.

---

## 15. Vault-Scoped Persistent Index Synchronization (Process A) vs. Run-Scoped Temporary Retrieval Embeddings (Process B)

### 15.1 Core Architecture: Two Distinct Lifecycles

The LivingAuthenticity Environment strictly separates two independent vector lifecycles:

| Dimension | Process A: Authorized Vault Synchronization | Process B: Run-Scoped Temporary Retrieval Embeddings |
|:---|:---|:---|
| **Trigger** | Explicit researcher authorization (`/api/vault/sync/authorize`) | Researcher submits text for analysis (`/api/run`) |
| **Lifecycle** | Persistent & continuous while authorized | Ephemeral & run-scoped (`cache-<run_id>`) |
| **Scope** | One dedicated persistent index per authorized Vault | Active input chunks during candidate retrieval |
| **Storage Location** | `<vector_db_root>/vault_<sha256[:12]>` | In-memory `TemporaryEmbeddingCache` |
| **Corpus Authority** | Strictly read-only to Vault; index is derived | Evaluates candidates; never mutates persistent store |
| **Cleanup Rules** | Cleared only upon explicit user command or re-indexing | Guaranteed wiped immediately after retrieval via `finally:` |
| **Change Detection** | Incremental mtime/hash manifest diffing | N/A (single-run query embedding) |

### 15.2 One Authorized Vault → Dedicated Persistent Index Isolation

* **Physical Isolation by Construction:** Rather than filtering by row tag in a shared table, each Vault receives a dedicated, non-sensitive filesystem directory:
  $$\text{Index Directory} = \text{PathBoundary}(\text{vector\_db\_root}) \mathbin{/} \text{vault\_}\langle\text{sha256}(\text{normalized\_vault\_root})[:12]\rangle$$
* **Cross-Vault Isolation:** Switching between Vaults never reuses, pollutes, or overwrites another Vault's persistent database. Re-selecting a previously synchronized Vault safely reattaches to its dedicated store.
* **Corpus Immutability & Read-Only Guarantee:** The authoritative Obsidian Vault is opened with strict read-only semantics. Synchronization NEVER creates, edits, moves, or deletes files inside the Vault.
* **Strict Source Exclusion Boundary:** Notes eligible for corpus indexing must be genuine `.md` files residing inside the authorized Vault. Symlinks are rejected. Files located inside Staging, Audit, Vector DB, or repository workspace roots are strictly excluded by construction.

### 15.3 Explicit Operator Reconciliation & Freshness Lifecycle

In accordance with system security contracts (operator action only — no watcher and no background reindex), synchronization and reconciliation execute strictly through explicit operator action (`POST /api/vault/sync/authorize`, `POST /api/vault/sync/reconcile`, or pre-retrieval run reconciliation):
1. `unauthorized`: Default initial state. No background task runs, no indexing occurs.
2. `authorizing`: User initiated authorization; resolving boundaries, initializing store, and performing initial synchronization.
3. `sync_in_progress`: Ingesting notes, generating embeddings, writing persistent rows.
4. `fresh`: Dedicated index is completely aligned with current Vault disk state.
5. `stale` / `change_detected`: Added, modified, or removed files detected awaiting explicit reconciliation.
6. `revoked`: User explicitly revoked authorization (`/api/vault/sync/revoke`).
7. `error`: Unhandled disk or permission failure; surfaces diagnostic reason without silent fallback.

### 15.4 Pre-Retrieval Freshness Verification, Post-Restart Read-Only Snapshots & Error Taxonomy

* **Non-Mutating Freshness Check & Synchronization vs. Read-Only Authorization:** Reading/retrieving from a verified persisted snapshot after restart is strictly read-only (`sync_authorized=False`) and does not authorize Vault synchronization, Vault writes, or persistent index mutation; Vault synchronization requires separate explicit operator authorization (`VaultSyncSession` / `VaultSyncApprovalTicket`).
* **Post-Restart Snapshot Verification (`inspect_vault_index_drift`):** After restart without an active sync session, semantic retrieval in `personal_vault` mode executes read-only verification requiring all five checks to pass before retrieval runs: (1) zero filesystem drift relative to the stored manifest, (2) Core identity and integrity validation (`validate_and_load_core`), (3) manifest completeness and source-row containment, (4) exact `core_hash`, `core_vector_digest`, and record ID matching, and (5) non-stale (`fresh`) metadata status. Any detected drift or verification failure halts retrieval fail-closed.
* **Explicit Update Approval / Rejected-Sync Snapshot Fallback (`verify_snapshot_fallback_eligibility`):**
  - When an authorized sync session detects changes (added, modified, or removed files), explicit operator approval is requested (`sync_approval_required`).
  - If approved, synchronization updates the persistent index explicitly.
  - If rejected (`sync_decision="reject"`), strictly read-only Snapshot Fallback (`snapshot_stale=True`, `index_fresh=False`, `sync_decision="reject"`) is permitted **only** when drift involves ordinary notes and Core identity, manifest completeness, and persisted Core baseline integrity all verify cleanly. Any Core change, Core integrity mismatch, or manifest corruption fails closed and records an audit entry without automatic synchronization or empty-Core substitution.
* **Fail-Closed Availability & Canonical Error Taxonomy:** Orchestrated runs invoke semantic retrieval with `raise_on_integrity_error=True`, preserve specific, auditable `error_code` classifications (`core_missing`, `core_identity_unverified`, `core_provenance_mismatch`, `core_hash_mismatch`, `manifest_missing_or_incomplete`, `manifest_verification_failed`, `snapshot_stale`, `snapshot_drift_detected`, `snapshot_integrity_failure`, `index_corrupted_or_unreadable`), never classify an absent or 0-vector expected Core index as a valid empty Core (`core_missing`), and never silently fall back to lexical search. CLI `--embed` remains conservative and explicitly marked unverified (`"status": "unverified"`, `"unverified": True`), unable to certify an authoritative Core baseline on its own.
* **Audit Provenance:** All audit records persist `vault_id` alongside the temporary cache receipt, guaranteeing full forensic traceability.

---

## 16. Resilient Audit Persistence, Emergency Journaling, and Artifact Quarantine

The governance layer enforces fail-closed audit durability: a staging artifact must never exist as an untracked or unreconciled file if its corresponding audit record cannot be durably written.

```mermaid
flowchart TD
    E["Controlled Execution:<br/>Write staging artifact (<hash>.md)"] --> A["Attempt Primary Audit Write<br/>(passed/audit.jsonl)"]
    A -- "Primary Success" --> D1["Receipt: persisted=True<br/>durability='written'<br/>Artifact Preserved"]
    A -- "Primary Fails" --> EJ["Attempt Emergency Journal<br/>(errors/audit_emergency.jsonl)"]
    EJ -- "Emergency Success + fsync confirmed" --> D2["Receipt: persisted=True<br/>mode='emergency'<br/>durability='confirmed'<br/>Artifact Preserved"]
    EJ -- "Emergency Fails / fsync fails" --> Q["Quarantine Artifact<br/>quarantine_artifact(source, target)"]
    Q -- "Clean Move" --> QR["Outcome: quarantined<br/>Moved to .unreconciled/<br/>Run Rejected (quarantined)"]
    Q -- "Source Unlink Fails (POSIX link)" --> QP["Outcome: partial_cleanup_failed<br/>Both Copies Preserved<br/>Run Rejected (partial quarantine)"]
```

### 16.1 Resilient Audit Persistence & Verified Fsync Durability
- **Primary Persistence:** Primary writes target `passed/audit.jsonl` (for executed CREATE proposals) or `failed/audit.jsonl` (for rejections and safe stops). Successful primary append reports `persisted=True`, `mode="primary"`, `durability="written"`, confirming that data was written to the operating system's stream without error, but without hardware-level disk synchronization (`fsync`).
- **Emergency Journaling & History Recovery (`append_emergency`):** If primary persistence encounters an I/O error or permission failure, resilient persistence recovers the complete collected audit history for the affected run up to the point of failure into `errors/audit_emergency.jsonl` (idempotently skipping records already present), while retaining all previously persisted primary records in `passed/` or `failed/` intact.
- **Fail-Closed Receipt Validation (`validate_persistence_receipt`):** All persistence receipts are strictly validated fail-closed before execution or post-execution confirmation proceeds. `None`, empty dictionaries, non-dictionary payloads, contradictory receipts (`persisted=True` alongside `durability="failed"`), or unconfirmed states (`durability="unconfirmed"`) are strictly rejected and treated as persistence failures (`persisted=False`).
- **Verifiable Durability Semantics:** Emergency writes enforce `handle.flush()` and `os.fsync(handle.fileno())` to synchronize file content and inode metadata to the storage controller:
  - `durability="written"`: Standard buffered write for primary audit logs. Confirms that data was passed to the operating system's file stream without error, but does not execute hardware-level disk synchronization (`fsync`).
  - `durability="confirmed"`: Emergency write flushed and synchronized to the storage controller via `os.fsync(handle.fileno())` (`persisted=True`, `mode="emergency"`).
  - `durability="unconfirmed"`: Emergency write reported success but lacked verified `fsync` confirmation; treated as unpersisted (`persisted=False`).
  - `durability="failed"`: Both primary and emergency persistence failed (`persisted=False`). Durability errors are never suppressed.
  - `durability="unconfigured"`: No `AuditWriter` configured (`persisted=False`).
- **Crash Durability and Directory Synchronization Limits:** File-level `fsync` flushes file content and metadata to the storage controller, but does not provide an unconditional cross-platform guarantee against sudden power loss. On POSIX systems, directory entry durability requires an additional `fsync` on the parent directory descriptor, whereas on Windows `os.fsync` cannot be invoked on directory handles. Cross-platform persistence guarantees file content and file-attribute flush rather than full directory-entry guarantees across platform crashes.
- **Fail-Closed Observation:** When reading journals via `Launcher.journals()`, audit and staging paths are strictly validated through `PathBoundary`. If boundary construction fails or path validation fails, inspection fails closed immediately without reading or leaking unvalidated paths. Operational records are loaded across `passed/audit.jsonl`, `failed/audit.jsonl`, `errors/audit.jsonl`, and emergency journals `errors/audit_emergency.jsonl`.

### 16.2 Non-Overwriting, Path-Confined Quarantine
If an artifact has been executed and written to staging, but BOTH primary persistence and emergency journaling fail:
- **Automatic Safe Quarantine:** `ControlledExecutor.quarantine_artifact` safely moves the unpersisted artifact out of the active staging root.
- **Destination Selection Policy:**
  - If `.unreconciled/` directory exists in the staging root, the artifact is moved to `.unreconciled/<file>.md`.
  - If `.unreconciled/` directory is absent, quarantine moves the artifact to sibling `.unreconciled.<file>.md` in the staging root, strictly preserving the AST invariant that ControlledExecutor and quarantine never create unverified directories (`no-mkdir`).
- **Non-Overwriting Guarantee:** If the quarantine destination already exists, quarantine refuses to overwrite it and returns a collision error (`FileExistsError`), preserving both files intact.
- **Strict Path Confinement:** Both the source artifact and the target destination must resolve strictly within the authorized staging root. Directory traversal (`..`), absolute external paths, and symlinks escaping the staging root are rejected.
- **Atomic Operations & Partial Cleanup Reporting:**
  - On Windows, quarantine uses `os.rename` (atomic within the filesystem volume, strictly rejecting overwrite via `FileExistsError`).
  - On POSIX, quarantine uses hard-linking (`os.link`) followed by unlinking the source (`os.unlink`).
  - If destination creation succeeds but source removal fails (`os.unlink` raises `OSError`), quarantine does NOT perform an unsafe rollback. It returns `QuarantineOutcome(status="partial_cleanup_failed", success=False, source_removed=False)`.
  - Both files remain on disk for inspection, and the runner truthfully records:
    $$\text{rejection\_reason} = \text{"audit persistence failure: partial quarantine"}$$
  - When source cleanup succeeds, the runner records:
    $$\text{rejection\_reason} = \text{"audit persistence failure: artifact quarantined"}$$

---

## 17. Bilingual Audit Lifecycle Narratives and Translation Traceability

### 17.1 Canonical Lifecycle Narratives
The governance audit module (`src.living_authenticity.knowledge.governance.audit.narrative`) generates human-readable lifecycle narratives in English (`en`) and Persian (`fa`):
- Narratives faithfully describe every pipeline step: query ingestion, candidate evaluation, classification, human approval or rejection, controlled execution, emergency journaling, full quarantine, and partial quarantine.
- Persian narratives apply bidirectional Unicode isolates (`LRI`...`PDI`) around hashes, file paths, numbers, and UUIDs to prevent LTR/RTL layout distortion.

### 17.2 Narrative Translation Records & Traceability
`build_narrative_translation_record` produces structured, verifiable `TranslationRecord` objects:
- **Source Hash Parity:** Computes SHA-256 hash strictly over the canonical source narrative text.
- **Truthful Provenance on Fallback:** If a custom translation function fails, raises an exception, or returns empty text, the record falls back to deterministic template localization. The translator field is set to `"template-fallback"`, NEVER `"custom-translator"`.
- **Custom Notes Preservation:** Custom notes appended to the source narrative are retained across fallback translations.
- **Stale Detection (`is_narrative_translation_stale`):** Compares the record's `source_hash` against the current narrative's SHA-256 hash. If the source content has changed, the UI displays a `[stale]` indicator.
- **Ephemeral Presentation Layer:** On-demand translations fetched via `POST /api/translate` return `persisted: false`. Live translations are presentation-layer representations and never claim to be durable audit logs.
