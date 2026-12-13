const svgNamespace = 'http://www.w3.org/2000/svg';
const architectureDialog = document.getElementById('architecture-dialog');
const architectureSvg = document.getElementById('architecture-svg');
const architectureTab = document.getElementById('architecture-tab');
const closeArchitectureButton = document.getElementById('close-architecture');

if (architectureDialog && architectureSvg && architectureTab && closeArchitectureButton) {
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
        { id: 'chromadb', label: 'ChromaDB (local by default or cloud)', x: 1035, y: 430, side: 'right', color: 'gold' },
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
        ['hybrid-search', 'chromadb'],
        ['chromadb', 'reranker'],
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
        ['embeddings', 'chromadb'],
        ['fastapi-query-api', 'embeddings']
    ].map(([from, to]) => ({ from, to }));

    const nodeById = new Map(nodes.map((node) => [node.id, node]));
    let selectedNodeId = null;
    let activeDrag = null;
    let closeTimer = 0;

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
        if (!architectureDialog.open) return;
        architectureDialog.classList.remove('is-open');
        window.clearTimeout(closeTimer);
        closeTimer = window.setTimeout(() => {
            if (architectureDialog.open) architectureDialog.close();
        }, 340);
    }

    architectureTab.addEventListener('click', openArchitecture);
    closeArchitectureButton.addEventListener('click', closeArchitecture);
    architectureDialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        closeArchitecture();
    });
    architectureDialog.addEventListener('close', () => {
        architectureDialog.classList.remove('is-open', 'is-animating');
    });
    architectureDialog.addEventListener('click', (event) => {
        if (event.target === architectureDialog) closeArchitecture();
    });

    renderGraph();
}
