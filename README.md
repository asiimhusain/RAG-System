# RAG Pipeline

RAG Pipeline is a self-hosted retrieval-augmented generation workspace for asking questions over an indexed knowledge base. It combines a FastAPI backend, a browser chat UI, Pinecone vector search, SQLite application data, and configurable language-model and embedding providers.

Live : https://ragpipeline.grayground-1f565d06.centralindia.azurecontainerapps.io

## What it does

- **Conversation-aware query planning:** resolves follow-up questions, classifies intent, detects ambiguity, and decomposes complex questions into focused retrieval branches. Model-assisted planning is optional; local planning remains available.
- **Hybrid retrieval:** combines semantic vector search with lexical search, metadata filters, diversity selection, and optional Jina reranking.
- **Evidence-aware answers:** checks claims and cited source IDs against retrieved passages, considers source freshness and possible conflicts, and returns a refusal or caveat when the evidence is insufficient.
- **Focused document analysis:** ask about temporary PDF, Word, Excel, CSV, text, and image attachments without adding them to the knowledge base; scope questions to selected indexed files or compare exactly two selected documents side by side.
- **Resume review:** request a role-specific, evidence-based 0–100 resume estimate with strengths and improvement suggestions. It is a subjective estimate, not an ATS result or hiring prediction.
- **Versioned knowledge base:** browse indexed files and versions, search and filter by metadata, and organize content by knowledge base and folder.
- **Voice and memory:** use voice input and spoken replies, interrupt a reply with a foreground spoken request, and optionally save preferences or recall relevant conversation context.
- **Answer controls and feedback:** choose research depth, response style, generation model, retrieval strategy, and memory behavior. Rate answers and leave a reason; later Auto mode requests in that chat can use the latest feedback to adjust research depth or response style.
- **Admin ingestion:** admins can upload supported files and index administrator-approved HTTPS websites. The document processor handles supported text, office, spreadsheet, archive, image, audio, video, and code formats.
- **Optional agent tools:** run bounded, permission-gated multi-step tasks when enabled by server configuration and explicitly requested.

## Architecture

```mermaid
flowchart LR
    UI[Chat and interruptible voice UI] --> API[FastAPI query API]
    API --> ATTACH[Temporary attachment extraction]
    ATTACH --> PLAN[Query understanding and planning]
    API --> PLAN
    PLAN --> ROUTER[RAG architecture router]
    ROUTER --> RETRIEVE[Hybrid retrieval]
    RETRIEVE --> PINECONE[(Pinecone vector index)]
    PINECONE --> RERANK[Optional reranker]
    RERANK --> LLM[OpenAI-compatible model API]
    ROUTER --> TOOLS[Permission-gated tools]
    TOOLS --> LLM
    LLM --> GUARD[Evidence, freshness, and resume checks]
    GUARD --> UI
    UI --> FEEDBACK[Answer rating and reason]
    FEEDBACK --> API
    API <--> SQLITE[(SQLite history, knowledge catalog, memory, feedback, jobs, evaluation, audit)]
    SQLITE --> PLAN

    ADMIN[Admin console] --> CONTENT[Content API]
    KB[Knowledge Base UI] --> CONTENT
    CONTENT --> EXTRACT[Extraction, OCR, and chunking]
    EXTRACT --> EMBED[Remote or optional local embeddings]
    EMBED --> PINECONE
```

Chat attachments are extracted into temporary request context and are not embedded into or saved in the indexed knowledge base. Admin uploads and approved websites follow the persistent extraction, embedding, and indexing path shown above. Pinecone stores vectors and chunk metadata; chat history, the knowledge catalog, memory, answer feedback, background jobs, evaluation, and security audit data remain in local SQLite databases.

## Requirements

- Python 3.11 or newer. Use Python 3.12 to match the Docker image.
- A Pinecone account and API key for vector storage
- An OpenAI-compatible generation API key and a Jina API key for the default remote generation, embedding, and reranking configuration
- Optional tools for particular media formats, such as Tesseract or FFmpeg, when enabled in configuration

