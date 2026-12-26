# LivingAuthenticity Environment — Development Setup

This document describes the local development environment and the basic requirements for running the **LivingAuthenticity Environment**.

## Python

* Python 3.13+

## Node.js (Frontend)

* Node.js `^20.19.0 || ^22.12.0 || >=24.0.0` (minimum `20.19.0`, matching `frontend/package.json` `engines.node` and the Vite 7 / Vitest 4 / jsdom 28 toolchain)

## External Software

The following software should be installed before running the project:

* Git
* Visual Studio Code
* Ollama
* Obsidian
* Zotero

## Models

### Embedding Model

* BGE-M3

### Local LLM

* Meta-Llama-3.1-8B-Instruct-Q5_K_M.gguf

Models are not downloaded automatically by the project. They must already exist in the configured model directories.

---

## Project Layout

The project separates **source code** from **persistent data**.

### Source Code

The repository contains:

* Source code
* Configuration
* Documentation
* Prompts
* Tests
* Development logs

The local development environment may also contain a virtual
environment (`Venv/`), which is not part of the repository.

### Persistent Data

Persistent data is stored outside the repository and may include:

* Models
* Memory
* Databases
* Knowledge sources
* Backups

The exact location of persistent data is configured through:

```text
Config/paths.local.yaml
```

which you create from the committed template:
[Config/paths.example.yaml](Config/paths.example.yaml)

This allows the project to remain independent of a specific machine or drive layout.

---

## Installation

### Create a virtual environment

```bash
python -m venv Venv
```

### Activate the virtual environment

#### Windows

```powershell
Venv\Scripts\activate
```

### Upgrade environment packaging tools

`pip-tools` excludes core packaging utilities (`pip` and `setuptools`) from compiled `.txt` manifests as unsafe packages. Baseline environment tooling must be updated to secure versions (addressing `GHSA-xmj3-9gf7-h52w` and `PYSEC-2026-3721`):

```powershell
python -m pip install --upgrade pip "setuptools>=84.1.0"
```

### Install dependencies

```bash
pip install -r requirements.txt
```

---

## Data Structure

The persistent data environment is organized conceptually into the following areas:

```text
Models/
Memory/
Knowledge/
Database/
Backups/
```

### Models

Contains:

* Embedding models
* Local LLMs

### Memory

Contains the project's persistent memory layers, where applicable:

* conversations
* episodic
* semantic
* reflection
* identity
* goals
* values
* working

### Knowledge

Contains external and structured research knowledge, including:

* Obsidian
* Zotero
* Exports

### Database

Contains database-related data such as:

* Cache
* Embeddings
* Vector databases

---

## Configuration

Configuration files are stored in:
[Config/](Config/)

Current configuration files include:

* [`paths.example.yaml`](Config/paths.example.yaml)
* `paths.local.yaml` (not committed)
* [`models.yaml`](Config/models.yaml)
* [`llm.example.yaml`](Config/llm.example.yaml)
* `llm.local.yaml` (not committed; set `provider: "ollama"` locally)
* [`localization.example.yaml`](Config/localization.example.yaml)
* `localization.local.yaml` (not committed; per-domain en/fa overrides)

### `paths.example.yaml`

The committed configuration template. It contains only generic,
portable placeholder values and defines the contract for a valid
paths configuration. It never contains real machine-specific values.

### `paths.local.yaml`

The real, machine-specific configuration for your computer.
It is ignored by git and must never be committed or pushed.

### `models.yaml`

Committed, machine-independent model settings (for example the
active embedding model and its dimension).

### `llm.example.yaml` / `llm.local.yaml`

Copy `Config/llm.example.yaml` to gitignored `Config/llm.local.yaml`
and set `provider: "ollama"` plus your local model name. The tracked
example defaults to `provider: "disabled"`, which stops safely
instead of proceeding. Activate the venv first
(`Venv\Scripts\activate`, or `Venv\Scripts\python -m ...`).

Run either input mode:

```bash
python -m src.living_authenticity.cli --input-file "note.md"
python -m src.living_authenticity.cli --text "my text..."
```

A different cloud API shape is added as one new small module under
`src/living_authenticity/llm/` implementing `LLMProvider`, plus one
registry branch — never by editing the shared interface.

### Configuration workflow

1. Copy the template:

   ```bash
   cp Config/paths.example.yaml Config/paths.local.yaml
   ```

