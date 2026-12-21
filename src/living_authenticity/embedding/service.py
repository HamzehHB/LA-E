from pathlib import Path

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

    @property
    def dimension(self) -> int:
        """Return embedding vector dimension."""
        if hasattr(self.model, "get_dimension"):
            return int(self.model.get_dimension())
        return int(getattr(self.model, "dimension", 0))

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