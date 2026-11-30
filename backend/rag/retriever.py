"""
The RAG bit: retrieval augmented generation.

What it does: we keep a small library of travel tips written by actual
travellers (gems.json). When you plan a trip, we FIND the tips that match
your destination and interests, and we FEED them to the LLM as context. So
the itinerary can suggest things that are not on any booking site.

How the retrieval works: TF-IDF plus cosine similarity, written from scratch
in about 60 lines. No numpy, no torch, no vector database.

  TF  (term frequency)          - how often a word appears in one document
  IDF (inverse document freq)   - how rare that word is across all documents
  TF x IDF                      - words that are common HERE but rare
                                  everywhere else describe this document best
  cosine similarity             - the angle between two of these vectors;
                                  smaller angle means more similar

v32 upgrade (see rag/eval_retrieval.py for the before/after numbers):
  BM25          - the ranking function search engines used for decades.
                  Like TF-IDF, but a word repeated ten times is not ten times
                  as relevant (saturation, k1), and long tips are not
                  favoured just for being long (length normalisation, b).
  Query expansion - "Spiritual" also looks for aarti, ghats, langar, temple;
                  "cheap stay" also looks for budget, hostel, homestay. The
                  interests on the form are words the tips rarely use, so
                  without this many relevant tips were never found.
  Light stemming - "forts" matches "fort", "walking" matches "walk".
  City names    - "Jaipur, Rajasthan" (what the city picker sends) now finds
                  Jaipur's tips. Before, only a bare "Jaipur" did.
The old TF-IDF scoring is kept as mode="tfidf" so the evaluation can compare.
This is still sparse retrieval, not embeddings. If you want to upgrade it later,
swap this file for sentence-transformers + pgvector and nothing else in the
project has to change - that is why retrieval lives behind one function.
"""

import json
import math
import re
from collections import Counter
from pathlib import Path

CORPUS_PATH = Path(__file__).parent / "gems.json"

# Words too common to be useful for matching.
STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "is", "are", "was", "were", "be", "been",
    "in", "on", "at", "to", "for", "of", "with", "by", "from", "up", "about", "into",
    "it", "its", "this", "that", "these", "those", "you", "your", "if", "as", "so",
    "not", "no", "do", "does", "did", "can", "will", "just", "very", "there", "here",
}

# Query word -> related words the tips actually use. Hand-written from the
# corpus vocabulary; expanded words count half as much as the user's own.
EXPANSIONS = {
    "spiritual": ["aarti", "ghat", "temple", "langar", "river", "evening"],
    "temple": ["aarti", "ghat", "spiritual"],
    "heritage": ["fort", "ruin", "palace", "church", "old", "history", "culture"],
    "culture": ["heritage", "old", "lane", "art", "langar", "church"],
    "history": ["heritage", "fort", "ruin"],
    "food": ["eat", "street", "shack", "langar", "cafe", "breakfast", "seafood"],
    "eat": ["food", "street", "cafe"],
    "nature": ["hill", "tea", "mountain", "trek", "lake", "root", "bridge", "garden", "park"],
    "adventure": ["trek", "rafting", "cycle", "cycling", "pass"],
    "trek": ["hike", "trail", "trek", "village"],
    "hike": ["trek", "walk"],
    "relaxation": ["quiet", "beach", "cafe", "slow", "rooftop"],
    "relax": ["quiet", "beach", "cafe", "slow"],
    "quiet": ["crowd", "calm", "weekday", "early"],
    "crowd": ["quiet", "queue", "weekend", "convoy"],
    "photography": ["sunset", "sunrise", "view", "photograph", "light"],
    "photo": ["photography", "view", "sunset", "sunrise"],
    "view": ["viewpoint", "sunset", "sunrise", "cliff"],
    "shopping": ["market", "bazaar", "haggling"],
    "nightlife": ["cafe", "evening", "rooftop"],
    "cheap": ["budget", "money", "saving", "free"],
    "budget": ["cheap", "money", "saving", "free"],
    "money": ["budget", "saving", "cheap"],
    "stay": ["sleep", "homestay", "hostel", "hotel", "base"],
    "sleep": ["stay", "homestay"],
    "hotel": ["stay", "homestay", "resort"],
    "transport": ["metro", "train", "scooter", "bus", "taxi", "ferry", "boat", "cycle"],
    "around": ["transport", "metro", "scooter", "walk"],
    "taxi": ["scooter", "metro", "transport"],
    "boat": ["ferry", "houseboat", "lake", "river"],
    "warning": ["permit", "altitude", "acclimatise", "planning", "season", "book"],
    "permit": ["warning", "planning"],
    "sunrise": ["dawn", "morning", "early"],
    "morning": ["dawn", "early", "sunrise"],
    "sunset": ["evening", "view"],
    "beach": ["shack", "sea", "swimming", "cliff"],
}

