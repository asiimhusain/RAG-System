# RAG performance review

The chat page loads the architecture diagram and voice assistant on demand. Opening chat makes no application API requests. HTML and assets are compressed, with browser revalidation for scripts and styles and short-lived caching for fonts. The app now serves pages while retrieval, generation and chat history warm up concurrently in the background. Retrieval removes redundant Pinecone startup calls and fetches the hybrid snapshot in batches of up to four concurrent requests.

## Architecture and confirmed bottlenecks

Docker runs one Uvicorn process. FastAPI validates production settings, opens the storage lock, warms retrieval and history, and starts the durable ingestion queue and optional source scheduler. Pinecone persists vectors, chunk text and metadata. SQLite stores application state. The browser posts to the SSE endpoint. Query handling applies session and policy checks, plans the request, obtains embeddings, retrieves and optionally reranks evidence, then either streams model output or returns the checked answer for modes that require verification. Upload and sync workflows extract, chunk, embed and incrementally write documents separately from the chat request path.

| Priority | Finding | Impact and change |
| --- | --- | --- |
| 1 | Azure was observed scaling to zero. The previous app waited for query warm-up before serving. | Index initialization no longer gates the first page. Azure replica allocation, image pull and required storage setup can still affect a cold visit. One minimum replica removes scale-to-zero from routine visits. |
| 2 | An existing Pinecone index was checked, described, opened by name, and queried for unused statistics. The in-memory hybrid index then fetched all existing vectors in serial batches. | One control-plane description now supplies validated dimension, metric and host. The unused statistics request is gone. Snapshot fetches overlap with a limit of four, leaving membership, order, vector values and ranking logic intact. Snapshot loading still scales with corpus size. |
| 3 | Chat eagerly loaded architecture and voice code, initialized an unopened diagram, and fetched model choices even for default chat. HTML and assets were sent uncompressed by the app. | The main chat binds its controls without those resources. Browser compression and revalidation reduce transfer. Lucide no longer blocks parsing and stays available to the existing page initialization handlers. |
| 4 | SQLite feedback lookups, scope validation and audit writes could occupy the ASGI event loop. The history singleton shared the lock used for Pinecone initialization. | These request operations run in worker threads. History initialization has its own lock. Audit writes are still awaited and continue to run before the middleware returns the response. |
| 5 | The image copied 182 Inter files unused by the shipped stylesheets, and changed requirements layers downloaded dependencies without a reusable pip cache. | The Docker context excludes 2,924,520 bytes of unused fonts, plus tests and host-side scripts. The pip cache is held in a BuildKit mount outside the image. The default build keeps the slim base and excludes the optional local embedding runtime. |

## Retrieval, state and response quality

Pinecone is already persistent. Startup hydrates a process-local view of stored records for BM25, version visibility and hybrid scoring. It does not re-embed documents or recreate an existing remote index. Document ingestion already performs duplicate and version checks. The change keeps those paths, chunking, model selection, filters, ranking, reranking, evidence checks and citations. Existing provider connection pools and SQLite chat connection reuse remain appropriate for a single process. Adding a database pool would not remove SQLite's single-writer constraint.

Remote embeddings and generation use provider endpoints. The application reuses clients and keeps optional local embeddings offline using a pre-downloaded model directory. A successfully loaded local model now survives retries caused by a failed Pinecone connection. For an optional local model on Azure, use a versioned read-only artifact and compare mounted-file load time against the increased pull time of an image containing the model. Keep the model path and artifacts stable because they determine the local model's vector index identity. The default remote-provider image needs no weights.

SSE already streams answer tokens for supported modes. Compression is scoped to frontend responses and does not buffer SSE. First progress, first answer token and final completion are distinct measurements. A checked answer may still wait for evidence verification. Preserving that behavior keeps the quality contract. The first real AI token depends on the configured providers, region, model and retrieval path.

## Production baseline

Read-only Azure inspection showed Central India, single-revision mode, **0.5 vCPU, 1 GiB RAM, 0 minimum and 10 maximum replicas**, an HTTP scaler with a concurrency target of 10, and TCP startup, readiness and liveness probes at 1, 5 and 10 second intervals respectively. The probes target port 23040 and the ingress configuration reports target port 0. There are no declared volumes or volume mounts on the live app. The current deployment script requires ingress port 8000 and a persistent mount covering `DATA_DIR`, so it would stop on these live settings.

Azure Monitor's prior two-hour sample, aggregated in five-minute buckets, showed maxima of **0.0076 CPU cores** and **74.3 MiB working set** across three populated buckets for each resource metric. Replica count peaked at **2** across 12 populated buckets. Sparse samples give little evidence about peak usage during startup, retrieval or ingestion.

