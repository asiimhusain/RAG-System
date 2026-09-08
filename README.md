# 🧠 Retrieval Augmented Generation (RAG) System

A production-ready, high-performance Retrieval-Augmented Generation (RAG) platform featuring **Hybrid Local/Cloud ChromaDB Vector Storage** with automated failover, **Dual-Stage Retrieval** (Dense Embeddings + Multilingual Cross-Encoder Reranking), **Persistent SQLite WAL Chat Sessions**, **Voice Assistant Engine**, and a modern, responsive web UI.

---

## 🌟 Key System Features

- ⚡ **Hybrid Vector Storage Architecture (ChromaDB)**:
  - **Local ChromaDB (`CHROMA_MODE=local`)**: High-speed, persistent vector store running on local disk in `data/db/` for sub-20ms queries without cloud network latency or billing overhead.
  - **Chroma Cloud (`CHROMA_MODE=cloud`)**: Hosted enterprise Chroma cluster connection via HTTPS and API key authentication.
  - **Automatic High-Availability Failover**: If Local ChromaDB encounters initialization, disk, or runtime errors in local or cloud environments (e.g. Azure Container Apps), the backend automatically and seamlessly fails over to Chroma Cloud without throwing errors to the user.

- 🎯 **Dual-Stage Knowledge Retrieval**:
  - **Stage 1 (Vector Search)**: Dense semantic search using BAAI / Jina embedding models.
  - **Stage 2 (Cross-Encoder Reranking)**: Candidate refinement utilizing `jina-reranker-v2-base-multilingual` to maximize context synthesis and eliminate hallucinations.

- 💬 **Persistent Chat Sessions & History**:
  - Threaded conversation sessions persisted in SQLite (`data/db/chats.db`) configured with Write-Ahead Logging (`WAL` mode) for fast concurrent reads and writes.
  - In-place conversation renaming and **interactive, compact confirmation popups** for deleting history.

- 🎙️ **Integrated Voice Assistant**:
  - Real-time voice mode featuring interactive 3D particle audio visualizers, Speech-to-Text dictation, and speech synthesis playback (Edge-TTS / ElevenLabs).

- 🎨 **Modern Dark-Theme UI**:
  - Borderless ChatGPT/Perplexity-style layout with default dark mode, glassmorphism aesthetics, responsive sidebar, file attachment previews, and SSE streaming responses.

---

## 📁 Repository Structure

```
.
├── app/
│   ├── api/              # FastAPI route handlers (/query, /upload, /sessions, /status)
│   ├── core/             # RAG engine, vector store manager, and document processor
│   ├── utils/            # DB helpers, chat history manager, and TTS handlers
│   ├── config.py         # Pydantic environment configuration
│   └── main.py           # FastAPI ASGI entrypoint
├── data/
│   ├── db/               # Local SQLite database & Chroma DB vector storage
│   └── uploads/          # Temporary document processing storage
├── frontend/
│   ├── css/              # Custom styling & animations
│   ├── js/               # ChatUI components, API services, voice assistant, modal helpers
│   ├── chat.html         # Main Chat application interface
│   ├── documents.html    # Knowledge document ingestion manager
│   └── index.html        # Platform landing page & Resources documentation
├── tests/                # Automated pytest suite (fallback logic, RAG, history)
├── Dockerfile            # Container build specification
├── .dockerignore         # Docker context exclusions
├── requirements.txt      # Python dependencies
└── README.md             # Project documentation
```

---

## ⚙️ Environment Variables

Create a `.env` file in the root directory:

```env
# FastRouter / OpenAI API Configuration
OPENAI_API_KEY=your_openai_or_fastrouter_api_key
OPENAI_BASE_URL=https://openrouter.ai/api/v1

# Embedding & Reranker API Configuration
JINA_API_KEY=your_jina_api_key

# Chroma Vector Database Configuration
CHROMA_MODE=local                       # "local" (default) or "cloud"
CHROMA_CLOUD_API_KEY=your_chroma_cloud_key
CHROMA_TENANT=your_tenant_id
CHROMA_DATABASE=rag-system

# Optional Voice Synthesis (ElevenLabs)
ELEVENLABS_API_KEY=your_elevenlabs_key
ELEVENLABS_VOICE_ID=21m00Tcm4TlvDq8ikWAM
```

---

## 💻 Local Setup & Development

### 1. Prerequisites
- **Python 3.11+**
- `pip` package manager

### 2. Installation
```bash
# Clone repository
git clone https://github.com/your-repo/rag-system.git
cd rag-system

# Install dependencies
pip install -r requirements.txt
```

### 3. Run Development Server
```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```
Navigate to `http://localhost:8000/chat` in your browser.

---

## 🐳 Docker & Cloud Deployment

### Local Docker Build & Execution

```bash
# Build Docker image
docker build -t rag-system .

# Run container locally
docker run -d -p 8000:8000 --env-file .env --name rag-app rag-system
```

Access the application at `http://localhost:8000`.

---

### Azure Container Apps Deployment

1. **Push Container to Azure Container Registry (ACR)**:
   ```bash
   az acr build --registry <YOUR_ACR_NAME> --image rag-system:latest .
   ```

2. **Deploy to Azure Container Apps**:
   ```bash
   az containerapp create \
     --name rag-container-app \
     --resource-group <YOUR_RESOURCE_GROUP> \
     --environment <YOUR_ENV_NAME> \
     --image <YOUR_ACR_NAME>.azurecr.io/rag-system:latest \
     --target-port 8000 \
     --ingress external \
     --env-vars OPENAI_API_KEY=secretref:openai-key JINA_API_KEY=secretref:jina-key CHROMA_MODE=local
   ```

3. **Persistent Volume Mounting (Recommended for SQLite & Local Vector Storage)**:
   Mount an **Azure File Share** to `/app/data` to ensure SQLite chat sessions and local vector database indexes persist across container updates.

---

## 🌐 API Reference

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/v1/query` | `POST` | Execute RAG pipeline with SSE response streaming |
| `/api/v1/upload` | `POST` | Upload PDF, DOCX, or TXT document for background ingestion |
| `/api/v1/status` | `GET` | Get engine status, document count, and Chroma DB mode |
| `/api/v1/sessions` | `GET` | List all historical chat sessions |
| `/api/v1/sessions/{id}/messages` | `GET` | Retrieve message history and source citations for a session |
| `/api/v1/sessions/{id}` | `PUT` | Rename chat session title |
| `/api/v1/sessions/{id}` | `DELETE` | Delete chat session and its stored history |

---

## 🧪 Testing

Run the automated test suite with `pytest`:

```bash
python -m pytest
```

---

## 📄 License

Distributed under the MIT License. See `LICENSE` for details.
