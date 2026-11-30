"""
Measure the tips search with numbers: v31 TF-IDF vs v32 BM25 (+ expansion).

    python -m rag.eval_retrieval          (from the backend folder)

Two tests:

1. RELEVANCE - 18 queries written the way travellers and the trip form talk
   ("Spiritual", "cheap place to sleep", "getting around without taxis"),
   each with the tips a person would call relevant, labelled by hand from
   gems.json. The city is ignored, so this measures ranking alone.
     recall@5  share of the relevant tips that appear in the top 5
     MRR       1 / rank of the first relevant tip, averaged (1.0 = always first)

Be honest about this number in a viva: the expansion list and these labels
were written by the same person who could see the corpus, so the gain is an
upper bound. The fair test is new tips and new queries written by someone
else; the harness below runs unchanged on them.

2. CITY MATCHING - for every city with tips, search the way the agent does
   (interests as the query) with the city written as the city picker sends
   it ("Jaipur, Rajasthan"). Counts how often the city's own tips come back.
"""

from rag.retriever import retriever

# query -> indexes into gems.json of the tips that answer it
LABELLED = {
    "Spiritual": {15, 38, 39},
    "Culture & Heritage": {2, 5, 10, 20, 22, 24, 32, 34, 38},
    "Food": {1, 9, 33, 38},
    "Nature": {13, 29, 33, 40, 41},
    "Adventure": {13, 16, 40},
    "Relaxation": {4, 7, 30, 34},
    "Photography": {0, 5, 19, 21, 26},
    "cheap place to sleep": {6, 11, 31, 33, 42},
    "getting around without taxis": {8, 23, 25, 32},
    "avoid the crowds": {0, 7, 10, 21, 22, 24, 35, 41},
    "permits and things that can go wrong": {12, 36, 37, 40, 43, 44},
    "watch the sunrise": {19, 29, 35, 39},
    "boat rides": {3, 19, 28},
    "save money on tickets": {2, 3, 16, 21},
    "quiet early morning walk": {5, 18, 24, 29},
    "temples and ghats": {15, 19, 39},
    "street food breakfast": {1, 9},
    "trek in the hills": {13, 40},
}

MODES = [("v31 TF-IDF", "tfidf"), ("BM25 only", "bm25-plain"), ("v32 BM25 + expansion", "bm25")]


def rank(query: str, mode: str) -> list[int]:
    scores = retriever.relevance(query, mode=mode)
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    return [i for i in order if scores[i] > 0]


def relevance_scores(mode: str) -> dict:
    recalls, rrs = [], []
    for query, relevant in LABELLED.items():
        ranked = rank(query, mode)
        top = set(ranked[:5])
        recalls.append(len(top & relevant) / min(5, len(relevant)))
        first = next((pos for pos, i in enumerate(ranked, 1) if i in relevant), None)
        rrs.append(1 / first if first else 0.0)
    return {"recall@5": sum(recalls) / len(recalls), "mrr": sum(rrs) / len(rrs)}


def city_scores(mode: str) -> dict:
    """Share of cities whose own tips come back when the city is written 'City, State'."""
    from collections import defaultdict
    by_city = defaultdict(list)
    for i, doc in enumerate(retriever.documents):
        by_city[doc["city"]].append(i)
    hits = 0
    for city in by_city:
        results = retriever.search("Culture & Heritage Food", city=f"{city.title()}, India",
                                   top_k=5, mode=mode)
        if any(r.get("same_city") for r in results):
            hits += 1
    return {"cities_found": hits, "cities": len(by_city)}


def main() -> dict:
    out = {}
    print(f"{'':24}{'recall@5':>10}{'MRR':>8}{'city match':>14}")
    for label, mode in MODES:
        rel = relevance_scores(mode)
        city = city_scores("tfidf" if mode == "tfidf" else "bm25")
        out[mode] = {**rel, **city}
        print(f"{label:24}{rel['recall@5']:>10.2f}{rel['mrr']:>8.2f}"
              f"{city['cities_found']:>8}/{city['cities']}")
    return out


if __name__ == "__main__":
    main()
