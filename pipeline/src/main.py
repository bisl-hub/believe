import argparse
import os
import sys
import resource
import socket
import csv
import io
import math
import time
import matplotlib
import matplotlib.pyplot as plt
from pathlib import Path
from typing import List, Dict, Sequence
from urllib.parse import urlparse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.utils.logging import log, setup_logging
from src.models.data import ArticleEvaluation, JobResult, Job, Base, QueryCache
from src.clients.pubtator import LiteratureClient
from src.clients.openai_client import evaluate_articles_with_llm, OPENAI_BASE_URL, OPENAI_MODEL, OPENAI_API_KEY

# Matplotlib setup
MPL_CACHE_DIRECTORY = Path(os.getenv("MPL_CACHE_DIR", ".mpl-cache"))
os.environ.setdefault("MPLCONFIGDIR", str(MPL_CACHE_DIRECTORY))
MPL_CACHE_DIRECTORY.mkdir(parents=True, exist_ok=True)
matplotlib.use("Agg")

# Constants
DEFAULT_QUERY_TERM = "@CHEMICAL_Dopamine AND @DISEASE_Schizophrenia"
DEFAULT_HYPOTHESIS = "The dopaminergic neurotransmission starting from the nucleus accumbens to the caudate nucleus is elevated in the patients with schizophrenia."
SUPPORTED_VERDICTS = ("support", "reject", "neutral")
FIGURE_TITLE = "Hypothesis Support Across PubMed Abstracts"
FIGURE_BAR_COLORS = {
    "support": "#2ca02c",
    "reject": "#d62728",
    "neutral": "#1f77b4",
}

OUTPUT_DIRECTORY = Path("outputs")
OUTPUT_CSV_PATH = OUTPUT_DIRECTORY / "pubtator_hypothesis_results.csv"
OUTPUT_FIGURE_PATH = OUTPUT_DIRECTORY / "pubtator_hypothesis_summary.png"
CSV_ENCODING = "utf-8"
CSV_NEWLINE = ""
JOB_ID = None
DB_URL = None

def _ensure_output_directory() -> None:
    OUTPUT_DIRECTORY.mkdir(parents=True, exist_ok=True)

def write_results_csv(evaluations: Sequence[ArticleEvaluation], qwen_ranking: Dict[str, Dict] = None) -> None:
    _ensure_output_directory()
    qwen_ranking = qwen_ranking or {}
    fieldnames = ["pmid", "title", "verdict", "confidence", "rationale", "hypothesis", "abstract", "year", "qwen_rank", "qwen_score"]
    with OUTPUT_CSV_PATH.open("w", encoding=CSV_ENCODING, newline=CSV_NEWLINE) as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in evaluations:
            rank_info = qwen_ranking.get(str(item.pmid), {})
            writer.writerow({
                "pmid": item.pmid, "title": item.title, "verdict": item.verdict,
                "confidence": item.confidence, "rationale": item.rationale,
                "hypothesis": item.hypothesis, "abstract": item.abstract, "year": item.year,
                "qwen_rank": rank_info.get("rank"), "qwen_score": rank_info.get("score")
            })
    log.info(f"Saved CSV results to {OUTPUT_CSV_PATH}")

def write_summary_figure(counts: Dict[str, int]) -> None:
    _ensure_output_directory()
    categories = list(SUPPORTED_VERDICTS)
    values = [counts.get(category, 0) for category in categories]
    colors = [FIGURE_BAR_COLORS.get(category, "#7f7f7f") for category in categories]
    plt.figure(figsize=(8, 5))
    bars = plt.bar(categories, values, color=colors)
    plt.title(FIGURE_TITLE)
    plt.ylabel("Number of abstracts")
    ymax = max(values) if values else 1
    plt.ylim(0, math.ceil((ymax or 1) * 1.2))
    for bar, value in zip(bars, values):
        plt.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.05, str(value), ha="center", va="bottom")
    plt.tight_layout()
    plt.savefig(OUTPUT_FIGURE_PATH, dpi=200)
    plt.close()
    log.info(f"Saved summary figure to {OUTPUT_FIGURE_PATH}")

def summarize_verdicts(evaluations: Sequence[ArticleEvaluation]) -> Dict[str, int]:
    counts: Dict[str, int] = {verdict: 0 for verdict in SUPPORTED_VERDICTS}
    for item in evaluations:
        counts[item.verdict] = counts.get(item.verdict, 0) + 1
    return counts

