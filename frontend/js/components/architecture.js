const svgNamespace = 'http://www.w3.org/2000/svg';
const architectureDialog = document.getElementById('architecture-dialog');
const architectureSvg = document.getElementById('architecture-svg');
const architectureTab = document.getElementById('architecture-tab');
const closeArchitectureButton = document.getElementById('close-architecture');
const architectureView = document.getElementById('architecture-view');
const pipelineView = document.getElementById('pipeline-view');
const showPipelineButton = document.getElementById('show-pipeline-view');
const backToArchitectureButton = document.getElementById('back-to-architecture');
const togglePipelineDemoButton = document.getElementById('toggle-pipeline-demo');
const pipelinePlaybackGlyph = document.getElementById('pipeline-playback-glyph');
const architectureTitle = document.getElementById('architecture-title');
const pipelineLiveStrip = document.querySelector('.pipeline-demo-status');
const pipelineLiveTitle = document.getElementById('pipeline-live-title');
const pipelineLiveSummary = document.getElementById('pipeline-live-summary');
const pipelineLiveFacts = document.getElementById('pipeline-live-facts');
const pipelineStepPhase = document.getElementById('pipeline-step-phase');
const pipelineStepTitle = document.getElementById('pipeline-step-title');
const pipelineStepCopy = document.getElementById('pipeline-step-copy');
const pipelineStepCount = document.getElementById('pipeline-step-count');
const pipelineStepper = document.getElementById('pipeline-stepper');

