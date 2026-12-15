import ApiService from '../services/api.js';
import { ThemeManager } from './utils.js';

const byId = id => document.getElementById(id);
const VISIBLE_DOCUMENT_ROWS = 6;

const TAB_META = {
    library: {
        title: 'Knowledge Base',
        subtitle: 'Search and review indexed content used by Chat answers.'
    }
};

export class DocumentsUI {
    constructor() {
        this.documents = [];
        this.statusBadge = byId('db-status');
        this.tbody = byId('documents-tbody');
        this.tableWrap = this.tbody?.closest('.docs-table-wrap');
        this.searchEl = byId('documents-search');

        this.init();
        this.refreshAll();
        window.addEventListener('resize', () => this.fitTableViewport(), { passive: true });
    }

    init() {
        globalThis.lucide?.createIcons();
        ThemeManager.init();

        byId('docs-refresh')?.addEventListener('click', () => this.refreshAll());
        document.querySelectorAll('[data-docs-tab]').forEach(btn => {
            btn.addEventListener('click', () => {
                this.switchTab(btn.getAttribute('data-docs-tab'));
                this.closeMobileSidebar();
            });
        });

        byId('docs-menu-toggle')?.addEventListener('click', () => this.openMobileSidebar());
        byId('docs-sidebar-close')?.addEventListener('click', () => this.closeMobileSidebar());
        byId('docs-sidebar-backdrop')?.addEventListener('click', () => this.closeMobileSidebar());

        this.searchEl?.addEventListener('input', () => this.renderDocuments());
        byId('docs-filter-media')?.addEventListener('change', () => this.renderDocuments());
        byId('docs-filter-status')?.addEventListener('change', () => this.renderDocuments());
        byId('docs-sort')?.addEventListener('change', () => this.renderDocuments());
    }

    openMobileSidebar() {
        byId('docs-sidebar')?.classList.add('is-open');
        const backdrop = byId('docs-sidebar-backdrop');
        if (backdrop) backdrop.hidden = false;
    }

    closeMobileSidebar() {
        byId('docs-sidebar')?.classList.remove('is-open');
        const backdrop = byId('docs-sidebar-backdrop');
        if (backdrop) backdrop.hidden = true;
    }

    switchTab(tab) {
        if (!TAB_META[tab]) return;
        document.querySelectorAll('[data-docs-tab]').forEach(btn => {
            btn.classList.toggle('is-active', btn.getAttribute('data-docs-tab') === tab);
        });
        document.querySelectorAll('[data-docs-panel]').forEach(panel => {
            panel.hidden = panel.getAttribute('data-docs-panel') !== tab;
        });
        const meta = TAB_META[tab];
        if (byId('docs-view-title')) byId('docs-view-title').textContent = meta.title;
        if (byId('docs-view-subtitle')) byId('docs-view-subtitle').textContent = meta.subtitle;
    }

    async refreshAll() {
        await Promise.all([this.fetchStatus(), this.fetchDocuments()]);
    }

    async fetchStatus() {
        const textEl = byId('db-status-text');
        try {
            const data = await ApiService.getStatus();
            if (byId('stat-docs')) byId('stat-docs').textContent = data.document_count;
            if (byId('stat-embedder')) byId('stat-embedder').textContent = data.embedding_model;
            if (byId('stat-status')) byId('stat-status').textContent = String(data.status || '').toUpperCase();
            if (this.statusBadge) {
                this.statusBadge.classList.remove('is-offline');
                this.statusBadge.classList.add('is-online');
            }
            if (textEl) textEl.textContent = 'Pinecone Active';
        } catch (e) {
            console.error(e);
            if (this.statusBadge) {
                this.statusBadge.classList.remove('is-online');
                this.statusBadge.classList.add('is-offline');
            }
            if (textEl) textEl.textContent = 'Pinecone Unactive';
            if (byId('stat-status')) byId('stat-status').textContent = 'ERROR';
        }
    }

    async fetchDocuments() {
        if (!this.tbody) return;
        try {
            const result = await ApiService.getDocumentVersions();
            this.documents = (result.documents || []).filter(d => d.status !== 'deleted');
            this.updateDocumentStats();
            this.populateMediaFilter();
            this.renderDocuments();
        } catch (error) {
            this.tbody.replaceChildren();
            this.tbody.setAttribute('aria-busy', 'false');
            const tr = document.createElement('tr');
            const td = document.createElement('td');
            td.colSpan = 5;
            td.className = 'adm-table-empty';
            td.textContent = error.message || 'Could not load documents.';
            tr.appendChild(td);
            this.tbody.appendChild(tr);
        }
    }

