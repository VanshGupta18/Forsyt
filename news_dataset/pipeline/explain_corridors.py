"""Daily job: a short natural-language explanation of each corridor's risk
score, generated once per day by an LLM (via the Strands Agents SDK) and
stored in Postgres — not served live.

The model provider is chosen by news_dataset/agent_model.py, shared with the
portfolio summary (api/ai_summary.py) so both features have one configuration
surface. On the GitHub Actions runner that means Ollama, installed and pulled
for the few minutes this job takes.

Beginner note — why this is a batch job, not a live API endpoint:
    Running LLM inference needs either a paid always-on server, or, here, a
    fresh Ollama pull on the GitHub Actions runner for the few minutes this
    takes once a day (see .github/workflows/daily_index.yml). The Flask API
    only ever reads what this script already wrote (see api/server.py's
    GET /api/corridor/<id>/explanation) — no inference happens at request
    time, so there is nothing here that needs an always-on server.

Run standalone: python -m news_dataset.pipeline.explain_corridors
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gpr_index.scripts.corridors import CORRIDOR_PLACES  # noqa: E402
from news_dataset import agent_model, db  # noqa: E402

ARTICLES_PER_CORRIDOR = 5
# Extra slots reserved for vector-search hits, on top of the exact place
# matches. Kept separate so semantically-relevant coverage still reaches the
# model on corridors whose exact matches already fill ARTICLES_PER_CORRIDOR.
SEMANTIC_EXTRA = 3

SYSTEM_PROMPT = (
    "You are a geopolitical risk analyst. Given a trade corridor's risk "
    "score and a handful of related recent headlines, write a 2-4 sentence "
    "explanation of why the risk score is where it is today. Reference the "
    "actual headlines given, not generic geopolitics commentary. Do not "
    "invent facts that are not present in the input. If no headlines are "
    "given, say the score reflects the absence of recent corridor-specific "
    "news rather than guessing at a cause."
)


def _places_for_corridor(corridor_id: str) -> list[str]:
    """Place names (from gpr_index's corridor definitions) belonging to a corridor,
    e.g. "taiwan_south_china_sea" -> ["Taiwan Strait", "South China Sea"]. These are
    the same place names embedded in articles' nlp_locations by nlp/locations.py,
    so they're what db.get_recent_news(corridor=...) actually matches against —
    the corridor *slug* itself (e.g. "taiwan_south_china_sea") never appears in
    article text and would match nothing.
    """
    return [
        name
        for name, spec in CORRIDOR_PLACES.items()
        if corridor_id in spec.get("corridors", ())
    ]


def _semantic_articles(corridor_row: dict, limit: int) -> list[dict]:
    """Coverage that is *about* this corridor without naming any of its places.

    _places_for_corridor() can only find articles whose nlp_locations carries
    one of the corridor's exact place names, so an article about, say, shipping
    insurance rates collapsing on a route is invisible to it. Vector search over
    the embeddings nlp/themes.py already computes catches those. A no-op
    returning [] when OpenSearch isn't configured (see search/opensearch_client.py).
    """
    from news_dataset.search import opensearch_client

    if not opensearch_client.is_enabled():
        return []
    places = _places_for_corridor(corridor_row["corridor"])
    query = f"{corridor_row['corridor_name']}. {', '.join(places)}"
    hits = opensearch_client.semantic_search(query, k=limit)
    return db.get_articles_by_ids([h["article_id"] for h in hits])


def _cited_articles(corridor_row: dict, limit: int = ARTICLES_PER_CORRIDOR) -> list[dict]:
    seen: dict[int, dict] = {}
    for place in _places_for_corridor(corridor_row["corridor"]):
        for row in db.get_recent_news(corridor=place, limit=limit, tagged_only=True):
            seen.setdefault(row["id"], row)
    articles = sorted(
        seen.values(),
        key=lambda r: r.get("published_at") or r.get("scraped_at") or "",
        reverse=True,
    )[:limit]

    # Top up with vector hits the exact match couldn't see. Failure here must
    # not cost us the exact matches we already have.
    try:
        known = {a["id"] for a in articles}
        for row in _semantic_articles(corridor_row, SEMANTIC_EXTRA):
            if row["id"] not in known:
                articles.append(row)
    except Exception as exc:  # noqa: BLE001 - vector search is an optional enrichment
        print(f"[explain_corridors] semantic retrieval skipped: {exc}")
    return articles


def _build_agent():
    return agent_model.build_agent(SYSTEM_PROMPT, temperature=0.2)


def explain_corridor(agent, corridor_row: dict, articles: list[dict]) -> str:
    headlines = (
        "\n".join(f"- {a['title']} ({a['source']})" for a in articles)
        if articles
        else "(no recent tagged articles for this corridor)"
    )
    def num(key):
        v = corridor_row.get(key)
        return f"{float(v):.1f}" if v is not None else "n/a"

    # The page headlines the 7-day operational average; today's value is a
    # single (often still-filling) day and is 0 on any day without a hit, so
    # anchoring on it produced "risk is 0.0" next to a non-zero headline.
    prompt = (
        f"Corridor: {corridor_row['corridor_name']}\n"
        f"Operational risk score (7-day average, the headline number): {num('corridor_risk_7ma')}\n"
        f"30-day average: {num('corridor_risk_30ma')}\n"
        f"Today's single-day reading (partial day, often 0 when no article "
        f"mentions the route yet): {num('corridor_risk')}\n"
        f"Recent related headlines:\n{headlines}\n\n"
        "Explain why this corridor's 7-day operational risk score is at this level, "
        "using the headlines. Compare it with the 30-day average."
    )
    result = agent(prompt)
    return str(result).strip()


def run() -> dict:
    latest, rows = db.get_corridors_latest()
    if not rows:
        db.log_pipeline_run("explain_corridors", "skipped", {"reason": "no corridor data"})
        return {"day": None, "explained": 0}

    agent = _build_agent()
    explained = 0
    errors: list[str] = []
    for row in rows:
        corridor_id = row["corridor"]
        try:
            articles = _cited_articles(row)
            text = explain_corridor(agent, row, articles)
            db.upsert_corridor_explanation(
                date=latest,
                corridor=corridor_id,
                explanation_text=text,
                cited_article_ids=[a["id"] for a in articles],
            )
            explained += 1
        except Exception as exc:  # noqa: BLE001 - one bad corridor shouldn't stop the rest
            errors.append(f"{corridor_id}: {exc}")

    status = "ok" if not errors else ("partial" if explained else "error")
    details = {"day": str(latest), "explained": explained, "corridors": len(rows), "errors": errors}
    db.log_pipeline_run("explain_corridors", status, details)
    return details


def main() -> int:
    result = run()
    print(f"[explain_corridors] {result}")
    return 0 if not result.get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())
