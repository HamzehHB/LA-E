"""Application core for the loopback launcher (no HTTP layer here).

Owns: run orchestration over the existing ``run_bounded_integration``
contract, the machine-readable approval seam, the per-call cloud privacy
consent gate, journal correlation, and the in-memory event log.

Performs no direct filesystem writes: staging artifacts are produced only
by the existing ``ControlledExecutor`` and audit records only by the
existing ``AuditWriter``, inside the runner.
"""
import copy
import hashlib
import json
import logging
import os
import secrets
import sys
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ContextManager, NoReturn

if TYPE_CHECKING:
    from src.living_authenticity.knowledge.analysis.retrieval.lancedb_retriever import (
        VectorEmbeddingService,
    )

from .events import RUN_SCOPED_EVENT_KINDS

logger = logging.getLogger(__name__)
_UNSET_SYNC_SESSION = object()
_UNSET = object()

APP_NAME = "living-authenticity"
VERSION = "0.1.0"

TOKEN_HEADER = "X-LAE-Token"

# Bounded request/decision limits.
MAX_TEXT_BYTES = 1_000_000
MAX_BODY_BYTES = 1_000_000
APPROVAL_TIMEOUT_SECONDS = 900
CONSENT_TIMEOUT_SECONDS = 300
MAX_JOURNAL_ENTRIES = 10

SOURCE_MODES = ("personal_vault", "examples")
APPROVE_DECISIONS = ("approve", "reject")
# Allowed UI/content language values (app/staging/audit). Validated at the
# run boundary; anything else is rejected rather than silently ignored.
LANGUAGE_MODES = ("en", "fa")

# Event kinds that describe exactly one processing run. The sink stamps
# these with the active run_id when the emitter did not set one, so the
# frontend can attribute every event to the run the user submitted.
# Events that already carry a run_id are never rewritten.
_RUN_SCOPED_EVENT_KINDS = RUN_SCOPED_EVENT_KINDS


