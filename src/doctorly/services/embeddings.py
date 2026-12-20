from functools import lru_cache

from sentence_transformers import SentenceTransformer

EMBEDDING_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIMENSION = 384


class EmbeddingService:
    def __init__(
        self,
        model_name: str = EMBEDDING_MODEL_NAME,
        device: str | None = None,
    ) -> None:
        self.model_name = model_name
        self.model = SentenceTransformer(model_name, device=device)
        if self.model.get_embedding_dimension() != EMBEDDING_DIMENSION:
            raise ValueError(
                f"{model_name} must produce {EMBEDDING_DIMENSION}-dimension vectors"
            )

    @property
    def max_tokens(self) -> int:
        """Input length the model reads; anything longer is truncated."""
        return int(self.model.max_seq_length)

    def count_tokens(self, text: str) -> int:
        """Word-piece tokens including the special tokens the model adds."""
        return len(self.model.tokenizer(text, add_special_tokens=True)["input_ids"])

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if any(not text.strip() for text in texts):
            raise ValueError("Text to embed cannot be empty")
        if not texts:
            return []
        embeddings = self.model.encode(
            [text.strip() for text in texts],
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
            batch_size=32,
        )
        return [[float(value) for value in row] for row in embeddings]

    def embed_text(self, text: str) -> list[float]:
        normalized_text = text.strip()
        if not normalized_text:
            raise ValueError("Text to embed cannot be empty")

        embedding = self.model.encode(
            normalized_text,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return [float(value) for value in embedding]


@lru_cache(maxsize=1)
def get_embedding_service() -> EmbeddingService:
    return EmbeddingService()
