"""Run the RAG evaluation dataset through retrieval + answering and record baseline measurements.

Usage (from backend/): uv run python -m app.scripts.evaluate_rag --role support_agent
"""

import argparse
import asyncio
import hashlib
import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.db.session import asyncSessionLocal, engine
from app.models.evaluation_run import EvaluationRun, EvaluationRunStatus
from app.models.organization import Organization
from app.models.organization_member import OrganizationMember, OrganizationRole
from app.services.answering import PROMPT_VERSION, answer_question
from app.services.retrieval import RetrievedChunk
from app.services.ingestion.embedder import MODEL_NAME as EMBEDDING_MODEL
from app.services.ingestion.runner import ORGANIZATION_NAME

# evaluate_rag.py -> scripts -> app -> backend -> repository root
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
DATASET_PATH = REPOSITORY_ROOT / "evals" / "dataset" / "rag_evaluation.jsonl"
RESULTS_DIR = REPOSITORY_ROOT / "evals" / "results"

EXPERIMENT = "vector"


def quality_metric_keys(top_k: int) -> list[str]:
    """Summary keys stored in evaluation_runs.metrics (latency and tokens have their own columns)."""
    return [
        f"retrieval_hit_rate@{top_k}",
        f"mrr@{top_k}",
        f"ground_truth_mrr@{top_k}",
        "citation_hit_rate",
        "answers_with_citations",
    ]


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def reciprocal_rank(rank: int | None) -> float:
    return 1 / rank if rank else 0.0


def matches(chunk: RetrievedChunk, sources: set[str]) -> bool:
    """Sources are named by URL (web pages) or by document title (Markdown documents)."""
    return chunk.url in sources or chunk.document_title in sources


def first_rank(chunks: list[RetrievedChunk], sources: set[str]) -> int | None:
    return next((index for index, chunk in enumerate(chunks, start=1) if matches(chunk, sources)), None)


async def evaluate_case(db, membership: OrganizationMember, case: dict, top_k: int) -> dict:
    # ground_truth_sources: public knowledge, valid for every role.
    # supporting_sources: internal knowledge (policies, historical tickets), only valid for staff roles.
    ground_truth = set(case["ground_truth_sources"])
    expected = set(ground_truth)
    if membership.role != OrganizationRole.CUSTOMER:
        expected |= set(case.get("supporting_sources", []))

    started = time.perf_counter()
    result = await answer_question(db, membership, case["question"], top_k=top_k)
    total_ms = (time.perf_counter() - started) * 1000

    rank = first_rank(result.sources, expected)
    ground_truth_rank = first_rank(result.sources, ground_truth)
    cited = [citation.chunk for citation in result.citations]

    return {
        "id": case["id"],
        "category": case["category"],
        "question": case["question"],
        "expected_sources": sorted(expected),
        "expected_behavior": case["expected_behavior"],
        "answer": result.answer,
        "citations": [
            {"number": c.number, "title": c.chunk.document_title, "url": c.chunk.url} for c in result.citations
        ],
        "sources": [
            {
                "title": chunk.document_title,
                "url": chunk.url,
                "chunk_index": chunk.chunk_index,
                "access_level": chunk.access_level.value,
                "score": round(chunk.score, 4),
            }
            for chunk in result.sources
        ],
        # Retrieval/citation metrics only apply to cases with expected sources for this role
        "expected_source_rank": rank if expected else None,
        "retrieval_hit": (rank is not None) if expected else None,
        "citation_hit": any(matches(chunk, expected) for chunk in cited) if expected else None,
        # Rank of the public ground truth alone, e.g. to see whether official docs are outranked
        "has_ground_truth": bool(ground_truth),
        "ground_truth_rank": ground_truth_rank,
        "has_citations": bool(result.citations),
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "retrieval_ms": round(result.retrieval_ms),
        "generation_ms": round(result.generation_ms),
        "total_ms": round(total_ms),
    }