class AdapterError(Exception):
    """Typed, bounded launcher error (never a raw stack trace)."""

    def __init__(self, kind: str, message: str, error_code: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.error_code = str(error_code or "")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApprovalState(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    ACKNOWLEDGED = "acknowledged"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    RECONCILING = "reconciling"
    TERMINAL = "terminal"


class _Pending:
    """One pending human decision (approval or consent), run-bound."""

    def __init__(self, run_id: str, key: str, payload: dict,
                 proposal=None, note=None, confidence=None) -> None:
        self.run_id = run_id
        self.key = key
        self.payload = dict(payload)
        # Authoritative objects backing this decision, stashed so a
        # server-side edit can rebuild the exact proposal/note without
        # trusting any client-supplied content or hash.
        self.proposal = proposal
        self.note = note
        self.confidence = confidence
        self.state = ApprovalState.PENDING
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._wait_entered = threading.Event()
        self._result = None

    def resolve(self, value) -> bool:
        with self._lock:
            if self.state != ApprovalState.PENDING:
                return False
            val_str = str(value).lower()
            if val_str == "approve":
                self.state = ApprovalState.APPROVED
                self._result = "approve"
            elif val_str == "reject":
                self.state = ApprovalState.REJECTED
                self._result = "reject"
            elif val_str == "acknowledge":
                self.state = ApprovalState.ACKNOWLEDGED
                self._result = "acknowledge"
            elif val_str == "cancelled":
                self.state = ApprovalState.CANCELLED
                self._result = "cancelled"
            else:
                self._result = value
            self._event.set()
            return True

    def wait(self, timeout: float):
        self._wait_entered.set()
        if not self._event.wait(timeout):
            with self._lock:
                if self.state == ApprovalState.PENDING:
                    self.state = ApprovalState.TIMED_OUT
                    self._result = "timeout"
                    self._event.set()
        return self._result


def _snapshot_paused_run(paused: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a detached copy of a JSON-safe paused_run dict (never locks/handles)."""
    if not isinstance(paused, dict):
        return None
    return copy.deepcopy(paused)


def _extract_safe_core_error_details(exc: BaseException) -> dict[str, Any] | None:
    """Return a sanitized, privacy-safe structured Core error payload if present."""
    raw = getattr(exc, "details", None)
    if not isinstance(raw, dict):
        return None
    raw_file = raw.get("file", "")
    raw_issues = raw.get("issues", ())
    if not raw_file and not raw_issues:
        return None
    from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text

    safe_file = sanitize_diagnostic_text(str(raw_file), max_length=120) if raw_file else ""
    safe_issues: list[dict[str, Any]] = []
    if isinstance(raw_issues, (list, tuple)):
        for item in raw_issues:
            if not isinstance(item, dict):
                continue
            code = sanitize_diagnostic_text(str(item.get("code", "")), max_length=64)
            if not code:
                continue
            entry: dict[str, Any] = {"code": code}
            for str_key in ("actual", "folder"):
                val = item.get(str_key)
                if isinstance(val, str) and val:
                    entry[str_key] = sanitize_diagnostic_text(val, max_length=80)
            for list_key in ("files", "entries"):
                vals = item.get(list_key)
                if isinstance(vals, (list, tuple)) and vals:
                    entry[list_key] = [
                        sanitize_diagnostic_text(str(v), max_length=80)
                        for v in vals
                        if str(v).strip()
                    ]
            safe_issues.append(entry)
    req_hdr = raw.get("required_header", "")
    safe_hdr = (
        "---\ncanonical_type: Core\n---"
        if req_hdr == "---\ncanonical_type: Core\n---"
        else ""
    )
    return {
        "file": safe_file,
        "issues": safe_issues,
        "required_header": safe_hdr,
    }


class _PendingSyncApproval:
    """One pending human Vault sync approval decision, run-bound."""

    def __init__(self, run_id: str, vault_id: str, vault_root: str,
                 diff: dict, manifest: dict | None = None, approval_id: str = "") -> None:
        self.approval_id = str(approval_id).strip() if approval_id else ""
        self.run_id = run_id
        self.vault_id = vault_id
        self.vault_root = vault_root
        self.diff = diff
        self.manifest = manifest or {}
        self.created_at = _utcnow()
        self.state = ApprovalState.PENDING
        self.ticket = None
        self._lock = threading.Lock()
        self._event = threading.Event()

    def resolve(self, decision: str, ticket=None) -> bool:
        """Atomically transition state from PENDING. Returns True if first transition."""
        with self._lock:
            if self.state != ApprovalState.PENDING:
                return False
            if decision == "approve":
                if ticket is None:
                    return False
                if not self.approval_id:
                    return False
                if not getattr(ticket, "is_valid", lambda: False)():
                    return False
                if not hasattr(ticket, "approval_id") or getattr(ticket, "approval_id") != self.approval_id:
                    return False
                if not hasattr(ticket, "run_id") or getattr(ticket, "run_id") != self.run_id:
                    return False
                if not hasattr(ticket, "vault_id") or getattr(ticket, "vault_id") != self.vault_id:
                    return False
                if not hasattr(ticket, "decision") or getattr(ticket, "decision") != "approve":
                    return False
                self.state = ApprovalState.APPROVED
                self.ticket = ticket
            elif decision == "reject":
                self.state = ApprovalState.REJECTED
                self.ticket = None
            elif decision == "cancelled":
                self.state = ApprovalState.CANCELLED
                self.ticket = None
            else:
                return False
            self._event.set()
            return True

    def transition_to_reconciling(self) -> bool:
        """Transition from APPROVED to RECONCILING before executing reconcile."""
        with self._lock:
            if self.state != ApprovalState.APPROVED:
                return False
            self.state = ApprovalState.RECONCILING
            return True

    def retire(self) -> None:
        """Mark as terminal and unblock any waiters."""
        with self._lock:
            self.state = ApprovalState.TERMINAL
            self._event.set()

    def wait(self, timeout: float = 0.5) -> bool:
        return self._event.wait(timeout)


class _PublishingGate:
    """Approval gate wrapper that publishes the exact pending request.

    Wraps the existing ``ExplicitApprovalGate`` semantics unchanged: one
    build, one display, one read (the injected reader), one decision.
    The only addition is registering the request with the launcher so the
    UI can answer the exact ``proposal_hash``/``query_unit_id`` pair.
    """

    _is_publishing_gate: bool = True

    def __init__(self, launcher, strategy: str = "explicit_ui") -> None:
        from src.living_authenticity.knowledge.governance.approval.explicit_gate import (
            ExplicitApprovalGate,
        )

        self._inner = ExplicitApprovalGate(strategy)
        self._launcher = launcher
        self._strategy = strategy
        self.last_active_proposal = None
        self.last_active_note = None

    @property
    def name(self) -> str:
        return self._strategy

    def build_request(self, query, proposal=None, confidence=None, note=None):
        self.last_active_proposal = proposal
        self.last_active_note = note
        return self._inner.build_request(query, proposal, confidence, note)

    def display(self, request):
        return self._inner.display(request)

    def decide(self, request, raw_input, timestamp: str = ""):
        return self._inner.decide(request, raw_input, timestamp)

    def request_approval(self, query, proposal=None, confidence=None,
                         reader=None, note=None):
        # Cooperative edit loop: the human may edit the proposal while the
        # decision is pending. Each edit rebuilds the authoritative request
        # from the server-side edited proposal (new content hash) and
        # re-displays it, so any prior approval of the old content can never
        # authorize the edited version. The loop ends on a real decision.
        while True:
            request = self._inner.build_request(
                query, proposal, confidence, note)
            req_act = (getattr(request, "proposal_action", "") or "").strip().upper()
            prop_act = (getattr(proposal, "action", "") or "").strip().upper()
            if req_act and prop_act and req_act != prop_act:
                raise AdapterError(
                    "validation_error",
                    f"Action mismatch: approval request declared '{req_act}' but proposal specifies '{prop_act}'"
                )
            self._launcher.register_approval(
                request, note, proposal=proposal, confidence=confidence)
            text = self._inner.display(request)
            raw = ""
            if reader is not None:
                if not callable(reader):
                    raise TypeError("reader must be callable")
                try:
                    raw = reader()
                except EOFError:
                    raw = "eof"
                except Exception as exc:
                    raw = f"reader_error:{type(exc).__name__}"
            if raw in ("cancel", "cancelled") or (bool(self._launcher._active_run_id) and self._launcher._active_run_id in self._launcher._cancel_flags):
                outcome = self._inner.decide(request, "cancel")
                self.last_active_proposal = proposal
                self.last_active_note = note
                return (request, text, outcome)
            # A pending edit supersedes this request: adopt the edited
            # proposal/note and loop to re-request approval of the new hash.
            edited = self._launcher.consume_pending_edit(
                request.proposal_hash)
            if edited is not None:
                proposal = edited.proposal
                note = edited.note
                continue
            outcome = self._inner.decide(request, raw)
            self.last_active_proposal = proposal
            self.last_active_note = note
            return (request, text, outcome)



class Launcher:
    """Backend application core behind the loopback HTTP transport.

    Injected seams (all optional, for tests): ``synthesis_factory``,
    ``pipeline_factory``, ``picker``, ``paths``/``llm_config``.
    """

    def __init__(self, paths=None, llm_config=None, web_root=None,
                 synthesis_factory=None, pipeline_factory=None,
                 picker=None, open_browser: bool = True,
                 on_ready=None, is_test_mode: bool = False,
                 test_authorizer_factory=None) -> None:
        # Per-launch, memory-only credentials (never logged/persisted).
        self.token = secrets.token_urlsafe(32)
        self.instance_id = f"inst-{uuid.uuid4().hex[:12]}"
        # Per-instance in-process capability token minted exclusively on
        # successful completion of _run_path_boundary_safety_checks().
        # Guards against accidental internal misuse / orchestration drift;
        # NOT a cryptographic boundary against hostile in-process Python code.
        self._safety_check_token = object()
        # Run-scoped cancellation flags (memory only). A run_id present in
        # this set means the user requested cancellation; the run observes
        # it at the next safe boundary and must not execute afterwards.
        self._cancel_flags: set = set()
        # Server-side proposal edits awaiting adoption by the approval loop,
        # keyed by the superseded proposal hash. Memory only; consumed once.
        self._pending_edits: dict = {}
        self._paths = paths
        self._explicit_paths_provided = paths is not None
        self._llm_config = llm_config
        self._web_root = web_root
        self._synthesis_factory = synthesis_factory
        self._pipeline_factory = pipeline_factory
        self._picker = picker
        self._open_browser = open_browser
        self._on_ready = on_ready
        self._is_test_mode = bool(is_test_mode)
        if test_authorizer_factory is not None and not callable(test_authorizer_factory):
            raise TypeError("test_authorizer_factory must be callable or None")
        self._test_authorizer_factory = test_authorizer_factory
        # UI-validated session destinations (memory only, never persisted
        # to configuration files). Set only by pick_folder() after the
        # existing backend validation accepts the selected path; consumed
        # by _execute_run()/journals() with revalidation on every use.
        self._session_destinations: dict = {}
        self._lock = threading.RLock()
        self._active_run_id = ""
        self._active_source_mode = "examples"
        self._active_retrieval_mode = "lexical"
        self._app_language = "en"
        self._staging_language = "en"
        self._audit_language = "en"
        self._live_metadata_note: tuple[str, Any] | None = None
        self._live_metadata_staging_language: str = "en"
        self._live_chunk_preview: tuple[str, tuple[Any, ...], str] | None = None
        self._paused_run: dict[str, Any] | None = None
        self._pending_approval = None
        self._pending_consent = None
        self._pending_vault_sync: _PendingSyncApproval | None = None
        self._vault_sync_run_info: dict[str, dict] = {}
        self._reports = {}
        from .events import RunEventLog

        self._vault_sync_session_instance: Any = _UNSET_SYNC_SESSION
        self._reconcile_lock = threading.Lock()
        self._embedder: "VectorEmbeddingService | None" = None
        self._embedder_model_path: str = ""
        self._reindex_in_progress: bool = False
        from src.living_authenticity.llm.ollama_runtime import OllamaRuntimeManager
        self._ollama_runtime = OllamaRuntimeManager()
        self.events = RunEventLog()
        self._bootstrap_from_paths()

    def _sync_session_observer(self, payload: Any) -> None:
        if isinstance(payload, dict) and payload.get("kind") == "sync_approval_required":
            return
        self._sink(payload)

    @property
    def _vault_sync_session(self) -> Any:
        if self._vault_sync_session_instance is _UNSET_SYNC_SESSION:
            from src.living_authenticity.knowledge.vault.sync import VaultSyncSession
            self._vault_sync_session_instance = VaultSyncSession(stage_observer=self._sync_session_observer)
        return self._vault_sync_session_instance

    @_vault_sync_session.setter
    def _vault_sync_session(self, value: Any) -> None:
        self._vault_sync_session_instance = value

    def _configured_paths_source(self) -> dict:
        """Return only user-configured paths (local YAML or explicit test paths).

        When ``paths`` was not explicitly injected, reads ONLY
        ``Config/paths.local.yaml`` without merging ``paths.example.yaml``.
        An absent key means unconfigured — no placeholder string matching.
        """
        if self._explicit_paths_provided:
            return self._paths if isinstance(self._paths, dict) else {}
        try:
            from Config.settings import load_paths_local_raw

            raw = load_paths_local_raw()
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _cfg_str(source: dict, section: str, key: str) -> str:
        if not isinstance(source, dict):
            return ""
        sub = source.get(section)
        if not isinstance(sub, dict):
            return ""
        val = sub.get(key)
        return val.strip() if isinstance(val, str) else ""

    def _configured_path_for(self, purpose: str, source: dict | None = None) -> str:
        """Return session destination or user-configured path for ``purpose``."""
        sess = self.session_destination(purpose)
        if sess:
            return sess
        cfg = source if isinstance(source, dict) else self._configured_paths_source()
        if purpose == "vault":
            return self._cfg_str(cfg, "obsidian", "vault") or self._cfg_str(cfg, "vault", "root")
        if purpose == "staging":
            return self._cfg_str(cfg, "staging", "root")
        if purpose == "audit":
            return self._cfg_str(cfg, "audit", "root")
        if purpose == "vector_db":
            return self._cfg_str(cfg, "vector_db", "lancedb") or self._cfg_str(cfg, "vector_db", "root")
        if purpose == "embedding_model":
            return self._cfg_str(cfg, "models", "bge_m3")
        if purpose == "local_llm":
            return self._cfg_str(cfg, "models", "local_llm")
        return ""

    def _bootstrap_from_paths(self) -> None:
        """Initialize session destinations from valid user-configured paths."""
        local_cfg = self._configured_paths_source()
        if not isinstance(local_cfg, dict):
            return
        from src.living_authenticity.security.path_boundary import (
            find_symlink_component,
        )
        vault = self._cfg_str(local_cfg, "obsidian", "vault") or self._cfg_str(local_cfg, "vault", "root")
        if vault:
            # Stay in personal_vault mode even if the configured folder was
            # deleted or became invalid — never fall back silently to examples.
            self._active_source_mode = "personal_vault"
            candidate = Path(vault)
            if find_symlink_component(candidate) is None and candidate.is_dir():
                self._session_destinations["vault"] = str(candidate)
        for purpose, path_str in (
            ("staging", self._cfg_str(local_cfg, "staging", "root")),
            ("audit", self._cfg_str(local_cfg, "audit", "root")),
            (
                "vector_db",
                self._cfg_str(local_cfg, "vector_db", "lancedb")
                or self._cfg_str(local_cfg, "vector_db", "root"),
            ),
            ("embedding_model", self._cfg_str(local_cfg, "models", "bge_m3")),
            ("local_llm", self._cfg_str(local_cfg, "models", "local_llm")),
        ):
            if not path_str:
                continue
            candidate = Path(path_str)
            exists_ok = candidate.exists() if purpose == "embedding_model" else candidate.is_dir()
            if find_symlink_component(candidate) is None and exists_ok:
                self._session_destinations[purpose] = str(candidate)
        try:
            from Config.settings import load_languages
            langs = load_languages()
            lang_sec = langs.get("language", {})
            if isinstance(lang_sec, dict):
                if lang_sec.get("app") in LANGUAGE_MODES:
                    self._app_language = lang_sec["app"]
                if lang_sec.get("staging") in LANGUAGE_MODES:
                    self._staging_language = lang_sec["staging"]
                if lang_sec.get("audit") in LANGUAGE_MODES:
                    self._audit_language = lang_sec["audit"]
        except Exception:
            pass

    # ---- token / auth -------------------------------------------------

    def check_token(self, candidate) -> bool:
        if not isinstance(candidate, str):
            return False
        return secrets.compare_digest(candidate, self.token)

    # ---- configuration -------------------------------------------------

    def paths(self):
        if self._paths is None:
            from Config.settings import load_paths

            self._paths = load_paths()
        return self._paths

    def llm_config(self):
        if self._llm_config is None:
            from Config.settings import load_llm

            self._llm_config = load_llm()
        return self._llm_config

    # ---- events --------------------------------------------------------

    def _sink(self, payload) -> None:
        if not isinstance(payload, dict):
            return
        event = dict(payload)
        # Attribute run-scoped events to the active run when the emitter
        # left run_id empty (e.g. pipeline-internal stage events). Events
        # already carrying an identity are never rewritten, and unknown or
        # future kinds are never attributed to a run they may not belong to.
        if (not event.get("run_id")
                and event.get("kind") in _RUN_SCOPED_EVENT_KINDS
                and isinstance(self._active_run_id, str)
                and self._active_run_id.strip()):
            event["run_id"] = self._active_run_id.strip()
        if not event.get("timestamp"):
            event["timestamp"] = _utcnow()

        self.events.append(event)

    # ---- approval seam -------------------------------------------------

    def register_approval(self, request, note=None, proposal=None,
                          confidence=None) -> None:
        """Publish one pending approval bound to the exact request."""
        body = ""
        if note is not None:
            body = getattr(note, "markdown", "") or ""
        evidence_list = list(getattr(proposal, "evidence", ())) if proposal else []
        provenance_list = list(getattr(proposal, "provenance", ())) if proposal else []
        if not provenance_list:
            src = getattr(request, "query_source", "") or ""
            if src:
                provenance_list = [src]
        uncertainties_list = list(getattr(proposal, "uncertainties", ())) if proposal else []
        req_action = (getattr(request, "proposal_action", "") or "").strip().upper()
        prop_action = (getattr(proposal, "action", "") or "").strip().upper()
        if req_action and prop_action and req_action != prop_action:
            raise AdapterError(
                "validation_error",
                f"Action mismatch: approval request declared '{req_action}' but proposal specifies '{prop_action}'"
            )
        action = req_action or prop_action
        payload = {
            "kind": "human_review_required",
            "stage": "human_review",
            "message": "explicit decision requested",
            "proposal_hash": getattr(request, "proposal_hash", ""),
            "query_unit_id": getattr(request, "query_unit_id", ""),
            "proposal_action": action,
            "title": getattr(request, "title", "") or getattr(proposal, "title", ""),
            "body": body,
            "confidence_level": getattr(request, "confidence_level", ""),
            "confidence_score": getattr(request, "confidence_score", 0.0),
            "confidence_score_band": getattr(confidence, "score_band", ""),
            # Obsidian knowledge class (Observation/Core/Concept), distinct
            # from the proposal action. Already computed by classification;
            # exposed read-only for the UI's CLASS field. Not authorization.
            "classification_type": getattr(proposal, "classification_type", ""),
            "destination": getattr(request, "destination", "") or getattr(proposal, "destination", ""),
            "reason": getattr(request, "reason", "") or getattr(proposal, "reason", ""),
            "evidence": evidence_list,
            "provenance": provenance_list,
            "uncertainties": uncertainties_list,
            "is_executable": (action == "CREATE"),
        }
        with self._lock:
            key = getattr(request, "proposal_hash", "")
            if not key:
                raise AdapterError("backend_error",
                                   "approval request missing proposal hash")
            pending = _Pending(self._active_run_id, key, payload,
                               proposal=proposal, note=note,
                               confidence=confidence)
            if bool(self._active_run_id) and self._active_run_id in self._cancel_flags:
                pending.resolve("cancelled")
            self._pending_approval = pending
        self._sink(payload)

    def _approval_reader(self) -> str:
        """Blocking reader handed to the gate; timeout rejects (fail closed)."""
        with self._lock:
            pending = self._pending_approval
            if pending is not None and bool(self._active_run_id) and self._active_run_id in self._cancel_flags:
                pending.resolve("cancelled")
        if pending is None:
            return ""
        decision = pending.wait(APPROVAL_TIMEOUT_SECONDS)
        with self._lock:
            self._pending_approval = None
            cancelled = (
                getattr(pending, "state", None) == ApprovalState.CANCELLED
                or decision == "cancelled"
                or (bool(self._active_run_id) and self._active_run_id in self._cancel_flags)
            )
            timed_out = (
                getattr(pending, "state", None) == ApprovalState.TIMED_OUT
                or decision == "timeout"
            )
        if cancelled:
            return "cancel"
        if timed_out:
            return "timeout"
        if decision == "acknowledge":
            return "acknowledge"
        if decision in ("approve", "reject"):
            return "y" if decision == "approve" else "n"
        return ""

    def approve(self, proposal_hash, query_unit_id, decision, run_id: str = "",
                proposal_action: str = ""):
        """Answer the single pending approval exactly and only once."""
        if decision not in APPROVE_DECISIONS:
            raise AdapterError("validation_error",
                               "decision must be approve or reject")
        if not isinstance(run_id, str) or not run_id.strip():
            raise AdapterError("validation_error",
                               "run_id is required and cannot be empty")
        clean_run_id = run_id.strip()
        with self._lock:
            if clean_run_id in self._cancel_flags or (bool(self._active_run_id) and self._active_run_id in self._cancel_flags):
                raise AdapterError("conflict", "run has been cancelled")
            if clean_run_id in self._reports:
                raise AdapterError("conflict", "run has already reached a terminal state")
            pending = self._pending_approval
            if pending is None or pending.key != proposal_hash:
                raise AdapterError(
                    "validation_error",
                    "no pending approval for this proposal hash")
            if pending.run_id != clean_run_id:
                raise AdapterError("conflict", "run_id does not match the pending review run")
            action = pending.payload.get("proposal_action", "")
            if proposal_action and isinstance(proposal_action, str) and proposal_action.strip():
                req_act = proposal_action.strip().upper()
                if req_act != action.strip().upper():
                    raise AdapterError(
                        "validation_error",
                        f"Action mismatch: request specified '{req_act}' but pending proposal action is '{action}'"
                    )
            if action != "CREATE" and decision == "approve":
                raise AdapterError(
                    "validation_error",
                    f"proposal action {action} is not executable and cannot be approved")
            if getattr(pending, "state", None) == ApprovalState.CANCELLED:
                raise AdapterError("conflict", "approval request was cancelled")
            if (pending.payload.get("query_unit_id")
                    != (query_unit_id or "")):
                raise AdapterError(
                    "validation_error",
                    "approval does not match the pending request")
            if not pending.resolve(decision):
                raise AdapterError("conflict" if getattr(pending, "state", None) in (ApprovalState.CANCELLED, ApprovalState.TIMED_OUT) else "validation_error",
                                   "approval already answered")
        self._sink({"kind": "approval_decided", "stage": "human_review",
                    "message": decision, "proposal_hash": proposal_hash})
        return {"proposal_hash": proposal_hash,
                "approved": decision == "approve",
                "reason": "explicit UI decision" if decision == "approve"
                else "rejected via UI"}

    def edit_proposal(self, title=None, body=None, reason=None,
                      client_hash=None):
        """Apply a server-side edit to the pending CREATE proposal.

        The authoritative proposal/note are resolved from the current
        pending approval (never from client state). The edit is validated
        and its content hash recomputed by the existing proposal-editing
        contract; a client-supplied hash is ignored. The edited proposal
        supersedes the pending one: the approval loop adopts it and
        requires a fresh explicit approval of the new hash before any
        execution. Returns the new review state for the UI.
        """
        from src.living_authenticity.knowledge.governance.approval.editing import (
            ProposalEditError,
            apply_proposal_edit,
        )

        with self._lock:
            pending = self._pending_approval
        if pending is None:
            raise AdapterError("validation_error",
                               "no proposal is currently awaiting review")
        proposal = pending.proposal
        note = pending.note
        confidence = pending.confidence
        if proposal is None or note is None:
            raise AdapterError(
                "backend_error",
                "pending proposal is not available for editing")
        action = getattr(proposal, "action", "")
        if action != "CREATE":
            raise AdapterError(
                "validation_error",
                f"only CREATE proposals can be edited, got {action}")
        try:
            edited = apply_proposal_edit(
                proposal, note, title=title, body=body, reason=reason,
                confidence=confidence, client_hash=client_hash)
        except ProposalEditError as exc:
            raise AdapterError("validation_error", str(exc))

        with self._lock:
            # Supersede the current pending approval: record the edit keyed
            # by the old hash so the approval loop adopts it and re-requests
            # approval of the new content. The old hash can no longer be
            # approved to authorize the edited version.
            self._pending_edits[pending.key] = edited
            pending.resolve("superseded")
        self._sink({"kind": "status", "stage": "human_review",
                    "message": "proposal edited; re-approval required",
                    "proposal_hash": edited.proposal_hash})
        return {
            "proposal_hash": edited.proposal_hash,
            "supersedes": edited.previous_hash,
            "query_unit_id": edited.proposal.query_unit_id,
            "proposal_action": edited.proposal.action,
            "title": edited.proposal.title,
            "body": edited.note.markdown,
            "confidence_level": getattr(confidence, "level", "")
            if confidence is not None else "",
            "review_state": "awaiting_reapproval",
            "reason": "edited proposal requires fresh explicit approval",
        }

    def consume_pending_edit(self, superseded_hash):
        """Return and clear a pending edit for ``superseded_hash`` (or None)."""
        with self._lock:
            return self._pending_edits.pop(superseded_hash, None)

    # ---- per-call cloud privacy consent gate ---------------------------

    def _consent_confirm(self, question, prompt):
        """Injected into Synthesis: per-call y/N consent; fail closed.

        Each synthesis call creates a new pending consent bound to the
        exact prompt digest; it is consumed once and never reused, so
        consenting to one call never authorizes a later one. Timeout or
        an unavailable answer declines the call.
        """
        digest = hashlib.sha256(
            prompt.encode("utf-8")).hexdigest()[:16]
        payload = {
            "kind": "consent_required",
            "stage": "llm_synthesis",
            "message": question,
            "consent_id": digest,
        }
        with self._lock:
            pending = _Pending(self._active_run_id, digest, payload)
            self._pending_consent = pending
        self._sink(payload)
        decision = pending.wait(CONSENT_TIMEOUT_SECONDS)
        with self._lock:
            self._pending_consent = None
        return decision == "approve"

    def consent(self, consent_id, decision):
        """Answer one pending cloud-privacy consent; mismatch fails closed."""
        if decision not in APPROVE_DECISIONS:
            raise AdapterError("validation_error",
                               "decision must be approve or reject")
        with self._lock:
            pending = self._pending_consent
            if pending is None or pending.key != consent_id:
                raise AdapterError(
                    "validation_error",
                    "no pending consent for this consent id")
            if not pending.resolve(decision):
                raise AdapterError("validation_error",
                                   "consent already answered")
        return {"consent_id": consent_id,
                "approved": decision == "approve"}

    # ---- run orchestration ----------------------------------------------

    def _validate_paused_provenance(self, paused: dict) -> tuple[str, str, str | None]:
        """Strictly validate historical paused-run provenance (fail-closed, no mutation).

        ``input_id=None`` is accepted ONLY when ``input_provenance_stage == "pre_input_dispatch"``
        (thread dispatch failed before ``process_input()`` ran).
        """
        from src.living_authenticity.knowledge.input.processor import (
            is_input_type_allowed_for_source,
            is_supported_input_type,
            is_supported_source_type,
            is_valid_input_id,
        )

        hist_source_mode = paused.get("source_mode")
        if not isinstance(hist_source_mode, str) or hist_source_mode not in SOURCE_MODES:
            raise AdapterError(
                "validation_error",
                "paused run has missing or unsupported historical source_mode; "
                "stop the paused run and start a new run",
                error_code="invalid_source_mode",
            )

        hist_source = paused.get("source_type")
        if not isinstance(hist_source, str) or not is_supported_source_type(hist_source):
            raise AdapterError(
                "validation_error",
                "paused run has missing or unsupported historical source_type; "
                "stop the paused run and start a new run",
                error_code="unsupported_source_type",
            )

        hist_input_type = paused.get("input_type")
        if (
            not isinstance(hist_input_type, str)
            or not is_supported_input_type(hist_input_type)
            or not is_input_type_allowed_for_source(hist_source, hist_input_type)
        ):
            raise AdapterError(
                "validation_error",
                "paused run has missing or unsupported historical input_type; "
                "stop the paused run and start a new run",
                error_code="unsupported_input_type",
            )

        hist_input_id = paused.get("input_id")
        prov_stage = paused.get("input_provenance_stage")
        if hist_input_id is None:
            if prov_stage == "pre_input_dispatch":
                return hist_source, hist_input_type, None
            raise AdapterError(
                "validation_error",
                "paused run is missing historical input_id provenance; "
                "stop the paused run and start a new run",
                error_code="invalid_input_provenance",
            )

        if not isinstance(hist_input_id, str) or not is_valid_input_id(hist_input_id):
            raise AdapterError(
                "validation_error",
                "paused run has invalid historical input_id provenance; "
                "stop the paused run and start a new run",
                error_code="invalid_input_provenance",
            )

        return hist_source, hist_input_type, hist_input_id

    def _resolve_configured_roots(self, paths: dict | None = None) -> dict[str, str]:
        """Resolve non-empty configured roots (session destination takes precedence).

        When ``paths`` was not explicitly injected (real app runtime), falls back
        ONLY to ``Config/paths.local.yaml`` rather than ``paths.example.yaml``.
        """
        cfg = (
            paths
            if (isinstance(paths, dict) and self._explicit_paths_provided)
            else self._configured_paths_source()
        )
        return {
            "vault": self._configured_path_for("vault", cfg),
            "staging": self._configured_path_for("staging", cfg),
            "audit": self._configured_path_for("audit", cfg),
            "vector_db": self._configured_path_for("vector_db", cfg),
            "embedding_model": self._configured_path_for("embedding_model", cfg),
            "local_llm": self._configured_path_for("local_llm", cfg),
        }

    def _run_path_boundary_safety_checks(self, mode_value: str, paths: dict):
        """Validate configured root presence, disjointness, and eligibility (fail-closed).

        Returns an immutable ``PathSafetyCheckResult`` containing only role labels,
        explicit check applicability/outcome statuses, and this Launcher's private
        in-process authority token; never returns raw absolute filesystem paths.
        """
        from src.living_authenticity.knowledge.input.processor import (
            PathSafetyCheckResult,
            SafetyCheckStatus,
        )
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_data_root,
            resolve_guarded_roots,
        )

        roots = self._resolve_configured_roots(paths)
        all_roles = ("vault", "staging", "audit", "vector_db", "embedding_model", "local_llm")
        configured_roles = tuple(role for role in all_roles if roots[role])
        if mode_value == "personal_vault":
            if not roots["audit"]:
                raise AdapterError(
                    "validation_error",
                    "personal_vault mode requires a configured audit.root before Stage 2",
                    error_code="missing_audit_root",
                )
            if not roots["staging"]:
                raise AdapterError(
                    "validation_error",
                    "personal_vault mode requires a configured staging.root before Stage 2",
                    error_code="missing_staging_root",
                )
        disjoint_status = SafetyCheckStatus.NOT_APPLICABLE
        non_empty_roots = [v for v in roots.values() if v]
        if len(non_empty_roots) >= 2:
            from src.living_authenticity.knowledge.integration.guard import (
                check_roots_disjoint,
            )
            disjoint_ok, disjoint_reason, _dcheck = check_roots_disjoint(
                staging_root=roots["staging"],
                audit_root=roots["audit"],
                vector_db_path=roots["vector_db"],
                vault_root=roots["vault"],
                embedding_model_root=roots["embedding_model"],
                local_llm_root=roots["local_llm"],
            )
            if not disjoint_ok:
                raise AdapterError(
                    "validation_error",
                    f"unsafe path boundary: {disjoint_reason}",
                    error_code="unsafe_path_boundary",
                )
            disjoint_status = SafetyCheckStatus.PASSED
        data_root = resolve_data_root(paths)
        audit_status = SafetyCheckStatus.NOT_APPLICABLE
        if roots["audit"]:
            audit_safe, audit_reason = self._validate_audit_root_safe(roots["audit"], paths)
            if not audit_safe:
                raise AdapterError(
                    "validation_error",
                    f"unsafe audit path boundary: {audit_reason}",
                    error_code="unsafe_path_boundary",
                )
            audit_status = SafetyCheckStatus.PASSED
        staging_status = SafetyCheckStatus.NOT_APPLICABLE
        if roots["staging"]:
            from contextlib import nullcontext
            from src.living_authenticity.knowledge.integration.guard import (
                TestOutputAuthorizationToken,
                authorized_test_mode,
                check_staging_eligible,
            )
            st_auth_ctx: ContextManager[TestOutputAuthorizationToken | None] = nullcontext()
            if self._is_test_mode and self._test_authorizer_factory is not None:
                st_auth_ctx = authorized_test_mode(
                    self._test_authorizer_factory("validate_staging_root")
                )
            with st_auth_ctx:
                authorized_staging = roots["staging"]
                staging_ok, staging_reason, _scheck = check_staging_eligible(
                    roots["staging"],
                    guarded_roots=resolve_guarded_roots(paths),
                    authorized_staging_root=authorized_staging,
                    allow_test_output=self._is_test_mode,
                    data_root=data_root,
                )
            if not staging_ok:
                raise AdapterError(
                    "validation_error",
                    f"unsafe staging path boundary: {staging_reason}",
                    error_code="unsafe_path_boundary",
                )
            staging_status = SafetyCheckStatus.PASSED
        overall_status = (
            SafetyCheckStatus.PASSED
            if any(
                st == SafetyCheckStatus.PASSED
                for st in (disjoint_status, audit_status, staging_status)
            )
            else SafetyCheckStatus.NOT_APPLICABLE
        )
        return PathSafetyCheckResult(
            operating_mode=mode_value,
            status=overall_status,
            configured_roles=configured_roles,
            disjoint_status=disjoint_status,
            audit_status=audit_status,
            staging_status=staging_status,
            _authority_token=self._safety_check_token,
        )

    def _validate_audit_root_safe(
        self, audit_root: str, paths: dict | None = None
    ) -> tuple[bool, str]:
        """Validate a non-empty audit root against eligibility and disjointness (fail-closed).

        Never called on empty strings; callers handle unconfigured/empty audit separately.
        """
        if not isinstance(audit_root, str) or not audit_root.strip():
            return (False, "")
        clean_audit = audit_root.strip()
        cfg = paths if isinstance(paths, dict) else self.paths()
        roots = self._resolve_configured_roots(cfg)

        from contextlib import nullcontext
        from src.living_authenticity.knowledge.integration.guard import (
            TestOutputAuthorizationToken,
            authorized_test_mode,
            check_audit_eligible,
            check_roots_disjoint,
            resolve_audit_guarded_roots,
            resolve_authorized_audit_failed,
            resolve_authorized_audit_passed,
            resolve_data_root,
        )

        auth_ctx: ContextManager[TestOutputAuthorizationToken | None] = nullcontext()
        if self._is_test_mode and self._test_authorizer_factory is not None:
            auth_ctx = authorized_test_mode(
                self._test_authorizer_factory("validate_audit_root")
            )

        with auth_ctx:
            ok, reason, _check = check_audit_eligible(
                clean_audit,
                guarded_roots=resolve_audit_guarded_roots(cfg),
                authorized_audit_root=clean_audit,
                authorized_passed=resolve_authorized_audit_passed(cfg),
                authorized_failed=resolve_authorized_audit_failed(cfg),
                allow_test_output=self._is_test_mode,
                data_root=resolve_data_root(cfg),
            )
            if not ok:
                return (False, reason)
            for other_name in ("staging", "vault", "vector_db", "embedding_model", "local_llm"):
                other_val = roots[other_name]
                if not other_val:
                    continue
                disjoint_ok, disjoint_reason, _dcheck = check_roots_disjoint(
                    audit_root=clean_audit,
                    staging_root=other_val if other_name == "staging" else "",
                    vault_root=other_val if other_name == "vault" else "",
                    vector_db_path=other_val if other_name == "vector_db" else "",
                    embedding_model_root=other_val if other_name == "embedding_model" else "",
                    local_llm_root=other_val if other_name == "local_llm" else "",
                )
                if not disjoint_ok:
                    return (False, disjoint_reason)
        return (True, "")

    def _audit_synchronous_input_rejection(
        self,
        *,
        run_id: str,
        validation_result: Any,
        mode_value: str,
        input_text: object,
        resumed_from_run_id: str = "",
        audit_language: str = "en",
    ) -> bool:
        """Persist a synchronous POST /api/run rejection audit without emitting SSE.

        Reserved exclusively for new-run boundary rejections in ``start_run()``.
        Never raises so audit persistence failures cannot mask the validation error.
        """
        try:
            from src.living_authenticity.knowledge.governance.audit import AuditWriter
            from src.living_authenticity.knowledge.governance.audit.persistence import (
                validate_persistence_receipt,
            )
            from src.living_authenticity.knowledge.input.processor import (
                record_input_failure_audit,
            )
            from src.living_authenticity.knowledge.integration.guard import (
                resolve_authorized_audit_root,
            )

            cfg = self.paths()
            session_audit = self._session_destinations.get("audit", "")
            authorized_audit = session_audit.strip() if isinstance(session_audit, str) else ""
            if not authorized_audit:
                authorized_audit = resolve_authorized_audit_root(cfg)
            if not authorized_audit:
                return False
            audit_safe, _audit_unsafe_reason = self._validate_audit_root_safe(
                authorized_audit, cfg
            )
            if not audit_safe:
                return False

            writer = AuditWriter(authorized_audit)
            receipt = record_input_failure_audit(
                writer,
                run_id=run_id,
                validation_result=validation_result,
                operating_mode=mode_value,
                input_text=input_text,
                resumed_from_run_id=resumed_from_run_id,
                audit_language=audit_language,
            )
            is_valid, _ = validate_persistence_receipt(receipt)
            return bool(
                is_valid and isinstance(receipt, dict) and receipt.get("persisted") is True
            )
        except Exception:
            return False

    def _dispatch_run(self, run_id, input_text, source_mode, retrieval_mode,
                      app_language, staging_language, audit_language,
                      source_type="chat_input", input_id=None,
                      resumed_from_run_id="", resumed_from_record_id="",
                      input_type="text"):
        try:
            worker = threading.Thread(
                target=self._run_thread,
                args=(run_id, input_text, source_mode, retrieval_mode,
                      staging_language, audit_language, source_type, input_id,
                      resumed_from_run_id, resumed_from_record_id, input_type),
                daemon=True)
            worker.start()
        except Exception as exc:
            with self._lock:
                if self._active_run_id == run_id:
                    self._active_run_id = ""
                # Preserve paused state so the run can be retried, fixed, or stopped
                self._paused_run = {
                    "run_id": run_id,
                    "input_text": input_text,
                    "source_type": source_type,
                    "input_type": input_type,
                    "input_id": input_id,
                    "input_provenance_stage": "pre_input_dispatch",
                    "source_mode": source_mode,
                    "retrieval_mode": retrieval_mode,
                    "error_record_id": resumed_from_record_id,
                    "error_message": f"Thread dispatch failed: {exc}",
                    "error_category": "operational_error",
                    "error": exc.__class__.__name__,
                    "audit_persisted": False,
                    "recovering": False,
                    "resumed_from_run_id": resumed_from_run_id,
                }
            raise
        res_payload = {"run_id": run_id, "accepted": True, "reason": "",
                       "retrieval_mode": retrieval_mode,
                       "app_language": app_language,
                       "staging_language": staging_language,
                       "audit_language": audit_language,
                       "source_type": source_type,
                       "input_type": input_type}
        if resumed_from_run_id:
            res_payload["resumed_from_run_id"] = resumed_from_run_id
        if resumed_from_record_id:
            res_payload["resumed_from_record_id"] = resumed_from_record_id
        return res_payload

    def start_run(self, input_text, source_mode="personal_vault",
                  retrieval_mode="lexical", app_language="en",
                  staging_language="en", audit_language="en",
                  source_type="chat_input", input_id=_UNSET,
                  resumed_from_run_id="", resumed_from_record_id="",
                  input_type="text"):
        """Begin one bounded text-input run; returns immediately.

        Language fields are validated at the boundary and never silently
        ignored. ``app_language`` is the interface language (kept separate
        from generated content). ``audit_language`` controls the language of
        generated Audit lifecycle narratives (``en``/``fa``).
        ``staging_language`` is recorded as preference metadata; source
        knowledge and Staging drafts preserve their original source language
        without automatic translation. On-demand translation (``/api/translate``)
        uses a configured local LLM provider when available or deterministic
        fallbacks, and localization status is reported honestly on each run.
        """
        from src.living_authenticity.knowledge.input.processor import (
            build_client_input_id_rejected_result,
            build_invalid_input_type_result,
            build_invalid_source_mode_result,
            build_unsupported_input_type_result,
            build_unsupported_source_result,
            is_input_type_allowed_for_source,
            is_supported_input_type,
            is_supported_source_type,
        )

        if not is_supported_source_type(source_type):
            rej = build_unsupported_source_result(
                source_type=source_type,
                operating_mode=source_mode,
                input_text=input_text,
                run_id="run-rej-" + uuid.uuid4().hex[:12],
            )
            self._audit_synchronous_input_rejection(
                run_id=rej.run_id,
                validation_result=rej,
                mode_value=source_mode if isinstance(source_mode, str) else "",
                input_text=input_text,
                resumed_from_run_id=resumed_from_run_id,
                audit_language=audit_language if audit_language in LANGUAGE_MODES else "en",
            )
            raise AdapterError(
                "validation_error",
                rej.reason,
                error_code="unsupported_source_type",
            )
        if not is_supported_input_type(input_type) or not is_input_type_allowed_for_source(source_type, input_type):
            rej = build_unsupported_input_type_result(
                input_type=input_type,
                source_type=source_type,
                operating_mode=source_mode,
                input_text=input_text,
                run_id="run-rej-" + uuid.uuid4().hex[:12],
            )
            self._audit_synchronous_input_rejection(
                run_id=rej.run_id,
                validation_result=rej,
                mode_value=source_mode if isinstance(source_mode, str) else "",
                input_text=input_text,
                resumed_from_run_id=resumed_from_run_id,
                audit_language=audit_language if audit_language in LANGUAGE_MODES else "en",
            )
            raise AdapterError(
                "validation_error",
                rej.reason,
                error_code="unsupported_input_type",
            )
        if input_id is not _UNSET:
            rej = build_client_input_id_rejected_result(
                source_type=source_type,
                input_type=input_type,
                operating_mode=source_mode,
                input_text=input_text,
                run_id="run-rej-" + uuid.uuid4().hex[:12],
            )
            self._audit_synchronous_input_rejection(
                run_id=rej.run_id,
                validation_result=rej,
                mode_value=source_mode if isinstance(source_mode, str) else "",
                input_text=input_text,
                resumed_from_run_id=resumed_from_run_id,
                audit_language=audit_language if audit_language in LANGUAGE_MODES else "en",
            )
            raise AdapterError(
                "validation_error",
                rej.reason,
                error_code="client_input_id_not_allowed",
            )
        if not isinstance(input_text, str):
            rej = build_invalid_input_type_result(
                input_text=input_text,
                source_type=source_type,
                input_type=input_type,
                operating_mode=source_mode,
                run_id="run-rej-" + uuid.uuid4().hex[:12],
            )
            self._audit_synchronous_input_rejection(
                run_id=rej.run_id,
                validation_result=rej,
                mode_value=rej.operating_mode,
                input_text=input_text,
                resumed_from_run_id=resumed_from_run_id,
                audit_language=audit_language if audit_language in LANGUAGE_MODES else "en",
            )
            raise AdapterError(
                "validation_error",
                rej.reason,
                error_code="invalid_input_type",
            )
        if not isinstance(source_mode, str) or source_mode not in SOURCE_MODES:
            rej = build_invalid_source_mode_result(
                source_mode=source_mode,
                source_type=source_type,
                input_type=input_type,
                input_text=input_text,
                run_id="run-rej-" + uuid.uuid4().hex[:12],
            )
            self._audit_synchronous_input_rejection(
                run_id=rej.run_id,
                validation_result=rej,
                mode_value=rej.operating_mode,
                input_text=input_text,
                resumed_from_run_id=resumed_from_run_id,
                audit_language=audit_language if audit_language in LANGUAGE_MODES else "en",
            )
            raise AdapterError(
                "validation_error",
                rej.reason,
                error_code="invalid_source_mode",
            )
        from src.living_authenticity.knowledge.analysis.retrieval.strategy import (
            RetrievalStrategyRegistry,
            UnsupportedStrategyError,
        )

        try:
            strategy_defn = RetrievalStrategyRegistry().validate(retrieval_mode)
            retrieval_mode = strategy_defn.name
        except UnsupportedStrategyError as exc:
            raise AdapterError("validation_error", str(exc))
        for name, value in (("app_language", app_language),
                            ("staging_language", staging_language),
                            ("audit_language", audit_language)):
            if value not in LANGUAGE_MODES:
                raise AdapterError(
                    "validation_error",
                    "%s must be one of: %s"
                    % (name, ", ".join(LANGUAGE_MODES)),
                    error_code="invalid_language_code",
                )
        with self._lock:
            if self._active_run_id:
                raise AdapterError("processing_error",
                                   "a run is already active")
            if self._reindex_in_progress:
                raise AdapterError(
                    "conflict",
                    "Cannot start a run while Full Re-index is in progress.",
                    error_code="run_blocked_reindex_in_progress",
                )
            if self._paused_run is not None:
                if isinstance(self._paused_run, dict) and self._paused_run.get("recovering"):
                    raise AdapterError("conflict",
                                       "paused run recovery is already in progress")
                raw_old_run_id = (
                    self._paused_run.get("run_id")
                    if isinstance(self._paused_run, dict)
                    else None
                )
                if not isinstance(raw_old_run_id, str) or not raw_old_run_id.strip():
                    raise AdapterError(
                        "conflict",
                        "paused run has invalid or missing run_id; stop the paused run before starting a new run",
                        error_code="invalid_paused_run_state",
                    )
                old_run_id = raw_old_run_id.strip()
                # Seal BEFORE clearing _paused_run or reserving _active_run_id (fail-closed if seal_run raises).
                self.events.seal_run(old_run_id)
                self._paused_run = None
            run_id = "run-" + uuid.uuid4().hex[:12]
            self._active_run_id = run_id
            self._live_metadata_note = None
            self._live_chunk_preview = None
        return self._dispatch_run(
            run_id=run_id,
            input_text=input_text,
            source_mode=source_mode,
            retrieval_mode=retrieval_mode,
            app_language=app_language,
            staging_language=staging_language,
            audit_language=audit_language,
            source_type=source_type,
            input_id=None,
            resumed_from_run_id=resumed_from_run_id,
            resumed_from_record_id=resumed_from_record_id,
            input_type=input_type,
        )

    def _persist_input_failure_audit(
        self,
        *,
        run_id: str,
        validation_result: Any,
        mode_value: str,
        input_text: object,
        terminal_outcome: str,
        resumed_from_run_id: str = "",
        audit_message: str = "",
        audit_language: str = "en",
    ) -> bool:
        """Persist an input-stage rejection/clarification/cancellation audit and verify its receipt."""
        from src.living_authenticity.knowledge.governance.audit import AuditWriter
        from src.living_authenticity.knowledge.governance.audit.persistence import (
            validate_persistence_receipt,
        )
        from src.living_authenticity.knowledge.input.processor import (
            record_input_failure_audit,
        )
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_authorized_audit_root,
        )

        cfg = self.paths()
        session_audit = self._session_destinations.get("audit", "")
        authorized_audit = session_audit.strip() if isinstance(session_audit, str) else ""
        if not authorized_audit:
            authorized_audit = resolve_authorized_audit_root(cfg)

        input_audit_persisted = False
        if authorized_audit:
            audit_safe, _audit_unsafe_reason = self._validate_audit_root_safe(
                authorized_audit, cfg
            )
            if audit_safe:
                try:
                    writer = AuditWriter(authorized_audit)
                    receipt = record_input_failure_audit(
                        writer,
                        run_id=run_id,
                        validation_result=validation_result,
                        operating_mode=mode_value,
                        input_text=input_text,
                        resumed_from_run_id=resumed_from_run_id,
                        audit_language=audit_language,
                    )
                    is_valid, _ = validate_persistence_receipt(receipt)
                    input_audit_persisted = bool(
                        is_valid and isinstance(receipt, dict) and receipt.get("persisted") is True
                    )
                except Exception:
                    input_audit_persisted = False

        if input_audit_persisted:
            default_audit_msg = (
                "input clarification audit persisted (input_clarification_required)"
                if terminal_outcome == "input_clarification_required"
                else f"input validation audit persisted ({terminal_outcome})"
            )
            self._sink({
                "kind": "audit_persisted",
                "stage": "audit",
                "run_id": run_id,
                "persisted": True,
                "message": audit_message or default_audit_msg,
                "audit_mode": "normal",
                "audit_partition": "failed",
                "audit_partitions": ["failed"],
            })
        else:
            self._sink({
                "kind": "audit_failed",
                "stage": "audit",
                "run_id": run_id,
                "message": "input validation audit persistence failed",
                "audit_mode": "unconfigured" if not authorized_audit else "failed",
                "audit_partition": "failed",
            })
        return input_audit_persisted

    def _run_thread(self, run_id, input_text, mode_value,
                    retrieval_mode="lexical", staging_language="en",
                    audit_language="en", source_type="chat_input",
                    input_id=None, resumed_from_run_id="", resumed_from_record_id="",
                    input_type="text"):
        from src.living_authenticity.knowledge.input.processor import (
            build_validated_input_payload,
            process_input,
            InputEvaluationResult,
            InputOutcome,
            SafetyCheckStatus,
        )

        prov = None
        resolved_input_id = input_id
        input_prov_stage = "pre_input_validated"
        stage1_safety_failed = False

        try:
            from contextlib import nullcontext
            from src.living_authenticity.knowledge.integration.guard import (
                TestOutputAuthorizationToken,
                authorized_test_mode,
            )

            auth_ctx: ContextManager[TestOutputAuthorizationToken | None] = nullcontext()
            if self._is_test_mode and self._test_authorizer_factory is not None:
                authorizer = self._test_authorizer_factory(f"run_{run_id}")
                auth_ctx = authorized_test_mode(authorizer)

            with auth_ctx:
                with self._lock:
                    if not self._active_run_id:
                        self._active_run_id = run_id
                    self._live_metadata_note = None
                    self._live_chunk_preview = None
                    self._live_metadata_staging_language = (
                        "fa" if staging_language == "fa" else "en"
                    )
                self._sink({"kind": "run_started", "stage": "input",
                            "message": "run initiated", "run_id": run_id})
                if resumed_from_run_id:
                    self._sink({"kind": "status", "stage": "input", "run_id": run_id,
                                "resumed_from_run_id": resumed_from_run_id,
                                "message": f"run resumed from previous paused run {resumed_from_run_id}"})

                if self._cancelled(run_id):
                    self._sink({"kind": "stopped", "stage": "input",
                                "message": "run cancelled by user request",
                                "run_id": run_id, "outcome": "STOPPED"})
                    self._sink({"kind": "run_rejected", "stage": "input",
                                "message": "run cancelled before downstream processing",
                                "run_id": run_id, "outcome": "STOPPED",
                                "recovery_options": ["fix_input", "stop"]})
                    cancelled_result = InputEvaluationResult(
                        outcome=InputOutcome.STOPPED,
                        valid=False,
                        can_proceed=False,
                        input_id=input_id or "inp-cancelled",
                        run_id=run_id,
                        source_type=source_type,
                        operating_mode=mode_value,
                        validation_status="stopped",
                        classification_category="cancellation",
                        reason="run cancelled by user request",
                        error_code="stopped_by_user",
                        message_key="ui.recovery.stoppedTitle",
                        recovery_options=("fix_input", "stop"),
                    )
                    input_audit_persisted = self._persist_input_failure_audit(
                        run_id=run_id,
                        validation_result=cancelled_result,
                        mode_value=mode_value,
                        input_text=input_text,
                        terminal_outcome="stopped_by_user",
                        resumed_from_run_id=resumed_from_run_id,
                        audit_message="input cancellation audit persisted (stopped_by_user)",
                        audit_language=audit_language,
                    )
                    with self._lock:
                        self._reports[run_id] = {
                            "run_id": run_id,
                            "accepted": False,
                            "outcome": "STOPPED",
                            "reason": "run cancelled by user",
                            "error_code": "stopped_by_user",
                            "processed": 0,
                            "executed": 0,
                            "held": 0,
                            "audit_persisted": input_audit_persisted,
                            "terminal_outcome": "stopped_by_user",
                        }
                    return

                self._sink({"kind": "stage_started", "stage": "input",
                            "message": "validating input and establishing provenance",
                            "run_id": run_id})

                # Knowledge-language contract (honest): emit once per Stage 1 run
                # so accepted, rejected, and clarification runs all record active
                # language alignment and translator availability.
                self._sink(
                    self._build_localization_status_event(
                        run_id=run_id,
                        staging_language=staging_language,
                        audit_language=audit_language,
                    )
                )

                input_result = process_input(
                    input_text,
                    source_type=source_type,
                    source_mode=mode_value,
                    input_id=input_id,
                    run_id=run_id,
                    observer=self._sink,
                    should_cancel=lambda: self._cancelled(run_id),
                    input_type=input_type,
                )

                prov = input_result.provenance
                if not input_result.valid or prov is None:
                    reason = input_result.reason or "input validation failed"
                    outcome_str = input_result.outcome.value
                    effective_recovery_options = list(input_result.recovery_options) or ["fix_input", "stop"]
                    if input_result.outcome == InputOutcome.STOPPED:
                        terminal_outcome = "stopped_by_user"
                        stopped_message = "run cancelled by user"
                        rejected_message = "run stopped by user"
                    elif input_result.outcome == InputOutcome.NEEDS_CLARIFICATION:
                        terminal_outcome = "input_clarification_required"
                        stopped_message = f"input requires clarification: {reason}"
                        rejected_message = f"input requires clarification: {reason}"
                    else:
                        terminal_outcome = "input_validation_failed"
                        stopped_message = f"input validation failed: {reason}"
                        rejected_message = f"input rejected: {reason}"

                    self._sink({
                        "kind": "stopped",
                        "stage": "input",
                        "message": stopped_message,
                        "run_id": run_id,
                        "error_code": input_result.error_code,
                        "outcome": outcome_str,
                    })
                    from src.living_authenticity.knowledge.input.processor import (
                        is_valid_input_id,
                    )
                    rejected_event = {
                        "kind": "run_rejected",
                        "stage": "input",
                        "message": rejected_message,
                        "run_id": run_id,
                        "error_code": input_result.error_code,
                        "outcome": outcome_str,
                        "recovery_options": effective_recovery_options,
                    }
                    if is_valid_input_id(input_result.input_id):
                        rejected_event["input_id"] = input_result.input_id
                    if input_result.content_hash:
                        rejected_event["input_hash"] = input_result.content_hash
                    self._sink(rejected_event)

                    input_audit_persisted = self._persist_input_failure_audit(
                        run_id=run_id,
                        validation_result=input_result,
                        mode_value=mode_value,
                        input_text=input_text,
                        terminal_outcome=terminal_outcome,
                        resumed_from_run_id=resumed_from_run_id,
                        audit_language=audit_language,
                    )

                    with self._lock:
                        self._reports[run_id] = {
                            "run_id": run_id,
                            "accepted": False,
                            "outcome": outcome_str,
                            "reason": reason,
                            "error_code": input_result.error_code,
                            "message_key": input_result.message_key,
                            "recovery_options": effective_recovery_options,
                            "processed": 0,
                            "executed": 0,
                            "held": 0,
                            "audit_persisted": input_audit_persisted,
                            "terminal_outcome": terminal_outcome,
                        }
                    return

                resolved_input_id = prov.input_id
                input_prov_stage = "post_input_validated"

                if self._cancelled(run_id):
                    self._sink({"kind": "stopped", "stage": "input",
                                "message": "run cancelled by user after validation",
                                "run_id": run_id, "outcome": "STOPPED"})
                    self._sink({"kind": "run_rejected", "stage": "input",
                                "message": "run stopped by user",
                                "run_id": run_id, "outcome": "STOPPED",
                                "recovery_options": ["fix_input", "stop"]})
                    cancelled_result = InputEvaluationResult(
                        outcome=InputOutcome.STOPPED,
                        valid=False,
                        can_proceed=False,
                        input_id=prov.input_id,
                        run_id=run_id,
                        source_type=source_type,
                        operating_mode=mode_value,
                        content_hash=prov.input_hash,
                        validation_status="stopped",
                        classification_category="cancellation",
                        reason="run cancelled by user after validation",
                        error_code="stopped_by_user",
                        message_key="ui.recovery.stoppedTitle",
                        recovery_options=("fix_input", "stop"),
                    )
                    input_audit_persisted = self._persist_input_failure_audit(
                        run_id=run_id,
                        validation_result=cancelled_result,
                        mode_value=mode_value,
                        input_text=input_text,
                        terminal_outcome="stopped_by_user",
                        resumed_from_run_id=resumed_from_run_id,
                        audit_message="input cancellation audit persisted (stopped_by_user)",
                        audit_language=audit_language,
                    )
                    with self._lock:
                        self._reports[run_id] = {
                            "run_id": run_id,
                            "accepted": False,
                            "outcome": "STOPPED",
                            "reason": "run cancelled by user",
                            "error_code": "stopped_by_user",
                            "processed": 0,
                            "executed": 0,
                            "held": 0,
                            "audit_persisted": input_audit_persisted,
                            "terminal_outcome": "stopped_by_user",
                        }
                    return

                # 6. Initial Safety Checks (path boundaries, root disjointness, eligibility)
                # Executed strictly BEFORE stage_completed(input) / "input accepted".
                self._sink({
                    "kind": "status",
                    "stage": "input",
                    "operation": "safety_checks",
                    "phase": "started",
                    "run_id": run_id,
                    "checked": "path_boundaries_and_root_eligibility",
                    "observed": f"mode={mode_value}",
                    "rule": "disjoint roots; valid audit/staging eligibility; personal_vault requires audit and staging roots",
                    "result": "in_progress",
                    "reason": "verifying configured root presence, disjointness, and safety boundaries",
                    "next_step": "",
                    "trace_key": "safety_checks.started",
                    "trace_data": {"operating_mode": mode_value},
                    "message": f"verifying initial path safety checks (mode: {mode_value})",
                })
                try:
                    safety_result = self._run_path_boundary_safety_checks(mode_value, self.paths())
                except AdapterError as safety_exc:
                    stage1_safety_failed = True
                    err_code = safety_exc.error_code or "unsafe_path_boundary"
                    self._sink({
                        "kind": "status",
                        "stage": "input",
                        "operation": "safety_checks",
                        "phase": "failed",
                        "run_id": run_id,
                        "error_code": err_code,
                        "checked": "path_boundaries_and_root_eligibility",
                        "observed": f"mode={mode_value}, error_code={err_code}",
                        "rule": "disjoint roots; valid audit/staging eligibility; personal_vault requires audit and staging roots",
                        "result": "failed",
                        "reason": safety_exc.message,
                        "next_step": "pause_for_recovery",
                        "trace_key": "safety_checks.failed",
                        "trace_data": {"operating_mode": mode_value, "error_code": err_code},
                        "message": safety_exc.message,
                    })
                    raise
                roles_label = ", ".join(safety_result.configured_roles) or "none"
                if safety_result.status == SafetyCheckStatus.PASSED:
                    self._sink({
                        "kind": "status",
                        "stage": "input",
                        "operation": "safety_checks",
                        "phase": "completed",
                        "run_id": run_id,
                        "checked": "path_boundaries_and_root_eligibility",
                        "observed": f"mode={mode_value}, roots={roles_label}, disjoint_checked={safety_result.disjoint_checked}",
                        "rule": "disjoint roots; valid audit/staging eligibility; personal_vault requires audit and staging roots",
                        "result": "passed",
                        "reason": "all applicable path boundary checks passed",
                        "next_step": "core_preflight",
                        "trace_key": "safety_checks.completed",
                        "trace_data": {
                            "operating_mode": mode_value,
                            "roots": roles_label,
                            "disjoint_checked": safety_result.disjoint_checked,
                            "audit_checked": safety_result.audit_checked,
                            "staging_checked": safety_result.staging_checked,
                        },
                        "message": f"initial safety checks passed (mode: {mode_value}, roots: {roles_label})",
                    })
                else:
                    self._sink({
                        "kind": "status",
                        "stage": "input",
                        "operation": "safety_checks",
                        "phase": "completed",
                        "run_id": run_id,
                        "checked": "path_boundaries_and_root_eligibility",
                        "observed": f"mode={mode_value}, roots={roles_label}, checks_run=0",
                        "rule": "disjoint roots; valid audit/staging eligibility; personal_vault requires audit and staging roots",
                        "result": "not_applicable",
                        "reason": "no configured path boundary checks applied in this mode",
                        "next_step": "core_preflight",
                        "trace_key": "safety_checks.not_applicable",
                        "trace_data": {
                            "operating_mode": mode_value,
                            "roots": roles_label,
                            "disjoint_checked": False,
                            "audit_checked": False,
                            "staging_checked": False,
                        },
                        "message": f"initial safety checks not applicable: no path boundary checks ran (mode: {mode_value}, roots: {roles_label})",
                    })

                validated_payload = build_validated_input_payload(
                    text=input_text,
                    evaluation=input_result,
                    safety_result=safety_result,
                    expected_safety_token=self._safety_check_token,
                )

                self._sink({"kind": "stage_completed", "stage": "input",
                            "message": f"input accepted (id={prov.input_id}, type={prov.input_type}, bytes={prov.byte_length})",
                            "run_id": run_id,
                            "source_type": prov.source_type,
                            "input_type": prov.input_type,
                            "input_id": prov.input_id,
                            "input_hash": prov.input_hash,
                            "byte_length": prov.byte_length,
                            "outcome": "ACCEPTED"})

                input_prov_stage = "stage1_completed"
                report = self._execute_validated_run(
                    validated_payload,
                    run_id=run_id,
                    mode_value=mode_value,
                    retrieval_mode=retrieval_mode,
                    staging_language=staging_language,
                    audit_language=audit_language,
                    resumed_from_run_id=resumed_from_run_id,
                    resumed_from_record_id=resumed_from_record_id,
                )
                summary = self._report_summary(report)
                summary["run_id"] = run_id
                with self._lock:
                    sync_info = self._vault_sync_run_info.pop(run_id, None)
                    if sync_info is not None:
                        summary["vault_sync"] = sync_info
                    self._reports[run_id] = summary
                if summary.get("audit_warning"):
                    self._sink({"kind": "warning", "stage": "audit",
                                "message": summary["audit_warning"]})
                self._sink({"kind": "run_completed", "stage": "",
                            "message": "run finished" + (" (with audit warnings)" if summary.get("audit_warning") else "")})
        except Exception as exc:  # bounded; never leaks a raw traceback
            from src.living_authenticity.knowledge.ingestion.cleaning.cleaner import (
                CleaningError,
            )
            from src.living_authenticity.knowledge.ingestion.cleaning.normalizer import (
                NormalizationError,
            )
            from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
                ChunkingError,
            )
            from src.living_authenticity.knowledge.ingestion.metadata.extractor import (
                MetadataExtractionError,
            )
            from src.living_authenticity.knowledge.ingestion.parser.base_parser import (
                ParsingError,
            )
            from src.living_authenticity.knowledge.ingestion.readers.base_reader import (
                ReaderError,
                ReaderExecutionError,
                ReaderSelectionError,
            )
            from src.living_authenticity.knowledge.integration.guard import (
                resolve_authorized_audit_root,
            )
            from src.living_authenticity.security.diagnostic import (
                safe_exception_diagnostic,
            )
            is_reader_selection_error = isinstance(exc, ReaderSelectionError)
            is_reader_execution_error = isinstance(exc, ReaderExecutionError)
            is_reader_error = isinstance(exc, ReaderError)
            is_cleaning_error = isinstance(exc, CleaningError)
            is_normalization_error = isinstance(exc, NormalizationError)
            is_parsing_error = isinstance(exc, ParsingError)
            is_metadata_error = isinstance(exc, MetadataExtractionError)
            is_missing_meta_provenance = (
                is_metadata_error and exc.error_code == "missing_input_provenance"
            )
            is_chunking_error = isinstance(exc, ChunkingError)
            is_chunking_empty = (
                is_chunking_error and exc.error_code == "chunking_empty_content"
            )
            is_stage2_error = (
                is_reader_error
                or is_cleaning_error
                or is_normalization_error
                or is_parsing_error
                or is_metadata_error
                or is_chunking_error
            )
            diag_stage = "ingestion" if is_stage2_error else "infrastructure"
            diag_cat = (
                "validation_failed"
                if (is_reader_selection_error or is_missing_meta_provenance or is_chunking_empty)
                else "operational_error"
            )
            safe_stop_reason, safe_errors = safe_exception_diagnostic(
                exc, stage=diag_stage, category=diag_cat
            )
            stage1_safety_codes = (
                "missing_audit_root",
                "missing_staging_root",
                "unsafe_path_boundary",
            )
            core_validator_mod = sys.modules.get(
                "src.living_authenticity.knowledge.vault.core_validator"
            )
            core_resolution_err_cls = (
                getattr(core_validator_mod, "CoreResolutionError", None)
                if core_validator_mod is not None
                else None
            )
            rec_terminal_outcome = "infrastructure_error"
            rec_selected_reader = ""
            stage2_halt_tag = ""
            failed_stage = ""
            if is_reader_selection_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "reader_selection_failed"
                rec_terminal_outcome = "validation_failed"
                rec_selected_reader = ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'reader_selection'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif is_reader_execution_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "reader_execution_failed"
                rec_terminal_outcome = "infrastructure_error"
                rec_selected_reader = exc.reader_id or ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'reading'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif is_cleaning_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "cleaning_failed"
                rec_terminal_outcome = "infrastructure_error"
                rec_selected_reader = exc.reader_id or ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'cleaning'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif is_normalization_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "normalization_failed"
                rec_terminal_outcome = "infrastructure_error"
                rec_selected_reader = exc.reader_id or ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'normalization'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif is_parsing_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "parsing_failed"
                rec_terminal_outcome = "infrastructure_error"
                rec_selected_reader = exc.reader_id or ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'parsing'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif is_metadata_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "metadata_extraction_failed"
                rec_terminal_outcome = (
                    "validation_failed"
                    if is_missing_meta_provenance
                    else "infrastructure_error"
                )
                rec_selected_reader = exc.reader_id or ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'metadata_extraction'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif is_chunking_error:
                is_core_error = False
                is_safety_path_error = False
                err_cat = exc.error_code or "chunking_failed"
                rec_terminal_outcome = (
                    "validation_failed"
                    if is_chunking_empty
                    else "infrastructure_error"
                )
                rec_selected_reader = exc.reader_id or ""
                stage2_halt_tag = f"stage2_halt:{exc.operation or 'chunking'}"
                failed_stage = "ingestion"
                recovery_opts = ["retry", "stop"]
            elif isinstance(exc, AdapterError) and exc.error_code:
                err_cat = exc.error_code
                is_core_error = err_cat.startswith("core_")
                is_safety_path_error = err_cat in stage1_safety_codes
                if is_core_error:
                    recovery_opts = ["retry", "fix_core", "stop"]
                elif is_safety_path_error:
                    recovery_opts = ["retry", "stop"]
                else:
                    recovery_opts = ["fix_input", "stop"]
            elif core_resolution_err_cls is not None and isinstance(exc, core_resolution_err_cls):
                is_core_error = True
                is_safety_path_error = False
                cat_obj = getattr(exc, "category", None)
                err_cat = str(getattr(cat_obj, "value", cat_obj or ""))
                recovery_opts = ["retry", "fix_core", "stop"]
            else:
                ec_attr = getattr(exc, "error_code", "")
                cat_attr = getattr(exc, "category", None)
                if ec_attr:
                    err_cat = str(ec_attr)
                    is_core_error = err_cat.startswith("core_")
                    is_safety_path_error = err_cat in stage1_safety_codes
                    if is_core_error:
                        recovery_opts = ["retry", "fix_core", "stop"]
                    elif is_safety_path_error:
                        recovery_opts = ["retry", "stop"]
                    else:
                        recovery_opts = ["fix_input", "stop"]
                elif cat_attr is not None:
                    is_core_error = True
                    is_safety_path_error = False
                    err_cat = str(getattr(cat_attr, "value", cat_attr))
                    recovery_opts = ["retry", "fix_core", "stop"]
                else:
                    is_core_error = False
                    is_safety_path_error = False
                    err_cat = ""
                    recovery_opts = ["fix_input", "stop"]

            expected_audit_partition = (
                "failed" if rec_terminal_outcome == "validation_failed" else "errors"
            )
            persisted_partition = expected_audit_partition
            if getattr(exc, "_sync_audit_handled", False):
                audit_persisted = bool(getattr(exc, "_sync_audit_persisted", False))
                error_rec_id = str(getattr(exc, "_sync_audit_record_id", "") or "")
            else:
                cfg = self.paths()
                session_audit = self._session_destinations.get("audit", "")
                authorized_audit = (session_audit.strip()
                                    if isinstance(session_audit, str) else "")
                if not authorized_audit:
                    authorized_audit = resolve_authorized_audit_root(cfg)

                audit_persisted = False
                error_rec_id = ""
                audit_safe = False
                if authorized_audit:
                    audit_safe, _audit_unsafe_reason = self._validate_audit_root_safe(
                        authorized_audit, cfg
                    )
                if authorized_audit and audit_safe and Path(authorized_audit).is_dir():
                    try:
                        from dataclasses import replace as _dc_replace
                        from src.living_authenticity.knowledge.governance.audit import AuditWriter
                        from src.living_authenticity.knowledge.governance.audit.narrative import (
                            generate_lifecycle_narrative,
                        )
                        from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
                        from src.living_authenticity.knowledge.governance.audit.persistence import (
                            validate_persistence_receipt,
                        )
                        writer = AuditWriter(authorized_audit)
                        rec_input_hash = prov.input_hash if prov is not None else ""
                        rec_input_hash_source = "input_provenance" if prov is not None and prov.input_hash else ""
                        rec_query_source = f"{prov.source_type}:{prov.input_id}" if prov is not None else ""
                        prov_items = (
                            [
                                f"source_type:{prov.source_type}",
                                f"input_id:{prov.input_id}",
                                f"input_type:{prov.input_type}",
                            ]
                            if prov is not None
                            else []
                        )
                        if stage2_halt_tag:
                            prov_items.append(stage2_halt_tag)
                        rec_provenance = tuple(prov_items)
                        rec_validation_result = (
                            err_cat
                            if ((is_safety_path_error or is_stage2_error) and err_cat)
                            else "FAILED"
                        )
                        base_rec = AuditRecord(
                            record_id="aud-" + uuid.uuid4().hex[:12],
                            run_id=run_id,
                            operating_mode=mode_value,
                            input_hash=rec_input_hash,
                            input_hash_source=rec_input_hash_source,
                            selected_reader=rec_selected_reader,
                            query_source=rec_query_source,
                            terminal_outcome=rec_terminal_outcome,
                            validation_result=rec_validation_result,
                            stop_reason=safe_stop_reason,
                            errors=safe_errors,
                            provenance=rec_provenance,
                            narrative_language=audit_language,
                            resumed_from_run_id=resumed_from_run_id,
                            resumed_from_record_id=resumed_from_record_id,
                        )
                        rec = _dc_replace(
                            base_rec,
                            narrative=generate_lifecycle_narrative(base_rec, language=audit_language),
                        )
                        receipt = writer.append(rec)
                        is_valid, _ = validate_persistence_receipt(
                            receipt,
                            expected_record_id=rec.record_id or None,
                        )
                        if is_valid and receipt.get("persisted") is True:
                            error_rec_id = receipt.get("record_id", "")
                            persisted_partition = str(
                                receipt.get("storage_category", "") or expected_audit_partition
                            )
                            audit_persisted = True
                        else:
                            audit_persisted = False
                    except Exception:
                        audit_persisted = False

                if audit_persisted:
                    audit_msg = (
                        f"validation failure audit persisted ({type(exc).__name__})"
                        if rec_terminal_outcome == "validation_failed"
                        else f"operational error audit persisted ({type(exc).__name__})"
                    )
                    self._sink({
                        "kind": "audit_persisted",
                        "stage": "audit",
                        "run_id": run_id,
                        "persisted": True,
                        "message": audit_msg,
                        "audit_mode": "normal",
                        "audit_partition": persisted_partition,
                        "audit_partitions": [persisted_partition],
                    })
                else:
                    self._sink({
                        "kind": "audit_failed",
                        "stage": "audit",
                        "run_id": run_id,
                        "message": "operational error audit persistence failed",
                        "audit_mode": "unconfigured" if not authorized_audit else "failed",
                        "audit_partition": expected_audit_partition,
                    })

            core_error_details = _extract_safe_core_error_details(exc) if is_core_error else None
            with self._lock:
                existing = self._reports.get(run_id, {})
                effective_terminal_outcome = existing.get(
                    "terminal_outcome", rec_terminal_outcome
                )
                rep = {
                    "run_id": run_id,
                    "accepted": False,
                    "error": type(exc).__name__,
                    "outcome": existing.get("outcome", "FAILED"),
                    "reason": safe_stop_reason,
                    "terminal_outcome": effective_terminal_outcome,
                    "audit_persisted": audit_persisted,
                    "processed": 0,
                    "executed": 0,
                    "held": 0,
                }
                if err_cat:
                    rep["error_code"] = err_cat
                if failed_stage:
                    rep["failed_stage"] = failed_stage
                if resumed_from_run_id:
                    rep["resumed_from_run_id"] = resumed_from_run_id
                if resumed_from_record_id:
                    rep["resumed_from_record_id"] = resumed_from_record_id
                self._reports[run_id] = rep
                self._paused_run = {
                    "run_id": run_id,
                    "error_record_id": error_rec_id,
                    "input_text": input_text,
                    "source_type": source_type,
                    "input_type": input_type,
                    "input_id": resolved_input_id,
                    "input_hash": prov.input_hash if prov is not None else "",
                    "input_provenance_stage": input_prov_stage,
                    "stage1_safety_halt": stage1_safety_failed,
                    "source_mode": mode_value,
                    "retrieval_mode": retrieval_mode,
                    "error": type(exc).__name__,
                    "error_category": err_cat,
                    "error_code": err_cat,
                    "error_message": safe_stop_reason,
                    "recovery_options": recovery_opts,
                    "timestamp": _utcnow(),
                }
                if failed_stage:
                    self._paused_run["failed_stage"] = failed_stage
                if core_error_details is not None:
                    self._paused_run["core_error_details"] = core_error_details
                if resumed_from_run_id:
                    self._paused_run["resumed_from_run_id"] = resumed_from_run_id
                if resumed_from_record_id:
                    self._paused_run["resumed_from_record_id"] = resumed_from_record_id

            rej_ev = {
                "kind": "run_rejected",
                "stage": "paused",
                "run_id": run_id,
                "message": f"run paused on error: {safe_stop_reason}",
                "outcome": "FAILED",
                "terminal_outcome": effective_terminal_outcome,
                "recovery_options": recovery_opts,
                "error_category": err_cat,
            }
            if failed_stage:
                rej_ev["failed_stage"] = failed_stage
            if prov is not None:
                rej_ev["input_id"] = prov.input_id
                rej_ev["input_hash"] = prov.input_hash
            if err_cat:
                rej_ev["error_code"] = err_cat
            if core_error_details is not None:
                rej_ev["core_error_details"] = core_error_details
            self._sink(rej_ev)
        finally:
            with self._lock:
                if self._pending_approval and getattr(self._pending_approval, "run_id", "") == run_id:
                    self._pending_approval.resolve("cancelled")
                    self._pending_approval = None
                if self._pending_vault_sync and self._pending_vault_sync.run_id == run_id:
                    self._pending_vault_sync.retire()
                    self._pending_vault_sync = None
                is_paused = bool(self._paused_run and self._paused_run.get("run_id") == run_id)
                if not is_paused:
                    self.events.seal_run(run_id)
                if self._active_run_id == run_id:
                    self._active_run_id = ""
                self._cancel_flags.discard(run_id)

    def request_cancel(self, run_id):
        """Request cooperative cancellation of the active run.

        Stops at the next safe boundary (between units, or immediately
        before the controlled write). Late requests after completion
        report the actual terminal state instead of pretending to stop.
        Cancellation is recorded through the audit trail (errors/).
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise AdapterError("validation_error", "run_id is required")
        with self._lock:
            if run_id in self._reports:
                return {"run_id": run_id,
                        "status": "already_completed",
                        "reason": "run has already reached a terminal state"}
            if run_id != self._active_run_id:
                raise AdapterError(
                    "validation_error", "unknown or inactive run_id")
            self._cancel_flags.add(run_id)
            if self._pending_approval and getattr(self._pending_approval, "run_id", "") == run_id:
                self._pending_approval.resolve("cancelled")
            if self._pending_vault_sync and self._pending_vault_sync.run_id == run_id:
                self._pending_vault_sync.resolve("cancelled")
        self._sink({"kind": "status", "stage": "cancellation",
                    "message": "cancellation requested"})
        return {"run_id": run_id, "status": "cancel_requested",
                "reason": "cancellation will take effect at the next "
                          "safe boundary"}

    def decide_vault_sync(self, run_id: str, vault_id: str, decision: str, approval_id: str | None = None) -> dict:
        """Validate and record explicit operator decision for pending Vault sync."""
        if not isinstance(run_id, str) or not run_id.strip():
            raise AdapterError("validation_error", "run_id is required")
        if not isinstance(vault_id, str) or not vault_id.strip():
            raise AdapterError("validation_error", "vault_id is required")
        if decision not in ("approve", "reject"):
            raise AdapterError("validation_error", "decision must be 'approve' or 'reject'")

        with self._lock:
            pending = self._pending_vault_sync
            if pending is None or pending.run_id != run_id:
                raise AdapterError("not_found", f"no pending vault sync approval for run_id '{run_id}'")
            if pending.vault_id != vault_id:
                raise AdapterError("unprocessable_entity", f"vault_id mismatch: expected '{pending.vault_id}', got '{vault_id}'")
            if pending.state != ApprovalState.PENDING:
                raise AdapterError("conflict", f"vault sync approval for run '{run_id}' is already {pending.state.value}")

            clean_pending_approval_id = str(pending.approval_id).strip() if pending.approval_id else ""
            if not clean_pending_approval_id:
                raise AdapterError("validation_error", f"pending vault sync approval for run '{run_id}' has no valid approval_id")

            clean_submitted_approval_id = str(approval_id).strip() if approval_id else ""
            if not clean_submitted_approval_id:
                raise AdapterError("validation_error", f"approval_id is required for pending approval on run '{run_id}'")

            if clean_pending_approval_id != clean_submitted_approval_id:
                raise AdapterError("unprocessable_entity", f"approval_id mismatch: expected '{clean_pending_approval_id}', got '{clean_submitted_approval_id}'")

            if decision == "approve":
                if self._vault_sync_session is None:
                    raise AdapterError("conflict", f"VaultSyncSession does not exist; cannot approve vault sync for run '{run_id}'")

                try:
                    res = self._vault_sync_session.resolve_approval(
                        clean_pending_approval_id, "approve", run_id=run_id, vault_id=vault_id
                    )
                    ticket_id = res.get("ticket_id")
                    ticket = getattr(self._vault_sync_session, "_active_ticket", None)
                except Exception as exc:
                    raise AdapterError("conflict", str(exc)) from exc

                if ticket is None:
                    raise AdapterError("conflict", f"failed to obtain valid synchronization ticket for run '{run_id}'")
                if getattr(ticket, "approval_id", None) != clean_pending_approval_id:
                    raise AdapterError("conflict", f"ticket approval_id mismatch: expected '{clean_pending_approval_id}', got '{getattr(ticket, 'approval_id', None)}'")
                if getattr(ticket, "run_id", None) and getattr(ticket, "run_id", None) != run_id:
                    raise AdapterError("conflict", f"ticket run_id mismatch: expected '{run_id}', got '{getattr(ticket, 'run_id', None)}'")
                if getattr(ticket, "vault_id", None) and getattr(ticket, "vault_id", None) != vault_id:
                    raise AdapterError("conflict", f"ticket vault_id mismatch: expected '{vault_id}', got '{getattr(ticket, 'vault_id', None)}'")
                if not getattr(ticket, "is_valid", lambda: False)():
                    raise AdapterError("conflict", f"issued ticket is not valid for run '{run_id}'")

                if not pending.resolve("approve", ticket=ticket):
                    raise AdapterError("conflict", f"vault sync approval for run '{run_id}' is already {pending.state.value}")

            else:  # decision == "reject"
                ticket_id = None
                if self._vault_sync_session is not None:
                    try:
                        self._vault_sync_session.resolve_approval(
                            clean_pending_approval_id, "reject", run_id=run_id, vault_id=vault_id
                        )
                    except Exception as exc:
                        raise AdapterError("conflict", str(exc)) from exc

                if not pending.resolve("reject", ticket=None):
                    raise AdapterError("conflict", f"vault sync approval for run '{run_id}' is already {pending.state.value}")

        return {
            "status": "ok",
            "run_id": run_id,
            "vault_id": vault_id,
            "decision": decision,
            "ticket_id": ticket_id,
        }

    def _cancelled(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._cancel_flags

    @staticmethod
    def _report_summary(report):
        if isinstance(report, dict):
            return dict(report)
        units = list(getattr(report, "units", ()))
        audits = list(getattr(report, "audits", ()))
        receipts = list(getattr(report, "audit_receipts", ()))
        executed_count = sum(
            1 for u in units if getattr(u, "execution_executed", False))
        held_count = sum(
            1 for u in units
            if not getattr(u, "execution_executed", False))

        failed_receipts = [
            r for r in receipts
            if not isinstance(r, dict)
            or not r.get("persisted", False)
            or r.get("durability") in ("failed", "unconfirmed", "unconfigured")
        ]

        # Extract and validate identities for expected audit records.
        # Empty or missing IDs cannot be matched ambiguously.
        missing_record_ids = []
        expected_id_counts = {}
        for rec in audits:
            rec_id = getattr(rec, "record_id", "") if not isinstance(rec, dict) else rec.get("record_id", "")
            if not isinstance(rec_id, str) or not rec_id.strip():
                missing_record_ids.append(rec)
            else:
                clean_id = rec_id.strip()
                expected_id_counts[clean_id] = expected_id_counts.get(clean_id, 0) + 1

        # Extract and validate identities for durable receipts.
        missing_receipt_ids = []
        receipt_id_counts = {}
        surplus_receipts = []
        for r in receipts:
            if not isinstance(r, dict):
                continue
            r_rec_id = r.get("record_id", "")
            if not isinstance(r_rec_id, str) or not r_rec_id.strip():
                missing_receipt_ids.append(r)
            else:
                clean_r_id = r_rec_id.strip()
                if r.get("persisted", False) and r.get("durability") in ("written", "confirmed"):
                    receipt_id_counts[clean_r_id] = receipt_id_counts.get(clean_r_id, 0) + 1
                    if clean_r_id not in expected_id_counts:
                        surplus_receipts.append(r)

        # Bijective checks: no duplicates, no missing receipts, no surplus receipts
        duplicate_expected_ids = [k for k, count in expected_id_counts.items() if count > 1]
        duplicate_receipt_ids = [k for k, count in receipt_id_counts.items() if count > 1]
        unmatched_expected_ids = [k for k in expected_id_counts if k not in receipt_id_counts]

        has_audits = len(audits) > 0 or len(receipts) > 0
        has_identity_errors = bool(missing_record_ids or missing_receipt_ids or duplicate_expected_ids)
        has_matching_errors = bool(
            unmatched_expected_ids
            or duplicate_receipt_ids
            or surplus_receipts
            or len(receipt_id_counts) != len(expected_id_counts)
        )

        all_accounted_and_persisted = (
            has_audits
            and len(audits) > 0
            and len(failed_receipts) == 0
            and not has_identity_errors
            and not has_matching_errors
            and sum(expected_id_counts.values()) == len(audits)
            and sum(receipt_id_counts.values()) == len(audits)
            and len(receipts) == len(audits)
        )
        audit_persisted = bool(all_accounted_and_persisted)

        audit_warning = ""
        if failed_receipts:
            first_fail = failed_receipts[0]
            fail_reason = first_fail.get("reason", "persistence error") if isinstance(first_fail, dict) else "persistence error"
            durability = first_fail.get("durability", "failed") if isinstance(first_fail, dict) else "failed"
            if durability == "unconfigured":
                audit_warning = (
                    "Audit infrastructure is unconfigured; audit records could "
                    "not be durably recorded."
                )
            elif executed_count > 0:
                audit_warning = (
                    f"Staging artifact created, but {len(failed_receipts)} "
                    f"audit record(s) failed to persist to disk: {fail_reason}"
                )
            else:
                audit_warning = (
                    f"Proposal held, but {len(failed_receipts)} "
                    f"audit record(s) failed to persist to disk: {fail_reason}"
                )
        elif missing_record_ids or missing_receipt_ids:
            audit_warning = (
                "Audit accounting error: expected audit record or persistence receipt "
                "lacks a valid, unambiguous record identity."
            )
        elif duplicate_expected_ids:
            audit_warning = (
                f"Audit accounting error: ambiguous expected audit records with duplicate "
                f"record ID(s): {', '.join(sorted(duplicate_expected_ids))}."
            )
        elif duplicate_receipt_ids:
            if unmatched_expected_ids:
                audit_warning = (
                    f"{len(unmatched_expected_ids)} expected audit record(s) missing durable persistence receipt, "
                    f"and duplicate receipt(s) detected for record ID(s): {', '.join(sorted(duplicate_receipt_ids))}."
                )
            else:
                audit_warning = (
                    f"Audit receipt accounting error: duplicate or surplus persistence receipt(s) "
                    f"detected for record ID(s): {', '.join(sorted(duplicate_receipt_ids))}; accounting is not unique."
                )
        elif unmatched_expected_ids:
            if executed_count > 0:
                audit_warning = (
                    f"Staging artifact created, but {len(unmatched_expected_ids)} "
                    f"expected audit record(s) missing durable persistence receipt; persistence is incomplete."
                )
            else:
                audit_warning = (
                    f"{len(unmatched_expected_ids)} expected audit record(s) missing durable "
                    f"persistence receipt; persistence is incomplete."
                )
        elif surplus_receipts:
            surplus_ids = [r.get("record_id", "") for r in surplus_receipts if isinstance(r, dict)]
            audit_warning = (
                f"Audit receipt accounting error: surplus persistence receipt(s) with "
                f"unmatchable record ID(s): {', '.join(sorted(surplus_ids))}."
            )
        elif not has_audits and len(units) > 0:
            audit_warning = "No audit records were constructed or persisted for this run."

        has_emergency = any(isinstance(r, dict) and r.get("emergency") for r in receipts)
        if has_emergency and not audit_warning:
            audit_warning = (
                "Primary audit persistence failed; durable emergency operational record "
                "written to errors partition (audit_emergency.jsonl)."
            )

        audit_status = (
            "emergency_persisted"
            if has_emergency
            else ("persistence_failed" if not audit_persisted else "normal_persisted")
        )
        audit_mode = (
            "emergency"
            if has_emergency
            else ("failed" if not audit_persisted else "normal")
        )

        run_outcome = str(getattr(report, "run_outcome", ""))
        accepted = bool(getattr(report, "accepted", False))
        is_terminal_success = bool(accepted and run_outcome == "full_success")
        return {
            "run_id": "",
            "accepted": accepted,
            "reason": str(getattr(report, "rejection_reason", "")),
            "rejection_check": str(getattr(report, "rejection_check", "")),
            "processed": int(getattr(report, "files_processed", 0)),
            "executed": executed_count,
            "held": held_count,
            "audit_persisted": audit_persisted,
            "audit_warning": audit_warning,
            "audit_status": audit_status,
            "audit_mode": audit_mode,
            "run_outcome": run_outcome,
            "is_terminal_success": is_terminal_success,
            "files_seen": int(getattr(report, "files_seen", 0)),
            "files_failed": int(getattr(report, "files_failed", 0)),
            "files_failed_operational": int(getattr(report, "files_failed_operational", 0)),
            "files_failed_validation": int(getattr(report, "files_failed_validation", 0)),
            "files_skipped": int(getattr(report, "files_skipped", 0)),
            "units_attempted": int(getattr(report, "units_attempted", len(units))),
            "units_cancelled": sum(1 for u in units if getattr(u, "outcome", "") == "cancelled"),
            "units_failed_operational": int(getattr(report, "units_failed_operational", 0)),
            "recoverable_errors": int(getattr(report, "recoverable_errors", 0)),
            "resumed_from_run_id": str(getattr(report, "resumed_from_run_id", "")),
            "resumed_from_record_id": str(getattr(report, "resumed_from_record_id", "")),
        }

    def run_status(self, run_id):
        with self._lock:
            summary = dict(self._reports.get(run_id, {}))
            summary["run_id"] = run_id
            summary["active"] = run_id == self._active_run_id
        return summary

    def _load_knowledge_corpus(
        self,
        mode_value,
        pipeline,
        paths,
        run_id="",
        validated_core=None,
        include_vault_context: bool = True,
    ):
        """Load corpus units, core units, and optional vault context according to mode.

        Test Mode ("examples"):
        - Evaluates strictly against built-in synthetic examples:
          `examples/bounded_local_integration/corpus` and `core`.
        - NEVER reads, discovers, indexes, or touches the personal Vault.
        - vault_context is None.

        Vault Mode ("personal_vault"):
        - Evaluates against the researcher's configured personal Obsidian Vault
          (`session_destination("vault")` or `paths["obsidian"]["vault"]`).
        - Discovers notes via `scan_vault_files(vault_root)` (failing closed when
          `scan_truncated=True`) and ingests them via `_ingest_vault_files`.
        - Ingests Core notes via `resolve_vault_core_root(vault_root)` / `validate_and_load_core`.
        - Provides informational bounded context via `read_vault_context(vault_root)`.
        - If unconfigured or empty, reports honest status and runs against empty baseline.
        """
        from Config.settings import ROOT as REPOSITORY_ROOT
        from src.living_authenticity.knowledge.integration.indexing import ingest_units

        if mode_value == "examples":
            from src.living_authenticity.knowledge.vault.core_validator import (
                validate_and_load_core,
            )
            examples_root = Path(REPOSITORY_ROOT) / "examples" / "bounded_local_integration"
            corpus_dir = examples_root / "corpus"
            corpus_units = []
            if corpus_dir.is_dir():
                try:
                    corpus_units = ingest_units(str(corpus_dir), pipeline, max_files=50)
                except Exception:
                    corpus_units = []
            if validated_core is not None:
                core_units = list(validated_core.units)
            else:
                c_res = validate_and_load_core("examples", paths=paths, pipeline=pipeline)
                core_units = list(c_res.units)
            self._sink({
                "kind": "status",
                "stage": "retrieval",
                "run_id": run_id,
                "message": (
                    f"Test Mode: evaluated against synthetic examples "
                    f"({len(corpus_units)} corpus unit(s), {len(core_units)} core unit(s))"
                ),
            })
            return corpus_units, core_units, None

        # Vault Mode ("personal_vault")
        from src.living_authenticity.knowledge.vault.context import (
            _ingest_vault_files,
            read_vault_context,
            resolve_vault_core_root,
            scan_vault_files,
        )
        vault_root = (
            self.session_destination("vault")
            or paths.get("obsidian", {}).get("vault", "")
            or paths.get("vault", {}).get("root", "")
        )
        if isinstance(vault_root, str) and vault_root.strip():
            from src.living_authenticity.security.path_boundary import (
                find_symlink_component as _find_symlink_component,
                is_symlink_or_junction as _is_symlink_or_junction,
            )
            if (
                _find_symlink_component(vault_root) is not None
                or _is_symlink_or_junction(vault_root)
            ):
                raise AdapterError(
                    "validation_error",
                    "Vault Mode: configured Vault root contains a symlink or junction",
                    error_code="snapshot_integrity_failure",
                )
        if not vault_root or not Path(vault_root).is_dir():
            raise AdapterError(
                "validation_error",
                "Vault Mode: configured Vault folder is missing or not a directory",
                error_code="missing_vault_root",
            )

        try:
            scan = scan_vault_files(vault_root)
            if scan.scan_truncated:
                msg = (
                    "Vault Mode: Vault scan truncated because traversal entry budget was exceeded "
                    f"({scan.unprocessed_entries} unprocessed entry/entries); refusing incomplete lexical retrieval."
                )
                self._sink({
                    "kind": "status",
                    "stage": "retrieval",
                    "operation": "vault_discovery",
                    "phase": "failed",
                    "run_id": run_id,
                    "error_code": "snapshot_integrity_failure",
                    "scan_truncated": True,
                    "unprocessed_entries": scan.unprocessed_entries,
                    "message": msg,
                })
                raise AdapterError(
                    "validation_error",
                    msg,
                    error_code="snapshot_integrity_failure",
                )
            vault_units, vault_files, vault_skipped = _ingest_vault_files(
                scan.files, scan.files_skipped, pipeline
            )
        except AdapterError:
            raise
        except Exception as exc:
            from src.living_authenticity.security.diagnostic import sanitize_diagnostic_text
            safe_msg = sanitize_diagnostic_text(f"Vault Mode: failed reading vault units ({exc})")
            raise AdapterError(
                "validation_error",
                safe_msg,
                error_code="index_corrupted_or_unreadable",
            ) from exc

        if validated_core is not None:
            core_units = list(validated_core.units)
        else:
            from src.living_authenticity.knowledge.vault.core_validator import (
                validate_and_load_core,
            )
            c_res = validate_and_load_core("personal_vault", paths=paths, pipeline=pipeline, vault_root=vault_root)
            core_units = list(c_res.units)

        vault_context = None
        if include_vault_context:
            try:
                excerpts, _ = read_vault_context(vault_root)
                if excerpts:
                    vault_context = excerpts
            except Exception:
                vault_context = None

        self._sink({
            "kind": "status",
            "stage": "retrieval",
            "run_id": run_id,
            "message": (
                f"Vault Mode: evaluated against authentic Vault "
                f"({len(vault_units)} vault unit(s), {len(core_units)} core unit(s), {vault_files} file(s) discovered, {vault_skipped} skipped)"
            ),
        })
        if vault_skipped > 0:
            self._sink({
                "kind": "status",
                "stage": "retrieval",
                "run_id": run_id,
                "message": (
                    f"Vault note discovery: {vault_files} note(s) included, "
                    f"{vault_skipped} note(s) skipped (hidden, symlinked, unreadable, or over resource limits)."
                ),
            })
        return list(vault_units), core_units, vault_context

    def _persist_sync_error_audit(
        self,
        *,
        paths: dict,
        run_id: str,
        mode_value: str,
        active_vault_id: str,
        raw_error: object,
        report_prefix: str,
        error_code: str = "",
        resumed_from_run_id: str = "",
        resumed_from_record_id: str = "",
    ) -> NoReturn:
        """Sanitize, persist to errors/ (verified), populate report, and fail closed."""
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_authorized_audit_root,
        )
        from src.living_authenticity.security.diagnostic import safe_exception_diagnostic

        safe_reason, safe_errs = safe_exception_diagnostic(
            raw_error, stage="synchronization", category="operational_error"
        )
        session_audit = self._session_destinations.get("audit", "")
        auth_audit = session_audit.strip() if isinstance(session_audit, str) else ""
        if not auth_audit:
            auth_audit = resolve_authorized_audit_root(paths)
        audit_persisted = False
        error_rec_id = ""
        if auth_audit and Path(auth_audit).is_dir():
            try:
                from src.living_authenticity.knowledge.governance.audit import AuditWriter
                from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
                from src.living_authenticity.knowledge.governance.audit.persistence import (
                    validate_persistence_receipt,
                )

                writer = AuditWriter(auth_audit)
                rec = AuditRecord(
                    run_id=run_id,
                    operating_mode=mode_value,
                    vault_id=active_vault_id,
                    terminal_outcome="infrastructure_error",
                    validation_result="FAILED",
                    stop_reason=safe_reason,
                    errors=safe_errs,
                    resumed_from_run_id=resumed_from_run_id,
                    resumed_from_record_id=resumed_from_record_id,
                )
                receipt = writer.append(rec)
                is_valid, _ = validate_persistence_receipt(
                    receipt, expected_record_id=rec.record_id or None
                )
                if is_valid and isinstance(receipt, dict) and receipt.get("persisted") is True:
                    error_rec_id = str(receipt.get("record_id", "") or "")
                    audit_persisted = True
                else:
                    audit_persisted = False
            except Exception:
                audit_persisted = False

        if audit_persisted:
            self._sink({
                "kind": "audit_persisted",
                "stage": "audit",
                "run_id": run_id,
                "persisted": True,
                "message": "synchronization error audit persisted (errors partition)",
                "audit_mode": "normal",
                "audit_partition": "errors",
                "audit_partitions": ["errors"],
            })
        else:
            self._sink({
                "kind": "audit_failed",
                "stage": "audit",
                "run_id": run_id,
                "message": "synchronization error audit persistence failed",
                "audit_mode": "unconfigured" if not auth_audit else "failed",
                "audit_partition": "errors",
            })

        with self._lock:
            rep = {
                "run_id": run_id,
                "accepted": False,
                "outcome": "FAILED",
                "reason": f"{report_prefix}: {safe_reason}",
                "processed": 0,
                "executed": 0,
                "held": 0,
                "terminal_outcome": "infrastructure_error",
                "audit_persisted": audit_persisted,
            }
            if error_code:
                rep["error_code"] = error_code
            self._reports[run_id] = rep
        err = AdapterError(
            "validation_error",
            f"{report_prefix}: {safe_reason}",
            error_code=error_code,
        )
        setattr(err, "_sync_audit_handled", True)
        setattr(err, "_sync_audit_persisted", audit_persisted)
        setattr(err, "_sync_audit_record_id", error_rec_id)
        raise err

    def _build_localization_status_event(
        self,
        *,
        run_id: str,
        staging_language: str,
        audit_language: str,
    ) -> dict:
        """Build an accurate localization status payload distinguishing domain settings,
        source-language preservation, on-demand provider availability, and automatic execution.
        """
        cfg = self.llm_config()
        section = (
            cfg.get("llm")
            if isinstance(cfg, dict) and isinstance(cfg.get("llm"), dict)
            else (cfg if isinstance(cfg, dict) else {})
        )
        raw_provider = section.get("provider", "") if isinstance(section, dict) else ""
        provider_name = (
            raw_provider.strip().lower() if isinstance(raw_provider, str) else ""
        ) or "disabled"
        raw_model = section.get("model", "") if isinstance(section, dict) else ""
        model_name = raw_model.strip() if isinstance(raw_model, str) else ""

        if provider_name == "ollama" and model_name:
            provider_key = "ollama"
            provider_available = True
            provider_phrase = (
                f"on-demand translation provider configured (ollama/{model_name}); "
                "automatic translation of source knowledge is disabled"
            )
        elif provider_name == "ollama":
            provider_key = "ollama_incomplete"
            provider_available = False
            provider_phrase = (
                "ollama provider configured without a model "
                "(on-demand LLM translation unavailable; deterministic audit narrative localization remains available); "
                "automatic translation of source knowledge is disabled"
            )
        elif provider_name == "cloud":
            provider_key = "cloud_privacy_blocked"
            provider_available = False
            provider_phrase = (
                "cloud provider is privacy-blocked for on-demand translation "
                "(deterministic audit narrative localization remains available); "
                "automatic translation of source knowledge is disabled"
            )
        else:
            provider_key = "none"
            provider_available = False
            provider_phrase = (
                "no LLM translation provider is configured "
                "(deterministic audit narrative localization remains available); "
                "automatic translation of source knowledge is disabled"
            )

        return {
            "kind": "status",
            "stage": "localization",
            "run_id": run_id,
            "staging_language": staging_language,
            "audit_language": audit_language,
            "audit_narrative_language": audit_language,
            "staging_preserves_source_language": True,
            "auto_translation_executed": False,
            "translation_provider": provider_key,
            "translation_provider_available": provider_available,
            "message": (
                f"requested content languages: staging={staging_language} "
                "(preference recorded; source knowledge language preserved without automatic translation), "
                f"audit={audit_language} (audit narratives follow {audit_language}); "
                f"{provider_phrase}"
            ),
        }

    def _verify_validated_payload(self, validated_payload: Any, mode_value: str) -> None:
        """Fail-closed in-process contract check on ValidatedInputPayload.

        Guards against accidental internal misuse, cross-instance mixing, and
        mode mismatch. NOT a cryptographic defense against hostile code already
        executing inside the Python process.
        """
        from src.living_authenticity.knowledge.input.processor import (
            ValidatedInputPayload,
            _VALIDATION_SEAL,
        )

        if not isinstance(validated_payload, ValidatedInputPayload):
            raise AdapterError(
                "validation_error",
                "invalid or unverified ValidatedInputPayload",
                error_code="invalid_input_provenance",
            )
        if validated_payload._seal is not _VALIDATION_SEAL:
            raise AdapterError(
                "validation_error",
                "unsealed ValidatedInputPayload rejected",
                error_code="invalid_input_provenance",
            )
        if validated_payload.safety_check._authority_token is not self._safety_check_token:
            raise AdapterError(
                "validation_error",
                "ValidatedInputPayload safety token does not belong to this Launcher instance",
                error_code="invalid_input_provenance",
            )
        if (
            validated_payload.provenance.operating_mode != mode_value
            or validated_payload.safety_check.operating_mode != mode_value
        ):
            raise AdapterError(
                "validation_error",
                "ValidatedInputPayload operating_mode does not match requested mode",
                error_code="invalid_input_provenance",
            )

    def _execute_validated_run(
        self,
        validated_payload,
        *,
        run_id,
        mode_value,
        retrieval_mode="lexical",
        staging_language="en",
        audit_language="en",
        resumed_from_run_id="",
        resumed_from_record_id="",
    ):
        """Production handoff from Stage 1 (_run_thread) into _execute_run."""
        self._verify_validated_payload(validated_payload, mode_value)
        return self._execute_run(
            run_id,
            validated_payload.text,
            mode_value,
            retrieval_mode=retrieval_mode,
            staging_language=staging_language,
            audit_language=audit_language,
            input_provenance=validated_payload.provenance,
            resumed_from_run_id=resumed_from_run_id,
            resumed_from_record_id=resumed_from_record_id,
            validated_payload=validated_payload,
            emit_localization_status=False,
        )

    def _execute_run(self, run_id, input_text, mode_value,
                     retrieval_mode="lexical", staging_language="en",
                     audit_language="en", input_provenance=None,
                     resumed_from_run_id="", resumed_from_record_id="",
                     validated_payload=None, emit_localization_status=True):
        if validated_payload is not None:
            self._verify_validated_payload(validated_payload, mode_value)
            if validated_payload.text != input_text:
                raise AdapterError(
                    "validation_error",
                    "ValidatedInputPayload text does not match input_text",
                    error_code="invalid_input_provenance",
                )
            if validated_payload.provenance != input_provenance:
                raise AdapterError(
                    "validation_error",
                    "ValidatedInputPayload provenance does not match input_provenance",
                    error_code="invalid_input_provenance",
                )
            input_text = validated_payload.text
            input_provenance = validated_payload.provenance
        with self._lock:
            if not self._active_run_id and run_id:
                self._active_run_id = run_id
        from src.living_authenticity.knowledge import integration as _integration
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_authorized_audit_failed,
            resolve_authorized_audit_passed,
            resolve_authorized_audit_root,
            resolve_authorized_staging_root,
            resolve_guarded_roots,
        )
        from src.living_authenticity.knowledge.orchestration import (
            EvidenceFirstPipeline,
        )

        paths = self.paths()
        from src.living_authenticity.knowledge.analysis.retrieval.strategy import (
            RetrievalStrategyRegistry,
            UnsupportedStrategyError,
        )

        # Step 0: Authoritative Pre-Flight Core Validation
        from src.living_authenticity.knowledge.vault.core_validator import (
            validate_and_load_core,
            CoreResolutionError,
        )
        vault_dest = (
            self.session_destination("vault")
            or paths.get("obsidian", {}).get("vault", "")
            or paths.get("vault", {}).get("root", "")
        )
        examples_dest = paths.get("examples", {}).get("root", "")
        self._sink({
            "kind": "stage_started",
            "stage": "core_preflight",
            "run_id": run_id,
            "message": f"validating authoritative Core (mode={mode_value})",
        })
        core_pipe = EvidenceFirstPipeline(stage_observer=None)
        validated_core = validate_and_load_core(
            mode_value=mode_value,
            paths=paths,
            vault_root=vault_dest,
            examples_root=examples_dest,
            pipeline=core_pipe,
        )
        self._sink({
            "kind": "stage_completed",
            "stage": "core_preflight",
            "run_id": run_id,
            "message": f"authoritative Core validated: '{validated_core.title}' ({len(validated_core.units)} unit(s), sha256={validated_core.sha256[:12]})",
            "core_id": validated_core.core_id,
            "core_title": validated_core.title,
            "core_sha256": validated_core.sha256,
        })

        # Knowledge-language contract (honest). Audit narratives follow
        # audit_language (en/fa); staging_language is recorded as preference
        # metadata while source knowledge and Staging drafts preserve their
        # original source language without automatic translation.
        # Emitted here only for direct _execute_run() callers; _run_thread()
        # emits it once during Stage 1 and passes emit_localization_status=False.
        if emit_localization_status:
            self._sink(
                self._build_localization_status_event(
                    run_id=run_id,
                    staging_language=staging_language,
                    audit_language=audit_language,
                )
            )

        custom_pipe = (
            self._pipeline_factory(self._sink)
            if self._pipeline_factory is not None
            else None
        )
        ingestion_pipe = (
            custom_pipe
            if custom_pipe is not None
            else EvidenceFirstPipeline(stage_observer=self._sink)
        )
        from src.living_authenticity.knowledge.input.processor import (
            _sanitize_input_type,
            _sanitize_source_type,
            is_input_type_allowed_for_source,
            is_supported_input_type,
            is_supported_source_type,
            is_valid_input_id,
        )

        prov_source_type = (
            getattr(input_provenance, "source_type", None)
            if input_provenance is not None
            else None
        )
        if not isinstance(prov_source_type, str) or not is_supported_source_type(prov_source_type):
            safe_src = _sanitize_source_type(prov_source_type)
            raise AdapterError(
                "validation_error",
                f"unsupported source_type '{safe_src}': only 'chat_input' is currently accepted",
                error_code="unsupported_source_type",
            )
        prov_input_id = getattr(input_provenance, "input_id", None)
        if not isinstance(prov_input_id, str) or not is_valid_input_id(prov_input_id):
            raise AdapterError(
                "validation_error",
                "invalid or missing input_id in input provenance",
                error_code="invalid_input_provenance",
            )
        prov_input_type = getattr(input_provenance, "input_type", None)
        if (
            not isinstance(prov_input_type, str)
            or not is_supported_input_type(prov_input_type)
            or not is_input_type_allowed_for_source(prov_source_type, prov_input_type)
        ):
            safe_type = _sanitize_input_type(prov_input_type)
            raise AdapterError(
                "validation_error",
                f"unsupported input_type '{safe_type}': only 'text' is currently accepted",
                error_code="unsupported_input_type",
            )
        source_label = f"{prov_source_type}:{prov_input_id}"

        # Defensive Pre-Stage-2 path boundary safety guard (never passes empty strings)
        self._run_path_boundary_safety_checks(mode_value, paths)

        prov_hash = getattr(input_provenance, "input_hash", "") or ""
        short_hash = prov_hash[:12] if isinstance(prov_hash, str) and prov_hash else ""
        self._sink({
            "kind": "status",
            "stage": "input",
            "operation": "handoff",
            "phase": "completed",
            "run_id": run_id,
            "source_type": prov_source_type,
            "input_type": prov_input_type,
            "input_id": prov_input_id,
            "input_hash": prov_hash,
            "checked": "stage1_to_stage2_handoff",
            "observed": f"id={prov_input_id}, sha256={short_hash}, source={prov_source_type}, type={prov_input_type}",
            "rule": "validated_payload_and_safety_checks_passed",
            "result": "handoff",
            "reason": "all Stage 1 validation, provenance, safety, and Core gates passed",
            "next_step": "ingestion",
            "trace_key": "handoff.input_to_ingestion",
            "trace_data": {
                "input_id": prov_input_id,
                "short_hash": short_hash,
                "source_type": prov_source_type,
                "input_type": prov_input_type,
            },
            "message": f"handing off validated payload ({prov_input_id}, sha256:{short_hash}) from INPUT to INGESTION",
        })

        self._sink(
            {
                "kind": "stage_started",
                "stage": "ingestion",
                "run_id": run_id,
                "message": "ingesting and extracting knowledge units",
            }
        )
        kind = prov_source_type
        if hasattr(ingestion_pipe, "ingestion"):
            ingestion_pipe.ingestion.phased = True
        try:
            from src.living_authenticity.knowledge.governance.audit.clock import (
                local_now_iso,
            )
            ingestion = ingestion_pipe.ingestion.ingest_text(
                input_text,
                source=source_label,
                kind=kind,
                observer=self._sink,
                input_provenance=input_provenance,
                phased=True,
                interactive_only=True,
                registration_date=local_now_iso()[:10],
            )
        except Exception as ing_exc:
            from src.living_authenticity.security.diagnostic import (
                sanitize_diagnostic_text,
            )
            fail_op = str(getattr(ing_exc, "operation", "") or "reader_selection")
            fail_code = str(getattr(ing_exc, "error_code", "") or "ingestion_failed")
            fail_reader_id = str(getattr(ing_exc, "reader_id", "") or "")
            fail_reader_class = str(getattr(ing_exc, "reader_class", "") or "")
            fail_ev = {
                "kind": "stage_failed",
                "stage": "ingestion",
                "operation": fail_op,
                "run_id": run_id,
                "error_code": fail_code,
                "source_type": prov_source_type,
                "input_id": prov_input_id,
                "input_hash": prov_hash,
                "message": sanitize_diagnostic_text(str(ing_exc)) or type(ing_exc).__name__,
            }
            if fail_reader_id:
                fail_ev["reader_id"] = fail_reader_id
            if fail_reader_class:
                fail_ev["reader"] = fail_reader_class
            self._sink(fail_ev)
            raise
        note_meta_obj = getattr(ingestion, "note_metadata", None)
        chunk_records_obj = getattr(ingestion, "chunk_records", None)
        if note_meta_obj is not None:
            with self._lock:
                self._live_metadata_note = (run_id, note_meta_obj)
                self._live_metadata_staging_language = (
                    "fa" if staging_language == "fa" else "en"
                )
        if isinstance(chunk_records_obj, (list, tuple)) and chunk_records_obj:
            with self._lock:
                self._live_chunk_preview = (
                    run_id,
                    tuple(chunk_records_obj),
                    "fa" if staging_language == "fa" else "en",
                )
        self._sink(
            {
                "kind": "stage_completed",
                "stage": "ingestion",
                "run_id": run_id,
                "message": (
                    f"ingestion completed ({len(ingestion.knowledge_units)} unit(s) extracted)"
                ),
            }
        )

        vector_components = None
        vector_service = None
        vector_retriever = None
        temporary_cache = None
        expected = 0
        got = 0
        sync_requested = False
        sync_decision = None
        snapshot_stale = False
        index_fresh = True
        snapshot_verified = True
        sync_authorized = False

        self._sink({
            "kind": "status",
            "stage": "retrieval",
            "operation": "retrieval_method_validation",
            "phase": "started",
            "run_id": run_id,
            "message": f"validating retrieval method '{retrieval_mode}' readiness",
        })
        retrieval_val_emitted_failed = False
        try:
            strategy_defn = RetrievalStrategyRegistry().validate(retrieval_mode)
            effective_retrieval = strategy_defn.name
            if effective_retrieval == "semantic":
                vector_db = (
                    self.session_destination("vector_db")
                    or paths.get("vector_db", {}).get("lancedb", "")
                    or paths.get("vector_db", {}).get("root", "")
                )
                if not vector_db:
                    raise AdapterError(
                        "validation_error",
                        "semantic retrieval requested but no vector database selected",
                    )
        except Exception as exc:
            retrieval_val_emitted_failed = True
            self._sink({
                "kind": "status",
                "stage": "retrieval",
                "operation": "retrieval_method_validation",
                "phase": "failed",
                "run_id": run_id,
                "error_code": "retrieval_readiness_failed",
                "message": f"retrieval method validation failed: {exc}",
            })
            if isinstance(exc, UnsupportedStrategyError):
                raise AdapterError("validation_error", str(exc))
            raise

        if effective_retrieval == "semantic":
            from src.living_authenticity.knowledge.integration import (
                vector as _vector,
            )

            vector_db = (
                self.session_destination("vector_db")
                or paths.get("vector_db", {}).get("lancedb", "")
                or paths.get("vector_db", {}).get("root", "")
            )
            if not vector_db:
                raise AdapterError(
                    "validation_error",
                    "semantic retrieval requested but no vector database selected",
                )
            vault_dest = (
                self.session_destination("vault")
                or paths.get("obsidian", {}).get("vault", "")
                or paths.get("vault", {}).get("root", "")
            )
            audit_dest = (
                self.session_destination("audit")
                or paths.get("audit", {}).get("root", "")
            )
            staging_dest = (
                self.session_destination("staging")
                or paths.get("staging", {}).get("root", "")
            )
            eligible, reason, _check = _vector.check_vector_store_eligible(
                vector_db,
                _vector.resolve_production_vector_db(paths) if mode_value == "examples" else "",
                vault_root=vault_dest,
                audit_root=audit_dest,
                staging_root=staging_dest,
                allow_test_output=self._is_test_mode,
            )
            if not eligible:
                err_c = (
                    "snapshot_integrity_failure"
                    if any(tok in reason.lower() for tok in ("symlink", "junction", "outside"))
                    else ""
                )
                raise AdapterError(
                    "validation_error",
                    f"semantic retrieval requested but vector database is not eligible: {reason}",
                    error_code=err_c,
                )
            if mode_value == "personal_vault" and not vault_dest:
                raise AdapterError(
                    "validation_error",
                    "semantic retrieval in Vault mode requires a configured Vault",
                )

            vdb_boundary = None
            if mode_value == "personal_vault" and vault_dest:
                from src.living_authenticity.knowledge.vault.identity import (
                    compute_vault_id,
                    resolve_vault_index_dir,
                )
                from src.living_authenticity.security.path_boundary import (
                    PathBoundary as _PathBoundary,
                    PathOutsideBoundaryError as _PathOutsideBoundaryError,
                    PathSymlinkError as _PathSymlinkError,
                    validate_no_symlink_path as _validate_no_symlink_path,
                )
                try:
                    v_canonical = _validate_no_symlink_path(
                        vault_dest,
                        must_exist=True,
                        must_be_dir=True,
                    )
                    vdb_canonical = _validate_no_symlink_path(
                        vector_db,
                        must_exist=False,
                        must_be_dir=True,
                    )
                    active_vault_id = compute_vault_id(str(v_canonical))
                    target_dir_path = resolve_vault_index_dir(
                        str(vdb_canonical), str(v_canonical)
                    )
                    vdb_boundary = _PathBoundary(str(vdb_canonical))
                    vdb_boundary.validate_no_symlink(
                        target_dir_path,
                        must_exist=False,
                        must_be_dir=True,
                        check_children=True,
                    )
                    target_vector_db = str(target_dir_path)
                except (_PathSymlinkError, _PathOutsideBoundaryError, ValueError) as exc:
                    raise AdapterError(
                        "validation_error",
                        f"semantic retrieval path security check failed: {exc}",
                        error_code="snapshot_integrity_failure",
                    ) from exc

                session_inst = self._vault_sync_session_instance
                session_active = (
                    session_inst is not None
                    and session_inst is not _UNSET_SYNC_SESSION
                    and session_inst.is_authorized
                    and session_inst.vault_root == str(v_canonical)
                )
                if session_active:
                    sync_authorized = True
                    try:
                        changes = self._vault_sync_session.check_changes()
                    except Exception as exc:
                        raise AdapterError(
                            "validation_error",
                            f"Vault vector index freshness check failed: {exc}",
                            error_code=str(getattr(exc, "error_code", "") or "index_corrupted_or_unreadable"),
                        ) from exc

                    if not changes.get("core_valid", True):
                        raise AdapterError(
                            "validation_error",
                            str(changes.get("core_error") or "Authoritative Core validation failed during sync check"),
                            error_code=str(changes.get("core_error_category") or "core_identity_unverified"),
                        )

                    if changes.get("stale", False):
                        sync_requested = True
                        app_req = self._vault_sync_session.request_approval(run_id=run_id)
                        req_approval_id = str(app_req.get("approval_id", "")).strip() if isinstance(app_req, dict) else ""
                        if not req_approval_id:
                            raise AdapterError(
                                "validation_error",
                                f"Vault synchronization approval request failed to generate a valid approval_id for run '{run_id}'",
                            )
                        pending = _PendingSyncApproval(
                            run_id=run_id,
                            vault_id=active_vault_id,
                            vault_root=str(Path(vault_dest).resolve()),
                            diff=changes,
                            manifest=getattr(self._vault_sync_session, "_manifest", {}),
                            approval_id=req_approval_id,
                        )
                        with self._lock:
                            self._pending_vault_sync = pending

                        self._sink({
                            "kind": "sync_approval_required",
                            "stage": "synchronization",
                            "run_id": run_id,
                            "vault_id": active_vault_id,
                            "approval_id": req_approval_id,
                            "message": (
                                f"Vault changes detected ({len(changes.get('added', []))} added, "
                                f"{len(changes.get('modified', []))} modified, "
                                f"{len(changes.get('removed', []))} removed). "
                                "Explicit synchronization approval required."
                            ),
                            "diff": changes,
                        })

                        # Wait for human decision or cancellation
                        while not pending.wait(timeout=0.25):
                            if self._cancelled(run_id):
                                pending.resolve("cancelled")
                                break

                        if pending.state == ApprovalState.CANCELLED or self._cancelled(run_id):
                            decision = "cancelled"
                        elif pending.state == ApprovalState.APPROVED:
                            decision = "approve"
                        elif pending.state == ApprovalState.REJECTED:
                            decision = "reject"
                        else:
                            decision = "cancelled"

                        sync_decision = decision
                        if decision == "approve":
                            # Atomic transition to reconciling before running reconcile
                            if not pending.transition_to_reconciling():
                                decision = "cancelled"
                            else:
                                self._sink({
                                    "kind": "status",
                                    "stage": "synchronization",
                                    "status": "reconciling",
                                    "run_id": run_id,
                                    "vault_id": active_vault_id,
                                    "message": "User approved persistent index synchronization; updating index explicitly.",
                                })
                                try:
                                    reconcile_res = self._vault_sync_session.reconcile(ticket=pending.ticket)
                                except Exception as exc:
                                    self._persist_sync_error_audit(
                                        paths=paths,
                                        run_id=run_id,
                                        mode_value=mode_value,
                                        active_vault_id=active_vault_id,
                                        raw_error=exc,
                                        report_prefix="Vault vector index reconciliation failed",
                                        error_code=str(getattr(exc, "error_code", "") or "index_corrupted_or_unreadable"),
                                        resumed_from_run_id=resumed_from_run_id,
                                        resumed_from_record_id=resumed_from_record_id,
                                    )

                                if not reconcile_res.get("fresh", False):
                                    raw_err = reconcile_res.get("error") or "reconciliation failed to produce a fresh index"
                                    self._persist_sync_error_audit(
                                        paths=paths,
                                        run_id=run_id,
                                        mode_value=mode_value,
                                        active_vault_id=active_vault_id,
                                        raw_error=raw_err,
                                        report_prefix="Vault vector index is not fresh",
                                        error_code=str(reconcile_res.get("error_code", "") or "snapshot_stale"),
                                        resumed_from_run_id=resumed_from_run_id,
                                        resumed_from_record_id=resumed_from_record_id,
                                    )

                                snapshot_stale = False
                                index_fresh = True
                                snapshot_verified = True
                                if self._cancelled(run_id):
                                    decision = "cancelled"

                        if decision == "reject":
                            # G.2: Permit strictly read-only Snapshot Fallback ONLY on ordinary-note staleness
                            # after Core and snapshot baseline verification pass; fail closed on Core/integrity errors.
                            from src.living_authenticity.knowledge.vault.sync import (
                                verify_snapshot_fallback_eligibility,
                            )
                            fallback = verify_snapshot_fallback_eligibility(
                                vault_dest,
                                vector_db,
                                validated_core=validated_core,
                                pipeline=core_pipe,
                            )
                            if (
                                changes.get("core_changed", False)
                                or not changes.get("core_valid", True)
                                or not fallback.get("usable", False)
                            ):
                                fail_code = str(
                                    fallback.get("error_code")
                                    or ("core_hash_mismatch" if changes.get("core_changed") else "snapshot_integrity_failure")
                                )
                                fail_reason = str(
                                    fallback.get("reason")
                                    or changes.get("core_error")
                                    or "Core or snapshot verification failed when index synchronization was rejected"
                                )
                                self._persist_sync_error_audit(
                                    paths=paths,
                                    run_id=run_id,
                                    mode_value=mode_value,
                                    active_vault_id=active_vault_id,
                                    raw_error=fail_reason,
                                    report_prefix="Vault snapshot fallback rejected (fail closed)",
                                    error_code=fail_code,
                                    resumed_from_run_id=resumed_from_run_id,
                                    resumed_from_record_id=resumed_from_record_id,
                                )

                            snapshot_stale = True
                            index_fresh = False
                            snapshot_verified = True
                            self._sink({
                                "kind": "status",
                                "stage": "synchronization",
                                "run_id": run_id,
                                "vault_id": active_vault_id,
                                "snapshot_stale": True,
                                "index_fresh": False,
                                "snapshot_verified": True,
                                "snapshot_fallback": True,
                                "sync_authorized": True,
                                "sync_decision": "reject",
                                "terminal_outcome": "sync_rejected_snapshot_fallback",
                                "message": (
                                    "User rejected persistent index update; proceeding with strictly read-only "
                                    "Snapshot Fallback against the verified prior snapshot (snapshot_stale=true)."
                                ),
                            })

                        elif decision == "cancelled":
                            self._sink({
                                "kind": "stopped",
                                "stage": "cancellation",
                                "run_id": run_id,
                                "terminal_outcome": "stopped_by_user",
                                "outcome": "STOPPED",
                                "reason": "run cancelled by user request",
                                "message": "Run cancelled by user request during synchronization.",
                            })
                            session_audit = self._session_destinations.get("audit", "")
                            auth_audit = session_audit.strip() if isinstance(session_audit, str) else ""
                            if not auth_audit:
                                auth_audit = resolve_authorized_audit_root(paths)
                            if auth_audit and Path(auth_audit).is_dir():
                                from src.living_authenticity.knowledge.governance.audit import AuditWriter
                                from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
                                writer = AuditWriter(auth_audit)
                                rec = AuditRecord(
                                    run_id=run_id,
                                    operating_mode=mode_value,
                                    vault_id=active_vault_id,
                                    terminal_outcome="stopped_by_user",
                                    validation_result="STOPPED",
                                    stop_reason="run cancelled by user request",
                                    resumed_from_run_id=resumed_from_run_id,
                                )
                                writer.append(rec)
                            with self._lock:
                                self._reports[run_id] = {
                                    "run_id": run_id,
                                    "accepted": False,
                                    "outcome": "STOPPED",
                                    "reason": "run cancelled by user request",
                                    "processed": 0,
                                    "executed": 0,
                                    "held": 0,
                                    "terminal_outcome": "stopped_by_user",
                                }
                            return {
                                "run_id": run_id,
                                "accepted": False,
                                "outcome": "STOPPED",
                                "terminal_outcome": "stopped_by_user",
                                "reason": "run cancelled by user request",
                            }
                else:
                    # I.2: Post-restart / unauthorized sync session read-only verification
                    sync_authorized = False
                    from src.living_authenticity.knowledge.vault.sync import (
                        inspect_vault_index_drift,
                    )
                    drift = inspect_vault_index_drift(
                        vault_dest,
                        vector_db,
                        validated_core=validated_core,
                        pipeline=core_pipe,
                    )
                    if drift.get("usable", False):
                        snapshot_stale = False
                        index_fresh = True
                        snapshot_verified = True
                        self._sink({
                            "kind": "status",
                            "stage": "synchronization",
                            "run_id": run_id,
                            "vault_id": active_vault_id,
                            "snapshot_stale": False,
                            "index_fresh": True,
                            "snapshot_verified": True,
                            "sync_authorized": False,
                            "message": (
                                f"Post-restart read-only snapshot verified for {active_vault_id} "
                                "(zero drift; sync authorization not held, no writes permitted)."
                            ),
                        })
                    elif drift.get("empty", False):
                        raise AdapterError(
                            "validation_error",
                            f"semantic retrieval requested but dedicated Vault index for {active_vault_id} holds 0 vectors. Please synchronize the Vault first.",
                            error_code="vault_index_empty",
                        )
                    else:
                        raise AdapterError(
                            "validation_error",
                            str(drift.get("reason") or "Vault vector snapshot verification failed"),
                            error_code=str(drift.get("error_code") or "snapshot_integrity_failure"),
                        )
            else:
                target_vector_db = vector_db
                active_vault_id = ""

            with self._lock:
                self._vault_sync_run_info[run_id] = {
                    "requested": sync_requested,
                    "decision": sync_decision,
                    "index_fresh": index_fresh,
                    "snapshot_stale": snapshot_stale,
                    "snapshot_verified": snapshot_verified,
                    "sync_authorized": sync_authorized,
                }

            model_path = (
                self.session_destination("embedding_model")
                or paths.get("models", {}).get("bge_m3", "")
                or paths.get("models", {}).get("root", "")
            )
            try:
                from src.living_authenticity.security.path_boundary import (
                    PathOutsideBoundaryError as _PathOutsideBoundaryError,
                    PathSymlinkError as _PathSymlinkError,
                    validate_no_symlink_path as _validate_no_symlink_path,
                )
                try:
                    validated_target_db = _validate_no_symlink_path(
                        target_vector_db,
                        must_exist=(mode_value == "personal_vault"),
                        must_be_dir=True,
                        boundary=vdb_boundary,
                        check_children=True,
                    )
                except (_PathSymlinkError, _PathOutsideBoundaryError) as exc:
                    raise AdapterError(
                        "validation_error",
                        f"semantic retrieval requested but vector database path validation failed: {exc}",
                        error_code="snapshot_integrity_failure",
                    ) from exc

                resolved_embedder, _ = self._resolve_active_embedder(model_path)
                if resolved_embedder is not None:
                    service = resolved_embedder
                    from src.living_authenticity.database.lancedb_manager import LanceDBManager
                    from src.living_authenticity.knowledge.analysis.retrieval.lancedb_retriever import (
                        LanceDBVectorRetriever,
                    )
                    store = LanceDBManager(str(validated_target_db))
                    if mode_value != "personal_vault":
                        store.create_knowledge_vector_table()
                    retriever = LanceDBVectorRetriever(
                        embedding_service=service,
                        db_manager=store,
                        vault_id=active_vault_id,
                        validated_core_hash=validated_core.sha256 if validated_core is not None else "",
                        validated_core=validated_core,
                        raise_on_integrity_error=True,
                        snapshot_stale=snapshot_stale,
                        index_fresh=index_fresh,
                        snapshot_verified=snapshot_verified,
                    )
                else:
                    if not model_path:
                        raise AdapterError(
                            "validation_error",
                            "semantic retrieval requested but no embedding model selected",
                        )
                    try:
                        service, store, retriever = _vector.build_vector_components(
                            str(validated_target_db),
                            model_path=model_path,
                            vault_id=active_vault_id,
                            validated_core_hash=validated_core.sha256 if validated_core is not None else "",
                            validated_core=validated_core,
                            raise_on_integrity_error=True,
                            snapshot_stale=snapshot_stale,
                            index_fresh=index_fresh,
                            snapshot_verified=snapshot_verified,
                            read_only=(mode_value == "personal_vault"),
                        )
                    except AdapterError:
                        raise
                    except (_PathSymlinkError, _PathOutsideBoundaryError) as exc:
                        raise AdapterError(
                            "validation_error",
                            f"semantic retrieval requested but vector database path validation failed: {exc}",
                            error_code="snapshot_integrity_failure",
                        ) from exc
                    except Exception as exc:
                        raise AdapterError(
                            "validation_error",
                            f"semantic retrieval requested but embedding model could not load ({type(exc).__name__}: {exc})",
                            error_code=str(getattr(exc, "error_code", "") or "index_corrupted_or_unreadable"),
                        )
                try:
                    from src.living_authenticity.database import schema as _schema

                    expected = int(getattr(_schema, "VECTOR_DIMENSION", 0))
                except Exception:
                    expected = 0
                got = int(getattr(service, "dimension", 0))
                if expected and got and expected != got:
                    raise AdapterError(
                        "validation_error",
                        f"semantic retrieval requested but embedding dimension {got} mismatches schema {expected}",
                    )

                if mode_value == "personal_vault" and vault_dest:
                    rows = store.show_all()
                    if not rows:
                        raise AdapterError(
                            "validation_error",
                            f"semantic retrieval requested but dedicated Vault index for {active_vault_id} holds 0 vectors. Please synchronize the Vault first.",
                            error_code="vault_index_empty",
                        )
            except Exception as exc:
                if not retrieval_val_emitted_failed:
                    retrieval_val_emitted_failed = True
                    self._sink({
                        "kind": "status",
                        "stage": "retrieval",
                        "operation": "retrieval_method_validation",
                        "phase": "failed",
                        "run_id": run_id,
                        "error_code": str(getattr(exc, "error_code", "") or "retrieval_readiness_failed"),
                        "message": f"retrieval method validation failed: {exc}",
                    })
                raise

            vector_service = service
            vector_retriever = retriever
            vector_components = (service, retriever)

        self._sink({
            "kind": "status",
            "stage": "retrieval",
            "operation": "retrieval_method_validation",
            "phase": "completed",
            "run_id": run_id,
            "strategy": effective_retrieval,
            "message": f"retrieval method '{effective_retrieval}' validated and ready",
        })

        if custom_pipe is not None:
            pipe = custom_pipe
            if vector_components is not None and hasattr(pipe, "retriever"):
                pipe.retriever = vector_components[1]
        elif vector_components is not None:
            _service, _retriever = vector_components
            pipe = EvidenceFirstPipeline(
                stage_observer=self._sink, retriever=_retriever
            )
        else:
            pipe = ingestion_pipe

        if validated_core is not None and hasattr(pipe, "set_validated_core"):
            pipe.set_validated_core(validated_core)

        if hasattr(pipe, "retriever") and hasattr(pipe.retriever, "retrieve"):
            _orig_retrieve = pipe.retriever.retrieve

            def _attributed_retrieve(query, corpus=(), **kwargs):
                qid = getattr(query, "id", "")
                sink_obs = kwargs.get("observer") or getattr(pipe.retriever, "_observer", None) or self._sink

                def _unit_obs(payload):
                    if isinstance(payload, dict):
                        ev = dict(payload)
                        if qid and not ev.get("query_unit_id"):
                            ev["query_unit_id"] = qid
                        if sink_obs:
                            sink_obs(ev)
                    elif sink_obs:
                        sink_obs(payload)

                kwargs["observer"] = _unit_obs
                return _orig_retrieve(query, corpus, **kwargs)

            setattr(pipe.retriever, "retrieve", _attributed_retrieve)

        if effective_retrieval == "semantic":
            self._sink(
                {
                    "kind": "status",
                    "stage": "retrieval",
                    "run_id": run_id,
                    "snapshot_stale": snapshot_stale,
                    "index_fresh": index_fresh,
                    "snapshot_verified": snapshot_verified,
                    "sync_authorized": sync_authorized,
                    "message": (
                        "retrieval strategy: semantic "
                        "(isolated vector similarity with temporary embedding cache)"
                    ),
                }
            )
        else:
            self._sink(
                {
                    "kind": "status",
                    "stage": "retrieval",
                    "run_id": run_id,
                    "message": (
                        "retrieval strategy: lexical "
                        "(deterministic token-overlap; no embedding required)"
                    ),
                }
            )

        # Knowledge-language contract (honest): source knowledge units
        # are already ingested above in their original source language;
        # no auto-translation occurs here.

        if effective_retrieval == "semantic":
            from src.living_authenticity.knowledge.analysis.retrieval.cache import (
                TemporaryEmbeddingCache,
            )

            provider_n = (
                getattr(vector_service, "provider_name", "embedding_service")
                if vector_service
                else "embedding_service"
            )
            model_n = (
                getattr(vector_service, "model_name", "local_embedding_model")
                if vector_service
                else "local_embedding_model"
            )
            model_v = (
                getattr(vector_service, "model_version", "1.0")
                if vector_service
                else "1.0"
            )
            dim_val = got or expected or 1024
            temporary_cache = TemporaryEmbeddingCache(
                run_id=run_id,
                input_ref=source_label,
                provider_name=provider_n,
                model_name=model_n,
                model_version=model_v,
                dimension=dim_val,
                chunk_count=len(ingestion.knowledge_units),
            )
            if hasattr(pipe, "retriever") and hasattr(
                pipe.retriever, "set_cache"
            ):
                pipe.retriever.set_cache(temporary_cache)
            self._sink(
                {
                    "kind": "status",
                    "stage": "retrieval",
                    "run_id": run_id,
                    "message": (
                        f"temporary embedding cache allocated (scope={temporary_cache.scope_id}, "
                        f"chunks={len(ingestion.knowledge_units)}, dim={temporary_cache.dimension})"
                    ),
                }
            )

        try:
            # Portable UI-first resolution: a UI-validated session destination
            # (set by pick_folder() this launch) takes precedence; otherwise
            # fall back to the config-declared location. The chosen value is
            # revalidated below by run_bounded_integration's own guards, so a
            # stale or tampered session value fails closed instead of writing
            # somewhere unexpected.
            session_staging = self._session_destinations.get("staging", "")
            session_audit = self._session_destinations.get("audit", "")
            staging_arg = (
                session_staging.strip() if isinstance(session_staging, str) else ""
            )
            if not staging_arg:
                staging_arg = resolve_authorized_staging_root(paths)
            authorized_audit = (
                session_audit.strip() if isinstance(session_audit, str) else ""
            )
            if not authorized_audit:
                authorized_audit = resolve_authorized_audit_root(paths)
            authorized_passed = resolve_authorized_audit_passed(paths)
            authorized_failed = resolve_authorized_audit_failed(paths)
            llm_config = self.llm_config()
            if self._synthesis_factory is not None:
                synthesis = self._synthesis_factory(
                    confirm=self._consent_confirm, config=llm_config
                )
            else:
                from src.living_authenticity.llm.base import LLMProvider, LLMUnavailable
                from src.living_authenticity.llm.orchestration import (
                    build_synthesis,
                )
                from src.living_authenticity.llm.registry import build_provider

                provider = build_provider(llm_config)
                if provider.name == "ollama" and provider.is_local:
                    local_llm_dir = self._configured_path_for("local_llm")
                    rt = self._ollama_runtime.ensure_ready(
                        endpoint=provider.endpoint,
                        model=provider.model,
                        models_dir=local_llm_dir,
                    )
                    self._sink({
                        "kind": "status" if rt.ok else "warning",
                        "stage": "llm_synthesis",
                        "operation": "ollama_runtime",
                        "run_id": run_id,
                        "runtime_status": rt.status,
                        "model": rt.model,
                        "model_available": rt.model_available,
                        "started_by_app": rt.started_by_app,
                        "folder_verified": rt.folder_verified,
                        "warning_code": rt.warning_code,
                        "error_code": rt.error_code,
                        "reason": rt.reason,
                        "message": rt.reason,
                    })
                    if rt.ok:
                        from src.living_authenticity.llm.ollama import OllamaProvider

                        if isinstance(provider, OllamaProvider):
                            provider = OllamaProvider(
                                model=provider.model,
                                endpoint=provider.endpoint,
                                timeout_seconds=provider.timeout_seconds,
                                temperature=provider.temperature,
                                max_candidates=provider.max_candidates,
                                max_tokens=provider.max_tokens,
                                configured_context_length=provider.configured_context_length,
                                runtime_context_length=getattr(rt, "runtime_context_length", None),
                                context_length_source=getattr(rt, "context_length_source", ""),
                                model_max_context_length=getattr(rt, "model_max_context_length", None),
                                context_probe_fn=getattr(self._ollama_runtime, "inspect_context_length", None),
                            )
                    else:
                        _fail_model = provider.model
                        _fail_endpoint = provider.endpoint
                        _fail_msg = f"{rt.error_code}: {rt.reason}" if rt.error_code else rt.reason

                        class _UnavailableOllamaProvider(LLMProvider):
                            @property
                            def name(self) -> str:
                                return "ollama"

                            @property
                            def model(self) -> str:
                                return _fail_model

                            @property
                            def endpoint(self) -> str:
                                return _fail_endpoint

                            def complete(self, prompt: str) -> str:
                                raise LLMUnavailable(_fail_msg)

                        provider = _UnavailableOllamaProvider()

                synthesis = build_synthesis(
                    provider,
                    confirm=self._consent_confirm,
                    config=llm_config,
                )
            include_live_vault_context = not (
                effective_retrieval == "semantic" and snapshot_stale
            )
            corpus_units, core_units, vault_ctx = self._load_knowledge_corpus(
                mode_value,
                pipe,
                paths,
                run_id=run_id,
                validated_core=validated_core,
                include_vault_context=include_live_vault_context,
            )
            report = _integration.run_bounded_integration(
                "",
                staging_arg,
                pipeline=pipe,
                corpus=corpus_units,
                core_units=core_units,
                max_files=1,
                llm_config=llm_config,
                synthesis=synthesis,
                ingestion=ingestion,
                vault_context=vault_ctx,
                approval_gate=_PublishingGate(self),
                approval_reader=self._approval_reader,
                run_id=run_id,
                event_sink=self._sink,
                operating_mode=mode_value,
                allow_test_output=self._is_test_mode,
                audit_root=authorized_audit,
                authorized_audit_root=authorized_audit,
                authorized_audit_passed=authorized_passed,
                authorized_audit_failed=authorized_failed,
                guarded_roots=resolve_guarded_roots(paths),
                should_cancel=lambda: self._cancelled(run_id),
                staging_language=staging_language,
                audit_language=audit_language,
                resumed_from_run_id=resumed_from_run_id,
                resumed_from_record_id=resumed_from_record_id,
                recoverable_errors=1 if bool(resumed_from_run_id) else 0,
                validated_core=validated_core,
                emit_run_started=False,
                emit_localization_status=False,
            )
            with self._lock:
                self._vault_sync_run_info[run_id] = {
                    "requested": sync_requested,
                    "decision": sync_decision,
                    "index_fresh": index_fresh,
                    "snapshot_stale": snapshot_stale,
                    "snapshot_verified": snapshot_verified,
                    "sync_authorized": sync_authorized,
                }
            return report
        finally:
            if temporary_cache is not None:
                cleanup_ok = temporary_cache.cleanup()
                if cleanup_ok:
                    self._sink(
                        {
                            "kind": "status",
                            "stage": "retrieval",
                            "run_id": run_id,
                            "message": (
                                f"temporary embedding cache released successfully (scope={temporary_cache.scope_id})"
                            ),
                        }
                    )
                else:
                    self._sink(
                        {
                            "kind": "warning",
                            "stage": "retrieval",
                            "run_id": run_id,
                            "message": (
                                f"temporary embedding cache cleanup failed: {temporary_cache.cleanup_error}"
                            ),
                        }
                    )


    # ---- journals (read-only observation) -------------------------------

    def journals(self, limit=MAX_JOURNAL_ENTRIES):
        """Correlate persisted audit records with staging artifacts.

        Read-only: scans nothing the user did not configure; correlation
        uses record/artifact identifiers, never filenames or positions.
        1:1 paired slots:
        - Reads passed/ and failed/ partitions, plus emergency audit records
          specifically from errors/audit_emergency.jsonl (unrelated internal
          error logs remain strictly excluded)
        - Computes digests and newspaper summary
        - Each audit slot is paired with a staging slot (or 'Unavailable' if missing/rejected)
        """
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_authorized_audit_root,
            resolve_authorized_staging_root,
        )
        from src.living_authenticity.security.path_boundary import PathBoundary


        paths = self.paths()
        session_audit = self.session_destination("audit")
        session_staging = self.session_destination("staging")
        audit_root = (session_audit
                      if session_audit else
                      resolve_authorized_audit_root(paths))
        staging_root = (session_staging
                        if session_staging else
                        resolve_authorized_staging_root(paths))
        audit_items = []
        if audit_root:
            try:
                boundary = PathBoundary(audit_root)
            except Exception:
                boundary = None

            if boundary is not None:
                for category in ("passed", "failed", "errors"):
                    log = Path(audit_root) / category / "audit.jsonl"
                    try:
                        validated_log = boundary.validate(str(log))
                    except Exception:
                        continue
                    audit_items.extend(self._read_audit_log(validated_log, category))

                emergency_log = Path(audit_root) / "errors" / "audit_emergency.jsonl"
                try:
                    validated_emerg = boundary.validate(str(emergency_log))
                except Exception:
                    validated_emerg = None
                if validated_emerg and validated_emerg.is_file():
                    audit_items.extend(self._read_audit_log(validated_emerg, "errors", is_emergency=True))

        audit_items.sort(key=lambda i: i.get("timestamp", ""), reverse=True)
        try:
            limit_val = max(1, min(int(limit), MAX_JOURNAL_ENTRIES))
        except (TypeError, ValueError):
            limit_val = MAX_JOURNAL_ENTRIES
        selected_audits = audit_items[:limit_val]

        paired_audits = []
        paired_staging = []

        staging_boundary = None
        if staging_root:
            try:
                staging_boundary = PathBoundary(staging_root)
            except Exception:
                staging_boundary = None

        for item in selected_audits:
            reference = item.get("artifact_reference") or ""
            artifact_p = item.get("artifact_path") or (
                str(Path(staging_root) / reference)
                if reference and staging_root else "")

            validated_artifact_p = None
            if artifact_p and staging_boundary is not None:
                try:
                    validated_artifact_p = staging_boundary.validate(artifact_p)
                except Exception:
                    validated_artifact_p = None

            is_staged = bool(validated_artifact_p and validated_artifact_p.is_file())
            staging_excerpt = ""
            staging_title = reference or "Unavailable"

            if is_staged and validated_artifact_p is not None:
                try:
                    with validated_artifact_p.open("r", encoding="utf-8") as f:
                        lines = [f.readline() for _ in range(10)]
                        staging_excerpt = "".join(lines).strip()[:300]
                except OSError:
                    staging_excerpt = ""
            else:
                staging_excerpt = "No staged artifact produced (terminal outcome: %s)." % (
                    item.get("outcome") or item.get("storage_category") or "none"
                )

            action = item.get("proposal_action") or "KNOWLEDGE_PROPOSAL"
            outcome = item.get("outcome") or item.get("storage_category") or "evaluated"
            is_emergency = bool(item.get("emergency", False))
            if is_emergency:
                summary = f"Emergency audit record: action {action} reached terminal outcome: {outcome}."
                title = f"Emergency Audit: {action}"
            else:
                summary = f"Proposal action {action} reached terminal outcome: {outcome}."
                title = f"Audit: {action}"
            raw_digest = item.get("record_digest") or hashlib.sha256(
                json.dumps(item, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()

            audit_slot = dict(item)
            audit_slot.update({
                "staging_available": is_staged,
                "digest": raw_digest[:16],
                "title": title,
                "summary": summary,
                "emergency": is_emergency,
            })

            staging_slot = {
                "record_id": item.get("record_id", ""),
                "run_id": item.get("run_id", ""),
                "proposal_hash": item.get("proposal_hash", ""),
                "timestamp": item.get("timestamp", ""),
                "storage_category": item.get("storage_category", ""),
                "outcome": "staged" if is_staged else "unavailable",
                "artifact_reference": reference if is_staged else "",
                "artifact_path": str(validated_artifact_p) if is_staged and validated_artifact_p else "",
                "staging_available": is_staged,
                "title": staging_title,
                "excerpt": staging_excerpt,
                "emergency": is_emergency,
            }

            paired_audits.append(audit_slot)
            paired_staging.append(staging_slot)

        # Check for unreconciled staging artifacts (e.g. terminal audit write failure)
        if staging_root and staging_boundary is not None and Path(staging_root).is_dir():
            referenced = {item.get("artifact_reference") for item in selected_audits if item.get("artifact_reference")}
            try:
                for sf in sorted(Path(staging_root).glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
                    try:
                        sf_val = staging_boundary.validate(str(sf))
                    except Exception:
                        continue
                    if sf.name not in referenced:
                        try:
                            with sf_val.open("r", encoding="utf-8") as h:
                                lines = [h.readline() for _ in range(5)]
                                orphan_excerpt = "".join(lines).strip()[:300]
                        except OSError:
                            orphan_excerpt = ""
                        stat = sf.stat()
                        from datetime import datetime, timezone
                        ts = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
                        stem = sf.stem.strip()
                        is_proposal_hash = len(stem) == 64 and all(c in "0123456789abcdefABCDEF" for c in stem)
                        if is_proposal_hash:
                            orphan_id = f"staged-{stem[:12]}"
                            paired_staging.append({
                                "record_id": orphan_id,
                                "run_id": "",
                                "proposal_hash": stem,
                                "timestamp": ts,
                                "storage_category": "staging_unreconciled",
                                "outcome": "staged_audit_pending",
                                "artifact_reference": sf.name,
                                "artifact_path": str(sf),
                                "staging_available": True,
                                "title": f"Staged Artifact (Audit Pending Persistence): {sf.name}",
                                "excerpt": orphan_excerpt or "Staging artifact exists on disk; terminal audit record is pending persistence.",
                            })
                            paired_audits.append({
                                "record_id": orphan_id,
                                "run_id": "",
                                "proposal_hash": stem,
                                "timestamp": ts,
                                "storage_category": "audit_pending",
                                "outcome": "staged_audit_pending",
                                "artifact_reference": sf.name,
                                "artifact_path": str(sf),
                                "staging_available": True,
                                "proposal_action": "CREATE",
                                "record_digest": stem[:16],
                                "digest": stem[:16],
                                "title": f"Staged Artifact (Audit Pending Persistence): {sf.name}",
                                "summary": "Staging artifact was created on disk, but terminal audit record persistence did not complete.",
                            })
                        else:
                            unlinked_id = f"unlinked-{stem[:12]}"
                            file_digest = hashlib.sha256(sf.name.encode("utf-8")).hexdigest()[:16]
                            paired_staging.append({
                                "record_id": unlinked_id,
                                "run_id": "",
                                "proposal_hash": "",
                                "timestamp": ts,
                                "storage_category": "staging_unlinked",
                                "outcome": "staging_unlinked",
                                "artifact_reference": sf.name,
                                "artifact_path": str(sf),
                                "staging_available": True,
                                "title": f"Unlinked Staging File: {sf.name}",
                                "excerpt": orphan_excerpt or f"Unlinked file in staging root: {sf.name}",
                            })
                            paired_audits.append({
                                "record_id": unlinked_id,
                                "run_id": "",
                                "proposal_hash": "",
                                "timestamp": ts,
                                "storage_category": "staging_unlinked",
                                "outcome": "staging_unlinked",
                                "artifact_reference": sf.name,
                                "artifact_path": str(sf),
                                "staging_available": True,
                                "proposal_action": "UNKNOWN",
                                "record_digest": file_digest,
                                "digest": file_digest,
                                "title": f"Unlinked Staging File: {sf.name}",
                                "summary": f"File {sf.name} was found in the staging directory without a corresponding audit trail record or proposal hash.",
                            })
            except Exception:
                pass

        return {"audits": paired_audits,
                "staging": paired_staging}

    @staticmethod
    def _read_audit_log(log_path, category, is_emergency=False):
        items = []
        if not Path(log_path).is_file():
            return items
        try:
            with Path(log_path).open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    items.append({
                        "record_id": str(record.get("record_id", "")),
                        "run_id": str(record.get("run_id", "")),
                        "proposal_hash": str(record.get("proposal_hash", "")),
                        "timestamp": str(record.get("timestamp", "")),
                        "storage_category": category,
                        "outcome": str(record.get("terminal_outcome", "") or record.get("outcome", "")),
                        "artifact_reference": str(
                            record.get("artifact_reference", "")),
                        "artifact_path": str(record.get("artifact_path", "")),
                        "staging_available": False,
                        "proposal_action": str(record.get("proposal_action", "")),
                        "record_digest": str(record.get("record_digest", "")),
                        "narrative": str(record.get("narrative", "")),
                        "narrative_language": str(record.get("narrative_language", "")),
                        "emergency": bool(is_emergency or record.get("emergency", False)),
                        "input_hash": str(record.get("input_hash", "")),
                        "input_hash_source": str(record.get("input_hash_source", "")),
                        "query_source": str(record.get("query_source", "")),
                        "evidence_hash": str(record.get("evidence_hash", "")),
                        "prompt_sha256": str(record.get("prompt_sha256", "")),
                        "llm_provider": str(record.get("llm_provider", "")),
                        "llm_model": str(record.get("llm_model", "")),
                        "retrieval_strategy": str(record.get("retrieval_strategy", "")),
                        "vault_id": str(record.get("vault_id", "")),
                        "provenance": list(record.get("provenance", ())) if isinstance(record.get("provenance"), (list, tuple)) else [],
                    })
        except OSError:
            return items
        return items

    # ---- folder selection -----------------------------------------------

    def pick_folder_detailed(self, purpose) -> dict:
        """Native dialog + backend validation; returns structured result dict.

        A validated selection is remembered as this launch's session
        destination, and persisted to Config/paths.local.yaml.
        """
        from .picker import (
            STATUS_CONFIGURED,
            normalize_purpose,
            tkinter_pick,
            validate_purpose_detailed,
        )

        canonical = normalize_purpose(purpose)
        choose = self._picker if self._picker is not None else tkinter_pick
        status, path, reason = choose(canonical)
        if status != STATUS_CONFIGURED:
            return {
                "status": status,
                "display": "",
                "reason": reason,
                "error_code": "",
                "conflict_folders": [],
            }
        from contextlib import nullcontext
        from src.living_authenticity.knowledge.integration.guard import (
            TestOutputAuthorizationToken,
            authorized_test_mode,
        )

        auth_ctx: ContextManager[TestOutputAuthorizationToken | None] = nullcontext()
        if self._is_test_mode and self._test_authorizer_factory is not None:
            authorizer = self._test_authorizer_factory(f"pick_folder_{canonical}")
            auth_ctx = authorized_test_mode(authorizer)

        with self._lock:
            session_snapshot = dict(self._session_destinations)
        with auth_ctx:
            result = validate_purpose_detailed(
                canonical,
                path,
                self.paths(),
                allow_test_output=self._is_test_mode,
                source_mode=self._active_source_mode,
                session_destinations=session_snapshot,
                configured_paths=self._configured_paths_source(),
            )
        if (result["status"] == STATUS_CONFIGURED
                and isinstance(path, str) and path.strip()):
            clean_path = path.strip()
            with self._lock:
                prev_vault = self._session_destinations.get("vault", "")
                self._session_destinations[canonical] = clean_path
                if canonical == "vault":
                    self._active_source_mode = "personal_vault"
                    session_inst = self._vault_sync_session_instance
                    if (
                        prev_vault
                        and prev_vault != clean_path
                        and session_inst is not None
                        and session_inst is not _UNSET_SYNC_SESSION
                    ):
                        session_inst.revoke()
                elif canonical == "embedding_model":
                    self._embedder = None
                    self._embedder_model_path = ""
            try:
                from Config.settings import save_paths_local
                mapping = {}
                if canonical == "vault":
                    mapping = {"obsidian": {"vault": clean_path}}
                elif canonical == "staging":
                    mapping = {"staging": {"root": clean_path}}
                elif canonical == "audit":
                    mapping = {
                        "audit": {
                            "root": clean_path,
                            "passed": str(Path(clean_path) / "passed"),
                            "failed": str(Path(clean_path) / "failed"),
                        }
                    }
                    try:
                        from src.living_authenticity.knowledge.governance.audit.persistence import (
                            AuditWriter,
                        )
                        writer = AuditWriter(clean_path)
                        writer.ensure_directories()
                    except Exception:
                        pass
                elif canonical == "vector_db":
                    mapping = {"vector_db": {"lancedb": clean_path}}
                elif canonical == "embedding_model":
                    mapping = {"models": {"bge_m3": clean_path}}
                elif canonical == "local_llm":
                    mapping = {"models": {"local_llm": clean_path}}
                if mapping:
                    save_paths_local(mapping)
                    if not self._explicit_paths_provided:
                        self._paths = None
            except Exception:
                pass
        return result

    def pick_folder(self, purpose):
        """Native dialog + backend validation; returns a typed tuple result."""
        res = self.pick_folder_detailed(purpose)
        return (res["status"], res["display"], res["reason"])

    def session_destination(self, purpose):
        """Return this launch's UI-validated destination, or ``""``."""
        with self._lock:
            value = self._session_destinations.get(purpose, "")
        return value.strip() if isinstance(value, str) else ""

    # ---- comprehensive state & config ------------------------------------

    def state(self) -> dict:
        """Return the comprehensive active state of all folders, modes, and LLM."""
        from .picker import STATUS_CONFIGURED, STATUS_INVALID, STATUS_UNAVAILABLE, display_for
        from src.living_authenticity.security.path_boundary import find_symlink_component

        local_cfg = self._configured_paths_source()
        folders = {}
        for purpose in ("vault", "staging", "audit", "vector_db", "embedding_model", "local_llm"):
            configured_path = self._configured_path_for(purpose, local_cfg)
            if not configured_path:
                folders[purpose] = {
                    "status": STATUS_UNAVAILABLE,
                    "display": "",
                    "configured": False,
                    "reason": "",
                    "error_code": "",
                }
                continue
            candidate = Path(configured_path)
            if find_symlink_component(configured_path) is not None or candidate.is_symlink():
                folders[purpose] = {
                    "status": STATUS_INVALID,
                    "display": display_for(configured_path),
                    "configured": False,
                    "reason": "configured folder is a symlink or junction",
                    "error_code": "folder_symlink_rejected",
                }
                continue
            exists_ok = candidate.exists() if purpose == "embedding_model" else candidate.is_dir()
            if exists_ok:
                folders[purpose] = {
                    "status": STATUS_CONFIGURED,
                    "display": display_for(configured_path),
                    "configured": True,
                    "reason": "",
                    "error_code": "",
                }
            else:
                folders[purpose] = {
                    "status": STATUS_INVALID,
                    "display": display_for(configured_path),
                    "configured": False,
                    "reason": "configured folder is missing or no longer a directory",
                    "error_code": "folder_not_directory",
                }

        from src.living_authenticity.llm.registry import KNOWN_PROVIDERS

        llm_cfg = self.llm_config()
        raw_sub = llm_cfg.get("llm") if isinstance(llm_cfg, dict) else None
        llm_section: dict[str, Any] = (
            raw_sub
            if isinstance(raw_sub, dict)
            else (llm_cfg if isinstance(llm_cfg, dict) else {})
        )
        raw_provider = llm_section.get("provider", "disabled")
        provider = (
            raw_provider.strip().lower()
            if isinstance(raw_provider, str) and raw_provider.strip()
            else "disabled"
        )
        model_name = ""
        endpoint = ""
        provider_cfg = llm_section.get(provider, {})
        if isinstance(provider_cfg, dict):
            model_name = str(provider_cfg.get("model", "") or "")
            endpoint = str(provider_cfg.get("endpoint", "") or "")
        if not model_name:
            model_name = str(llm_section.get("model", "") or "")
        if not endpoint:
            endpoint = str(llm_section.get("endpoint", "") or "")

        with self._lock:
            modes_snap = {
                "source_mode": self._active_source_mode,
                "retrieval_mode": self._active_retrieval_mode,
                "app_language": self._app_language,
                "staging_language": self._staging_language,
                "audit_language": self._audit_language,
            }
            raw_local_llm = self._session_destinations.get("local_llm", "")
            local_llm_dest = raw_local_llm.strip() if isinstance(raw_local_llm, str) else ""
            active_run_id = self._active_run_id
            reindex_in_progress = bool(self._reindex_in_progress)
            paused_run_snap = _snapshot_paused_run(self._paused_run)
            live_meta_snap = self._live_metadata_note
            live_meta_lang = (
                "fa"
                if self._live_metadata_staging_language == "fa"
                else "en"
            )
            live_chunk_snap = self._live_chunk_preview
            pending_sync = self._pending_vault_sync
            pending_sync_snap = None
            if pending_sync is not None:
                with pending_sync._lock:
                    if pending_sync.state == ApprovalState.PENDING:
                        pending_sync_snap = {
                            "run_id": pending_sync.run_id,
                            "vault_id": pending_sync.vault_id,
                            "approval_id": pending_sync.approval_id,
                            "diff": (
                                copy.deepcopy(pending_sync.diff)
                                if isinstance(pending_sync.diff, dict)
                                else pending_sync.diff
                            ),
                            "message": "Vault changes detected requiring synchronization approval",
                            "created_at": pending_sync.created_at,
                        }

        metadata_preview: dict[str, str] | None = None
        if live_meta_snap is not None:
            preview_run_id, preview_note_meta = live_meta_snap
            try:
                from src.living_authenticity.knowledge.ingestion.metadata.extractor import (
                    NoteMetadata as _NoteMetadata,
                    render_metadata_block as _render_meta_block,
                )
                if isinstance(preview_note_meta, _NoteMetadata):
                    eff_lang = "fa" if live_meta_lang == "fa" else "en"
                    rendered_block = _render_meta_block(
                        preview_note_meta,
                        staging_language=eff_lang,
                    )
                    metadata_preview = {
                        "run_id": preview_run_id,
                        "staging_language": eff_lang,
                        "rendered_block": rendered_block,
                    }
            except Exception:
                metadata_preview = None

        chunk_preview: dict[str, Any] | None = None
        if live_chunk_snap is not None:
            cp_run_id, cp_chunks, cp_lang = live_chunk_snap
            try:
                from src.living_authenticity.knowledge.ingestion.chunking.base_chunker import (
                    Chunk as _Chunk,
                )

                def _detect_dir(text: str, fallback: str) -> str:
                    for ch in text:
                        code = ord(ch)
                        if (
                            0x0590 <= code <= 0x08FF
                            or 0xFB1D <= code <= 0xFDFF
                            or 0xFE70 <= code <= 0xFEFF
                        ):
                            return "rtl"
                        if ch.isalpha():
                            return "ltr"
                    return "rtl" if fallback == "fa" else "ltr"

                items: list[dict[str, Any]] = []
                for c in cp_chunks:
                    if isinstance(c, _Chunk):
                        items.append({
                            "chunk_id": c.chunk_id,
                            "position": c.position,
                            "section": c.section,
                            "char_count": c.char_count,
                            "dir": _detect_dir(c.text, cp_lang),
                            "text": c.text,
                        })
                if items:
                    chunk_preview = {
                        "run_id": cp_run_id,
                        "chunk_count": len(items),
                        "items": items,
                    }
            except Exception:
                chunk_preview = None

        return {
            "app": APP_NAME,
            "version": VERSION,
            "instance_id": self.instance_id,
            "modes": modes_snap,
            "folders": folders,
            "llm": {
                "provider": provider,
                "model": model_name,
                "endpoint": endpoint,
                "local_available": bool(local_llm_dest or provider == "ollama"),
                "cloud_available": bool(provider == "cloud" and endpoint),
                "supported_providers": list(KNOWN_PROVIDERS),
            },
            "active_run_id": active_run_id,
            "reindex_in_progress": reindex_in_progress,
            "paused_run": paused_run_snap,
            "pending_sync_approval": pending_sync_snap,
            "metadata_preview": metadata_preview,
            "chunk_preview": chunk_preview,
        }

    def update_config(self, updates: dict) -> dict:
        """Update and persist application configuration."""
        if not isinstance(updates, dict):
            raise AdapterError("validation_error", "updates must be a JSON object")

        with self._lock:
            if "source_mode" in updates and updates["source_mode"] in SOURCE_MODES:
                self._active_source_mode = updates["source_mode"]
            if "retrieval_mode" in updates and updates["retrieval_mode"] in ("lexical", "semantic"):
                self._active_retrieval_mode = updates["retrieval_mode"]
            if "app_language" in updates and updates["app_language"] in LANGUAGE_MODES:
                self._app_language = updates["app_language"]
            if "staging_language" in updates and updates["staging_language"] in LANGUAGE_MODES:
                self._staging_language = updates["staging_language"]
                self._live_metadata_staging_language = (
                    "fa" if updates["staging_language"] == "fa" else "en"
                )
            if "audit_language" in updates and updates["audit_language"] in LANGUAGE_MODES:
                self._audit_language = updates["audit_language"]

        loc_updates = {}
        if "app_language" in updates and updates["app_language"] in LANGUAGE_MODES:
            loc_updates["app"] = updates["app_language"]
        if "staging_language" in updates and updates["staging_language"] in LANGUAGE_MODES:
            loc_updates["staging"] = updates["staging_language"]
        if "audit_language" in updates and updates["audit_language"] in LANGUAGE_MODES:
            loc_updates["audit"] = updates["audit_language"]
        if loc_updates:
            try:
                from Config.settings import save_localization_local
                save_localization_local({"language": loc_updates})
            except Exception:
                pass

        if "llm" in updates:
            raw_llm_updates = updates["llm"]
            if not isinstance(raw_llm_updates, dict):
                raise AdapterError(
                    "validation_error",
                    "llm updates must be a JSON object",
                    error_code="invalid_llm_config",
                )
            from Config.settings import ConfigError, save_llm_local
            from src.living_authenticity.llm.registry import KNOWN_PROVIDERS

            is_nested = isinstance(raw_llm_updates.get("llm"), dict)
            llm_payload = dict(raw_llm_updates["llm"]) if is_nested else dict(raw_llm_updates)
            if "provider" in llm_payload:
                raw_provider = llm_payload.get("provider")
                norm_provider = (
                    raw_provider.strip().lower()
                    if isinstance(raw_provider, str)
                    else ""
                )
                if norm_provider not in KNOWN_PROVIDERS:
                    raise AdapterError(
                        "validation_error",
                        f"unsupported llm.provider: {raw_provider!r} "
                        f"(supported: {', '.join(KNOWN_PROVIDERS)})",
                        error_code="unsupported_llm_provider",
                    )
                llm_payload["provider"] = norm_provider
            normalized_llm = (
                {**raw_llm_updates, "llm": llm_payload}
                if is_nested
                else llm_payload
            )
            try:
                save_llm_local(normalized_llm)
                self._llm_config = None
            except ConfigError as exc:
                raise AdapterError(
                    "validation_error",
                    str(exc),
                    error_code="invalid_llm_config",
                ) from exc

        return {"success": True, "modes": {
            "source_mode": self._active_source_mode,
            "retrieval_mode": self._active_retrieval_mode,
            "app_language": self._app_language,
            "staging_language": self._staging_language,
            "audit_language": self._audit_language,
        }}

    def translate_text(
        self,
        text: str,
        target_lang: str = "en",
        source_lang: str = "",
        source_kind: str = "dynamic_text",
        source_id: str = "",
    ) -> dict:
        """Translate text between en and fa using local LLM or deterministic fallback."""
        import dataclasses
        from types import SimpleNamespace
        from src.living_authenticity.localization.config import normalize_language
        from src.living_authenticity.localization.present import (
            build_translation_record,
            TranslationStatus,
        )
        from src.living_authenticity.localization.bidi_core import contains_persian

        MAX_TRANSLATE_CHARS = 16_000
        if isinstance(text, str) and len(text) > MAX_TRANSLATE_CHARS:
            raise AdapterError(
                "validation_error",
                f"text exceeds maximum translation length ({MAX_TRANSLATE_CHARS} characters)",
            )

        effective_target = normalize_language(
            target_lang if target_lang in LANGUAGE_MODES else ("en" if self._app_language == "fa" else "fa")
        )
        if source_lang and source_lang in LANGUAGE_MODES:
            effective_source = normalize_language(source_lang)
        elif isinstance(text, str) and text.strip():
            effective_source = "fa" if contains_persian(text) else "en"
        else:
            effective_source = "en"
        kind = source_kind or "dynamic_text"
        src_id = source_id or ""

        if not isinstance(text, str) or not text.strip():
            rec = build_translation_record(
                source_kind=kind,
                source_id=src_id,
                source_text=text or "",
                source_language=effective_source,
                target_language=effective_target,
                translated_text="",
                translator="empty",
                status=TranslationStatus.UNAVAILABLE,
            )
            d = dataclasses.asdict(rec)
            d["target_lang"] = rec.target_language
            d["persisted"] = False
            d["source_text"] = text or ""
            return d

        if effective_source == effective_target:
            rec = build_translation_record(
                source_kind=kind,
                source_id=src_id,
                source_text=text,
                source_language=effective_source,
                target_language=effective_target,
                translated_text=text,
                translator="identity",
                status=TranslationStatus.CURRENT,
            )
            d = dataclasses.asdict(rec)
            d["target_lang"] = rec.target_language
            d["persisted"] = False
            d["source_text"] = text
            return d

        translated = ""
        translator_name = ""
        translation_succeeded = False
        cloud_privacy_blocked = False
        try:
            llm_cfg = self.llm_config()
            from src.living_authenticity.llm.registry import build_provider
            provider = build_provider(llm_cfg)
            if getattr(provider, "requires_privacy_confirmation", False):
                # G.7: Fail closed for non-local providers requiring privacy confirmation
                cloud_privacy_blocked = True
                translator_name = "cloud-privacy-blocked"
            else:
                prompt = (
                    f"You are a professional translator. Translate the following text into "
                    f"{'Persian (Farsi)' if effective_target == 'fa' else 'English'}.\n"
                    f"Provide ONLY the translation, without explanation or introductory text:\n\n"
                    f"{text}"
                )
                complete_fn = getattr(provider, "complete_text", None) or provider.complete
                resp_text = complete_fn(prompt)
                if isinstance(resp_text, str) and resp_text.strip():
                    translated = resp_text.strip()
                    p_name = getattr(provider, "name", "llm-provider")
                    translator_name = f"llm-{p_name}"
                    translation_succeeded = True
        except Exception:
            translated = ""
            translation_succeeded = False

        if not translation_succeeded and not cloud_privacy_blocked:
            translations_en_to_fa = {
                "Summary Of Recent Audits": "خلاصه بررسی‌های اخیر",
                "Summary Of Recent Staging": "خلاصه یادداشت‌های اخیر آماده‌سازی",
                "Processing Result": "نتیجه پردازش",
                "Workflow": "گردش کار",
                "Current Audit": "بررسی جاری",
                "Database": "پایگاه داده",
                "AI": "هوش مصنوعی",
                "Knowledge Language": "زبان دانش",
                "Test Mode": "حالت آزمایشی",
                "Vault Mode": "حالت یادداشت‌دان",
                "Approved": "تایید شده",
                "Rejected": "رد شده",
                "Staged": "آماده‌سازی شده",
                "Unavailable": "در دسترس نیست",
                "Evidence Verification": "بررسی شواهد",
                "Synthesizing Note": "تولید یادداشت",
                "Waiting for Human Review": "در انتظار بازبینی انسانی",
                "Proposal Type": "نوع پیشنهاد",
                "Confidence": "میزان اطمینان",
                "Class": "کلاس",
            }
            translations_fa_to_en = {v: k for k, v in translations_en_to_fa.items()}

            if effective_target == "fa":
                matched = translations_en_to_fa.get(text.strip())
                if matched:
                    translated = matched
                    translator_name = "static-dictionary-v1"
                    translation_succeeded = True
            else:
                matched = translations_fa_to_en.get(text.strip())
                if matched:
                    translated = matched
                    translator_name = "static-dictionary-v1"
                    translation_succeeded = True

        # Deterministic zero-network localization for verified local persisted
        # audit narratives remains available even when Cloud LLM translation is
        # privacy-blocked. Never calls any LLM or outbound HTTP endpoint; freeform
        # dynamic_text, staging_note, proposal, and unmatched record IDs remain
        # strictly blocked under cloud_privacy_blocked.
        if not translation_succeeded and kind == "audit_narrative" and src_id:
            try:
                from src.living_authenticity.knowledge.integration.guard import (
                    resolve_authorized_audit_root,
                )
                from src.living_authenticity.knowledge.governance.audit.narrative import (
                    build_narrative_translation_record,
                )
                audit_base = self.session_destination("audit") or resolve_authorized_audit_root(self.paths())
                if audit_base and Path(audit_base).is_dir():
                    matched_rec = None
                    for sub in ("passed", "failed", "errors"):
                        log_f = Path(audit_base) / sub / "audit.jsonl"
                        if not log_f.is_file():
                            continue
                        for raw_line in log_f.read_text(encoding="utf-8").splitlines():
                            sline = raw_line.strip()
                            if not sline:
                                continue
                            try:
                                parsed = json.loads(sline)
                            except ValueError:
                                continue
                            if isinstance(parsed, dict) and parsed.get("record_id") == src_id:
                                matched_rec = parsed
                                break
                        if matched_rec is not None:
                            break
                    if matched_rec is not None:
                        nav_rec = build_narrative_translation_record(
                            SimpleNamespace(**matched_rec),
                            target_language=effective_target,
                        )
                        if nav_rec.status == TranslationStatus.CURRENT and nav_rec.translated_text.strip():
                            translated = nav_rec.translated_text
                            translator_name = nav_rec.translator
                            translation_succeeded = True
            except Exception:
                pass

        if not translation_succeeded and not cloud_privacy_blocked:
            if effective_target == "fa":
                translated = f"«{text.strip()}» (ترجمه خودکار در دسترس نیست — مدل زبانی متصل نیست)"
            else:
                translated = f"{text.strip()} (translation unavailable — LLM not connected)"
            translator_name = "offline-fallback"

        status = (
            TranslationStatus.CURRENT
            if translation_succeeded
            else TranslationStatus.UNAVAILABLE
        )

        rec = build_translation_record(
            source_kind=kind,
            source_id=src_id,
            source_text=text,
            source_language=effective_source,
            target_language=effective_target,
            translated_text=translated,
            translator=translator_name,
            status=status,
        )
        d = dataclasses.asdict(rec)
        d["target_lang"] = rec.target_language
        d["persisted"] = False
        d["source_text"] = text
        return d

    def accept_proposal(self, run_id: str = "", proposal_hash: str = "",
                        proposal_action: str = "") -> dict:
        """Acknowledge and accept a non-actionable proposal (NEEDS_REVIEW / DO_NOT_IMPORT / non-CREATE).

        Requires a valid, nonempty run_id matching the active pending review.
        Requires a valid, nonempty proposal_hash matching the active pending review.
        Preserves non-executability, rejects CREATE actions, and deterministically
        rejects stale, duplicate, or mismatched requests without state mutation.
        """
        import string

        if not isinstance(run_id, str) or not run_id.strip():
            raise AdapterError("validation_error", "run_id is required and cannot be empty")
        clean_run_id = run_id.strip()

        if not isinstance(proposal_hash, str) or not proposal_hash.strip():
            raise AdapterError("validation_error", "proposal_hash is required and cannot be empty")
        clean_hash = proposal_hash.strip().lower()
        if len(clean_hash) != 64 or not all(c in string.hexdigits for c in clean_hash):
            raise AdapterError("validation_error", "proposal_hash must be a valid 64-character hexadecimal hash")

        with self._lock:
            # Active cancel check
            if clean_run_id in self._cancel_flags or (bool(self._active_run_id) and self._active_run_id in self._cancel_flags):
                raise AdapterError("conflict", "run has been cancelled")

            if clean_run_id in self._reports:
                raise AdapterError("conflict", "run has already reached a terminal state")

            pending = self._pending_approval
            if pending is None:
                raise AdapterError("validation_error", "no pending review awaiting acknowledgment")

            # Check if pending request is already terminal/cancelled/timed out
            pending_state = getattr(pending, "state", None)
            if pending_state == ApprovalState.CANCELLED:
                raise AdapterError("conflict", "review request was cancelled")
            if pending_state == ApprovalState.TIMED_OUT:
                raise AdapterError("conflict", "review request timed out")
            if pending_state != ApprovalState.PENDING:
                raise AdapterError("conflict", "review already answered or not in pending state")

            # Validate exact run_id match
            if pending.run_id != clean_run_id:
                raise AdapterError("conflict", "run_id does not match the pending review run")

            # Validate proposal hash match (exact identity)
            if pending.key.lower() != clean_hash:
                raise AdapterError("validation_error", "proposal_hash does not match the active proposal")

            # Validate action consistency if supplied
            action = pending.payload.get("proposal_action", "")
            if proposal_action and isinstance(proposal_action, str) and proposal_action.strip():
                req_act = proposal_action.strip().upper()
                if req_act != action.strip().upper():
                    raise AdapterError(
                        "validation_error",
                        f"Action mismatch: request specified '{req_act}' but pending proposal action is '{action}'"
                    )

            # Keep acknowledgment distinct from approval: CREATE cannot be accepted via accept_proposal
            if action == "CREATE":
                raise AdapterError(
                    "validation_error",
                    "CREATE proposals require explicit approval via /api/approve"
                )

            # Resolve pending review atomically
            if not pending.resolve("acknowledge"):
                raise AdapterError("conflict", "review already answered or not in pending state")

            prop_hash = pending.key
            assigned_run_id = clean_run_id
            self._pending_approval = None

            self._sink({
                "kind": "approval_decided",
                "stage": "human_review",
                "message": f"acknowledged_{action.lower()}",
                "proposal_hash": prop_hash,
            })
            self._sink({
                "kind": "status",
                "stage": "human_review",
                "message": f"proposal {action} acknowledged by human",
            })
            return {
                "accepted": True,
                "action": action,
                "run_id": assigned_run_id,
                "proposal_hash": prop_hash,
            }

    def retry_paused_run(self, run_id: str = "") -> dict:
        """Retry a paused run after resolving the external cause (e.g. creating/fixing Core note).

        Governance invariant:
        - Revalidates Core BEFORE clearing _paused_run.
        - If revalidation fails, writes a new ERROR record with resumed_from_run_id and keeps _paused_run.
        - If revalidation succeeds, clears _paused_run and starts the run with resumed_from_run_id and resumed_from_record_id.
        """
        from src.living_authenticity.knowledge.vault.core_validator import (
            validate_and_load_core,
            CoreResolutionError,
        )
        from src.living_authenticity.knowledge.governance.audit import AuditWriter
        from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_authorized_audit_root,
        )

        with self._lock:
            paused = self._paused_run
            if not paused or (run_id and paused.get("run_id") != run_id):
                raise AdapterError("validation_error", "no paused run matching run_id")
            if self._active_run_id:
                raise AdapterError("processing_error", "a run is already active")
            if self._reindex_in_progress:
                raise AdapterError(
                    "conflict",
                    "Cannot start a run while Full Re-index is in progress.",
                    error_code="run_blocked_reindex_in_progress",
                )
            if paused.get("recovering"):
                raise AdapterError("conflict", "paused run recovery is already in progress")
            paused["recovering"] = True
            prev_run_id = paused.get("run_id", "") or run_id
            prev_record_id = paused.get("error_record_id", "")
            text = paused.get("input_text", "")
            src_mode = paused.get("source_mode", self._active_source_mode)
            ret_mode = paused.get("retrieval_mode", self._active_retrieval_mode)
            paused_snapshot = dict(paused)

        try:
            hist_source_type, hist_input_type, hist_input_id = self._validate_paused_provenance(paused_snapshot)
        except Exception:
            with self._lock:
                if self._paused_run and self._paused_run.get("run_id") == prev_run_id:
                    self._paused_run["recovering"] = False
            raise

        paths = self.paths()
        vault_dest = (
            self.session_destination("vault")
            or paths.get("obsidian", {}).get("vault", "")
            or paths.get("vault", {}).get("root", "")
        )
        examples_dest = paths.get("examples", {}).get("root", "")

        # Revalidate Core before clearing paused run state
        try:
            validate_and_load_core(
                mode_value=src_mode,
                paths=paths,
                vault_root=vault_dest,
                examples_root=examples_dest,
            )
        except CoreResolutionError as c_err:
            from src.living_authenticity.security.diagnostic import (
                safe_exception_diagnostic,
            )
            safe_reason, safe_errs = safe_exception_diagnostic(
                c_err, stage="infrastructure", category="operational_error"
            )
            session_audit = self._session_destinations.get("audit", "")
            auth_audit = session_audit.strip() if isinstance(session_audit, str) else ""
            if not auth_audit:
                auth_audit = paths.get("audit", {}).get("root", "") or resolve_authorized_audit_root(paths)

            new_record_id = ""
            audit_persisted = False
            audit_safe = False
            if auth_audit:
                audit_safe, _audit_unsafe_reason = self._validate_audit_root_safe(
                    auth_audit, paths
                )
            if auth_audit and audit_safe and Path(auth_audit).is_dir():
                try:
                    from dataclasses import replace as _dc_replace
                    from src.living_authenticity.knowledge.governance.audit.narrative import (
                        generate_lifecycle_narrative,
                    )
                    from src.living_authenticity.knowledge.governance.audit.persistence import (
                        persist_record_resilient,
                    )
                    hist_hash_raw = paused_snapshot.get("input_hash", "")
                    hist_hash = (
                        hist_hash_raw
                        if isinstance(hist_hash_raw, str) and len(hist_hash_raw) == 64
                        else ""
                    )
                    retry_prov_items: list[str] = [f"source_type:{hist_source_type}"]
                    if hist_input_id:
                        retry_prov_items.append(f"input_id:{hist_input_id}")
                    if hist_input_type:
                        retry_prov_items.append(f"input_type:{hist_input_type}")
                    retry_query_source = (
                        f"{hist_source_type}:{hist_input_id}"
                        if hist_input_id
                        else hist_source_type
                    )
                    writer = AuditWriter(auth_audit)
                    base_rec = AuditRecord(
                        record_id="aud-" + uuid.uuid4().hex[:12],
                        run_id=prev_run_id,
                        operating_mode=src_mode,
                        input_hash=hist_hash,
                        input_hash_source="input_provenance" if hist_hash else "",
                        query_source=retry_query_source,
                        terminal_outcome="infrastructure_error",
                        validation_result="FAILED",
                        stop_reason=safe_reason,
                        errors=safe_errs,
                        provenance=tuple(retry_prov_items),
                        narrative_language=self._audit_language,
                        resumed_from_run_id=prev_run_id,
                        resumed_from_record_id=prev_record_id,
                    )
                    rec = _dc_replace(
                        base_rec,
                        narrative=generate_lifecycle_narrative(
                            base_rec, language=self._audit_language
                        ),
                    )
                    receipt = persist_record_resilient(writer, rec)
                    audit_persisted = bool(receipt.get("persisted", False))
                    new_record_id = str(receipt.get("record_id", ""))
                except Exception:
                    audit_persisted = False
                    new_record_id = ""

            if not audit_persisted:
                self._sink({
                    "kind": "audit_failed",
                    "stage": "audit",
                    "run_id": prev_run_id,
                    "message": "operational error audit persistence failed on retry",
                    "audit_mode": "unconfigured" if not auth_audit else "failed",
                    "audit_partition": "errors",
                })

            err_cat = getattr(c_err.category, "value", str(c_err.category))
            core_error_details = _extract_safe_core_error_details(c_err)
            with self._lock:
                if self._paused_run and self._paused_run.get("run_id") == prev_run_id:
                    if new_record_id:
                        self._paused_run["error_record_id"] = new_record_id
                    self._paused_run["error_message"] = safe_reason
                    self._paused_run["error_code"] = err_cat
                    self._paused_run["error_category"] = err_cat
                    if core_error_details is not None:
                        self._paused_run["core_error_details"] = core_error_details
                    else:
                        self._paused_run.pop("core_error_details", None)
                    self._paused_run["audit_persisted"] = audit_persisted
                    self._paused_run["recovering"] = False

            retry_rej_ev: dict[str, Any] = {
                "kind": "run_rejected",
                "stage": "paused",
                "run_id": prev_run_id,
                "message": f"retry failed; run paused on error: {safe_reason}",
                "outcome": "FAILED",
                "terminal_outcome": "infrastructure_error",
                "recovery_options": ["retry", "fix_core", "stop"],
                "error_code": err_cat,
                "error_category": err_cat,
                "audit_persisted": audit_persisted,
            }
            if core_error_details is not None:
                retry_rej_ev["core_error_details"] = core_error_details
            self._sink(retry_rej_ev)
            raise AdapterError(
                "validation_error",
                f"Core revalidation failed: {safe_reason}",
                error_code=err_cat,
            ) from c_err
        except Exception:
            with self._lock:
                if self._paused_run and self._paused_run.get("run_id") == prev_run_id:
                    self._paused_run["recovering"] = False
            raise

        # Successful revalidation: seal prior run, reserve new run, and clear paused run state atomically under lock
        with self._lock:
            self.events.seal_run(prev_run_id)
            new_run_id = "run-" + uuid.uuid4().hex[:12]
            self._active_run_id = new_run_id
            self._paused_run = None

        return self._dispatch_run(
            run_id=new_run_id,
            input_text=text,
            source_mode=src_mode,
            retrieval_mode=ret_mode,
            app_language=self._app_language,
            staging_language=self._staging_language,
            audit_language=self._audit_language,
            source_type=hist_source_type,
            input_id=hist_input_id,
            resumed_from_run_id=prev_run_id,
            resumed_from_record_id=prev_record_id,
            input_type=hist_input_type,
        )

    def fix_paused_run(
        self,
        run_id: str = "",
        input_text: object = None,
        source_mode: object = None,
        retrieval_mode: object = None,
        source_type: object = _UNSET,
        input_type: object = _UNSET,
        input_id: object = _UNSET,
    ) -> dict:
        """Fix input or config for a paused/errored run and restart it."""
        from src.living_authenticity.knowledge.analysis.retrieval.strategy import (
            RetrievalStrategyRegistry,
            UnsupportedStrategyError,
        )
        from src.living_authenticity.knowledge.input.processor import (
            build_client_input_id_rejected_result,
            build_invalid_input_type_result,
            build_invalid_source_mode_result,
            build_unsupported_input_type_result,
            build_unsupported_source_result,
            is_input_type_allowed_for_source,
            is_supported_input_type,
            is_supported_source_type,
        )

        with self._lock:
            paused = self._paused_run
            if not paused or (run_id and paused.get("run_id") != run_id):
                raise AdapterError("validation_error", "no paused run matching run_id")
            if self._active_run_id:
                raise AdapterError("processing_error", "a run is already active")
            if self._reindex_in_progress:
                raise AdapterError(
                    "conflict",
                    "Cannot start a run while Full Re-index is in progress.",
                    error_code="run_blocked_reindex_in_progress",
                )
            if paused.get("recovering"):
                raise AdapterError("conflict", "paused run recovery is already in progress")
            paused["recovering"] = True
            prev_run_id = paused.get("run_id", "") or run_id
            prev_record_id = paused.get("error_record_id", "")
            orig_text = paused.get("input_text", "")
            text = input_text if input_text is not None else orig_text
            src_mode = source_mode if source_mode is not None else paused.get("source_mode", self._active_source_mode)
            ret_mode = retrieval_mode if retrieval_mode is not None else paused.get("retrieval_mode", self._active_retrieval_mode)
            paused_snapshot = dict(paused)

        try:
            # Fail-closed historical provenance validation FIRST (Path 4 removed).
            hist_source_type, hist_input_type, hist_input_id = self._validate_paused_provenance(paused_snapshot)
            if input_id is not _UNSET:
                rej = build_client_input_id_rejected_result(
                    source_type=hist_source_type,
                    input_type=hist_input_type,
                    operating_mode=src_mode if isinstance(src_mode, str) else "",
                    input_text=text if isinstance(text, str) else None,
                    run_id="run-rej-" + uuid.uuid4().hex[:12],
                )
                self._audit_synchronous_input_rejection(
                    run_id=rej.run_id,
                    validation_result=rej,
                    mode_value=src_mode if isinstance(src_mode, str) else "",
                    input_text=text if isinstance(text, str) else None,
                    resumed_from_run_id=prev_run_id,
                    audit_language=self._audit_language,
                )
                raise AdapterError(
                    "validation_error",
                    rej.reason,
                    error_code="client_input_id_not_allowed",
                )
            if source_type is not _UNSET and not is_supported_source_type(source_type):
                rej = build_unsupported_source_result(
                    source_type=source_type,
                    operating_mode=src_mode if isinstance(src_mode, str) else "",
                    input_text=text if isinstance(text, str) else None,
                    run_id="run-rej-" + uuid.uuid4().hex[:12],
                )
                self._audit_synchronous_input_rejection(
                    run_id=rej.run_id,
                    validation_result=rej,
                    mode_value=src_mode if isinstance(src_mode, str) else "",
                    input_text=text if isinstance(text, str) else None,
                    resumed_from_run_id=prev_run_id,
                    audit_language=self._audit_language,
                )
                raise AdapterError(
                    "validation_error",
                    rej.reason,
                    error_code="unsupported_source_type",
                )
            if input_type is not _UNSET and (
                not is_supported_input_type(input_type)
                or not is_input_type_allowed_for_source(hist_source_type, input_type)
            ):
                rej = build_unsupported_input_type_result(
                    input_type=input_type,
                    source_type=hist_source_type,
                    operating_mode=src_mode if isinstance(src_mode, str) else "",
                    input_text=text if isinstance(text, str) else None,
                    run_id="run-rej-" + uuid.uuid4().hex[:12],
                )
                self._audit_synchronous_input_rejection(
                    run_id=rej.run_id,
                    validation_result=rej,
                    mode_value=src_mode if isinstance(src_mode, str) else "",
                    input_text=text if isinstance(text, str) else None,
                    resumed_from_run_id=prev_run_id,
                    audit_language=self._audit_language,
                )
                raise AdapterError(
                    "validation_error",
                    rej.reason,
                    error_code="unsupported_input_type",
                )
            # Pre-validate before clearing paused state to preserve run on invalid corrections
            if not isinstance(text, str):
                rej = build_invalid_input_type_result(
                    input_text=text,
                    source_type=hist_source_type,
                    input_type=hist_input_type,
                    operating_mode=src_mode if isinstance(src_mode, str) else "",
                    run_id="run-rej-" + uuid.uuid4().hex[:12],
                )
                self._audit_synchronous_input_rejection(
                    run_id=rej.run_id,
                    validation_result=rej,
                    mode_value=rej.operating_mode,
                    input_text=text,
                    resumed_from_run_id=prev_run_id,
                    audit_language=self._audit_language,
                )
                raise AdapterError(
                    "validation_error",
                    rej.reason,
                    error_code="invalid_input_type",
                )
            if not text.strip():
                raise AdapterError("validation_error", "input_text is required and cannot be empty")
            if not isinstance(src_mode, str) or src_mode not in SOURCE_MODES:
                rej = build_invalid_source_mode_result(
                    source_mode=src_mode,
                    source_type=hist_source_type,
                    input_type=hist_input_type,
                    input_text=text,
                    run_id="run-rej-" + uuid.uuid4().hex[:12],
                )
                self._audit_synchronous_input_rejection(
                    run_id=rej.run_id,
                    validation_result=rej,
                    mode_value=rej.operating_mode,
                    input_text=text,
                    resumed_from_run_id=prev_run_id,
                    audit_language=self._audit_language,
                )
                raise AdapterError(
                    "validation_error",
                    rej.reason,
                    error_code="invalid_source_mode",
                )
            if not isinstance(ret_mode, str):
                raise AdapterError("validation_error", "retrieval_mode must be a string")
            try:
                strategy_defn = RetrievalStrategyRegistry().validate(ret_mode)
                effective_retrieval_mode = strategy_defn.name
            except UnsupportedStrategyError as exc:
                raise AdapterError("validation_error", str(exc))
            text_changed = (input_text is not None) and (input_text != orig_text)
            next_input_id = None if text_changed else hist_input_id
        except Exception:
            with self._lock:
                if self._paused_run and self._paused_run.get("run_id") == prev_run_id:
                    self._paused_run["recovering"] = False
            raise

        with self._lock:
            self.events.seal_run(prev_run_id)
            new_run_id = "run-" + uuid.uuid4().hex[:12]
            self._active_run_id = new_run_id
            self._paused_run = None

        return self._dispatch_run(
            run_id=new_run_id,
            input_text=text,
            source_mode=src_mode,
            retrieval_mode=effective_retrieval_mode,
            app_language=self._app_language,
            staging_language=self._staging_language,
            audit_language=self._audit_language,
            source_type=hist_source_type,
            input_id=next_input_id,
            resumed_from_run_id=prev_run_id,
            resumed_from_record_id=prev_record_id,
            input_type=hist_input_type,
        )

    def stop_paused_run(self, run_id: str = "") -> dict:
        """Stop and cleanly terminate a paused/errored run."""
        from src.living_authenticity.knowledge.governance.audit import AuditWriter
        from src.living_authenticity.knowledge.governance.audit.outcome import AuditRecord
        from src.living_authenticity.knowledge.integration.guard import (
            resolve_authorized_audit_root,
        )

        with self._lock:
            paused = self._paused_run
            if paused is None:
                return {"stopped": True, "run_id": run_id}
            raw_paused_run_id = paused.get("run_id") if isinstance(paused, dict) else None
            if not isinstance(raw_paused_run_id, str) or not raw_paused_run_id.strip():
                if self._active_run_id:
                    raise AdapterError("processing_error", "a run is already active")
                if isinstance(paused, dict) and paused.get("recovering"):
                    raise AdapterError("conflict", "paused run recovery is already in progress")
                if not isinstance(run_id, str):
                    raise AdapterError(
                        "validation_error",
                        "run_id must be a string",
                        error_code="invalid_run_id",
                    )
                if run_id.strip():
                    raise AdapterError(
                        "conflict",
                        "paused run has invalid or missing run_id; omit run_id to clear malformed paused state",
                        error_code="invalid_paused_run_state",
                    )
                # Controlled cleanup of empty/malformed paused state when run_id="" and no active run.
                # Never fabricate a run_id, persist a synthetic AuditRecord, emit _sink events, or call seal_run().
                self._paused_run = None
                return {
                    "stopped": True,
                    "run_id": "",
                    "cleared_malformed_state": True,
                }
            valid_paused_run_id = raw_paused_run_id.strip()
            if run_id and valid_paused_run_id != run_id:
                return {"stopped": True, "run_id": run_id}
            if self._active_run_id:
                raise AdapterError("processing_error", "a run is already active")
            if paused.get("recovering"):
                raise AdapterError("conflict", "paused run recovery is already in progress")
            paused["recovering"] = True
            target_run_id = valid_paused_run_id
            paused_snapshot = _snapshot_paused_run(paused) or {}

        try:
            cfg = self.paths()
            session_audit = self._session_destinations.get("audit", "")
            auth_audit = session_audit.strip() if isinstance(session_audit, str) else ""
            if not auth_audit:
                auth_audit = resolve_authorized_audit_root(cfg)

            audit_persisted = False
            receipt = None
            audit_safe = False
            if auth_audit:
                audit_safe, _audit_unsafe_reason = self._validate_audit_root_safe(
                    auth_audit, cfg
                )
            if auth_audit and audit_safe and Path(auth_audit).is_dir():
                try:
                    from dataclasses import replace as _dc_replace
                    from src.living_authenticity.knowledge.governance.audit.narrative import (
                        generate_lifecycle_narrative,
                    )
                    from src.living_authenticity.knowledge.governance.audit.persistence import (
                        validate_persistence_receipt,
                    )
                    from src.living_authenticity.knowledge.input.processor import (
                        _sanitize_input_type,
                        _sanitize_source_type,
                        is_valid_input_id,
                    )
                    from src.living_authenticity.security.diagnostic import (
                        sanitize_diagnostic_text,
                    )
                    safe_err_msg = sanitize_diagnostic_text(paused_snapshot.get("error_message", ""))
                    hist_src_raw = paused_snapshot.get("source_type", "")
                    hist_type_raw = paused_snapshot.get("input_type", "")
                    hist_id_raw = paused_snapshot.get("input_id", "")
                    hist_hash_raw = paused_snapshot.get("input_hash", "")
                    hist_src = _sanitize_source_type(hist_src_raw) if isinstance(hist_src_raw, str) and hist_src_raw else ""
                    hist_type = _sanitize_input_type(hist_type_raw) if isinstance(hist_type_raw, str) and hist_type_raw else ""
                    hist_id = hist_id_raw if isinstance(hist_id_raw, str) and is_valid_input_id(hist_id_raw) else ""
                    hist_hash = hist_hash_raw if isinstance(hist_hash_raw, str) and len(hist_hash_raw) == 64 else ""
                    stop_prov_items: list[str] = []
                    if hist_src:
                        stop_prov_items.append(f"source_type:{hist_src}")
                    if hist_id:
                        stop_prov_items.append(f"input_id:{hist_id}")
                    if hist_type:
                        stop_prov_items.append(f"input_type:{hist_type}")
                    stage1_safety_codes = (
                        "missing_audit_root",
                        "missing_staging_root",
                        "unsafe_path_boundary",
                    )
                    if (
                        paused_snapshot.get("stage1_safety_halt") is True
                        and paused_snapshot.get("input_provenance_stage") == "post_input_validated"
                        and paused_snapshot.get("error_code") in stage1_safety_codes
                    ):
                        stop_prov_items.append("stage1_halt:safety_checks")
                    stop_query_source = (
                        f"{hist_src}:{hist_id}"
                        if (hist_src and hist_id)
                        else hist_src
                    )
                    stop_lang = self._audit_language
                    writer = AuditWriter(auth_audit)
                    base_rec = AuditRecord(
                        record_id="aud-" + uuid.uuid4().hex[:12],
                        run_id=target_run_id,
                        operating_mode=paused_snapshot.get("source_mode", self._active_source_mode),
                        input_hash=hist_hash,
                        input_hash_source="input_provenance" if hist_hash else "",
                        query_source=stop_query_source,
                        terminal_outcome="stopped_by_user",
                        validation_result="STOPPED",
                        stop_reason="paused run stopped by user",
                        errors=(f"Paused on {paused_snapshot.get('error', 'Error')}: {safe_err_msg}",) if safe_err_msg else ("paused run stopped by user",),
                        provenance=tuple(stop_prov_items),
                        narrative_language=stop_lang,
                        resumed_from_run_id=paused_snapshot.get("resumed_from_run_id", ""),
                        resumed_from_record_id=paused_snapshot.get("error_record_id", ""),
                    )
                    rec = _dc_replace(
                        base_rec,
                        narrative=generate_lifecycle_narrative(base_rec, language=stop_lang),
                    )
                    receipt = writer.append(rec)
                    is_valid, _ = validate_persistence_receipt(
                        receipt,
                        expected_record_id=rec.record_id or None,
                    )
                    audit_persisted = bool(is_valid and receipt.get("persisted") is True)
                except Exception:
                    audit_persisted = False

            partition = "failed"
            if audit_persisted and isinstance(receipt, dict):
                partition = receipt.get("partition", "failed")

            if audit_persisted:
                self._sink({
                    "kind": "audit_persisted",
                    "stage": "audit",
                    "run_id": target_run_id,
                    "persisted": True,
                    "message": f"paused run termination audit persisted ({partition} partition)",
                    "audit_mode": "normal",
                    "audit_partition": partition,
                    "audit_partitions": [partition],
                })
            else:
                self._sink({
                    "kind": "audit_failed",
                    "stage": "audit",
                    "run_id": target_run_id,
                    "message": "paused run termination audit persistence failed",
                    "audit_mode": "unconfigured" if not auth_audit else "failed",
                    "audit_partition": partition,
                })

            with self._lock:
                self._reports[target_run_id] = {
                    "run_id": target_run_id,
                    "accepted": False,
                    "outcome": "STOPPED",
                    "reason": "paused run stopped by user",
                    "processed": 0,
                    "executed": 0,
                    "held": 0,
                    "terminal_outcome": "stopped_by_user",
                    "audit_persisted": audit_persisted,
                }

            self._sink({
                "kind": "stopped",
                "stage": "recovery",
                "run_id": target_run_id,
                "message": "paused run stopped by user",
                "outcome": "STOPPED",
                "terminal_outcome": "stopped_by_user",
            })
            with self._lock:
                self.events.seal_run(target_run_id)
                self._paused_run = None
            return {"stopped": True, "run_id": target_run_id, "terminal_outcome": "stopped_by_user"}
        except Exception:
            with self._lock:
                if isinstance(self._paused_run, dict) and self._paused_run.get("run_id") == raw_paused_run_id:
                    self._paused_run["recovering"] = False
            raise

    def reveal_folder(self, purpose: str) -> dict:
        """List files in the synced directory for the given purpose without leaking secrets."""
        from .picker import display_for, normalize_purpose
        canonical = normalize_purpose(purpose)
        folder = self.session_destination(canonical)
        if not folder or not Path(folder).is_dir():
            return {"purpose": canonical, "display": "", "items": []}

        items = []
        try:
            for child in Path(folder).iterdir():
                if child.name.startswith("."):
                    continue
                try:
                    stat = child.stat()
                    items.append({
                        "name": child.name,
                        "is_dir": child.is_dir(),
                        "size": stat.st_size if child.is_file() else 0,
                        "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    })
                except OSError:
                    continue
        except OSError:
            pass

        items.sort(key=lambda x: x["name"])
        return {
            "purpose": canonical,
            "display": display_for(folder),
            "items": items[:100],
        }

    @staticmethod
    def _norm_model_path(path: str) -> str:
        if not isinstance(path, str) or not path.strip():
            return ""
        try:
            return os.path.normcase(os.path.realpath(path.strip()))
        except OSError:
            return os.path.normcase(path.strip())

    def _resolve_active_embedder(self, model_path: str) -> tuple[Any, str | None]:
        """Return ``(embedder, model_path)``, invalidating a cached embedder if a different folder is selected."""
        selected_norm = self._norm_model_path(model_path)
        with self._lock:
            cached = self._embedder
            if cached is not None:
                cached_raw = (
                    str(getattr(cached, "model_path", "") or "")
                    or self._embedder_model_path
                )
                cached_norm = self._norm_model_path(cached_raw)
                if selected_norm and cached_norm and cached_norm != selected_norm:
                    self._embedder = None
                    self._embedder_model_path = ""
                    return (None, model_path)
                return (cached, None)
            return (None, model_path or None)

    def _record_session_embedder(self, fallback_model_path: str = "") -> None:
        loaded_emb = getattr(self._vault_sync_session, "_embedder", None)
        if loaded_emb is not None:
            raw_path = str(getattr(loaded_emb, "model_path", "") or "") or fallback_model_path
            with self._lock:
                self._embedder = loaded_emb
                self._embedder_model_path = self._norm_model_path(raw_path)

    def authorize_vault_sync(self, vault_root: str | None = None) -> dict:
        """Explicitly authorize synchronization for the selected Vault."""
        paths = self.paths()
        vault = (
            vault_root
            or self.session_destination("vault")
            or paths.get("obsidian", {}).get("vault", "")
            or paths.get("vault", {}).get("root", "")
        )
        if not vault:
            raise AdapterError("validation_error", "No Vault folder is configured.")
        vector_db = (
            self.session_destination("vector_db")
            or paths.get("vector_db", {}).get("lancedb", "")
            or paths.get("vector_db", {}).get("root", "")
        )
        if not vector_db:
            raise AdapterError("validation_error", "No Database folder is configured for the vector index.")
        model_path = (
            self.session_destination("embedding_model")
            or paths.get("models", {}).get("bge_m3", "")
            or paths.get("models", {}).get("root", "")
        )
        embedder, eff_model_path = self._resolve_active_embedder(model_path)
        if embedder is None and not eff_model_path:
            raise AdapterError("validation_error", "No embedding model configured.")
        staging_root = self.session_destination("staging") or paths.get("staging", {}).get("root", "")
        audit_root = self.session_destination("audit") or paths.get("audit", {}).get("root", "")

        from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
        pipe = EvidenceFirstPipeline(stage_observer=self._sink)
        try:
            report = self._vault_sync_session.authorize(
                vault_root=vault,
                vector_db_root=vector_db,
                embedder=embedder,
                model_path=eff_model_path,
                pipeline=pipe,
                staging_root=staging_root,
                audit_root=audit_root,
                auto_watch=False,
            )
            self._record_session_embedder(model_path)
            if report.get("status") not in ("fresh", "stale", "sync_active", "reindex_required"):
                err = report.get("error") or "Initial synchronization failed to produce a fresh index"
                raise AdapterError(
                    "validation_error",
                    f"Vault synchronization authorization failed: {err}",
                    error_code=str(report.get("error_code", "") or ""),
                )
            return {
                "indexed": report.get("status") in ("fresh", "stale"),
                "vault_id": report.get("vault_id", ""),
                "files_discovered": report.get("indexed_notes", 0),
                "notes_indexed": report.get("indexed_vectors", 0),
                "files_skipped": 0,
                "status": report.get("status", ""),
                "reindex_required": bool(report.get("reindex_required", False)),
                "embedding_status": str(report.get("embedding_status", "") or ""),
                "error_code": str(report.get("error_code", "") or ""),
                "error": str(report.get("error", "") or ""),
                "last_synced_at": report.get("last_synced_at", ""),
            }
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                "validation_error",
                f"Vault synchronization authorization failed: {exc}",
                error_code=str(getattr(exc, "error_code", "") or ""),
            )

    def revoke_vault_sync(self) -> dict:
        """Revoke synchronization authorization for the active Vault."""
        return self._vault_sync_session.revoke()

    def get_vault_sync_status(self) -> dict:
        """Return the current synchronization and freshness status."""
        return self._vault_sync_session.get_status()

    def reconcile_vault_sync(self, ticket_id: str | None = None) -> dict:
        """Explicitly reconcile changes for the authorized Vault."""
        with self._reconcile_lock:
            if ticket_id is not None:
                ticket = getattr(self._vault_sync_session, "_active_ticket", None)
                if ticket is None or ticket.ticket_id != ticket_id:
                    raise AdapterError("stale_approval", "Approval ticket is invalid, expired, or already used")
                try:
                    return self._vault_sync_session.reconcile(ticket=ticket)
                except Exception as exc:
                    raise AdapterError(
                        "reconcile_error",
                        str(exc),
                        error_code=str(getattr(exc, "error_code", "") or ""),
                    ) from exc
            else:
                try:
                    changes = self._vault_sync_session.check_changes()
                except AdapterError:
                    raise
                except Exception as exc:
                    raise AdapterError(
                        "reconcile_error",
                        str(exc),
                        error_code=str(getattr(exc, "error_code", "") or ""),
                    ) from exc
                if changes.get("case_a_eligible"):
                    try:
                        return self._vault_sync_session.reconcile()
                    except AdapterError:
                        raise
                    except Exception as exc:
                        raise AdapterError(
                            "reconcile_error",
                            str(exc),
                            error_code=str(getattr(exc, "error_code", "") or ""),
                        ) from exc
                if changes.get("stale"):
                    raise AdapterError("approval_required", "Vault changes detected; explicit operator approval required")
                try:
                    return self._vault_sync_session.reconcile()
                except AdapterError:
                    raise
                except Exception as exc:
                    raise AdapterError(
                        "reconcile_error",
                        str(exc),
                        error_code=str(getattr(exc, "error_code", "") or ""),
                    ) from exc

    def check_vault_sync_changes(self) -> dict:
        """Inspect current Vault changes against recorded index manifest without mutating."""
        return self._vault_sync_session.check_changes()

    def index_vault(self) -> dict:
        """Run initial vector index on configured Vault notes into isolated vector DB."""
        return self.authorize_vault_sync()

    def reindex_vault(self) -> dict:
        """Explicit user-triggered full re-index rebuilding the Vault vector store."""
        with self._lock:
            if self._active_run_id or (self._paused_run and self._paused_run.get("recovering")):
                raise AdapterError(
                    "conflict",
                    "Cannot run Full Re-index while a run is active.",
                    error_code="reindex_blocked_active_run",
                )
            if self._reindex_in_progress:
                raise AdapterError(
                    "conflict",
                    "A Full Re-index is already in progress.",
                    error_code="reindex_in_progress",
                )
            self._reindex_in_progress = True

        try:
            paths = self.paths()
            vault = (
                self.session_destination("vault")
                or self._cfg_str(paths, "obsidian", "vault")
                or self._cfg_str(paths, "vault", "root")
            )
            if not vault:
                raise AdapterError("validation_error", "No Vault folder is configured.")
            vector_db = (
                self.session_destination("vector_db")
                or self._cfg_str(paths, "vector_db", "lancedb")
                or self._cfg_str(paths, "vector_db", "root")
            )
            if not vector_db:
                raise AdapterError("validation_error", "No Database folder is configured for the vector index.")
            model_path = (
                self.session_destination("embedding_model")
                or self._cfg_str(paths, "models", "bge_m3")
                or self._cfg_str(paths, "models", "root")
            )
            embedder, eff_model_path = self._resolve_active_embedder(model_path)
            if embedder is None and not eff_model_path:
                raise AdapterError("validation_error", "No embedding model configured.")
            staging_root = self.session_destination("staging") or self._cfg_str(paths, "staging", "root")
            audit_root = self.session_destination("audit") or self._cfg_str(paths, "audit", "root")

            from src.living_authenticity.knowledge.orchestration import EvidenceFirstPipeline
            pipe = EvidenceFirstPipeline(stage_observer=self._sink)
            try:
                report = self._vault_sync_session.full_reindex(
                    vault_root=vault,
                    vector_db_root=vector_db,
                    embedder=embedder,
                    model_path=eff_model_path,
                    pipeline=pipe,
                    staging_root=staging_root,
                    audit_root=audit_root,
                    auto_watch=False,
                )
                self._record_session_embedder(model_path)
                if report.get("status") not in ("fresh", "stale", "sync_active"):
                    err = report.get("error") or "Full re-index failed to produce a fresh index"
                    raise AdapterError(
                        "validation_error",
                        f"Vault full re-index failed: {err}",
                        error_code=str(report.get("error_code", "") or ""),
                    )
                return {
                    "indexed": report.get("status") in ("fresh", "stale"),
                    "vault_id": report.get("vault_id", ""),
                    "files_discovered": report.get("indexed_notes", 0),
                    "notes_indexed": report.get("indexed_vectors", 0),
                    "files_skipped": 0,
                    "status": report.get("status", ""),
                    "reindex_required": False,
                    "last_synced_at": report.get("last_synced_at", ""),
                }
            except AdapterError:
                raise
            except Exception as exc:
                raise AdapterError(
                    "validation_error",
                    str(exc),
                    error_code=str(getattr(exc, "error_code", "") or ""),
                ) from exc
        finally:
            with self._lock:
                self._reindex_in_progress = False

    def close(self) -> None:
        """Shut down background monitor threads and any app-started Ollama process."""
        with self._lock:
            self._live_metadata_note = None
            self._live_chunk_preview = None
        session_inst = getattr(self, "_vault_sync_session_instance", None)
        if session_inst is not None and session_inst is not _UNSET_SYNC_SESSION:
            session_inst.close()
        runtime = getattr(self, "_ollama_runtime", None)
        if runtime is not None:
            runtime.stop_if_owned()

    # ---- health ---------------------------------------------------------

    def health(self):
        return {"app": APP_NAME, "version": VERSION,
                "instance_id": self.instance_id}


__all__ = [
    "Launcher",
    "AdapterError",
    "APP_NAME",
    "VERSION",
    "TOKEN_HEADER",
    "SOURCE_MODES",
    "APPROVE_DECISIONS",
    "MAX_TEXT_BYTES",
    "MAX_BODY_BYTES",
    "APPROVAL_TIMEOUT_SECONDS",
    "CONSENT_TIMEOUT_SECONDS",
    "MAX_JOURNAL_ENTRIES",
]
