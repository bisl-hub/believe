import httpx
import time
import threading
import logging
import json
import math
import random
import re
import os
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Sequence, Union, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed

from ..models.data import Article
from ..utils.logging import log, ProgressLogger


class RetrieverError(RuntimeError):
    """Raised when a PMID search backend (e.g. the Qwen retriever / its
    embedding service) fails, so the job is marked FAILED instead of quietly
    completing with zero results."""

# Configuration
PUBTATOR_SEARCH_URL = "https://www.ncbi.nlm.nih.gov/research/pubtator3-api/search/"
PUBTATOR_PAGE_SIZE = 1000 
SEARCH_THREAD_COUNT = int(os.getenv("SEARCH_THREAD_COUNT", "4"))

PUBMED_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
PUBMED_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_FETCH_CHUNK_SIZE = 200 
FETCH_THREAD_COUNT = int(os.getenv("FETCH_THREAD_COUNT", "8"))

NCBI_MAX_REQUESTS_PER_SECOND = float(os.getenv("NCBI_MAX_REQUESTS_PER_SECOND", "3.0"))

# Internal PubMed mirror (pubmed-mirror project). Abstracts are fetched from
# here — it's local (no NCBI rate limits), covers ~all of PubMed, and is far
# faster/more robust than eutils efetch. PMIDs the mirror doesn't have are
# ignored (keeping the mirror complete, and abstracts correct, is the mirror's
# job). NCBI efetch is used only when the mirror is unreachable. Set the URL
# empty to disable the mirror and use NCBI exclusively.
PUBMED_MIRROR_BASE_URL = os.getenv("PUBMED_MIRROR_BASE_URL", "http://host.docker.internal:8000").rstrip("/")
PUBMED_MIRROR_TIMEOUT_SEC = float(os.getenv("PUBMED_MIRROR_TIMEOUT_SEC", "60.0"))
# The mirror API is a single uvicorn process sharing Mongo with a sync job;
# keep concurrency modest (recommended 8–16). With batch fetching this is
# plenty.
MIRROR_FETCH_THREAD_COUNT = int(os.getenv("MIRROR_FETCH_THREAD_COUNT", "12"))
# The mirror's POST /articles/batch accepts up to 200 PMIDs per call.
MIRROR_BATCH_SIZE = min(200, int(os.getenv("MIRROR_BATCH_SIZE", "200")))
# Only the fields believe needs — drops the huge raw_xml, ~28x smaller payload.
MIRROR_FETCH_FIELDS = "pmid,title,abstract,pub_date"

QWEN_RETRIEVER_BASE_URL = os.getenv("QWEN_RETRIEVER_BASE_URL", "http://neuron.uiyunkim.com:8001")
# Qwen retrieval can take very long for large `n`; allow up to 3 hours.
QWEN_RETRIEVER_TIMEOUT_SEC = float(os.getenv("QWEN_RETRIEVER_TIMEOUT_SEC", "10800.0"))
HTTP_TIMEOUT_SEC = float(os.getenv("HTTP_TIMEOUT_SEC", "3600.0"))
# Hard errors (5xx / network) give up after MAX_RETRIES. Rate-limit (429)
# responses get their own, much larger budget with exponential backoff so a
# throttled job waits it out instead of dying in ~60s.
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "30"))
RATE_LIMIT_MAX_RETRIES = int(os.getenv("RATE_LIMIT_MAX_RETRIES", "1000"))
RETRY_BACKOFF_BASE_SEC = float(os.getenv("RETRY_BACKOFF_BASE_SEC", "2.0"))
RETRY_MAX_WAIT_SEC = float(os.getenv("RETRY_MAX_WAIT_SEC", "120.0"))
NCBI_API_KEY = os.getenv("NCBI_API_KEY")

HEADERS = {
    "User-Agent": "HypothesisValidation/2.3 (+research@hypothesis-validation.example)",
}

class RateLimiter:
    def __init__(self, max_per_second: float) -> None:
        self._interval = 1.0 / max_per_second if max_per_second > 0 else 0.0
        self._last_time = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        if self._interval <= 0.0:
            return
        
        with self._lock:
            now = time.monotonic()
            since_last = now - self._last_time
            delay = self._interval - since_last
            if delay > 0:
                time.sleep(delay)
            self._last_time = time.monotonic()