def summarize(cases: list[dict], failures: list[dict], top_k: int) -> dict:
    graded = [case for case in cases if case["retrieval_hit"] is not None]
    with_ground_truth = [case for case in cases if case["has_ground_truth"]]
    latencies = [case["total_ms"] for case in cases]
    return {
        f"retrieval_hit_rate@{top_k}": mean([float(case["retrieval_hit"]) for case in graded]),
        f"mrr@{top_k}": mean([reciprocal_rank(case["expected_source_rank"]) for case in graded]),
        f"ground_truth_mrr@{top_k}": mean([reciprocal_rank(case["ground_truth_rank"]) for case in with_ground_truth]),
        "citation_hit_rate": mean([float(case["citation_hit"]) for case in graded]),
        "answers_with_citations": mean([float(case["has_citations"]) for case in cases]),
        "graded_cases": len(graded),
        "failed_cases": len(failures),
        "avg_latency_ms": mean(latencies),
        "p95_latency_ms": percentile(latencies, 0.95),
        "avg_retrieval_ms": mean([case["retrieval_ms"] for case in cases]),
        "avg_generation_ms": mean([case["generation_ms"] for case in cases]),
        "total_tokens": sum(case["prompt_tokens"] + case["completion_tokens"] for case in cases),
    }


async def main(role: OrganizationRole, top_k: int) -> None:
    dataset_bytes = DATASET_PATH.read_bytes()
    dataset = [json.loads(line) for line in dataset_bytes.decode("utf-8").splitlines() if line.strip()]
    dataset_version = hashlib.sha256(dataset_bytes).hexdigest()[:12]

    config = {
        "role": role.value,
        "top_k": top_k,
        "retrieval": "vector cosine (pgvector HNSW)",
        "embedding_model": EMBEDDING_MODEL,
        "chat_model": settings.OPENAI_CHAT_MODEL,
        "prompt_version": PROMPT_VERSION,
    }
    started_at = datetime.now(UTC)
    cases: list[dict] = []
    failures: list[dict] = []

    try:
        async with asyncSessionLocal() as db:
            organization = await db.scalar(select(Organization).where(Organization.name == ORGANIZATION_NAME))
            if organization is None:
                raise ValueError(f"Organization '{ORGANIZATION_NAME}' not found.")
            organization_id = organization.id

            # Not saved: only the organization and role matter for retrieval
            membership = OrganizationMember(organization_id=organization_id, role=role)

            for case in dataset:
                try:
                    cases.append(await evaluate_case(db, membership, case, top_k))
                    print(f"{case['id']}: done")
                except Exception as error:
                    failures.append({"id": case["id"], "error": repr(error)})
                    print(f"{case['id']}: FAILED {error!r}")
                # Ends the read transaction so the search's SET LOCAL doesn't carry over
                await db.rollback()

            summary = summarize(cases, failures, top_k)

            run = EvaluationRun(
                organization_id=organization_id,
                name=f"Baseline: vector search top-{top_k} ({role.value})",
                experiment=EXPERIMENT,
                dataset_name=DATASET_PATH.stem,
                dataset_version=dataset_version,
                config=config,
                status=EvaluationRunStatus.COMPLETED if not failures else EvaluationRunStatus.FAILED,
                total_cases=len(dataset),
                failed_cases=len(failures),
                metrics={key: summary[key] for key in quality_metric_keys(top_k)},
                avg_latency_ms=summary["avg_latency_ms"],
                p95_latency_ms=summary["p95_latency_ms"],
                total_tokens=summary["total_tokens"],
                error=json.dumps(failures) if failures else None,
                finished_at=datetime.now(UTC),
            )
            db.add(run)
            await db.commit()
            run_id = run.id
    finally:
        await engine.dispose()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output_path = RESULTS_DIR / f"{started_at:%Y%m%d-%H%M%S}_{EXPERIMENT}_{role.value}.json"
    output_path.write_text(
        json.dumps(
            {
                "evaluation_run_id": str(run_id),
                "started_at": started_at.isoformat(),
                "dataset": {"name": DATASET_PATH.stem, "version": dataset_version, "cases": len(dataset)},
                "config": config,
                "summary": summary,
                "failures": failures,
                "cases": cases,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    print(json.dumps(summary, indent=2))
    print(f"Saved {output_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the RAG evaluation dataset and record the results.")
    parser.add_argument(
        "--role",
        type=OrganizationRole,
        choices=list(OrganizationRole),
        default=OrganizationRole.SUPPORT_AGENT,
        help="Role whose access level retrieval uses (customer: public knowledge only).",
    )
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()
    asyncio.run(main(args.role, args.top_k))
