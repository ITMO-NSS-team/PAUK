"""The explicitly selected experimental profile; generic similarity commands remain configurable."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class SimilarityProfile:
    name: str = "metadata-v2"
    model: str = "BAAI/bge-m3"
    revision: str = "5617a9f61b028005a4858fdac845db406aefb181"
    dimensions: int = 1024
    max_tokens: int = 512
    text_variant: str = "metadata-cleaned"
    top_k: int = 3
    min_score: float = 0.66
    mutual: bool = False
    similarity_layout: bool = True
    minimum_cleaner_version: int = 2

    def as_dict(self) -> dict:
        return asdict(self)


SELECTED_PROFILE = SimilarityProfile()
