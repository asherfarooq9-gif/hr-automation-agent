"""Policy search over Markdown sections, using BM25."""

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

STOPWORDS = frozenset(
    "a an and are as at be by can do does for from get have how i if in is it many may me much my"
    " of on or our please the their to up us we what when where which who will with you"
    " your".split()
)
K1, B = 1.5, 0.75


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    text: str


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in STOPWORDS]


def load_sections(folder: Path) -> list[Section]:
    sections = []
    for path in sorted(folder.glob("*.md")):
        for part in re.split(r"^## ", path.read_text(encoding="utf-8"), flags=re.M)[1:]:
            title, _, text = part.partition("\n")
            slug = "-".join(re.findall(r"[a-z0-9]+", title.lower()))
            sections.append(Section(f"{path.stem}#{slug}", title.strip(), " ".join(text.split())))
    if not sections:
        raise ValueError(f"no policy sections found in {folder}")
    return sections


class PolicyIndex:
    def __init__(self, sections: list[Section]) -> None:
        # Title words count twice because they name the topic.
        self._documents = [(s, Counter(tokens(f"{s.title} {s.title} {s.text}"))) for s in sections]
        self._average = sum(sum(c.values()) for _, c in self._documents) / len(sections)
        self._frequency = Counter(word for _, counts in self._documents for word in counts)

    def search(self, query: str, limit: int = 2) -> list[Section]:
        """Best sections first. Empty when no query word appears in any policy."""
        words = set(tokens(query))
        scored = [(self._score(words, counts), section) for section, counts in self._documents]
        ranked = sorted((pair for pair in scored if pair[0] > 0), key=lambda pair: -pair[0])
        return [section for _, section in ranked[:limit]]

    def _score(self, words: set[str], counts: Counter) -> float:
        length = sum(counts.values()) / self._average
        total = 0.0
        for word in words & counts.keys():
            seen = self._frequency[word]
            rarity = math.log(1 + (len(self._documents) - seen + 0.5) / (seen + 0.5))
            total += rarity * counts[word] * (K1 + 1) / (counts[word] + K1 * (1 - B + B * length))
        return total
