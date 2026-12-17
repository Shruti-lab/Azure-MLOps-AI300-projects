from prometheus_client import Counter, Histogram

RETRIEVAL_SCORE = Histogram(
    "rag_retrieval_cosine_score",
    "Cosine similarity score of retrieved chunks",
    buckets=[0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
)
REFUSAL_COUNTER = Counter(
    "rag_refusal_total",
    "Number of queries refused due to insufficient evidence",
)
QUERY_COUNTER = Counter(
    "rag_query_total",
    "Total queries received (answered + refused)",
)
CHUNKS_RETRIEVED = Histogram(
    "rag_chunks_retrieved",
    "Number of chunks above threshold per query",
    buckets=[0, 1, 2, 3, 4, 5],
)