DB_WRITE_MAX_RETRIES = 6
DB_WRITE_BASE_DELAY = 2.0  # seconds; exponential backoff: 2, 4, 8, 16, 32, 64

def write_results_db(evaluations: List[ArticleEvaluation], job_id: int, db_url: str, counts: Dict[str, int], qwen_ranking: Dict[str, Dict] = None) -> None:
    log.info(f"Writing {len(evaluations)} results to database for Job {job_id}...")

    qwen_ranking = qwen_ranking or {}

    # Convert to raw dictionaries once for massive speedup in bulk insert
    records = [
        {
            "job_id": job_id,
            "pmid": eval_item.pmid,
            "title": eval_item.title,
            "abstract": eval_item.abstract,
            "verdict": eval_item.verdict,
            "confidence": eval_item.confidence,
            "rationale": eval_item.rationale,
            "year": eval_item.year,
            "qwen_rank": qwen_ranking.get(str(eval_item.pmid), {}).get("rank"),
            "qwen_score": qwen_ranking.get(str(eval_item.pmid), {}).get("score"),
        }
        for eval_item in evaluations
    ]

    # Retry with exponential backoff: under concurrent load the Postgres
    # connection slots can be momentarily exhausted ("too many clients
    # already"). The results are already computed, so we must not drop them
    # on a transient connection failure — retry until a slot frees up.
    last_exc = None
    for attempt in range(1, DB_WRITE_MAX_RETRIES + 1):
        # Fresh engine per attempt so a poisoned pool from a failed connect
        # doesn't linger; pre_ping validates the connection before use.
        engine = create_engine(db_url, pool_pre_ping=True)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        db = SessionLocal()
        try:
            chunk_size = 10000
            for i in range(0, len(records), chunk_size):
                chunk = records[i:i + chunk_size]
                db.bulk_insert_mappings(JobResult, chunk)
            db.commit()
            log.info("Database write successful." + (f" (attempt {attempt})" if attempt > 1 else ""))
            return
        except Exception as e:
            last_exc = e
            db.rollback()
            if attempt < DB_WRITE_MAX_RETRIES:
                delay = DB_WRITE_BASE_DELAY * (2 ** (attempt - 1))
                log.warning(f"Database write attempt {attempt}/{DB_WRITE_MAX_RETRIES} failed ({e}). Retrying in {delay:.0f}s...")
                time.sleep(delay)
            else:
                log.error(f"Database write failed after {DB_WRITE_MAX_RETRIES} attempts: {e}")
        finally:
            db.close()
            engine.dispose()

    raise last_exc