The default requirements use the Jina API instead of installing a local model runtime. To use local Sentence Transformers embeddings, install `requirements.txt` and run `python -m pip install 'sentence-transformers>=5,<6'` and set `PERF_LOCAL_EMBEDDING_PATH` to an available model directory. Local model inference can require substantial disk space and memory.

## Run locally

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

For a Docker image with local embedding support, build it with `--build-arg INSTALL_LOCAL_EMBEDDINGS=true`. The Azure deploy script accepts `-EnableLocalEmbeddings` to pass the same build option; leave it off for the smaller default image.

Add the required provider credentials to `.env`. By default, generation uses the OpenRouter-compatible endpoint configured in `OPENAI_BASE_URL`, embeddings use Jina, and Pinecone stores vectors. The app creates the configured Pinecone serverless index if it does not already exist. The default index uses 1024 dimensions and cosine similarity to match `jina-embeddings-v5-text-small`.

Start the app:

```powershell
python -m app.main
```

The first page is served while retrieval, generation and chat history warm up in the background. A document query submitted during warm-up may wait for retrieval to finish. For automatic reload during development, run `python -m uvicorn app.main:app --reload`.

To host both the frontend and FastAPI on Vercel from source, see [Vercel deployment](VERCEL.md).

Open <http://127.0.0.1:8000>. The main pages are Chat (`/`), Knowledge Base (`/documents`), and Admin (`/admin`). The FastAPI schema is available at `/docs`.

When running the Docker image locally, `.env` must set `APP_DOCKER_LOOPBACK=true`. Publish only on host loopback so the app recognizes requests forwarded through Docker's bridge:

```powershell
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 -v ragpipeline-data:/app/data ragpipeline:latest
```

If Docker reports a different bridge gateway address, set `APP_DOCKER_GATEWAY_IP` to that address. Keep the published host address at `127.0.0.1` for this local HTTP mode.

Chat, Documents, and the app APIs are available without an owner login. The Admin Console still requires its configured username and password; file uploads, website indexing, and deletion stay Admin-only. Use HTTPS when exposing the app remotely.

Anonymous visitors use shared backend chat and memory storage. Admins can review saved chat history in the Admin Console.

Use the Admin page to add documents or approved websites. The Knowledge Base page is for browsing and filtering indexed content. New installations create empty storage directories automatically.

## Configuration

Configuration is read from environment variables or `.env`; `.env` must stay private and should not be committed.

| Setting | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | Generation API credential; `OPENAI_BASE_URL` selects the compatible provider endpoint. |
| `JINA_API_KEY` | Default remote embedding and reranking credential. |
| `PINECONE_API_KEY` | Pinecone project API key. Keep it in server-side `.env` or deployment secrets. |
| `PINECONE_INDEX`, `PINECONE_NAMESPACE` | Index and namespace used for the knowledge base. |
| `PINECONE_DIMENSION` | Dense-vector dimension; defaults to `1024` for the configured Jina model. |
| `PINECONE_CLOUD`, `PINECONE_REGION` | Serverless index cloud and region used when the app creates the index. |
| `PINECONE_CREATE_TIMEOUT_SECONDS` | Maximum wait for a newly created index to become ready. |
| `DATA_DIR` | Root for generated uploads and application databases; defaults to the project `data/` folder. |
| `PERF_LOCAL_EMBEDDING_PATH` | Optional path to a locally available Sentence Transformers model. |
| `APP_ADMIN_USERNAME`, `APP_ADMIN_PASSWORD` | Credentials for the protected Admin Console. Set a strong unique password for remote deployments. |

`.env.example` contains the environment variable names present in the local `.env` file. Replace environment-specific values with your deployment's values. Other optional settings have defaults in `app/config.py`; add only the overrides your deployment needs.

## Data and deployment

Generated data is stored under `data/` by default:

- `data/uploads/` holds uploaded source files and temporary ingestion files.
- `data/db/` holds SQLite databases for chat history, knowledge metadata, jobs, evaluation, and security auditing. Pinecone stores the vector index remotely.