Two consecutive public page requests timed out after 20 seconds without an HTTP response. The following health request completed with HTTP 200 in 7.08 seconds. A separate sequence returned HTTP 200 for health in 0.646 seconds, then served the two root-page requests in 0.358 and 0.126 seconds. These are HTTPS client timings from this workstation. Replica state and image-pull timing were not correlated to each individual request, so the first sequence is not a controlled scale-from-zero benchmark. There are no production after measurements.

## Measured before and after

Baseline commit `8561b54` and the first optimization pass ran in separate Windows directories on Python 3.12 and Uvicorn. These historical measurements predate the background warm-up change. Neither checkout used the workspace's credentials or data. Pinecone credentials were blank, so the real provider warm-up could not complete. Background ingestion and source sync were disabled. Server timings are medians across three process starts, with 20 timed warm HTTP requests per endpoint per process. CPU is total user plus system time through the first successful health response. RSS is the working set at that point and excludes loaded models and a live index. Edge used loopback with a cleared browser cache before each of three page loads against a warm server.

| Metric | Before | After |
| --- | ---: | ---: |
| Chat encoded response bodies transferred, excluding headers | 799,748 B | 221,025 B |
| Chat resource requests after the main HTML request | 22 | 18 |
| API requests on opening chat | 1 | 0 |
| Browser load event | 135.4 ms | 130.3 ms |
| Chat startup through DOMContentLoaded handlers | 133.7 ms | 128.7 ms |
| Browser LCP | 104 ms | 112 ms |
| Process start to first successful health response | 3.62 s | 3.64 s |
| CPU time through health response | 2.56 CPU-s | 2.66 CPU-s |
| Startup RSS | 89.5 MiB | 89.7 MiB |
| Warm loopback `/healthz` | 1.95 ms | 1.74 ms |
| Warm loopback `/`, gzip accepted | 3.01 ms | 4.01 ms |
| Warm loopback `/api/v1/experience/options` | 9.12 ms | 10.16 ms |
| First answer SSE event for a deterministic calculation, first request per process | 51.9 ms | 81.1 ms |
| First answer SSE event for the same calculation, subsequent requests | 13.0 ms | 13.7 ms |

Transfer fell **72.4%**. The warm loopback HTML request took about 1 ms more while transferring 6,406 bytes instead of 26,041. LCP and startup did not improve consistently across the small loopback samples. The deterministic SSE test uses the same public endpoint as chat but bypasses the model. It does not verify the under-2-second first AI token target.

**Controlled snapshot test.** With 1,024 synthetic vectors, 64 records per fetch and an injected 40 ms delay per provider fetch, the median of five snapshot builds fell from **683.9 ms to 205.9 ms**. This includes local snapshot construction and demonstrates overlap of fetch waits. It does not predict the live Pinecone improvement. Production-size memory, provider throttling, cold image pulls and representative document retrieval still need staging measurements.

**Background warm-up verification.** With an injected two-second retrieval delay, a local Uvicorn smoke comparison returned the first HTTP 200 page in **4.28 s** in blocking mode and **1.98 s** in background mode. The background response arrived while retrieval was still running. This single comparison demonstrates startup independence and does not measure live provider latency.

**Verification.** All 12 Python tests passed, including a test that holds retrieval open while the page and health endpoint respond. In the earlier frontend pass, Edge opened chat, enabled Send on input, opened the architecture dialog and populated research model choices. JavaScript syntax checks and the diff whitespace check passed. Every font referenced by the shipped Inter stylesheets survives Docker context filtering. The browser test did not exercise a physical microphone. Docker was unavailable for a local image build. Real-corpus retrieval and answer parity remain deployment gates.

## Azure rollout recommendation

| Setting | Starting point |
| --- | --- |
| Replicas | Use minimum 1 and maximum 1 for latency-sensitive use. Minimum 0 and maximum 1 is the lower-cost choice when start delays and sleeping background workers are acceptable. The current maximum of 10 is unsuitable for the shared SQLite state, exclusive storage lock and in-memory sessions. |
| Resources | Keep the observed 0.5 vCPU and 1 GiB for the remote-provider image until staging shows sustained CPU contention or memory pressure. Compare with 1 vCPU and 2 GiB only if startup, ingestion, or request concurrency warrants it. |
| Ingress and probes | Keep port 8000. Start with HTTP GET `/healthz` for startup, readiness and liveness. A reasonable starting configuration is startup every 2 seconds with a threshold of 30, readiness every 2 seconds with a threshold of 3, and liveness every 10 seconds with a threshold of 3. Use a 2-second timeout and tune startup tolerance against measured tail latency. This endpoint confirms app availability after lifespan startup. It does not continuously probe external providers. Check provider status separately during rollout. |
| Scaling and storage | Keep one revision serving traffic. Establish where the live replica stores application data and back it up before a revision or scale change. Confirm an approved durable storage configuration and migration plan. SQLite documents WAL's network filesystem limitations. Verify locking and the deployment handoff on staging. A second live replica or revision sharing the same data directory is unsafe. |
| Registry and provider placement | Compare the existing ACR and Pinecone locations with the app's Central India region. Time pull and process readiness separately using system and application logs. Measure per-provider latency before considering any data move. The code's Pinecone region default applies only when it creates an index. The existing index's location may differ. |