def run_pipeline(query: str, hypothesis: str, source_type: str = "pubtator3", max_articles: float = float('inf'), max_articles_percent: float = None, pmids: List[str] = None, force_refresh: bool = False):
    log.info("=" * 60)
    log.info("            [ BISL PIPELINE WORKER INITIATED ]")
    log.info("=" * 60)
    
    # --- 1. MODE & SOURCE ---
    log.info("\n=== [1] MODE & SOURCE ===")
    log.info(f" ╰─ Mode: [ EVALUATION ] (Fetch + LLM Evaluation)")
    
    if source_type == 'txt_file':
        log.info(f" ╰─ Source: [ TXT FILE ] (Direct PMID List)")
    elif source_type == 'pubtator3':
        log.info(f" ╰─ Source: [ PUBTATOR3 ] (Entity Search API)")
    elif source_type == 'pubmed':
        log.info(f" ╰─ Source: [ PUBMED ] (Standard E-Utilities)")
    else:
        log.info(f" ╰─ Source: [ {source_type.upper()} ]")
        
    log.info(f" ╰─ Query: {query}")

    # --- 2. SYSTEM & LLM CONFIG ---
    log.info("\n=== [2] SYSTEM & CONFIG ===")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    log.info(f" ╰─ File Limits (Soft/Hard): {soft} / {hard}")
    
    if max_articles != float('inf') and max_articles > 0:
        log.info(f" ╰─ Target Quantity: Maximum {int(max_articles)} articles")
    elif max_articles_percent:
        log.info(f" ╰─ Target Quantity: Top {max_articles_percent}% of search results")
    else:
        log.info(f" ╰─ Target Quantity: Unlimited (All Matches)")
        
    log.info(f" ╰─ LLM Model Parameter: {OPENAI_MODEL}")
    log.info(f" ╰─ LLM Endpoint URL: {OPENAI_BASE_URL}")
    log.info(f" ╰─ LLM API Key: {'[PROVIDED: **********]' if OPENAI_API_KEY else '[NOT PROVIDED]'}")

    try:
        hostname = urlparse(OPENAI_BASE_URL).hostname
        if hostname:
            resolved_ip = socket.gethostbyname(hostname)
            log.info(f"     └─ Network Resolution: {hostname} -> {resolved_ip}")
    except Exception:
        pass

    log.info(" ╰─ LLM Connectivity Check: (Delegated to Go Worker)")

    # --- 3. DATA ACQUISITION & CACHE ---
    log.info("\n=== [3] DATA ACQUISITION & CACHE ===")
    articles = []
    # {pmid -> {"rank": int, "score": float}} from the Qwen retriever, if used.
    qwen_ranking: Dict[str, Dict] = {}
    
    # If source_type is txt_file and no explicit PMIDs passed via CLI, parsing query string as PMIDs
    if source_type == "txt_file" and not pmids:
        pmids = [p.strip() for p in query.split(",") if p.strip()]
        log.info(f" ╰─ Local Parsing: Extracted {len(pmids)} PMIDs directly from TXT input content.")
    
    if DB_URL:
        engine = create_engine(DB_URL)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        db = SessionLocal()
        
        try:
            import json
            if not pmids and not force_refresh:
                cached_query = db.query(QueryCache).filter(QueryCache.query_term == query).first()
                if cached_query and cached_query.pmids:
                    pmids = json.loads(cached_query.pmids)
                    log.info(f" ╰─ DB Cache Hit (Query Level): Successfully recovered {len(pmids)} PMIDs mapped to this exact query.")
                    if getattr(cached_query, "rankings", None):
                        try:
                            qwen_ranking = json.loads(cached_query.rankings)
                            log.info(f"     └─ Recovered Qwen ranking (rank/score) for {len(qwen_ranking)} PMIDs from cache.")
                        except Exception as e:
                            log.warning(f"     └─ Failed to parse cached Qwen ranking: {e}")
                    if max_articles != float('inf') and max_articles > 0:
                        pmids = pmids[:int(max_articles)]
                        log.info(f"     └─ Limiting Target: Reduced to Top {int(max_articles)} PMIDs to satisfy user constraints.")
            
            # Abstracts are fetched live from the local PubMed mirror (fast and
            # complete), so no believe-side article cache is consulted here.
            # Only the query -> PMID list (QueryCache above) is cached.
        except Exception as e:
            log.warning(f" ╰─ DB Cache Error: Unexpected issue checking cache -> {e}")
        finally:
            db.close()
            
    if not articles and not pmids:
        log.info(f" ╰─ Network Execution (Query): Consulting {source_type.upper()} API...")
        with LiteratureClient() as client:
            if source_type == "pubmed":
                pmids = client.search_pmids_via_pubmed(query, max_articles=max_articles, max_articles_percent=max_articles_percent)
            elif source_type == "qwen_retriever":
                pmids = client.search_pmids_via_qwen_retriever(query, max_articles=max_articles)
                qwen_ranking = client.last_qwen_ranking or {}
            else:
                pmids = client.search_pmids_via_pubtator(query, max_articles=max_articles, max_articles_percent=max_articles_percent)
        log.info(f"     └─ Search Complete: Discovered {len(pmids) if pmids else 0} new PMIDs to process.")
            
        # Cache the query results
        if pmids and DB_URL:
            import json
            engine = create_engine(DB_URL)
            SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
            db = SessionLocal()
            try:
                rankings_json = json.dumps(qwen_ranking) if qwen_ranking else None
                existing_cache = db.query(QueryCache).filter(QueryCache.query_term == query).first()
                if not existing_cache:
                    db.add(QueryCache(query_term=query, pmids=json.dumps(pmids), rankings=rankings_json))
                else:
                    existing_cache.pmids = json.dumps(pmids)
                    if rankings_json is not None:
                        existing_cache.rankings = rankings_json
                db.commit()
                log.info(f"     └─ Query Cache Sync: Saved {len(pmids)} PMIDs to DB for future jobs.")
            except Exception as e:
                db.rollback()
                log.warning(f"     └─ Query Cache Sync Error: {e}")
            finally:
                db.close()
            
    if pmids:
        log.info(f" ╰─ Network Execution (Abstracts): Fetching {len(pmids)} abstracts from the PubMed mirror...")
        with LiteratureClient() as client:
            new_articles = client.fetch_abstracts_via_pubmed(pmids)
            if new_articles:
                articles.extend(new_articles)
                log.info(f"     └─ Fetched {len(new_articles)} abstracts from the PubMed mirror.")

    log.info(f"\n[!] DATA ACQUISITION FINAL SCORE: Returning a total of {len(articles)} abstracts for next phase.")
    log.info("=" * 60)

    if not articles:
        log.warning("No articles found to evaluate.")
        return
    
    evaluations = evaluate_articles_with_llm(hypothesis, articles)

    if not evaluations:
        log.warning("Hypothesis evaluation produced no results.")
        return

    counts = summarize_verdicts(evaluations)
    log.info(f"Results: Support({counts['support']}) / Reject({counts['reject']}) / Neutral({counts['neutral']})")
    
    try:
        write_results_csv(evaluations, qwen_ranking=qwen_ranking)
        write_summary_figure(counts)
    except Exception as e:
        log.error(f"Failed to write results to files: {e}")

    if JOB_ID and DB_URL:
        try:
            write_results_db(evaluations, JOB_ID, DB_URL, counts, qwen_ranking=qwen_ranking)
        except Exception as e:
            log.error(f"Failed to write results to DB: {e}")
    else:
        log.info("No DB configured, skipping database write.")
            
    log.info(f"=== Pipeline Finished ===")

