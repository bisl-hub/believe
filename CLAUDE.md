# believe — operations notes

Production (believe.kaist.ac.kr → front proxy 143.248.74.61 → neuron:15001) runs from this folder.

## Running compose
Always run compose from the **host path** of this folder:

```bash
cd /opt/claude-fleet/workspace/believe
docker compose ps
docker compose up -d --build hypothesis-frontend      # rebuild one service
docker compose --profile builder build hypothesis-pipeline-builder   # pipeline image (hypothesis-validator:latest)
```

Running it from `/workspace/believe` resolves `./postgres_data` to a path that doesn't exist on the host, so an **empty DB** would start.

## Data (gitignored, never delete)
- `postgres_data/`: production Postgres (~900 GB, 350k+ jobs). Moved here from the old host checkout on 2026-12-08.
- `.env`: DB/secret settings (also used as the compose env_file).
- `eval/*/data`, `eval/*/runs`: evaluation data.

## Dependencies outside this repo
- LLM: `http://143.248.74.105:11434/v1` (Dynamo, gpt-oss-120b; managed by the vllm-omni project)
- Abstracts: pubmed-mirror `http://host.docker.internal:8000`
- qwen retriever: `pubmed_embedding_api` (:8001), a separate project (fleet session `neuron/pubmed-embedding`, repo uiyunkim-git/pubmed-embedding). believe uses only the default and 0.6B models.
- Frontend nginx: keep `server_tokens off` and a supported nginx branch (`nginx:stable-alpine`) (KAIST CERT 26-A-991).
- If no jobs are running (`select status,count(*) from jobs group by 1`), it is safe to restart.