Use Azure Monitor's replica count, CPU usage, working set, restarts and request metrics to validate those settings. Correlate app readiness and image-pull events, then track the separate retrieval warm-up completion log and document-query latency. [Scaling](https://learn.microsoft.com/en-us/azure/container-apps/scale-app) · [Health probes](https://learn.microsoft.com/en-us/azure/container-apps/health-probes) · [Metrics](https://learn.microsoft.com/en-us/azure/container-apps/metrics) · [SQLite WAL](https://sqlite.org/wal.html)

**Cost.** The code and image changes require no new Azure resources. On Consumption, scale-to-zero avoids replica compute charges while stopped. A 0.5 vCPU, 1 GiB replica continually allocated for a 30-day month represents 1,296,000 vCPU-seconds and 2,592,000 GiB-seconds before free grants and idle or active pricing. Actual cost depends on subscription grants, region, utilization, background work and network traffic. Existing ACR, storage, egress and provider charges are separate. Parallel fetches overlap the same batches. They can raise instantaneous request concurrency. [Azure billing](https://learn.microsoft.com/en-us/azure/container-apps/billing)

## Changes by file

| File | Purpose |
| --- | --- |
| `app/main.py` | Frontend compression, static cache policy, rendered production HTML cache, deferred Lucide, non-blocking successful-request auditing, lightweight health handler, warm-up duration log. |
| `app/api/routes.py` | Offload SQLite feedback and scope operations and separate the history and vector initialization locks. |
| `app/core/pinecone_store.py` | Reuse the validated Pinecone host, remove redundant startup requests and fetch snapshot records concurrently with a fixed bound. |
| `app/core/hybrid_retrieval.py` and `app/core/vector_store.py` | Read the optimized snapshot batches while retaining the generic store path and count checks. Reuse the offline encoder across Pinecone initialization retries. |
| `frontend/chat.html` and `frontend/js/components/chat.js` | Load the diagram and voice assistant only on interaction. |
| `frontend/js/components/architecture.js` | Bind diagram interactions and render the graph when opened. |
| `frontend/js/components/experience.js` | Fetch model choices on first opening Research options and reuse successful results. |
| `Dockerfile` and `.dockerignore` | Reuse dependency downloads and omit unused build inputs while keeping the existing runtime, non-root user and startup command. A separate build stage would offer little benefit with the current wheel-based installation and no compiler toolchain. |
| `tests/test_performance_paths.py` | Verify gzip, revalidation, range behavior, SSE, Pinecone host reuse and snapshot parity. |

## Deployment and verification

1. Run `python -B -m unittest discover -s tests` and build with `docker build --platform linux/amd64 -t rag-system:perf .`. Compare image size with `docker image inspect` and compare clean and cached build times on the same builder. Use the existing staging storage and secrets configuration and an isolated test namespace. Record the previous image tag for rollback.
2. On each build, run three or more fresh container starts with the same representative index and one warm-request series. Measure from launch to the first successful `/healthz`, log query-stack warm-up duration, and collect `docker stats` and peak working set under concurrent requests and ingestion. Keep browser cache state separate from replica state. Measure fresh-profile LCP and chat usability at a representative network and device profile.
3. Measure an approved representative request against `/api/v1/query/stream` with a streaming client such as `curl.exe -N`. Time the first `type:"token"` event and the final `[DONE]` independently. Include general and document queries in fast and checked modes. Use the same fixtures and providers on both builds. Evaluate ranking with `python -m scripts.evaluate_rag --input <cases.jsonl>`. The optional `--generate` checks answers and can consume provider credits. Compare recall, ranked IDs, citation accuracy and grounding.
4. Resolve the live ingress and persistent-storage prerequisites before any production image update. Take a consistent backup of current SQLite databases and uploads, validate the restore on staging, and set explicit ingress and probe port 8000 for this image. After approval, apply the replica and probe settings, then run the existing `scripts/deploy-azure.ps1` with the resource group, Container App name and registry name. Allow for a serial revision handoff on shared storage. Verify the active revision, health response, static gzip and 304 responses, query SSE tokens, admin login, and the persistence of documents and chat history. Check system logs for lock conflicts and probe failures. Reuse the previous known image if the new revision fails validation.