2. Edit `Config/paths.local.yaml` and set the real locations for
   your machine (persistent data root, model path, vector database,
   Obsidian vault, Zotero library, exports, cache, staging, and audit).

3. Set `staging.root` to the single directory that may receive
   controlled-execution artifacts. This is an explicit, config-declared
   exception: `data.root` stays guarded, and staging is still refused
   anywhere else — including arbitrary children of `data.root` and any
   subdirectory of the declared staging root. Leaving it unset
   authorizes no staging location inside guarded persistent data.

4. Set `audit.root` to the single directory that receives persistent
   audit records (append-only traceability, one JSON line per record).
   Primary persistence uses buffered stream writes (`durability="written"`).
   When primary persistence fails, resilient persistence recovers the complete
   run history into emergency journals (`errors/audit_emergency.jsonl`) with
   hardware synchronization (`durability="confirmed"` via `os.fsync`), while
   leaving previously persisted primary records intact.
   It is part of the guarded-root family: it must resolve outside the
   repository and must not overlap the vault, staging, or vector
   database roots. When configured, the audit writer may create the
   root and its category subroots (`passed/`, `failed/`, and `errors/`) if missing; it never creates anything
   outside that boundary. Leaving it unset keeps audit records in
   memory only. Optional `audit.passed` and `audit.failed` select
   independently where successful vs unsuccessful terminal records are
   stored; each must resolve inside `audit.root` (defaults:
   `<audit.root>/passed`, `<audit.root>/failed`, and `<audit.root>/errors`). Storage category
   `failed` includes intentional safety holds/rejections and is not
   synonymous with a system error (operational execution faults and cancellations are partitioned under `errors/`) — richer lifecycle outcomes remain
   on the audit record. The launcher UI exposes these directories as native OS folder picks (`POST /api/folders/pick` and `POST /api/config`)
   without requiring manual YAML editing.

