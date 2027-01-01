"""Central configuration loading for the LivingAuthenticity Environment.

All configuration files live in the ``Config`` directory, and this module
is the single place in the codebase that reads them.

Configuration files:

* ``paths.example.yaml`` -- committed template with generic, portable
  values. It defines the contract for a valid paths configuration and is
  the starting point for every new developer.
* ``paths.local.yaml`` -- optional, gitignored file with the real
  machine-specific values. It overrides ``paths.example.yaml`` value by
  value and must never be committed.
* ``models.yaml`` -- committed, machine-independent model settings.

Repository-internal locations are always derived from the repository
root and can never be overridden by any config file:

* ``project.root``  -- the repository root itself
* ``logs.root``     -- ``<repository root>/Logs``
* ``prompts.root``  -- ``<repository root>/Prompts``

Public API:

* ``load_paths(config_dir)`` -- load ``paths.example.yaml``, apply the
  optional ``paths.local.yaml`` overrides, inject the derived
  repository-internal locations, and validate the result.
* ``load_models(config_dir)`` -- load and validate ``models.yaml``.
* ``ConfigError`` -- raised when a configuration file is missing or
  invalid.

The module-level ``PATHS`` and ``MODELS`` objects hold the validated
configuration of the repository ``Config`` directory and are the values
consumed by the rest of the codebase.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

CONFIG_DIR = ROOT / "Config"

PATHS_EXAMPLE_FILE = "paths.example.yaml"
PATHS_LOCAL_FILE = "paths.local.yaml"
MODELS_FILE = "models.yaml"
LLM_EXAMPLE_FILE = "llm.example.yaml"
LLM_LOCAL_FILE = "llm.local.yaml"
LOCALIZATION_EXAMPLE_FILE = "localization.example.yaml"
LOCALIZATION_LOCAL_FILE = "localization.local.yaml"

_PATHS_REQUIRED_KEYS = (
    "data.root",
    "models.bge_m3",
    "vector_db.lancedb",
    "memory.root",
    "obsidian.vault",
    "zotero.library",
    "exports.root",
    "cache.root",
)

# Optional keys: validated only when present, because a deployment that
# never stages anything does not need them. ``staging.root`` is the single
# explicitly authorized controlled-execution staging destination; leaving
# it unset authorizes no staging location inside guarded persistent data.
# ``audit.root`` is the single explicitly authorized persistent-audit
# destination (append-only traceability records); ``audit.passed`` and
# ``audit.failed`` optionally relocate the two storage categories to
# independently selectable directories inside that root (defaults:
# ``<audit.root>/passed`` and ``<audit.root>/failed``).
_PATHS_OPTIONAL_STRING_KEYS = (
    "staging.root",
    "audit.root",
    "audit.passed",
    "audit.failed",
)


class ConfigError(RuntimeError):
    """Raised when a configuration file is missing or invalid."""


def _load_yaml(path: Path) -> dict:

    if not path.is_file():
        raise ConfigError(
            f"Configuration file not found: {path}"
        )

    try:
        with path.open("r", encoding="utf-8") as file:
            data = yaml.safe_load(file)
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(
            f"Could not read configuration file {path}: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ConfigError(
            f"Configuration file {path} must contain a mapping at the top level."
        )

    return data


def _deep_merge(base: dict, override: dict) -> dict:

    merged = dict(base)

    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value

    return merged


def _resolve(data: dict, dotted_key: str):

    value = data

    for part in dotted_key.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]

    return value


def _require_non_empty_strings(data: dict, dotted_keys, source: Path) -> None:

    for key in dotted_keys:
        value = _resolve(data, key)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"Invalid configuration in {source}: "
                f"'{key}' must be set to a non-empty string. "
                f"Copy paths.example.yaml to paths.local.yaml "
                f"and set the real values there."
            )


def _require_optional_strings(data: dict, dotted_keys, source: Path) -> None:

    for key in dotted_keys:
        value = _resolve(data, key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"Invalid configuration in {source}: "
                f"'{key}' must be either absent or a non-empty string."
            )


def _derived_repository_paths() -> dict:

    return {
        "project": {"root": str(ROOT)},
        "logs": {"root": str(ROOT / "Logs")},
        "prompts": {"root": str(ROOT / "Prompts")},
    }


def load_paths(config_dir: Path | str | None = None) -> dict:
    """Load the paths configuration for ``config_dir``.

    ``paths.example.yaml`` provides the defaults, an optional
    ``paths.local.yaml`` overrides it value by value, and the
    repository-internal locations (``project``, ``logs`` and
    ``prompts``) are always derived from the repository root.
    """
    if config_dir is None:
        config_dir = CONFIG_DIR
    config_dir = Path(config_dir)

    data = _load_yaml(config_dir / PATHS_EXAMPLE_FILE)

    local = config_dir / PATHS_LOCAL_FILE
    if local.is_file():
        data = _deep_merge(data, _load_yaml(local))

    data.update(_derived_repository_paths())

    _require_non_empty_strings(data, _PATHS_REQUIRED_KEYS, config_dir)
    _require_optional_strings(data, _PATHS_OPTIONAL_STRING_KEYS, config_dir)

    return data


def load_paths_local_raw(config_dir: Path | str | None = None) -> dict:
    """Load only ``paths.local.yaml`` without merging ``paths.example.yaml``.

    Returns an empty mapping when ``paths.local.yaml`` does not exist.
    Used to determine which keys the user has actually configured,
    without inspecting placeholder values from ``paths.example.yaml``.
    """
    if config_dir is None:
        config_dir = CONFIG_DIR
    local = Path(config_dir) / PATHS_LOCAL_FILE
    if not local.is_file():
        return {}
    return _load_yaml(local)


def load_models(config_dir: Path | str | None = None) -> dict:
    """Load and validate ``models.yaml`` from ``config_dir``."""
    if config_dir is None:
        config_dir = CONFIG_DIR
    source = Path(config_dir) / MODELS_FILE
    data = _load_yaml(source)

    embedding = data.get("embedding")
    if not isinstance(embedding, dict) or not isinstance(embedding.get("active"), str):
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"'embedding.active' must be a string."
        )

    active = embedding["active"]

    model = data.get(active)
    if not isinstance(model, dict):
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"no section found for the active embedding model '{active}'."
        )

    dimension = model.get("dimension")
    if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension <= 0:
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"'{active}.dimension' must be a positive integer."
        )

    if not isinstance(model.get("normalize"), bool):
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"'{active}.normalize' must be a boolean."
        )

    batch_size = model.get("batch_size")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"'{active}.batch_size' must be a positive integer."
        )

    if "max_chunk_chars" in model:
        max_chunk_chars = model.get("max_chunk_chars")
        if (
            not isinstance(max_chunk_chars, int)
            or isinstance(max_chunk_chars, bool)
            or max_chunk_chars <= 0
        ):
            raise ConfigError(
                f"Invalid configuration in {source}: "
                f"'{active}.max_chunk_chars' must be a positive integer."
            )

    return data


def get_max_chunk_chars(models: dict | None = None, default: int = 1600) -> int:
    """Return the single configured ``max_chunk_chars`` limit for the active embedding model."""
    data = models if isinstance(models, dict) else MODELS
    embedding = data.get("embedding") if isinstance(data, dict) else None
    active = embedding.get("active") if isinstance(embedding, dict) else None
    model = data.get(active) if (isinstance(data, dict) and isinstance(active, str)) else None
    val = model.get("max_chunk_chars") if isinstance(model, dict) else None
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    return int(default)


def load_llm(config_dir: Path | str | None = None) -> dict:
    """Load and validate ``llm.example.yaml`` with local overrides.

    Follows the same contract as :func:`load_paths`: the committed
    example provides portable defaults and an optional gitignored
    ``llm.local.yaml`` overrides it value by value. The provider layer
    is a formal workflow component; ``provider`` selects only the
    implementation behind it.
    """
    if config_dir is None:
        config_dir = CONFIG_DIR
    config_dir = Path(config_dir)
    source = config_dir / LLM_EXAMPLE_FILE
    data = _load_yaml(source)

    local = config_dir / LLM_LOCAL_FILE
    if local.is_file():
        data = _deep_merge(data, _load_yaml(local))

    section = data.get("llm")
    if not isinstance(section, dict):
        raise ConfigError(
            f"Invalid configuration in {source}: 'llm' must be a mapping."
        )

    provider = section.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"'llm.provider' must be a non-empty string "
            f"(use \"disabled\" for the safe default: the formal stage "
            f"then stops safely instead of proceeding)."
        )

    for key in ("model", "endpoint", "credential_env"):
        value = section.get(key, "")
        if value is None:
            section[key] = ""
            continue
        if not isinstance(value, str):
            raise ConfigError(
                f"Invalid configuration in {source}: "
                f"'llm.{key}' must be a string."
            )

    for key in ("timeout_seconds", "max_tokens", "max_candidates",
                "max_body_characters", "context_length"):
        value = section.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"Invalid configuration in {source}: "
                f"'llm.{key}' must be a positive integer."
            )

    return data


_LANGUAGES_SUPPORTED = ("en", "fa")
_LANGUAGES_DEFAULTS = {"app": "en", "staging": "en", "audit": "en"}


def load_languages(config_dir: Path | str | None = None) -> dict:
    """Load and validate the three independent language domains.

    Follows the same contract as :func:`load_llm`: the committed
    ``localization.example.yaml`` provides portable defaults and an
    optional gitignored ``localization.local.yaml`` overrides each domain
    independently. Only ``en``/``fa`` are accepted; anything else raises
    ``ConfigError``. The three domains never collapse to one value.
    """
    if config_dir is None:
        config_dir = CONFIG_DIR
    config_dir = Path(config_dir)
    source = config_dir / LOCALIZATION_EXAMPLE_FILE
    data = _load_yaml(source)
    local = config_dir / LOCALIZATION_LOCAL_FILE
    if local.is_file():
        data = _deep_merge(data, _load_yaml(local))
    section = data.get("language")
    if not isinstance(section, dict):
        raise ConfigError(
            f"Invalid configuration in {source}: "
            f"'language' must be a mapping."
        )
    result = {}
    for domain in ("app", "staging", "audit"):
        raw = section.get(domain, _LANGUAGES_DEFAULTS[domain])
        text = raw.strip().lower() if isinstance(raw, str) else ""
        aliases = {"english": "en", "persian": "fa", "farsi": "fa"}
        code = aliases.get(text, text)
        if code not in _LANGUAGES_SUPPORTED:
            raise ConfigError(
                f"Invalid configuration in {source}: "
                f"'language.{domain}' must be one of: en, fa."
            )
        result[domain] = code
    return {"language": result}


def save_paths_local(updates: dict, config_dir: Path | str | None = None) -> dict:
    """Save updates to paths.local.yaml and reload PATHS."""
    if config_dir is None:
        config_dir = CONFIG_DIR
    config_dir = Path(config_dir)
    target = config_dir / PATHS_LOCAL_FILE
    existing = _load_yaml(target) if target.is_file() else {}
    merged = _deep_merge(existing, updates)
    with target.open("w", encoding="utf-8") as f:
        yaml.safe_dump(merged, f, sort_keys=False, allow_unicode=True)
    global PATHS
    PATHS = load_paths(config_dir)
    return PATHS


_LLM_SUPPORTED_PROVIDERS = ("disabled", "ollama", "cloud")


def save_llm_local(updates: dict, config_dir: Path | str | None = None) -> dict:
    """Save updates to llm.local.yaml and reload (fail closed on unsupported provider)."""
    if not isinstance(updates, dict):
        raise ConfigError("llm updates must be a mapping.")
    if config_dir is None:
        config_dir = CONFIG_DIR
    config_dir = Path(config_dir)
    target = config_dir / LLM_LOCAL_FILE
    existing = _load_yaml(target) if target.is_file() else {}
    if "llm" in updates and isinstance(updates["llm"], dict):
        merged = _deep_merge(existing, updates)
    else:
        merged = _deep_merge(existing, {"llm": updates})
    llm_section = merged.get("llm")
    if isinstance(llm_section, dict) and "provider" in llm_section:
        raw_provider = llm_section.get("provider")
        normalized = raw_provider.strip().lower() if isinstance(raw_provider, str) else ""
        if normalized not in _LLM_SUPPORTED_PROVIDERS:
            raise ConfigError(
                f"Unsupported llm.provider: {raw_provider!r} "
                f"(supported: {', '.join(_LLM_SUPPORTED_PROVIDERS)})"
            )
        llm_section["provider"] = normalized
    with target.open("w", encoding="utf-8") as f:
        yaml.safe_dump(merged, f, sort_keys=False, allow_unicode=True)
    return load_llm(config_dir)


def save_localization_local(updates: dict, config_dir: Path | str | None = None) -> dict:
    """Save updates to localization.local.yaml and reload LANGUAGES."""
    if config_dir is None:
        config_dir = CONFIG_DIR
    config_dir = Path(config_dir)
    target = config_dir / LOCALIZATION_LOCAL_FILE
    existing = _load_yaml(target) if target.is_file() else {}
    if "language" in updates and isinstance(updates["language"], dict):
        merged = _deep_merge(existing, updates)
    else:
        merged = _deep_merge(existing, {"language": updates})
    with target.open("w", encoding="utf-8") as f:
        yaml.safe_dump(merged, f, sort_keys=False, allow_unicode=True)
    global LANGUAGES
    LANGUAGES = load_languages(config_dir)
    return LANGUAGES


def reload_settings(config_dir: Path | str | None = None) -> tuple:
    """Reload PATHS, MODELS, and LANGUAGES from disk."""
    if config_dir is None:
        config_dir = CONFIG_DIR
    global PATHS, MODELS, LANGUAGES
    PATHS = load_paths(config_dir)
    MODELS = load_models(config_dir)
    LANGUAGES = load_languages(config_dir)
    return (PATHS, MODELS, LANGUAGES)


PATHS = load_paths()
MODELS = load_models()
LANGUAGES = load_languages()