Both folders are runtime data and are excluded from source control. To reset a local installation, stop the RAG server and clear the contents of these folders; this permanently removes local application databases and uploaded files. Pinecone vectors are stored remotely and must be cleared from Pinecone separately. Back up these folders before resetting if the data matters.

For production, point `DATA_DIR` at a persistent writable volume and keep regular backups. SQLite application data still needs a persistent local volume and the app should run as a single instance. Set `APP_PRODUCTION=true`, configure strong owner and administrator passwords, and review the relevant settings in `app/config.py` before exposing the app remotely.

Existing local Chroma indexes are not imported automatically. Re-index the source documents through the Admin Console or migrate their vectors into the configured Pinecone index before relying on the new store. The old files under `data/db/` are left untouched by the app.

### First deployment to a new Azure account

Install the Azure CLI from PowerShell, then close and reopen the terminal:

```powershell
winget install --exact --id Microsoft.AzureCLI
```

The CLI must be installed before `az login` will work. Then sign in to the new account and select the correct subscription:

```powershell
az login
az account list --output table
az account set --subscription "<subscription-id>"
az extension add --name containerapp --upgrade
```

Start Docker Desktop and open PowerShell in the repository folder. Create a resource group and a new Azure Container Registry; ACR names must be globally unique and lowercase:

```powershell
$resourceGroup = "rag-system-rg"
$location = "centralindia"
$acrName = "<unique-lowercase-acr-name>"

az group create --name $resourceGroup --location $location
az acr create --resource-group $resourceGroup --name $acrName --sku Basic --admin-enabled false
```

Build and push the app image to that registry:

```powershell
$loginServer = az acr show --resource-group $resourceGroup --name $acrName --query loginServer --output tsv
az acr login --name $acrName
$tag = Get-Date -Format "yyyyMMdd-HHmmss"
$image = "${loginServer}/rag-system:${tag}"

docker build --platform linux/amd64 --tag $image .
docker push $image
$image
```

Then create the Container Apps environment and app in Azure Portal using the new subscription and resource group. Select the pushed ACR image shown by `$image`, enable HTTPS ingress on target port `8000`, and set maximum replicas to `1`. Configure the app's secrets/environment variables before exposing it:

- Add `APP_ADMIN_PASSWORD` as a secret, at least 16 characters.
- Add `OPENAI_API_KEY` and `JINA_API_KEY` as secrets for the default generation and embedding setup.
- Set environment variables `APP_PRODUCTION=true` and `DATA_DIR=/app/data`.
- Mount an Azure Files share read/write at `/app/data` before using the app. This path stores uploads and SQLite records; vectors live in Pinecone.

In the Container App, use its Storage mounts settings to connect an Azure Files share and mount it at `/app/data`. Azure Files data persists across container restarts; unmounted container storage is ephemeral. [Azure storage mount instructions](https://learn.microsoft.com/en-us/azure/container-apps/storage-mounts) describe the portal setup. After creating the new revision, check **Revisions and replicas** and confirm the latest revision is healthy and receives 100% of traffic. In multiple-revision mode, set the latest revision's traffic to 100% manually.

### Replace an existing Azure Container App image

This repository includes a Docker image and a PowerShell deploy script for updating an existing Azure Container App. The script builds this checkout for Linux, pushes a uniquely tagged image to the existing Azure Container Registry, and updates the selected app container. It keeps the app's existing environment variables, secrets, and ingress settings, caps the app at one replica to match its local SQLite storage, and routes all traffic to the newest revision when the app uses multiple-revision mode. The local `.env` file is excluded from the image; provider keys and passwords, including `PINECONE_API_KEY`, must be configured in the Container App.

Before running it, install Docker Desktop and Azure CLI, sign in with `az login`, and confirm the existing app can pull from the selected registry. The app must mount an Azure Files share over its `DATA_DIR` (default `/app/data`); the script checks for that mount and stops before pushing if it is missing. This protects uploads and SQLite records from being left on ephemeral container storage. The existing app's ingress target port should be `8000`; label-based revision mode must be switched to single or multiple revision mode first.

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
