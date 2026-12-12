# RAG Pipeline

RAG Pipeline is a self-hosted retrieval-augmented generation workspace for asking questions over an indexed knowledge base. It combines a FastAPI backend, a browser chat UI, Chroma vector search, SQLite application data, and configurable language-model and embedding providers.

## What it does

- **Conversation-aware query planning:** resolves follow-up questions, classifies intent, detects ambiguity, and decomposes complex questions into focused retrieval branches. Model-assisted planning is optional; local planning remains available.
- **Hybrid retrieval:** combines semantic vector search with lexical search, metadata filters, diversity selection, and optional Jina reranking.
- **Evidence-aware answers:** checks claims and cited source IDs against retrieved passages, considers source freshness and possible conflicts, and returns a refusal or caveat when the evidence is insufficient.
- **Focused document analysis:** scope questions to selected files, or compare exactly two selected documents side by side with retrieved evidence excerpts.
- **Versioned knowledge base:** browse indexed files and versions, search and filter by metadata, and organize content by knowledge base and folder.
- **Voice and memory:** use voice input or the live voice assistant, and optionally save preferences or recall relevant conversation context.
- **Admin ingestion:** admins can upload supported files and index administrator-approved HTTPS websites. The document processor handles supported text, office, spreadsheet, archive, image, audio, video, and code formats.
- **Optional agent tools:** run bounded, permission-gated multi-step tasks when enabled by server configuration and explicitly requested.

## Architecture

```mermaid
flowchart LR
    UI[Chat and voice UI] --> API[FastAPI query API]
    API --> PLAN[Query understanding and planning]
    PLAN --> ROUTER[RAG architecture router]
    ROUTER --> RETRIEVE[Hybrid retrieval]
    RETRIEVE --> CHROMA[(Chroma vector store)]
    CHROMA --> RERANK[Optional reranker]
    RERANK --> LLM[OpenAI-compatible model API]
    ROUTER --> TOOLS[Permission-gated tools]
    TOOLS --> LLM
    LLM --> GUARD[Evidence and claim checks]
    GUARD --> UI
    API <--> SQLITE[(SQLite history, knowledge catalog, jobs, evaluation, audit)]
    SQLITE --> PLAN

    ADMIN[Admin console] --> CONTENT[Content API]
    KB[Knowledge Base UI] --> CONTENT
    CONTENT --> EXTRACT[Extraction, OCR, and chunking]
    EXTRACT --> EMBED[Remote or optional local embeddings]
    EMBED --> CHROMA
```

The default vector store is local ChromaDB. Chroma Cloud is available with `CHROMA_MODE=cloud` and its credentials. Chat history, the knowledge catalog, background jobs, evaluation, and security audit data remain in local SQLite databases even when Chroma Cloud is selected.

## Requirements

- Python 3.11 or newer
- An OpenAI-compatible generation API key and a Jina API key for the default remote generation, embedding, and reranking configuration
- Optional tools for particular media formats, such as Tesseract or FFmpeg, when enabled in configuration

The default requirements use the Jina API instead of installing a local model runtime. To enable local Sentence Transformers embeddings, install `requirements-local-embeddings.txt` after creating the application environment; local model inference can require substantial disk space and memory.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

If you plan to use local Sentence Transformers embeddings, install the optional dependencies with:

```powershell
python -m pip install -r requirements-local-embeddings.txt
```

Add the required provider credentials to `.env`. By default, generation uses the OpenRouter-compatible endpoint configured in `OPENAI_BASE_URL`, and embeddings use Jina. Local ChromaDB is selected by default with `CHROMA_MODE=local`.

Start the app:

```powershell
python -m app.main
```

Open <http://127.0.0.1:8000>. The main pages are Chat (`/`), Knowledge Base (`/documents`), and Admin (`/admin`). The FastAPI schema is available at `/docs`.