# Interests from the form, as one phrase -> the word to expand from.
PHRASES = {"culture & heritage": "heritage", "culture and heritage": "heritage"}

TAG_WEIGHT = 3          # a tag says what a tip is about: count it three times
TITLE_WEIGHT = 2
EXPANSION_WEIGHT = 0.5
BM25_K1 = 1.2
BM25_B = 0.75
# score / (score + BM25_HALF) turns any BM25 score into 0..1, reaching 0.5 at
# BM25_HALF. Fixed, so the "other city" bar below means the same for every query.
BM25_HALF = 4.0


def tokenize(text: str) -> list[str]:
    """Lowercase, strip punctuation, drop stopwords and single letters."""
    words = re.findall(r"[a-z]+", text.lower())
    return [w for w in words if w not in STOPWORDS and len(w) > 2]


def stem(word: str) -> str:
    """A deliberately tiny stemmer: plurals and -ing. Enough for this corpus."""
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
        if len(word) > 3 and word[-1] == word[-2]:      # "shopping" -> "shop"
            word = word[:-1]
        return word
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _stems(words: list[str]) -> list[str]:
    return [stem(w) for w in words]


def _city_key(city: str) -> str:
    from tools.city_prices import normalise_city
    return normalise_city(city)


class GemRetriever:
    """
    Loads the corpus once at startup and builds both indexes in memory.
    With a few dozen documents this takes microseconds.
    """

    def __init__(self, corpus_path: Path = CORPUS_PATH):
        self.documents: list[dict] = []
        self.doc_vectors: list[dict[str, float]] = []   # TF-IDF (baseline)
        self.idf: dict[str, float] = {}
        self.doc_terms: list[Counter] = []              # BM25
        self.doc_len: list[int] = []
        self.avg_len = 1.0
        self.bm25_idf: dict[str, float] = {}
        self._load(corpus_path)

    def _load(self, path: Path):
        if not path.exists():
            print("[rag] gems.json not found, retrieval disabled")
            return

        self.documents = json.loads(path.read_text(encoding="utf-8"))

        # --- baseline TF-IDF index (unchanged from v31) ---
        tokenized = []
        for doc in self.documents:
            blob = " ".join([
                doc.get("city", ""),
                doc.get("title", ""),
                doc.get("text", ""),
                " ".join(doc.get("tags", [])),
            ])
            tokenized.append(tokenize(blob))
        total_docs = len(tokenized)
        appears_in = Counter()
        for words in tokenized:
            for word in set(words):
                appears_in[word] += 1
        self.idf = {
            word: math.log((total_docs + 1) / (count + 1)) + 1.0
            for word, count in appears_in.items()
        }
        self.doc_vectors = [self._vector(words) for words in tokenized]

        # --- BM25 index: stemmed, with tags and title weighted up ---
        for doc in self.documents:
            words = (_stems(tokenize(doc.get("city", "")))
                     + _stems(tokenize(doc.get("title", "")))   * TITLE_WEIGHT
                     + _stems(tokenize(doc.get("text", "")))
                     + _stems(tokenize(" ".join(doc.get("tags", [])))) * TAG_WEIGHT)
            self.doc_terms.append(Counter(words))
            self.doc_len.append(len(words))
        self.avg_len = sum(self.doc_len) / max(1, len(self.doc_len))
        df = Counter()
        for terms in self.doc_terms:
            df.update(terms.keys())
        n = len(self.doc_terms)
        self.bm25_idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        print(f"[rag] indexed {total_docs} travel tips")

    # ------------------------------------------------------------------
    # Baseline: TF-IDF + cosine (v31)
    # ------------------------------------------------------------------
    def _vector(self, words: list[str]) -> dict[str, float]:
        """Build one normalised TF-IDF vector. Stored as a dict = sparse vector."""
        if not words:
            return {}
        counts = Counter(words)
        vector = {w: (c / len(words)) * self.idf.get(w, 1.0) for w, c in counts.items()}
        magnitude = math.sqrt(sum(v * v for v in vector.values()))
        if magnitude == 0:
            return {}
        return {w: v / magnitude for w, v in vector.items()}

    @staticmethod
    def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
        """Dot product of two already-normalised vectors = cosine similarity."""
        if len(a) > len(b):
            a, b = b, a
        return sum(value * b.get(word, 0.0) for word, value in a.items())

    # ------------------------------------------------------------------
    # v32: BM25 + query expansion
    # ------------------------------------------------------------------
    def expand(self, query: str, use_expansion: bool = True) -> dict[str, float]:
        """Query -> {stemmed term: weight}. The user's own words weigh 1.0."""
        low = query.lower()
        for phrase, word in PHRASES.items():
            low = low.replace(phrase, f" {word} ")
        weights: dict[str, float] = {}
        for word in tokenize(low):
            weights[stem(word)] = 1.0
        for word in list(weights) if use_expansion else []:
            for extra in EXPANSIONS.get(word, []):
                term = stem(extra)
                weights.setdefault(term, EXPANSION_WEIGHT)
        return weights

    def _bm25(self, weights: dict[str, float], i: int) -> float:
        terms, length = self.doc_terms[i], self.doc_len[i]
        score = 0.0
        for term, weight in weights.items():
            tf = terms.get(term, 0)
            if not tf:
                continue
            idf = self.bm25_idf.get(term, 0.0)
            norm = tf * (BM25_K1 + 1) / (tf + BM25_K1 * (1 - BM25_B + BM25_B * length / self.avg_len))
            score += weight * idf * norm
        return score

    def relevance(self, query: str, mode: str = "bm25") -> list[float]:
        """A 0..1 relevance for every document, ignoring the city.

        mode: "bm25" (v32), "bm25-plain" (BM25 without query expansion, for
        the evaluation) or "tfidf" (v31)."""
        if mode == "tfidf":
            qv = self._vector(tokenize(query))
            return [self._cosine(qv, dv) if qv else 0.0 for dv in self.doc_vectors]
        weights = self.expand(query, use_expansion=(mode != "bm25-plain"))
        if not weights:
            return [0.0] * len(self.documents)
        raw = [self._bm25(weights, i) for i in range(len(self.documents))]
        return [r / (r + BM25_HALF) for r in raw]

    # A tip from a DIFFERENT city has to be this relevant on its own merits
    # before we will show it. Without this, a Dehradun trip was being shown
    # "eat at the langar in Amritsar" just because both mention food.
    OTHER_CITY_THRESHOLD = 0.18
    OTHER_CITY_THRESHOLD_BM25 = 0.5

    def search(self, query: str, city: str = "", top_k: int = 5,
               min_score: float = 0.02, mode: str = "bm25") -> list[dict]:
        """
        Find the most relevant tips.

        Two rules working together:
          1. tips from the right city get a bonus, because "a quiet cafe" in
             Goa is useless if you are going to Manali
          2. tips from anywhere else must clear a much higher bar on their own
             relevance, and get tagged so the UI can label them honestly
        """
        if not self.documents:
            return []
        if not tokenize(query + " " + city):
            return []

        if mode == "tfidf":
            # v31 behaviour, kept for the evaluation: raw city string, city
            # words mixed into the query.
            city_key = city.strip().lower()
            scores = self.relevance(query + " " + city, mode="tfidf")
            threshold = self.OTHER_CITY_THRESHOLD
        else:
            city_key = _city_key(city)
            scores = self.relevance(query, mode="bm25")
            threshold = self.OTHER_CITY_THRESHOLD_BM25

        scored = []
        for i, raw_score in enumerate(scores):
            doc_city = self.documents[i].get("city", "").lower()
            same_city = bool(city_key) and (doc_city == city_key or city_key in doc_city)
            if same_city:
                score = raw_score + (0.35 if doc_city == city_key else 0.15)
            else:
                if city_key and raw_score < threshold:
                    continue
                score = raw_score
            if score >= min_score:
                scored.append((score, i, same_city))

        # Same-city tips always come first, then by score.
        scored.sort(key=lambda row: (row[2], row[0]), reverse=True)

        # If we have anything at all for the real destination, show only those.
        local = [row for row in scored if row[2]]
        if local:
            scored = local

        results = []
        for score, i, same_city in scored[:top_k]:
            gem = dict(self.documents[i])
            gem["score"] = round(score, 3)
            gem["same_city"] = same_city
            results.append(gem)
        return results

    def as_prompt_context(self, gems: list[dict]) -> str:
        """Format the retrieved tips so we can paste them into the LLM prompt."""
        if not gems:
            return "No local tips found for this destination."
        lines = [f"- {g['title']} ({g['city']}): {g['text']}" for g in gems
                 if g.get("same_city", True)]
        if not lines:
            return "No local tips found for this destination."
        return "Local tips from travellers:\n" + "\n".join(lines)


# One shared instance for the whole app.
retriever = GemRetriever()