def main() -> None:
    setup_logging()
    parser = argparse.ArgumentParser(description="PubTator/PubMed Hypothesis Validator")
    parser.add_argument("--source-type", type=str, default="pubtator3", help="Source type: pubtator3, pubmed, txt_file")
    parser.add_argument("--query", type=str, default=DEFAULT_QUERY_TERM, help="Query term for PubTator")
    parser.add_argument("--hypothesis", type=str, default=DEFAULT_HYPOTHESIS, help="Hypothesis to validate")
    parser.add_argument("--max-articles", type=float, default=float('inf'), help="Max articles to analyze")
    parser.add_argument("--max-articles-percent", type=float, default=None, help="Max articles percent to analyze (0-100)")
    parser.add_argument("--output-dir", type=str, default="outputs", help="Output directory")
    parser.add_argument("--job-id", type=int, default=None, help="Job ID for DB logging")
    parser.add_argument("--db-url", type=str, default=None, help="Database URL")
    parser.add_argument("--pmids", type=str, default=None, help="Comma-separated list of PMIDs to process (skips PubTator search)")
    parser.add_argument("--force-refresh", action="store_true", help="Bypass cache and force refresh PMIDs from network")
    
    args = parser.parse_args()
    
    global OUTPUT_DIRECTORY, OUTPUT_CSV_PATH, OUTPUT_FIGURE_PATH, JOB_ID, DB_URL
    OUTPUT_DIRECTORY = Path(args.output_dir)
    OUTPUT_CSV_PATH = OUTPUT_DIRECTORY / "pubtator_hypothesis_results.csv"
    OUTPUT_FIGURE_PATH = OUTPUT_DIRECTORY / "pubtator_hypothesis_summary.png"
    JOB_ID = args.job_id
    DB_URL = args.db_url
    
    pmids_list = None
    if args.pmids:
        pmids_list = [p.strip() for p in args.pmids.split(",") if p.strip()]

    run_pipeline(args.query, args.hypothesis, source_type=args.source_type, max_articles=args.max_articles, max_articles_percent=args.max_articles_percent, pmids=pmids_list, force_refresh=args.force_refresh)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Exit non-zero so the QueueManager marks the job FAILED (not COMPLETED)
        # and the reason is visible in the job logs — e.g. the retriever /
        # embedding service being down must never look like a successful run.
        log.error(f"=== Pipeline FAILED: {type(e).__name__}: {e} ===")
        sys.exit(1)