Use the Admin page to add documents or approved websites. The Knowledge Base page is for browsing and filtering indexed content. New installations create empty storage directories automatically.

## Configuration

Configuration is read from environment variables or `.env`; `.env` must stay private and should not be committed.

| Setting | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | Generation API credential; `OPENAI_BASE_URL` selects the compatible provider endpoint. |
| `JINA_API_KEY` | Default remote embedding and reranking credential. |
| `CHROMA_MODE` | `local` by default, or `cloud` to use Chroma Cloud for vector data. |
| `CHROMA_API_KEY`, `CHROMA_TENANT`, `CHROMA_DATABASE` | Chroma Cloud connection details. |
| `DATA_DIR` | Root for generated uploads and application databases; defaults to the project `data/` folder. |
| `PERF_LOCAL_EMBEDDING_PATH` | Optional path to a locally available Sentence Transformers model. |
| `APP_ACCESS_PASSWORD`, `APP_ADMIN_PASSWORD` | Owner and administrator credentials. Configure strong unique values for remote deployments. |

See `.env.example` for the full set of retrieval, memory, voice, ingestion, security, and performance options.

## Data and deployment

Generated data is stored under `data/` by default:

- `data/uploads/` holds uploaded source files and temporary ingestion files.
- `data/db/` holds the Chroma index and SQLite databases for chat history, knowledge metadata, jobs, evaluation, and security auditing.

Both folders are runtime data and are excluded from source control. To reset a local installation, stop the RAG server and clear the contents of these folders; this permanently removes application databases, indexes, and uploaded files. Back up these folders before resetting if the data matters.

For production, point `DATA_DIR` at a persistent writable volume and keep regular backups. The local Chroma and SQLite stores are designed for a single application instance; do not share the same local data directory across multiple server instances. Using Chroma Cloud moves only vector storage to the cloud; SQLite data still needs a persistent local volume. Set `APP_PRODUCTION=true`, configure strong owner and administrator passwords, and review the production security settings in `.env.example` before exposing the app remotely.

### Replace an existing Azure Container App image

This repository includes a Docker image and a PowerShell deploy script for updating an existing Azure Container App. The script builds this checkout for Linux, pushes a uniquely tagged image to the existing Azure Container Registry, and updates the selected app container. It keeps the app's existing environment variables, secrets, and ingress settings, caps the app at one replica to match its local SQLite/Chroma storage, and routes all traffic to the newest revision when the app uses multiple-revision mode. The local `.env` file is excluded from the image; provider keys and passwords must already be configured in the Container App.

Before running it, install Docker Desktop and Azure CLI, sign in with `az login`, and confirm the existing app can pull from the selected registry. The app must mount an Azure Files share over its `DATA_DIR` (default `/app/data`); the script checks for that mount and stops before pushing if it is missing. This protects the Chroma index, uploads, and SQLite records from being left on ephemeral container storage. The existing app's ingress target port should be `8000`; label-based revision mode must be switched to single or multiple revision mode first.

Run from the repository root in PowerShell:

```powershell
.\scripts\deploy-azure.ps1 `
  -ResourceGroup "<resource-group>" `
  -ContainerAppName "<container-app-name>" `
  -AcrName "<registry-name>"
```

If the app has multiple containers, also pass `-ContainerName "<rag-container-name>"`. The script prints the app URL after submitting the image update. Azure Container Apps stores data on a volume only when one is configured; its container-scoped storage is ephemeral. See [Azure Container Apps storage mounts](https://learn.microsoft.com/azure/container-apps/storage-mounts) for the Azure Files requirement.

## Project layout

```text
app/                  FastAPI routes, retrieval, generation, storage, and security
frontend/             Chat, Knowledge Base, Admin, and static assets
scripts/              Evaluation utilities and Azure deploy script
Dockerfile            Production container image
data/                 Runtime uploads and generated databases (ignored by Git)
requirements.txt      Python application dependencies
```