export function setupArchitecture() {
    if (!(architectureDialog && architectureSvg && architectureTab && closeArchitectureButton
        && architectureView && pipelineView && showPipelineButton && backToArchitectureButton && togglePipelineDemoButton
        && pipelinePlaybackGlyph && pipelineStepper && pipelineStepPhase && pipelineStepTitle && pipelineStepCopy && pipelineStepCount)) {
        return;
    }
    const colors = {
        blue: '#0a96dc',
        cyan: '#4db6e8',
        teal: '#008f89',
        gold: '#a67a00'
    };

    const nodes = [
        { id: 'user-question', label: 'User question', x: 70, y: 110, side: 'right', color: 'gold' },
        { id: 'chat-voice-ui', label: 'Chat + interruptible voice UI', x: 300, y: 110, side: 'right', color: 'cyan' },
        { id: 'fastapi-query-api', label: 'FastAPI query API', x: 535, y: 180, side: 'right', color: 'blue' },
        { id: 'temporary-chat-attachments', label: 'Temporary chat file context', x: 535, y: 75, side: 'right', color: 'teal' },
        { id: 'query-planner', label: 'Query understanding + planning', x: 770, y: 75, side: 'right', color: 'blue' },
        { id: 'architecture-router', label: 'RAG architecture router', x: 770, y: 175, side: 'right', color: 'blue' },
        { id: 'local-rag-tools', label: 'Local knowledge tools', x: 770, y: 285, side: 'right', color: 'teal' },
        { id: 'hybrid-search', label: 'Hybrid vector + keyword search', x: 1035, y: 130, side: 'right', color: 'blue' },
        { id: 'reranker', label: 'Optional Jina reranking', x: 1035, y: 235, side: 'right', color: 'cyan' },
        { id: 'grounded-context', label: 'Evidence, freshness + resume review', x: 1300, y: 180, side: 'left', color: 'blue' },
        { id: 'llm-provider', label: 'OpenAI-compatible LLM', x: 1300, y: 290, side: 'left', color: 'teal' },
        { id: 'streamed-answer', label: 'Streamed answer to chat', x: 1500, y: 400, side: 'left', color: 'cyan' },

        { id: 'knowledge-base-ui', label: 'Knowledge Base UI', x: 70, y: 300, side: 'right', color: 'cyan' },
        { id: 'admin-console', label: 'Admin Console', x: 70, y: 440, side: 'right', color: 'gold' },
        { id: 'fastapi-content-api', label: 'FastAPI content API', x: 300, y: 430, side: 'right', color: 'blue' },
        { id: 'content-extraction', label: 'Extract / OCR / chunk', x: 535, y: 430, side: 'right', color: 'teal' },
        { id: 'embeddings', label: 'Jina or optional local embeddings', x: 800, y: 430, side: 'right', color: 'cyan' },
        { id: 'pinecone', label: 'Pinecone vector database', x: 1035, y: 430, side: 'right', color: 'gold' },
        { id: 'sqlite-history-memory', label: 'SQLite history, catalog, memory, feedback + jobs', x: 1300, y: 510, side: 'left', color: 'gold' }
    ];

    const edges = [
        ['user-question', 'chat-voice-ui'],
        ['chat-voice-ui', 'fastapi-query-api'],
        ['fastapi-query-api', 'query-planner'],
        ['fastapi-query-api', 'temporary-chat-attachments'],
        ['temporary-chat-attachments', 'query-planner'],
        ['query-planner', 'architecture-router'],
        ['architecture-router', 'hybrid-search'],
        ['hybrid-search', 'pinecone'],
        ['pinecone', 'reranker'],
        ['reranker', 'llm-provider'],
        ['architecture-router', 'local-rag-tools'],
        ['local-rag-tools', 'llm-provider'],
        ['llm-provider', 'grounded-context'],
        ['grounded-context', 'streamed-answer'],
        ['streamed-answer', 'chat-voice-ui'],
        ['fastapi-query-api', 'sqlite-history-memory'],
        ['sqlite-history-memory', 'query-planner'],

        ['knowledge-base-ui', 'fastapi-content-api'],
        ['admin-console', 'fastapi-content-api'],
        ['fastapi-content-api', 'content-extraction'],
        ['content-extraction', 'embeddings'],
        ['embeddings', 'pinecone'],
        ['fastapi-query-api', 'embeddings']
    ].map(([from, to]) => ({ from, to }));

    const nodeById = new Map(nodes.map((node) => [node.id, node]));
    let selectedNodeId = null;
    let activeDrag = null;
    let closeTimer = 0;
    let viewTransitionTimer = 0;
    let pipelineDemoTimer = 0;
    let pipelineDemoRunning = false;
    let pipelineDemoPaused = false;
    let pipelineDemoDeadline = 0;
    let pipelineDemoRemaining = 0;
    let pipelineDemoNextAction = null;
    let pipelineDemoStepIndex = 0;
    let pipelineDemoCycleComplete = false;
    let pipelineDemoCycle = 0;
    let manualPipelineSelection = false;
    const pipelineSteps = new Map();

    function svgElement(name, attributes = {}) {
        const element = document.createElementNS(svgNamespace, name);
        for (const [key, value] of Object.entries(attributes)) {
            element.setAttribute(key, String(value));
        }
        return element;
    }

    function edgePath(from, to) {
        const middleX = (from.x + to.x) / 2;
        return `M ${from.x} ${from.y} C ${middleX} ${from.y}, ${middleX} ${to.y}, ${to.x} ${to.y}`;
    }

    function renderGraph() {
        architectureSvg.replaceChildren();
        const connectedEdges = new Set();
        const connectedNodes = new Set();

        if (selectedNodeId) {
            edges.forEach((edge, index) => {
                if (edge.from === selectedNodeId || edge.to === selectedNodeId) {
                    connectedEdges.add(index);
                    connectedNodes.add(edge.from);
                    connectedNodes.add(edge.to);
                }
            });
        }

        edges.forEach((edge, index) => {
            const from = nodeById.get(edge.from);
            const to = nodeById.get(edge.to);
            const path = svgElement('path', {
                d: edgePath(from, to),
                pathLength: 1,
                class: `architecture-edge${selectedNodeId ? (connectedEdges.has(index) ? ' is-highlighted' : ' is-muted') : ''}`,
                style: `--reveal-delay:${index * 22}ms`,
                'data-from': edge.from,
                'data-to': edge.to
            });
            architectureSvg.appendChild(path);
        });

        nodes.forEach((node, nodeIndex) => {
            const group = svgElement('g', {
                class: `architecture-node${selectedNodeId ? (node.id === selectedNodeId ? ' is-selected' : (connectedNodes.has(node.id) ? '' : ' is-muted')) : ''}`,
                transform: `translate(${node.x} ${node.y})`,
                style: `--node-color:${colors[node.color]};--reveal-delay:${200 + nodeIndex * 25}ms`,
                'data-node-id': node.id
            });
            const hitArea = svgElement('circle', {
                class: 'architecture-node-hit-area',
                r: 6,
                tabindex: 0,
                role: 'button',
                'pointer-events': 'all',
                'aria-label': `${node.label}; click to highlight connections and drag to move`
            });
            const circle = svgElement('circle', { class: 'architecture-node-dot', r: 5.2, 'pointer-events': 'none', 'aria-hidden': 'true' });
            const label = svgElement('text', {
                x: node.side === 'left' ? -10 : 10,
                y: 0,
                'text-anchor': node.side === 'left' ? 'end' : 'start'
            });
            label.textContent = node.label;
            group.addEventListener('pointerdown', (event) => {
                if (event.button !== 0 || event.target !== hitArea) return;
                event.preventDefault();
                architectureDialog.classList.remove('is-animating');
                selectedNodeId = node.id;
                activeDrag = { id: node.id };
                architectureSvg.setPointerCapture(event.pointerId);
                renderGraph();
            });
            hitArea.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    architectureDialog.classList.remove('is-animating');
                    selectedNodeId = node.id;
                    renderGraph();
                }
            });
            group.append(hitArea, circle, label);
            architectureSvg.appendChild(group);
        });
    }

    const pipelineDemoSteps = [
        {id:'source-intake',phase:'Indexing the knowledge base',label:'Submit source',title:'A file or website enters the knowledge base',duration:1550,copy:'An Admin adds a supported file or website URL. The API validates its name, type, size and knowledge-base/folder scope before accepting it.'},
        {id:'secure-extract',phase:'Indexing the knowledge base',label:'Scan and extract',title:'The source is checked and readable content is extracted',duration:1600,copy:'Uploaded files are safety-scanned; websites are fetched through their ingestion path. The matching parser extracts text and available page, sheet, slide or OCR locations.'},
        {id:'profile-source',phase:'Indexing the knowledge base',label:'Profile source',title:'Identity, quality and source metadata are prepared',duration:1450,copy:'The app derives a stable document identity and content hash, then records title, category, quality status, warnings and selected knowledge-base scope.'},
        {id:'deduplicate-version',phase:'Indexing the knowledge base',label:'Check duplicate/version',title:'Existing content is compared before a new version is written',duration:1500,copy:'An identical complete source can reuse its existing version. Changed content is assigned a new version while older versions remain available.'},
        {id:'section-chunk',phase:'Indexing the knowledge base',label:'Split into chunks',title:'Sections are split into bounded retrieval chunks',duration:1650,copy:'Headings and source boundaries guide the split. Chunk boundaries use semantic similarity when enabled, or lexical cohesion as a fallback, within size limits.'},
        {id:'enrich-chunks',phase:'Indexing the knowledge base',label:'Add chunk context',title:'Chunks keep the context needed for later retrieval',duration:1450,copy:'Each chunk receives source/page/section locations, parent links and metadata. The embedding input can add a short section context while preserving the original passage as evidence.'},
        {id:'reuse-embeddings',phase:'Indexing the knowledge base',label:'Reuse embeddings',title:'Unchanged passage vectors can be reused',duration:1400,copy:'For the same document family and embedding model, matching passage-input hashes let the app reuse existing vectors and avoid unnecessary embedding calls.'},
        {id:'create-embeddings',phase:'Indexing the knowledge base',label:'Create embeddings',title:'Missing chunks are converted into vectors',duration:1650,copy:'The configured embedding model processes missing passages in batches. The app checks vector counts, values and dimensions before indexing.'},
        {id:'write-verify-index',phase:'Indexing the knowledge base',label:'Write and verify index',title:'Pinecone stores the completed document version',duration:1700,copy:'Chunk IDs, text, vectors and metadata are upserted to Pinecone. The app verifies every expected chunk before the version appears as indexed/searchable in the catalog.'},

        {id:'query-security',phase:'Preparing the question',label:'Receive and check query',title:'The query passes request and security checks',duration:1600,copy:'Remote requests require HTTPS; cross-origin POSTs must match the origin allow-list. Configured production-security, rate-limit and content-length checks run before request/model/limit validation and prompt screening. This demo sends no request.'},
        {id:'session-context',phase:'Preparing the question',label:'Load session context',title:'Conversation history and preferences are prepared',duration:1500,copy:'The app validates or creates a chat session, applies saved feedback to Auto settings, and loads recent turns plus eligible session or cross-session memory.'},
        {id:'understand-query',phase:'Preparing the question',label:'Understand the question',title:'Text, language, intent and follow-up context are analyzed',duration:1550,copy:'The local planner corrects spelling conservatively, detects language, extracts entities/keywords and resolves follow-ups. It identifies whether the request is lookup, comparison, summary or another intent.'},
        {id:'plan-searches',phase:'Preparing the question',label:'Plan searches',title:'Complex questions can be split into focused searches',duration:1650,copy:'If enabled and eligible, the model planner can refine the local plan. It may add subquestions, search variants, a step-back query or a hypothetical passage used only as an embedding hint.'},
        {id:'route-scope',phase:'Preparing the question',label:'Choose route and scope',title:'The router selects a path and limits its search',duration:1500,copy:'This example assumes Documents to Hybrid search. The app applies knowledge-base, folder, document and metadata filters plus top-k/top-n limits; general chat, calculations, clarification and attachments can branch elsewhere.'},
        {id:'prepare-retrieval',phase:'Preparing the question',label:'Prepare retrieval',title:'The index view, cache and query vectors are checked',duration:1600,copy:'The retriever builds or reuses a consistent snapshot of complete eligible versions and checks the retrieval cache. On a cache miss, planned phrases are embedded; query-vector cache may also avoid an embedding call.'},

        {id:'hybrid-search',phase:'Searching and checking evidence',label:'Run hybrid search',title:'Meaning-based and keyword search find candidates',duration:1700,copy:'On a cache miss, Pinecone searches dense vectors while local BM25 searches exact terms. Expanded terms and document/parent-level vector signals can add candidates within the selected scope.'},
        {id:'merge-context',phase:'Searching and checking evidence',label:'Merge results and restore context',title:'Ranked search branches are combined',duration:1550,copy:'Weighted reciprocal-rank fusion combines retrieval channels and planned query branches. Verified sibling chunks are merged in source order to restore surrounding passage context.'},
        {id:'rerank-select',phase:'Searching and checking evidence',label:'Rerank and select evidence',title:'The strongest diverse passages are prepared',duration:1650,copy:'When needed, the optional reranker reorders candidates; cached ranks may be reused and failures fall back to hybrid ranking. MMR reduces redundancy, then context is compressed to fit the answer.'},
        {id:'screen-evidence',phase:'Searching and checking evidence',label:'Check evidence',title:'Unsafe or weak evidence is removed or qualified',duration:1550,copy:'Security rules filter unsafe retrieved instructions. Accepted passages receive relevance, citation and freshness details; if an explicit document request has no usable evidence, the app can refuse rather than invent facts.'},

        {id:'answer-context',phase:'Generating and finishing the response',label:'Prepare answer',title:'The app chooses a safe answer path and builds context',duration:1500,copy:'A direct planned answer can skip generation. Otherwise, the prompt combines the question, approved evidence, relevant history, response mode and chosen style; grounded responses may reuse a verified response cache.'},
        {id:'generate-check',phase:'Generating and finishing the response',label:'Generate and check response',title:'The response is generated and protected',duration:1750,copy:'The configured model writes from the selected evidence. When enabled, grounding checks review claims/citations and may revise the draft; configured PII masking processes output before it is sent.'},
        {id:'stream-save',phase:'Generating and finishing the response',label:'Stream, measure and save',title:'The answer reaches chat and the turn is completed',duration:1800,copy:'SSE sends session/source metadata, then answer chunks. The app records response time and configured quality/knowledge-gap signals, saves the user turn, answer, sources and analysis to SQLite, then sends saved and DONE events.'}
    ];
    function renderPipelineSteps() {
        let currentPhase = '';
        pipelineDemoSteps.forEach((step, index) => {
            if (step.phase !== currentPhase) {
                currentPhase = step.phase;
                const divider = document.createElement('li');
                divider.className = 'pipeline-phase-divider';
                const heading = document.createElement('h3');
                heading.textContent = currentPhase;
                divider.appendChild(heading);
                pipelineStepper.appendChild(divider);
            }
            const item = document.createElement('li');
            item.className = 'pipeline-step-item';
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.pipelineStep = step.id;
            button.setAttribute('aria-label', 'Step ' + (index + 1) + ': ' + step.title);
            const marker = document.createElement('span');
            marker.className = 'pipeline-step-marker';
            marker.textContent = String(index + 1).padStart(2, '0');
            const label = document.createElement('span');
            label.className = 'pipeline-step-label';
            label.textContent = step.label;
            button.append(marker, label);
            item.appendChild(button);
            pipelineStepper.appendChild(item);
            pipelineSteps.set(step.id, button);
        });
    }

    function updatePipelineStepDetail(stepIndex) {
        const step = pipelineDemoSteps[stepIndex];
        if (!step) return;
        pipelineStepPhase.textContent = step.phase;
        pipelineStepCount.textContent = 'STEP ' + (stepIndex + 1) + ' OF ' + pipelineDemoSteps.length;
        pipelineStepTitle.textContent = step.title;
        pipelineStepCopy.textContent = step.copy;
    }

    function updatePipelineStepper(stepIndex) {
        pipelineDemoSteps.forEach((step, index) => {
            const button = pipelineSteps.get(step.id);
            if (!button) return;
            const state = index < stepIndex ? 'complete' : index === stepIndex ? 'active' : 'upcoming';
            button.dataset.stageState = state;
            button.parentElement.dataset.stageState = state;
            if (index === stepIndex) button.setAttribute('aria-current', 'step');
            else button.removeAttribute('aria-current');
        });
        if (!manualPipelineSelection) {
            updatePipelineStepDetail(stepIndex);
            const button = pipelineSteps.get(pipelineDemoSteps[stepIndex] && pipelineDemoSteps[stepIndex].id);
            const scroller = button && button.closest('.pipeline-stepper-scroll');
            if (button && scroller && architectureDialog.open && !pipelineView.hidden) {
                const item = button.parentElement.getBoundingClientRect();
                const frame = scroller.getBoundingClientRect();
                const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                if (item.top < frame.top + 8) scroller.scrollBy({top: item.top - frame.top - 8, behavior: reducedMotion ? 'auto' : 'smooth'});
                else if (item.bottom > frame.bottom - 8) scroller.scrollBy({top: item.bottom - frame.bottom + 8, behavior: reducedMotion ? 'auto' : 'smooth'});
            }
        }
    }
    function setPipelineSummary(title, summary, facts, runState = 'running') {
        pipelineLiveTitle.textContent = title;
        pipelineLiveSummary.textContent = summary;
        pipelineLiveFacts.textContent = facts;
        pipelineLiveStrip.dataset.runState = runState;
    }

    function preparePipelineDemoCycle() {
        manualPipelineSelection = false;
    }

    function setPipelinePlaybackControl(paused) {
        togglePipelineDemoButton.setAttribute('aria-pressed', String(paused));
        togglePipelineDemoButton.setAttribute('aria-label', paused ? 'Resume pipeline walkthrough' : 'Pause pipeline walkthrough');
        togglePipelineDemoButton.title = paused ? 'Resume pipeline walkthrough' : 'Pause pipeline walkthrough';
        pipelinePlaybackGlyph.setAttribute('d', paused
            ? 'M7 5.25v13.5l11-6.75z'
            : 'M7 5h4v14H7zM13 5h4v14h-4z');
    }

    function schedulePipelineDemoAction(delay, action) {
        window.clearTimeout(pipelineDemoTimer);
        pipelineDemoNextAction = action;
        pipelineDemoRemaining = Math.max(0, delay);
        pipelineDemoDeadline = performance.now() + pipelineDemoRemaining;
        pipelineDemoTimer = window.setTimeout(() => {
            pipelineDemoTimer = 0;
            if (!pipelineDemoRunning || pipelineDemoPaused) return;
            pipelineDemoRemaining = 0;
            pipelineDemoNextAction = null;
            action();
        }, pipelineDemoRemaining);
    }

    function playPipelineDemoStep(stepIndex) {
        if (!pipelineDemoRunning || pipelineDemoPaused || !architectureDialog.open) return;
        if (stepIndex === 0) {
            preparePipelineDemoCycle();
            pipelineDemoCycleComplete = false;
        }
        const step = pipelineDemoSteps[stepIndex];
        pipelineDemoStepIndex = stepIndex;
        updatePipelineStepper(stepIndex);
        setPipelineSummary(
            'Cycle ' + pipelineDemoCycle + ' · ' + step.label,
            'Illustration only - ' + step.title + '. The highlighted step belongs to the assumed source-to-answer walkthrough.',
            'Step ' + (stepIndex + 1) + '/' + pipelineDemoSteps.length,
            'running'
        );

        schedulePipelineDemoAction(step.duration, () => {
            if (!pipelineDemoRunning || !architectureDialog.open) return;
            if (stepIndex + 1 < pipelineDemoSteps.length) {
                playPipelineDemoStep(stepIndex + 1);
                return;
            }
            pipelineDemoCycleComplete = true;
            updatePipelineStepper(pipelineDemoSteps.length);
            setPipelineSummary(
                'Lifecycle ' + pipelineDemoCycle + ' complete',
                'Illustration only - ' + pipelineDemoSteps[stepIndex].title + '. The highlighted step belongs to the assumed source-to-answer walkthrough.',
                'Looping illustration · ' + pipelineDemoSteps.length + '/' + pipelineDemoSteps.length + ' steps',
                'complete'
            );
            schedulePipelineDemoAction(1800, () => {
                pipelineDemoCycle += 1;
                playPipelineDemoStep(0);
            });
        });
    }

    function pausePipelineDemo() {
        if (!pipelineDemoRunning || pipelineDemoPaused) return;
        pipelineDemoPaused = true;
        window.clearTimeout(pipelineDemoTimer);
        pipelineDemoTimer = 0;
        pipelineDemoRemaining = Math.max(0, pipelineDemoDeadline - performance.now());
        const step = pipelineDemoSteps[pipelineDemoStepIndex];
        pipelineLiveStrip.dataset.runState = 'paused';
        pipelineLiveTitle.textContent = 'Paused';
        pipelineLiveSummary.textContent = 'Illustration only - ' + step.title + '. The highlighted step belongs to the assumed source-to-answer walkthrough.';
        pipelineLiveFacts.textContent = 'Paused · Step ' + (pipelineDemoStepIndex + 1) + '/' + pipelineDemoSteps.length;
        setPipelinePlaybackControl(true);
    }

    function resumePipelineDemo() {
        if (!pipelineDemoRunning || !pipelineDemoPaused) return;
        pipelineDemoPaused = false;
        setPipelinePlaybackControl(false);
        if (pipelineDemoCycleComplete) {
            setPipelineSummary(
                'Lifecycle ' + pipelineDemoCycle + ' complete',
                'Illustration only - ' + pipelineDemoSteps[pipelineDemoSteps.length - 1].title + '. The highlighted step belongs to the assumed source-to-answer walkthrough.',
                'Paused · ' + pipelineDemoSteps.length + '/' + pipelineDemoSteps.length + ' steps',
                'complete'
            );
        } else {
            const step = pipelineDemoSteps[pipelineDemoStepIndex];
            setPipelineSummary(
                'Cycle ' + pipelineDemoCycle + ' · ' + step.label,
                'Illustration only - ' + step.title + '. The highlighted step belongs to the assumed source-to-answer walkthrough.',
                'Paused · Step ' + (pipelineDemoStepIndex + 1) + '/' + pipelineDemoSteps.length,
                'running'
            );
        }
        if (pipelineDemoNextAction) {
            schedulePipelineDemoAction(pipelineDemoRemaining, pipelineDemoNextAction);
        }
    }

    function startPipelineDemo() {
        if (pipelineDemoRunning) return;
        pipelineDemoRunning = true;
        pipelineDemoPaused = false;
        pipelineDemoCycle = 1;
        setPipelinePlaybackControl(false);
        playPipelineDemoStep(0);
    }

    function stopPipelineDemo() {
        pipelineDemoRunning = false;
        pipelineDemoPaused = false;
        window.clearTimeout(pipelineDemoTimer);
        pipelineDemoTimer = 0;
        pipelineDemoRemaining = 0;
        pipelineDemoNextAction = null;
        setPipelinePlaybackControl(false);
    }
    function switchArchitectureView(showPipeline) {
        if (viewTransitionTimer) return;
        const outgoing = showPipeline ? architectureView : pipelineView;
        const incoming = showPipeline ? pipelineView : architectureView;
        if (outgoing.hidden) return;
        outgoing.classList.add('is-leaving');
        const delay = window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 160;
        viewTransitionTimer = window.setTimeout(() => {
            outgoing.hidden = true;
            outgoing.classList.remove('is-leaving');
            incoming.hidden = false;
            incoming.classList.add('is-entering');
            architectureTitle.textContent = showPipeline ? 'How Pipeline Works' : 'RAG System Architecture';
            showPipelineButton.hidden = showPipeline;
            backToArchitectureButton.hidden = !showPipeline;
            (showPipeline ? backToArchitectureButton : showPipelineButton).focus();
            window.requestAnimationFrame(() => window.requestAnimationFrame(() => incoming.classList.remove('is-entering')));
            if (showPipeline) startPipelineDemo();
            viewTransitionTimer = 0;
        }, delay);
    }

    pipelineView.addEventListener('click', (event) => {
        const button = event.target.closest('[data-pipeline-step]');
        if (!button) return;
        const stepIndex = pipelineDemoSteps.findIndex((step) => step.id === button.dataset.pipelineStep);
        if (stepIndex < 0) return;
        manualPipelineSelection = true;
        updatePipelineStepDetail(stepIndex);
    });
    showPipelineButton.addEventListener('click', () => switchArchitectureView(true));
    backToArchitectureButton.addEventListener('click', () => switchArchitectureView(false));
    togglePipelineDemoButton.addEventListener('click', () => {
        if (pipelineDemoPaused) resumePipelineDemo();
        else pausePipelineDemo();
    });
    renderPipelineSteps();
    updatePipelineStepper(0);

    function svgPoint(event) {
        const point = architectureSvg.createSVGPoint();
        point.x = event.clientX;
        point.y = event.clientY;
        return point.matrixTransform(architectureSvg.getScreenCTM().inverse());
    }

    architectureSvg.addEventListener('pointermove', (event) => {
        if (!activeDrag) return;
        const node = nodeById.get(activeDrag.id);
        const point = svgPoint(event);
        node.x = Math.max(12, Math.min(1549, point.x));
        node.y = Math.max(14, Math.min(522, point.y));
        renderGraph();
    });

    function endDrag(event) {
        if (!activeDrag) return;
        activeDrag = null;
        if (architectureSvg.hasPointerCapture(event.pointerId)) {
            architectureSvg.releasePointerCapture(event.pointerId);
        }
    }

    architectureSvg.addEventListener('pointerup', endDrag);
    architectureSvg.addEventListener('pointercancel', endDrag);

    function openArchitecture() {
        if (architectureDialog.open) return;
        window.clearTimeout(closeTimer);
        window.clearTimeout(viewTransitionTimer);
        viewTransitionTimer = 0;
        architectureView.hidden = false;
        pipelineView.hidden = true;
        architectureView.classList.remove('is-leaving', 'is-entering');
        pipelineView.classList.remove('is-leaving', 'is-entering');
        architectureTitle.textContent = 'RAG System Architecture';
        showPipelineButton.hidden = false;
        backToArchitectureButton.hidden = true;
        selectedNodeId = null;
        activeDrag = null;
        architectureDialog.classList.remove('is-open', 'is-animating');
        renderGraph();
        architectureDialog.showModal();
        window.requestAnimationFrame(() => window.requestAnimationFrame(() => {
            architectureDialog.classList.add('is-open', 'is-animating');
        }));
    }

    function closeArchitecture() {
        stopPipelineDemo();
        if (!architectureDialog.open) return;
        window.clearTimeout(viewTransitionTimer);
        viewTransitionTimer = 0;
        architectureDialog.classList.remove('is-open');
        window.clearTimeout(closeTimer);
        closeTimer = window.setTimeout(() => {
            if (architectureDialog.open) architectureDialog.close();
        }, 340);
    }

    closeArchitectureButton.addEventListener('click', closeArchitecture);
    architectureDialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        closeArchitecture();
    });
    architectureDialog.addEventListener('close', () => {
        stopPipelineDemo();
        architectureDialog.classList.remove('is-open', 'is-animating');
        architectureView.hidden = false;
        pipelineView.hidden = true;
        architectureView.classList.remove('is-leaving', 'is-entering');
        pipelineView.classList.remove('is-leaving', 'is-entering');
        architectureTitle.textContent = 'RAG System Architecture';
        showPipelineButton.hidden = false;
        backToArchitectureButton.hidden = true;
        manualPipelineSelection = false;
        updatePipelineStepper(0);
        setPipelineSummary(
            'Full lifecycle demo',
            'Illustration only - ' + pipelineDemoSteps[0].title + '. The highlighted step belongs to the assumed source-to-answer walkthrough.',
            'Cycle 1 · Step 1/' + pipelineDemoSteps.length,
            'idle'
        );
    });
    architectureDialog.addEventListener('click', (event) => {
        if (event.target === architectureDialog) closeArchitecture();
    });

    return openArchitecture;
}