    updateDocumentStats() {
        const total = this.documents.length;
        const currentCount = this.documents.filter(d => d.status === 'current').length;
        if (byId('stat-total-docs')) byId('stat-total-docs').textContent = String(total);
        if (byId('stat-docs-foot')) byId('stat-docs-foot').textContent = `${currentCount} current | ${total - currentCount} older versions`;
        if (byId('docs-nav-count')) byId('docs-nav-count').textContent = String(total);
    }

    populateMediaFilter() {
        const select = byId('docs-filter-media');
        if (!select) return;
        const prev = select.value;
        const types = Array.from(new Set(this.documents.map(d => d.media_type).filter(Boolean))).sort();
        select.replaceChildren();
        const allOpt = document.createElement('option');
        allOpt.value = '';
        allOpt.textContent = 'All media';
        select.appendChild(allOpt);
        for (const t of types) {
            const opt = document.createElement('option');
            opt.value = t;
            opt.textContent = t;
            select.appendChild(opt);
        }
        select.value = types.includes(prev) ? prev : '';
    }

    renderDocuments() {
        if (!this.tbody) return;
        const query = (this.searchEl?.value || '').trim().toLowerCase();
        const mediaFilter = byId('docs-filter-media')?.value || '';
        const statusFilter = byId('docs-filter-status')?.value || '';
        const sortBy = byId('docs-sort')?.value || 'name';

        let filtered = this.documents.filter(d => {
            if (mediaFilter && d.media_type !== mediaFilter) return false;
            if (statusFilter && d.status !== statusFilter) return false;
            if (!query) return true;
            return [d.source_file, d.media_type, d.category, d.knowledge_base_id, d.folder, d.status]
                .filter(Boolean)
                .join(' ')
                .toLowerCase()
                .includes(query);
        });

        filtered = filtered.slice().sort((a, b) => {
            if (sortBy === 'chunks_desc') return (b.chunk_count || 0) - (a.chunk_count || 0);
            if (sortBy === 'version_desc') return (b.version || 0) - (a.version || 0);
            return String(a.source_file || '').localeCompare(String(b.source_file || ''));
        });

        this.tbody.replaceChildren();
        this.tbody.setAttribute('aria-busy', 'false');
        if (!filtered.length) {
            const tr = document.createElement('tr');
            const td = document.createElement('td');
            td.colSpan = 5;
            td.className = 'adm-table-empty';
            td.textContent = this.documents.length
                ? 'No documents match your search and filters.'
                : 'No files are indexed yet. Ask an admin to add documents.';
            tr.appendChild(td);
            this.tbody.appendChild(tr);
            this.fitTableViewport(true);
            return;
        }

        const rows = document.createDocumentFragment();
        for (const doc of filtered) {
            const tr = document.createElement('tr');

            const tdName = document.createElement('td');
            const nameEl = document.createElement('div');
            nameEl.className = 'adm-doc-name';
            nameEl.textContent = doc.source_file || 'Untitled document';
            const subEl = document.createElement('div');
            subEl.className = 'adm-doc-sub';
            subEl.textContent = [doc.knowledge_base_id || 'default', doc.folder || 'Root', doc.category || null]
                .filter(Boolean)
                .join(' · ');
            tdName.append(nameEl, subEl);

            const tdVer = document.createElement('td');
            tdVer.textContent = `v${doc.version || 1}`;

            const tdStatus = document.createElement('td');
            const pill = document.createElement('span');
            const status = doc.status || 'current';
            pill.className = 'adm-pill ' + (status === 'current' ? 'is-current' : 'is-historical');
            pill.textContent = status === 'current' ? 'Current' : status === 'historical' ? 'Historical' : status;
            tdStatus.appendChild(pill);

            const tdMedia = document.createElement('td');
            tdMedia.textContent = doc.media_type || '\u2014';

            const tdChunks = document.createElement('td');
            tdChunks.textContent = doc.chunk_count != null ? String(doc.chunk_count) : '0';

            tr.append(tdName, tdVer, tdStatus, tdMedia, tdChunks);
            rows.appendChild(tr);
        }
        this.tbody.appendChild(rows);
        this.fitTableViewport(true);
    }

    fitTableViewport(resetScroll = false) {
        if (!this.tableWrap || !this.tbody) return;
        const rows = Array.from(this.tbody.rows);
        if (resetScroll) this.tableWrap.scrollTop = 0;
        if (rows.length <= VISIBLE_DOCUMENT_ROWS) {
            this.tableWrap.style.maxHeight = 'none';
            return;
        }

        const headerHeight = this.tbody.closest('table')?.tHead?.getBoundingClientRect().height || 0;
        const visibleRowsHeight = rows.slice(0, VISIBLE_DOCUMENT_ROWS)
            .reduce((total, row) => total + row.getBoundingClientRect().height, 0);
        this.tableWrap.style.maxHeight = `${Math.ceil(headerHeight + visibleRowsHeight + 2)}px`;
    }


}

if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', () => {
        new DocumentsUI();
    });
}