def _chunked(sequence: Sequence[str], size: int) -> Iterable[List[str]]:
    if size <= 0:
        size = 1
    for start in range(0, len(sequence), size):
        yield list(sequence[start:start + size])

class LiteratureClient:
    def __init__(self) -> None:
        timeout = httpx.Timeout(HTTP_TIMEOUT_SEC)
        limits = httpx.Limits(max_connections=50, max_keepalive_connections=20)
        self._client = httpx.Client(timeout=timeout, limits=limits, headers=HEADERS)
        self._limiter = RateLimiter(NCBI_MAX_REQUESTS_PER_SECOND)
        # Populated by search_pmids_via_qwen_retriever: {pmid -> {"rank": int, "score": float}}
        self.last_qwen_ranking: Dict[str, Dict[str, Union[int, float]]] = {}

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "LiteratureClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _request(self, method: str, url: str, params: Dict[str, Union[str, int]], data: Dict = None, timeout: float = None) -> httpx.Response:
        # Inject API Key for NCBI/PubMed domains
        if NCBI_API_KEY and ("ncbi.nlm.nih.gov" in url or "pubtator3-api" in url):
            params["api_key"] = NCBI_API_KEY

        request_timeout = httpx.Timeout(timeout) if timeout is not None else httpx.USE_CLIENT_DEFAULT

        # Two independent budgets: hard errors (5xx / network) give up quickly,
        # but 429 rate-limits keep retrying with exponential backoff + jitter so
        # a throttled job just waits it out (thundering-herd is spread by jitter).
        hard_failures = 0
        rate_limit_hits = 0
        attempt = 0
        while True:
            attempt += 1
            self._limiter.wait()
            try:
                if method.upper() == "POST":
                    response = self._client.post(url, data=data, params=params, timeout=request_timeout)
                else:
                    response = self._client.get(url, params=params, timeout=request_timeout)

                if response.status_code == 429:
                    raise httpx.HTTPStatusError("Rate Limit", request=response.request, response=response)

                if response.status_code >= 500:
                    response.raise_for_status()

                return response

            except httpx.HTTPError as exc:
                is_rate_limit = (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code == 429
                )

                if is_rate_limit:
                    rate_limit_hits += 1
                    if rate_limit_hits >= RATE_LIMIT_MAX_RETRIES:
                        log.warning(f"Request still rate-limited after {rate_limit_hits} attempts, giving up: {url}")
                        return None
                    # Exponential backoff on the number of 429s seen so far,
                    # capped. Retry-After (if sent) is treated as a *floor*, not
                    # an override, so the wait still grows over time.
                    backoff = RETRY_BACKOFF_BASE_SEC * (2 ** min(rate_limit_hits, 8))
                    wait_time = min(RETRY_MAX_WAIT_SEC, backoff)
                    header_wait = exc.response.headers.get("Retry-After")
                    if header_wait:
                        try:
                            wait_time = max(wait_time, float(header_wait))
                        except ValueError:
                            pass
                    # Jitter (±25%) so concurrent workers don't retry in lockstep.
                    wait_time += random.uniform(-0.25, 0.25) * wait_time
                    log.error(f"     └─ [RATE LIMIT 429] {url} — {exc.response.text[:200]}")
                    log.info(f"Rate-limited (429 #{rate_limit_hits}). Backing off {wait_time:.1f}s...")
                else:
                    hard_failures += 1
                    if hard_failures >= MAX_RETRIES:
                        log.warning(f"Request failed after {hard_failures} attempts: {exc}")
                        return None
                    backoff = RETRY_BACKOFF_BASE_SEC * (2 ** min(hard_failures, 8))
                    wait_time = min(RETRY_MAX_WAIT_SEC, backoff)
                    wait_time += random.uniform(0, 0.25) * wait_time
                    if isinstance(exc, httpx.HTTPStatusError):
                        log.error(f"     └─ [HTTP ERROR] {url} Status: {exc.response.status_code}, Response: {exc.response.text[:200]}")
                    log.info(f"Request attempt {hard_failures}/{MAX_RETRIES} failed ({type(exc).__name__}). Retrying in {wait_time:.1f}s...")

                time.sleep(wait_time)

    def search_pmids_via_qwen_retriever(self, query: str, max_articles: float = float('inf')) -> List[str]:
        log.info(f"Searching PMIDs via Qwen-Retriever: '{query}'")
        self.last_qwen_ranking = {}
        try:
            q_text = query
            n = int(max_articles) if max_articles != float('inf') else 50
            start_date = None
            end_date = None
            model_id = None

            try:
                payload = json.loads(query)
                q_text = payload.get("q", query)
                n = payload.get("n", 50)
                if max_articles != float('inf'):
                    n = min(n, int(max_articles))
                start_date = payload.get("start_date")
                end_date = payload.get("end_date")
                model_id = payload.get("model_id")
            except json.JSONDecodeError:
                pass

            QWEN_MAX_N = 5000000
            if n > QWEN_MAX_N:
                log.info(f"  ╰─ Capping n={n} to server max {QWEN_MAX_N}")
                n = QWEN_MAX_N

            qwen_url = f"{QWEN_RETRIEVER_BASE_URL}/search"
            params: Dict[str, Union[str, int]] = {"q": q_text, "n": n, "include_content": "false"}
            if start_date:
                params["start_date"] = start_date
            if end_date:
                params["end_date"] = end_date
            if model_id:
                params["model_id"] = model_id

            log.info(f"  ╰─ Qwen URL: {qwen_url}, model_id={model_id or '(default)'}, n={n}")

            resp = self._request("GET", qwen_url, params=params, timeout=QWEN_RETRIEVER_TIMEOUT_SEC)
            if not resp or resp.status_code != 200:
                status = resp.status_code if resp is not None else "no response (request failed after retries)"
                detail = resp.text[:300] if resp is not None else "the retriever/embedding service was unreachable"
                # Fail the job with a clear reason rather than returning [] and
                # completing as if it succeeded with zero results.
                raise RetrieverError(f"Qwen-Retriever search failed (HTTP {status}): {detail}")

            results = resp.json()
            pmids = []
            ranking: Dict[str, Dict[str, Union[int, float]]] = {}
            for idx, r in enumerate(results):
                rid = r.get("id")
                if not rid:
                    continue
                pmid = str(rid)
                pmids.append(pmid)
                # Server returns results in descending score order, so the
                # list position (1-based) is the retrieval rank.
                ranking[pmid] = {"rank": idx + 1, "score": r.get("score")}
            self.last_qwen_ranking = ranking

            log.info(f"Qwen-Retriever Search: Collected {len(pmids)} unique PMIDs (with rank/score).")
            return pmids
        except RetrieverError:
            # Already a clear failure — propagate so the job is marked FAILED.
            raise
        except Exception as e:
            # Any other unexpected error is still a real failure, not a
            # zero-result success: surface it instead of returning [].
            log.error(f"Error connecting to Qwen-Retriever: {e}")
            raise RetrieverError(f"Qwen-Retriever search error: {e}") from e

    def _fetch_search_page(self, query: str, page: int) -> List[str]:
        params = {"text": query, "page": page, "size": PUBTATOR_PAGE_SIZE, "format": "json"}
        resp = self._request("GET", PUBTATOR_SEARCH_URL, params=params)
        if not resp:
            return []
        try:
            return self._extract_pmids_from_json(resp.json())
        except Exception:
            return []

    def search_pmids_via_pubtator(self, query: str, max_articles: float = float('inf'), max_articles_percent: float = None) -> List[str]:
        if max_articles < 0:
            max_articles = float('inf')
            
        log.info(f"Searching PMIDs via PubTator: '{query}' (Threads: {SEARCH_THREAD_COUNT})")
        log.info("Sending initial query to PubTator (this may take a moment)...")
        
        first_params = {"text": query, "page": 1, "size": PUBTATOR_PAGE_SIZE, "format": "json"}
        first_payload = None
        
        # [Retry] Initial search retry logic (MAX_RETRIES attempts)
        for attempt in range(1, MAX_RETRIES + 1):
            first_resp = self._request("GET", PUBTATOR_SEARCH_URL, params=first_params)
            
            if first_resp and first_resp.status_code == 200:
                try:
                    first_payload = first_resp.json()
                    # Basic validation logic could go here if needed
                    break # Success
                except json.JSONDecodeError:
                    log.warning(f"Search response JSON decode failed (Attempt {attempt}/{MAX_RETRIES}).")
            else:
                 log.warning(f"Search request failed or status not 200 (Attempt {attempt}/{MAX_RETRIES}).")
            
            if attempt < MAX_RETRIES:
                wait_time = min(60.0, RETRY_BACKOFF_BASE_SEC * (1.5 ** attempt))
                log.info(f"Retrying initial search in {wait_time:.1f}s...")
                time.sleep(wait_time)

        if not first_payload:
            log.warning(f"Search failed after {MAX_RETRIES} attempts. Returning empty list.")
            return []

        collected_pmids = self._extract_pmids_from_json(first_payload)
        
        total_hits = first_payload.get("count")
        if total_hits is None: 
            total_hits = 999999
        else:
            total_hits = int(total_hits)

        target_count = total_hits
        required_pages = math.ceil(target_count / PUBTATOR_PAGE_SIZE)

        if max_articles_percent is not None:
            log.info(f"Found {total_hits:,} hits. Fetching ALL PMIDs to sample top {max_articles_percent}% randomly.")
        else:
            log.info(f"Found {total_hits:,} hits. Fetching ALL PMIDs to sample top {max_articles} randomly.")

        if required_pages <= 1:
             collected_pmids = collected_pmids[:total_hits]
        else:
            pages_to_fetch = list(range(2, required_pages + 1))
            
            # Use ProgressLogger instead of tqdm
            logger = ProgressLogger(total=required_pages, desc="[1/3] Searching Pages")
            logger.update(1) # Account for first page

            with ThreadPoolExecutor(max_workers=SEARCH_THREAD_COUNT) as executor:
                future_to_page = {
                    executor.submit(self._fetch_search_page, query, page): page 
                    for page in pages_to_fetch
                }
                
                for future in as_completed(future_to_page):
                    page_pmids = future.result()
                    if page_pmids:
                        collected_pmids.extend(page_pmids)
                    logger.update(1)

        seen = set()
        final_pmids = []
        duplicates_count = 0
        
        for pmid in collected_pmids:
            if pmid not in seen:
                seen.add(pmid)
                final_pmids.append(pmid)
            else:
                duplicates_count += 1
        
        log.info(f"PubTator Search: Collected {len(collected_pmids)} PMIDs. Removed {duplicates_count} duplicates. Unique count: {len(final_pmids)}.")
        
        target_count = max_articles
        if max_articles_percent is not None:
            calculated_count = int(len(final_pmids) * (max_articles_percent / 100.0))
            target_count = max(1, calculated_count) if len(final_pmids) > 0 else 0
            log.info(f"Sampling {max_articles_percent}% of {len(final_pmids)} hits => {target_count} articles.")

        return final_pmids

    def search_pmids_via_pubmed(self, query: str, max_articles: float = float('inf'), max_articles_percent: float = None) -> List[str]:
        if max_articles < 0:
            max_articles = float('inf')
            
        log.info(f"Searching PMIDs via PubMed (ESearch): '{query}'")
        
        import datetime
        
        # Determine total valid records first
        params_count = {
            "db": "pubmed",
            "term": query,
            "retmode": "json",
            "retmax": "0" 
        }
        resp = self._request("GET", PUBMED_ESEARCH_URL, params=params_count)
        if not resp or resp.status_code != 200:
            log.warning("PubMed ESearch initial count failed. Returning empty list.")
            return []
            
        try:
            total_count = int(resp.json().get("esearchresult", {}).get("count", "0"))
        except Exception as e:
            log.warning(f"Failed to parse count response: {e}")
            return []
            
        log.info(f"PubMed ESearch: Total available PMIDs: {total_count}")
        
        final_pmids_list = []
        seen_pmids = set()
        
        if total_count <= 9999: # Easy fast path for typical queries
            params = {
                "db": "pubmed",
                "term": query,
                "retmode": "json",
                "retmax": "9999"
            }
            resp = self._request("GET", PUBMED_ESEARCH_URL, params=params)
            if resp and resp.status_code == 200:
                try:
                    for p in resp.json().get("esearchresult", {}).get("idlist", []):
                        sp = str(p)
                        if sp not in seen_pmids:
                            seen_pmids.add(sp)
                            final_pmids_list.append(sp)
                except Exception as e:
                    log.warning(f"Failed to parse ESearch response: {e}")
        else:
            log.info(f"Query exceeds 9999 limit. Employing E-utilities WebEnv history to retrieve all {total_count} PMIDs...")
            
            log.info(f"Falling back to Date-Chunking method to fetch {total_count} PMIDs because ESearch limits retstart <= 9998.")
            stack = [(datetime.date(1800, 1, 1), datetime.date(datetime.datetime.now().year + 1, 12, 31))]
            
            while stack:
                if len(final_pmids_list) >= max_articles:
                    break
                    
                start_date, end_date = stack.pop()
                start_str = start_date.strftime("%Y/%m/%d")
                end_str = end_date.strftime("%Y/%m/%d")
                
                params = {
                    "db": "pubmed",
                    "term": query,
                    "retmode": "json",
                    "retstart": "0",
                    "retmax": "9999",
                    "mindate": start_str,
                    "maxdate": end_str,
                    "datetype": "pdat"
                }
                
                resp = self._request("GET", PUBMED_ESEARCH_URL, params=params)
                if not resp or resp.status_code != 200:
                    log.warning(f"Failed to fetch date chunk {start_str}-{end_str}")
                    continue
                    
                try:
                    payload = resp.json().get("esearchresult", {})
                    count = int(payload.get("count", "0"))
                    id_list = payload.get("idlist", [])
                except Exception as e:
                    log.warning(f"Failed to parse chunk {start_str}-{end_str}: {e}")
                    continue
                    
                if count > 8000 and (end_date - start_date).days > 0:
                    mid_date = start_date + datetime.timedelta(days=(end_date - start_date).days // 2)
                    # Push right half then left half to process left (older) first
                    stack.append((mid_date + datetime.timedelta(days=1), end_date))
                    stack.append((start_date, mid_date))
                else:
                    if count > 9999:
                        log.warning(f"Limit reached for interval {start_str}-{end_str} ({count} results). Truncating.")
                    new_adds = 0
                    for p in id_list:
                        sp = str(p)
                        if len(final_pmids_list) >= max_articles:
                            break
                        if sp not in seen_pmids:
                            seen_pmids.add(sp)
                            final_pmids_list.append(sp)
                            new_adds += 1
                    log.info(f"Fetched {count} PMIDs for {start_str} to {end_str}. Unique added: {new_adds}. Total: {len(final_pmids_list)}/{total_count}")

        final_pmids = final_pmids_list
        log.info(f"PubMed ESearch: Collected {len(final_pmids)} unique PMIDs.")
        
        target_count = max_articles
        if max_articles_percent is not None:
            calculated_count = int(len(final_pmids) * (max_articles_percent / 100.0))
            target_count = max(1, calculated_count) if len(final_pmids) > 0 else 0
            log.info(f"Sampling {max_articles_percent}% of {len(final_pmids)} hits => {target_count} articles.")

        if target_count != float('inf') and len(final_pmids) > target_count:
            log.info(f"Sampling {target_count} articles from {len(final_pmids)} hits.")
            final_pmids = random.sample(final_pmids, int(target_count))
            
        return final_pmids

    def _fetch_pubmed_chunk(self, chunk: List[str]) -> List[Article]:
        data_payload = {
            "db": "pubmed",
            "retmode": "xml",
            "id": ",".join(chunk)
        }
        response = self._request("POST", PUBMED_EFETCH_URL, params={}, data=data_payload)
        if response and response.status_code == 200:
            return self._parse_pubmed_xml(response.content, expected_count=len(chunk))
        elif response:
            log.warning(f"     └─ [NCBI API Warning] eFetch HTTP {response.status_code}: {response.text[:100]}")
        else:
            log.warning(f"     └─ [NCBI API Error] eFetch request totally failed for chunk of {len(chunk)} PMIDs.")
        return []

    def fetch_abstracts_via_pubmed(self, pmids: Sequence[str]) -> List[Article]:
        """Fetch abstracts from the local PubMed mirror.

        PMIDs the mirror doesn't have are simply ignored — keeping the mirror
        complete is the mirror's job, not ours. NCBI eutils is used only as a
        whole-run fallback when the mirror is unreachable, so a mirror outage
        doesn't silently yield zero abstracts.
        """
        pmids = list(pmids)
        if not pmids:
            return []

        if PUBMED_MIRROR_BASE_URL and self._mirror_available():
            articles, missing = self.fetch_abstracts_via_mirror(pmids)
            if missing:
                log.info(f"     └─ {len(missing)} PMIDs not in mirror — ignored (mirror coverage is the mirror's responsibility).")
            log.info(f"     └─ Mirror: {len(articles)} abstracts fetched.")
            return articles

        if PUBMED_MIRROR_BASE_URL:
            log.warning("     └─ PubMed mirror unreachable; falling back to NCBI efetch for this run.")
        return self._fetch_abstracts_via_ncbi(pmids)

    def _mirror_available(self) -> bool:
        try:
            resp = self._client.get(f"{PUBMED_MIRROR_BASE_URL}/health",
                                    timeout=httpx.Timeout(5.0))
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def fetch_abstracts_via_mirror(self, pmids: Sequence[str]) -> tuple:
        """Return (articles found in the mirror, list of PMIDs the mirror lacks).

        Uses the mirror's batch endpoint (up to 200 PMIDs/call) with a field
        projection, so this is a handful of small requests rather than one call
        per PMID.
        """
        articles: List[Article] = []
        missing: List[str] = []
        pmids = list(pmids)
        chunks = list(_chunked(pmids, MIRROR_BATCH_SIZE))
        log.info(f"Fetching abstracts for {len(pmids)} PMIDs from PubMed mirror in {len(chunks)} batches (Threads: {MIRROR_FETCH_THREAD_COUNT})")
        logger = ProgressLogger(total=len(chunks), desc="[2/3] Fetching Abstracts (mirror)")

        with ThreadPoolExecutor(max_workers=MIRROR_FETCH_THREAD_COUNT) as executor:
            future_to_chunk = {executor.submit(self._fetch_mirror_batch, c): c for c in chunks}
            for future in as_completed(future_to_chunk):
                chunk = future_to_chunk[future]
                try:
                    batch_articles, batch_missing = future.result()
                except Exception as e:
                    log.warning(f"     └─ Mirror batch raised {type(e).__name__}; treating {len(chunk)} PMIDs as unavailable.")
                    batch_articles, batch_missing = [], list(chunk)
                articles.extend(batch_articles)
                missing.extend(batch_missing)
                logger.update(1)

        return articles, missing

    def _fetch_mirror_batch(self, chunk: Sequence[str]) -> tuple:
        """POST one batch to the mirror. Returns (articles, missing_pmids).

        Transient failures (network / 5xx) are retried a few times; if the
        batch still can't be fetched those PMIDs are reported as missing (and
        thus ignored) rather than silently lost — a warning is logged.
        """
        url = f"{PUBMED_MIRROR_BASE_URL}/articles/batch"
        payload = {"pmids": list(chunk), "fields": MIRROR_FETCH_FIELDS}
        for attempt in range(1, 4):
            try:
                resp = self._client.post(url, json=payload,
                                         timeout=httpx.Timeout(PUBMED_MIRROR_TIMEOUT_SEC))
                if resp.status_code == 200:
                    data = resp.json()
                    articles = [a for a in (self._article_from_mirror_doc(d)
                                            for d in data.get("articles", [])) if a is not None]
                    missing = [str(p) for p in (data.get("missing") or [])]
                    return articles, missing
                if resp.status_code < 500:
                    # 4xx won't succeed on retry (e.g. 422 malformed request).
                    log.warning(f"     └─ Mirror batch HTTP {resp.status_code}: {resp.text[:120]}")
                    return [], list(chunk)
            except httpx.HTTPError:
                pass
            if attempt < 3:
                time.sleep(1.5 * attempt)
        log.warning(f"     └─ Mirror batch failed after retries for {len(chunk)} PMIDs; ignoring them.")
        return [], list(chunk)

    @staticmethod
    def _article_from_mirror_doc(doc: Dict) -> Optional[Article]:
        pmid = str(doc.get("pmid") or doc.get("_id") or "").strip()
        if not pmid:
            return None
        title = (doc.get("title") or "").strip()
        # Use the mirror's `abstract` field directly. Its completeness (incl.
        # structured multi-section abstracts) is the mirror's responsibility.
        abstract = (doc.get("abstract") or "").strip()
        year = ""
        pub_date = doc.get("pub_date")
        if isinstance(pub_date, str):
            m = re.search(r"\d{4}", pub_date)
            if m:
                year = m.group(0)
        if pmid and (title or abstract):
            return Article(pmid=pmid, title=title, abstract=abstract, year=year)
        return None

    def _fetch_abstracts_via_ncbi(self, pmids: Sequence[str]) -> List[Article]:
        articles: List[Article] = []
        if not pmids:
            return articles

        chunks = list(_chunked(list(pmids), PUBMED_FETCH_CHUNK_SIZE))
        log.info(f"Fetching abstracts for {len(pmids)} PMIDs in {len(chunks)} chunks (Threads: {FETCH_THREAD_COUNT})")

        # Use ProgressLogger instead of tqdm
        logger = ProgressLogger(total=len(chunks), desc="[2/3] Fetching Abstracts")

        with ThreadPoolExecutor(max_workers=FETCH_THREAD_COUNT) as executor:
            future_to_chunk = {
                executor.submit(self._fetch_pubmed_chunk, chunk): chunk
                for chunk in chunks
            }

            for future in as_completed(future_to_chunk):
                try:
                    chunk_articles = future.result()
                    articles.extend(chunk_articles)
                except Exception as e:
                    log.warning(f"Failed to fetch a chunk: {e}")
                logger.update(1)

        return articles

    @staticmethod
    def _extract_pmids_from_json(payload: dict) -> List[str]:
        pmids = []
        results = payload.get("results") or payload.get("documents") or []
        for item in results:
            if isinstance(item, dict):
                val = item.get("pmid") or item.get("_id")
                if val: pmids.append(str(val))
        return pmids

    @staticmethod
    def _parse_pubmed_xml(xml_content: bytes, expected_count: int = None) -> List[Article]:
        articles = []
        try:
            root = ET.fromstring(xml_content)
        except ET.ParseError:
            log.warning("     └─ [NCBI XML Parse Error] Root XML was malformed.")
            return []

        dropped_count = 0
        for pubmed_article in root.findall(".//PubmedArticle"):
            try:
                medline_citation = pubmed_article.find("MedlineCitation")
                if medline_citation is None: 
                    dropped_count += 1
                    continue
                
                pmid_elem = medline_citation.find("PMID")
                pmid = pmid_elem.text if pmid_elem is not None else ""
                
                article_elem = medline_citation.find("Article")
                if article_elem is None: 
                    dropped_count += 1
                    continue
                
                title_elem = article_elem.find("ArticleTitle")
                title = "".join(title_elem.itertext()) if title_elem is not None else ""
                
                year = ""
                journal_issue = article_elem.find("Journal/JournalIssue")
                if journal_issue is not None:
                    pub_date = journal_issue.find("PubDate")
                    if pub_date is not None:
                        year_elem = pub_date.find("Year")
                        if year_elem is not None:
                            year = year_elem.text
                        else:
                            medline_date = pub_date.find("MedlineDate")
                            if medline_date is not None and medline_date.text:
                                match = re.search(r"\d{4}", medline_date.text)
                                if match:
                                    year = match.group(0)
                
                abstract_elem = article_elem.find("Abstract")
                abstract_text = ""
                if abstract_elem is not None:
                    texts = []
                    for txt_elem in abstract_elem.findall("AbstractText"):
                        label = txt_elem.get("Label")
                        txt = "".join(txt_elem.itertext())
                        if label:
                            texts.append(f"{label}: {txt}")
                        else:
                            texts.append(txt)
                    abstract_text = " ".join(texts)
                
                if pmid and (title or abstract_text):
                    articles.append(Article(pmid=pmid, title=title, abstract=abstract_text, year=year))
                else:
                    dropped_count += 1
            except Exception:
                dropped_count += 1
                continue
        
        if dropped_count > 0:
            log.warning(f"     └─ [NCBI Data Quality] Dropped {dropped_count} articles from chunk due to missing titles or abstracts.")
            
        if expected_count is not None:
            total_processed = len(articles) + dropped_count
            if total_processed < expected_count:
                 missing_from_xml = expected_count - total_processed
                 log.warning(f"     └─ [NCBI Missing Entity] Requested {expected_count} PMIDs but only found {total_processed} items in XML. The remaining {missing_from_xml} PMIDs likely do not exist in the PubMed DB or are unsupported document types.")

        return articles