5. Run the test suite (see [Testing](#testing)) to verify your configuration
   loads correctly.

Repository-internal locations — the repository root itself and the
[`Logs`](Logs/) and [`Prompts`](Prompts/) directories — are always derived automatically
from the repository root. They must not be set in
[paths.example.yaml](Config/paths.example.yaml) or `paths.local.yaml`.

If `Config/paths.local.yaml` is missing, the loader falls back to the
generic values in [`paths.example.yaml`](Config/paths.example.yaml). These values are placeholders
and should be replaced with machine-specific paths before using
persistent data.

---

## Dependency Management

The project uses **pip-tools** for Python dependency management and **npm** for the frontend application.

### Python Runtime Dependencies

* Source manifest: [requirements.in](requirements.in)
* Compiled manifest: [requirements.txt](requirements.txt)

Runtime dependencies define the exact packages required to execute the LivingAuthenticity backend and adapter.

### Python Development Dependencies

* Source dev manifest: [requirements-dev.in](requirements-dev.in)
* Compiled dev manifest: [requirements-dev.txt](requirements-dev.txt)

Development dependencies include testing tools (`pytest`, `pytest-cov`, `pytest-asyncio`), code quality tools (`ruff`), static type checking (`pyright`), and security auditing utilities (`pip-audit`, `pip-tools`).

Install development dependencies into the active virtual environment:

```powershell
pip install -r requirements-dev.txt
```

### Regenerating Python Dependencies (pip-tools)

Dependency compilation and updates are controlled development tasks. Always recompile manifests from `.in` sources using `pip-tools` rather than editing compiled `.txt` files directly:

1. Recompile runtime dependencies:

   ```powershell
   pip-compile requirements.in
   ```

2. Recompile development dependencies:

   ```powershell
   pip-compile --output-file=requirements-dev.txt requirements-dev.in
   ```

### Core Packaging Tools & Unsafe Package Policy

`pip-tools` excludes core packaging utilities (`pip` and `setuptools`) by default from compiled `.txt` manifests because upgrading the active installer or build system while pip is running can destabilize the running environment.

Baseline packaging tools are upgraded directly during environment initialization to ensure known vulnerabilities (such as `GHSA-xmj3-9gf7-h52w` and `PYSEC-2026-3721`) are resolved:

```powershell
python -m pip install --upgrade pip "setuptools>=84.1.0"
```

### Static Type Checking (Pyright)

The project uses **Pyright** as its authoritative static type checker. Pyright is managed as a reproducible Python development dependency via `pyright` in `requirements-dev.in` (which provisions `pyright`, `nodeenv`, and `typing-extensions`).

Virtual environment path resolution is configured in the repository root [pyrightconfig.json](pyrightconfig.json):

```json
{
  "venvPath": ".",
  "venv": "Venv"
}
```

Run static type checking across the entire project from the repository root:

```powershell
python -m pyright
```

### Python Security Auditing (pip-audit)

Python dependencies are audited against the PyPA Advisory Database using `pip-audit`. Both runtime and development requirement manifests must be audited:

```powershell
python -m pip_audit -r requirements.txt
python -m pip_audit -r requirements-dev.txt
```

Or audit the active virtual environment directly:

```powershell
python -m pip_audit
```

#### Note on Windows 8.3 Path Normalization in pip-audit

When auditing requirement files, `pip-audit` constructs an ephemeral temporary virtual environment. On Windows, Python 3.13's `venv` module resolves short 8.3 directory aliases (e.g. `LITTLE~1`) to the long directory path (`Little Prince`) using `os.path.realpath()`. When the requested path string differs from the canonical real path, Python emits:

```text
WARNING:venv:Actual environment location may have moved due to redirects, links or junctions.
  Requested location: "C:\Users\LITTLE~1\AppData\Local\Temp\...\Scripts\python.exe"
  Actual location: "C:\Users\Little Prince\AppData\Local\Temp\...\Scripts\python.exe"
```

This warning is purely a harmless Windows 8.3 path-string normalization artifact in temporary directories; it does not indicate environment movement, corrupt files, or audit inaccuracy.

---

### Frontend Dependencies & Security Auditing

The frontend application is structured as an independent Node.js project located in the [frontend/](frontend/) subdirectory.

* **Minimum Node.js Version**: `^20.19.0 || ^22.12.0 || >=24.0.0` (minimum `20.19.0`, declared in [frontend/package.json](frontend/package.json) `engines.node`; older Node 20 releases such as `20.12.0` are not supported by Vite 7, `@vitejs/plugin-react` 5, or `jsdom` 28).
* **Project Root vs. Frontend Subdirectory**: The repository root is **not** an npm workspace and contains no `package.json` or `package-lock.json`. Running `npm audit` or `npm install` at the repository root will fail with `ENOLOCK`.
* **Authoritative Lockfile**: [frontend/package-lock.json](frontend/package-lock.json) is the single source of truth for frontend dependencies and must be committed.

#### Frontend npm Audit Procedure

Third-party npm registry mirrors (such as `https://registry.npmmirror.com`) do not implement the bulk security advisory query endpoint (`/-/npm/v1/security/advisories/bulk`), returning `501 Not Implemented` (`[NOT_IMPLEMENTED]`).

To execute a reliable security audit of frontend dependencies, always target the `frontend/` directory and explicitly specify the official npm registry:

```powershell
npm --prefix frontend audit --registry=https://registry.npmjs.org/
```

### Security Audit Reproducibility & Dependency Pinning

When remediating security advisories (CVEs):
1. **Targeted Minimum Pins**: Pin the exact minimum safe release in `requirements.in` or `requirements-dev.in` (e.g., `msgpack==1.2.3` for `CVE-2026-114613`).
2. **Avoid Indiscriminate Upgrades**: Do not run broad upgrades (`pip-compile --upgrade` or unconstrained `npm audit fix --force`) that introduce breaking changes or untested major version bumps. Use targeted package upgrades (`pip-compile -P <package>`) and verify with regression suites.

## Testing

The project uses **pytest**. Dev-only dependencies are managed with
pip-tools separately from the runtime dependencies:

[requirements-dev.in](requirements-dev.in)
[requirements-dev.txt](requirements-dev.txt)

Install the dev dependencies:

```bash
pip install -r requirements-dev.txt
```

Run the full test suite from the repository root:

```bash
python -m pytest
```

The tests run against the real `Config/` directory for the
integration check and against synthetic temporary configurations for
everything else. No production data is read by the test suite.

Three verification states stay distinct (see also [README.md](README.md)):

1. **Synthetic test coverage** — the committed suite above; fixtures
   and temporary directories only, no production data.
2. **Real-environment readiness** — bounded, read-only checks against
   the actual local deployment (config resolution, staging isolation
   guards, local model load, read-only vector-store probe). Results
   are machine-local and never committed.
3. **An authorized real-data run** — a separately bounded operation on
   explicitly selected real data, only with explicit human
   authorization and every existing safety control. Tests and
   readiness checks never imply this state.

### Local-infrastructure tests (opt-in, never in ordinary runs)

`tests/local/` holds machine-specific checks that cannot be expressed
with synthetic values (real model load, local LLM endpoint, bounded
read-only vault read). They skip unless explicitly opted in:

```bash
set LIVINGAUTHENTICITY_RUN_LOCAL=1
python -m pytest tests/local -q
```

Each has a tracked public `.example` counterpart. The ordinary suite
never contacts a model service and never reads the vault.

---

## Bounded Local Integration (optional)

The bounded local-integration runner composes the existing pipeline and
governance contracts over **explicitly supplied** paths. It performs no
discovery of its own: there are no defaults for source, staging, corpus,
Core, or vector-store roots.

Token-overlap retrieval (no local infrastructure required):

```bash
python -m src.living_authenticity.cli \
  --source-root <existing directory of .md/.txt inputs> \
  --staging-root <existing isolated directory> \
  --max-files 1
```

Real local embedding and vector retrieval:

```bash
python -m src.living_authenticity.cli \
  --source-root <existing directory of .md/.txt inputs> \
  --staging-root <existing isolated directory> \
  --max-files 2 \
  --corpus-root <existing directory of known notes> \
  --core-root <existing directory of approved Core references> \
  --embed \
  --vector-db <existing empty directory for the isolated database>
```

Notes:

* `--max-files` defaults to `1` and bounds source, corpus, and Core files
  alike; each additional file is an explicit operator decision.
* Every extracted knowledge unit is evaluated through the 3-layer
  multiplicative confidence formula ($C_{\text{final}} = E_{\text{base}} \times P_{\text{conflict}} \times D_{\text{uncert}} \in [0.00, 1.00]$)
  and the 4-Gate Algorithmic Knowledge Filter (which routes any substantive
  conflict with the active `Core` note or existing candidate notes safely to
  `NEEDS_REVIEW` with latent evolution tags `LATENT_CONFLICT_CORE`,
  `LATENT_CONFLICT_CANDIDATE` / `CONTRADICTION`, `LATENT_UPDATE`, or
  `LATENT_MERGE`), and is then governed independently through the unified
  **`STAGE 12 [MERGED 12 & 13]: HUMAN REVIEW & EXPLICIT APPROVAL`** boundary:
  the complete proposal, evidence, and uncertainties are displayed for all
  actions (`CREATE`, `NEEDS_REVIEW`, `DO_NOT_IMPORT`), followed by explicit
  human acknowledgment (for non-CREATE) or explicit approval / hash-rebinding
  proposal edit ($H_0 \to H_1$) (default No for `CREATE`), fresh 7-check
  revalidation (`STAGE 13`, including single-target / no-duplicate output
  verification), controlled execution (`STAGE 14`), continuous audit record
  (`STAGE 15`), and final output assembly (`STAGE 16`).
* `--embed` uses the configured local embedding model
  (`Config/models.yaml` + `Config/paths.local.yaml`) and an isolated
  LanceDB vector database. `--vector-db` is required with `--embed`, must
  resolve outside the repository, and is refused when it resolves to the
  configured production vector database. Active query chunks are embedded
  into a run-scoped `TemporaryEmbeddingCache` that stays in memory only for
  that run and is wiped immediately afterward.
* The corpus is indexed into that isolated database as retrieval context.
  A vector store is a retrieval index, never an authoritative knowledge
  store, and a vector result is evidence only — never identity,
  confidence, or authorization.
* Indexing is refused when the isolated database is not empty. Storing
  the same corpus twice would accumulate duplicate rows and change the
  retrieval evidence while the inputs stayed identical, so the operator
  either reuses the existing index (omit `--corpus-root`), uses the
  human-authorized Vault reconciliation contract (which adds new note
  embeddings, replaces modified note embeddings, and removes deleted note
  embeddings), or supplies a fresh empty `--vector-db` directory.
* The staging root is validated before anything is read: explicit,
  existing, real directory, not a symlink, outside the repository. Inside
  persistent-data roots it is accepted only when it resolves identically
  to the single config-declared `staging.root`; every other
  persistent-data location, and every other child of `data.root`, remains
  rejected.
* The `Core` class holds a single active reference note representing the
  central research thesis of the repository (carrying dynamic retrieval
  priority boosting, while superseded Core versions move to `99 Archive`).
  Under Cold Start Governance, a missing, empty, unreadable, malformed, or
  otherwise invalid Core is strictly an operational and infrastructure
  failure, not an empty Core and not a normal knowledge-analysis outcome.
  The system fails closed: it never produces a normal proposal or downgrades
  the failure to `NEEDS_REVIEW`. Instead, it halts immediately as an
  operational `ERROR`, writes durable audit records under the established
  `errors/` partition, and requires correcting the underlying Core note
  followed by fresh validation/retry through the recovery path.
* This is not a vault migration and not an authoritative write. `CREATE`
  means creation into the isolated staging area only.

A synthetic walkthrough lives in
[examples/bounded_local_integration/](examples/bounded_local_integration/README.md).

### Additional input and vault flags

Besides `--source-root`, the CLI also accepts:

* `--input-file <path>` — process a single existing file instead of
  scanning a directory.
* `--text "<text>"` — process a single piece of text supplied directly
  on the command line, with no file read. Exactly one of
  `--input-file`, `--text`, or `--source-root` must be given.
* `--vault-context` — include a small number of bounded, read-only
  excerpts from the configured Vault directly in the LLM prompt
  (informational context, not retrieval evidence).
* `--vault-retrieval` — include the configured Vault as part of the
  retrieval corpus (token-overlap by default; semantic when combined
  with `--embed` and an isolated `--vector-db`). The Vault is always
  read-only: nothing in this path ever writes to it.
* `--verbose` — print the full inspectable intermediate result for
  every candidate (retrieval, comparison, relation, core, classification,
  proposal, confidence, filter, LLM synthesis), not just the summary line.

### Personal Vault vs. Examples mode (Vault Mode vs. Test Mode)

The project distinguishes two operating modes (`knowledge/modes.py`):
Example files and designated test-specific files belong strictly to
**TEST MODE** (`examples`), which uses only the synthetic material under
`examples/` and fails closed rather than ever resolving a configured personal
Vault. **VAULT MODE** (`personal_vault`) means the user selects folders
through the frontend and the application is intended to process the user's
own data from those selected folders. While the current implementation provides
root directory configuration and fail-closed path validation, end-to-end
processing of arbitrary user vaults remains an ongoing integration goal.
The active mode is recorded on every audit record produced during that run.

---

## Running the Application (interim browser launcher)

The delivery method for the current stage is a local loopback launcher
that serves the React/TypeScript presentation layer in the system
browser. A dedicated application window is a separate future packaging
decision.

### 1. Build the frontend (once, and after frontend changes)

```bash
cd frontend
npm install
npm run build
```

### 2. Start the launcher

```bash
python -m src.living_authenticity.adapter
```

The launcher binds `127.0.0.1` only, mints a fresh in-memory launch
token per start (never persisted, never placed in URLs or logs), and
opens the system browser. If `frontend/dist` is missing, a placeholder
page explains that the frontend must be built first.

Transport surface (JSON + SSE, token header on every non-health route):
- `GET /api/health`: Discovery and instance check.
- `GET /api/state`: Snapshot configuration, folder validity, active models, Knowledge Language settings (`app`, `staging`, `audit`), and paused runs.
- `GET /api/journals`: 1:1 paired recent audits and staging records (including `passed/`, `failed/`, `errors/audit.jsonl`, and emergency recovery journals `errors/audit_emergency.jsonl`, with quarantine reporting for unreconciled staging artifacts).
- `GET /api/events`: SSE stream for live DeepThink-style `Current Audit` analytical traces (`Continuous Cognitive Audit Hook`) and sanitized operational run events across the 16 unified stages (`STAGE 1: INPUT` to `STAGE 16: OUTPUT`)—including the 5 `Input` validation/provenance checks ($\ge 50$-letter threshold `DEFAULT_MIN_LETTERS = 50`), the 8 discrete `Ingestion` sub-stages (`reader_selection`, `reading`, `cleaning`, `normalization`, `parsing`, `metadata_extraction`, `chunking`, `extraction`), the discrete `Retrieval` operations (`query_preparation`, strategy/method health check, `candidate_retrieval`, `relevance_assessment`, `candidate_identification`, `retrieval_evidence_recording` across `started`, `completed`, and `failed` phases), 3-layer multiplicative confidence scores ($C_{\text{final}} = E_{\text{base}} \times P_{\text{conflict}} \times D_{\text{uncert}} \in [0.00, 1.00]$), 4-Gate Knowledge Filter signals, and synchronized wait/resume during `STAGE 12: HUMAN REVIEW & EXPLICIT APPROVAL`.
- `GET /api/vault/sync/status`: Inspect current Vault vector index authorization and freshness state (`unauthorized`, `fresh`, `stale`, `revoked`).
- `POST /api/config`: Persist paths, LLM settings, and per-domain localization (`app`, `staging`, `audit`) to `Config/*.local.yaml`.
- `POST /api/folders/pick`: Open native OS folder dialog server-side with guard validation.
- `POST /api/folders/reveal`: Safe file listing of configured directories.
- `POST /api/vault/index`: Execute initial vault vector baseline indexing via BGE-M3 and LanceDB.
- `POST /api/vault/sync/authorize`: Authorize persistent vector index synchronization for configured Obsidian Vault.
- `POST /api/vault/sync/reconcile`: Perform 3-way Vault reconciliation (indexing added notes, replacing modified note embeddings, and deleting removed note embeddings in the dedicated store).
- `POST /api/vault/sync/decide`: Record explicit human operator approval or rejection when pre-retrieval Vault changes are detected (`sync_approval_required`).
- `POST /api/vault/sync/revoke`: Revoke authorization for Vault indexing.
- `POST /api/run`: Submit interactive chat input (`chat_input` text $\ge 50$ letters in current scope, with extensible foundation for future file/media formats) for processing through the full 16-stage unified backend pipeline (`STAGE 1: INPUT` → `STAGE 2: INGESTION` → `STAGE 3: RETRIEVAL` → `STAGE 4: COMPARISON` → `STAGE 5: RELATION ANALYSIS` → `STAGE 6: CORE ANALYSIS` → `STAGE 7: CLASSIFICATION` → `STAGE 8: PROPOSAL TYPE` → `STAGE 9: CONFIDENCE` → `STAGE 10: KNOWLEDGE FILTER` → `STAGE 11: LLM SYNTHESIS` → `STAGE 12: HUMAN REVIEW & EXPLICIT APPROVAL` → `STAGE 13: REVALIDATION` → `STAGE 14: CONTROLLED EXECUTION` → `STAGE 15: AUDIT` → `STAGE 16: OUTPUT`).
- `POST /api/cancel`: Request cooperative cancellation of an active in-flight run at the next safe boundary.
- `POST /api/approve`: Submit explicit human approval or rejection for `CREATE` proposals bound to `proposal_hash` and `query_unit_id`.
- `POST /api/proposal/edit`: Server-side authoritative edit of pending `CREATE` proposal with SHA-256 hash recomputation ($H_0 \to H_1$, superseding prior hash without file corruption).
- `POST /api/run/accept`: Human acknowledgment for non-CREATE proposals (`NEEDS_REVIEW`, `DO_NOT_IMPORT`) bound to `run_id` and `proposal_hash`.
- `POST /api/run/fix`: Error recovery / paused run resumption with corrected input/parameters.
- `POST /api/run/stop`: Cleanly terminate a paused or safe-stopped run.
- `POST /api/translate`: Live on-demand bilingual translation (English ↔ Persian) across `Audit`, `Staging`, and proposal views, returning a structured `TranslationRecord` (`persisted: false`, with `source_hash` staleness detection).
- `POST /api/consent`: Record explicit per-call user consent for cloud provider interactions.

Without a launcher token (for example plain `npm run dev`), the UI stays in fixture/demo mode and performs no backend calls. Run the launcher with:

```bash
python -m src.living_authenticity.adapter
```

---

## Private Project Documents

Some project documents are intentionally kept local and are not committed to the public repository.

They are stored under:

```text
.project/
```

This directory may contain:

* `.project/Project-Vision.md`
* `.project/Current-Summer-Scope.md`

The `.project/` directory is excluded through `.gitignore`.

---

## Coding Agent Access

Coding agents (Cursor, Codex, Claude Code, and others) must not access the production persistent-data tree by default.

The canonical contract is:
[Coding-Agent-Access.md](Coding-Agent-Access.md)

The development workspace should open only the source-code repository, not the persistent data root.

---

## Development Notes

* Source code and persistent data should remain physically separable.
* Persistent data should not be committed to the public repository.
* Local model files should not be committed to the repository.
* Project-specific paths should be configured through
  `Config/paths.local.yaml`, created from
  [`Config/paths.example.yaml`](Config/paths.example.yaml).
* AI models are not downloaded automatically.
* Ollama is used for local LLM inference where configured.
* Obsidian and Zotero serve as external knowledge sources.
* The development environment should remain portable across machines.
* Provider- and model-specific configuration should remain separate from the core Knowledge Management logic.
