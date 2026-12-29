from pathlib import Path

from .identity import compute_model_fingerprint
from .loader import load_embedding_model


class EmbeddingService:
    def __init__(self, model_path: str):
        self.model_path = str(model_path or "")
        self.model = load_embedding_model(model_path)
        self.provider_name = str(
            getattr(self.model, "provider_name", None) or "sentence_transformers"
        )
        base_name = Path(self.model_path).name if self.model_path else ""
        self.model_name = str(
            getattr(self.model, "model_name", None) or base_name or "local_embedding_model"
        )
        self.model_version = str(getattr(self.model, "model_version", None) or "1.0")
        self._cached_dimension: int | None = None
        self._cached_fingerprint: str = ""

    @property
    def dimension(self) -> int:
        """Return embedding vector dimension."""
        if self._cached_dimension is None:
            if hasattr(self.model, "get_dimension"):
                self._cached_dimension = int(self.model.get_dimension())
            else:
                self._cached_dimension = int(getattr(self.model, "dimension", 0))
        return self._cached_dimension

    @property
    def model_fingerprint(self) -> str:
        """Return privacy-safe content/metadata fingerprint for this embedding model."""
        if not self._cached_fingerprint:
            self._cached_fingerprint = compute_model_fingerprint(
                model_path=self.model_path,
                provider_name=self.provider_name,
                model_name=self.model_name,
                model_version=self.model_version,
                dimension=self.dimension,
            )
        return self._cached_fingerprint

    def embed(self, text: str):
        return self.model.encode([text])[0]

    def embed_batch(self, texts):
        """Embed many texts in one call, preserving input order."""
        items = list(texts)
        for item in items:
            if not isinstance(item, str):
                raise TypeError("texts must hold strings")
        if not items:
            return []
        return list(self.model.encode(items))