import { ThemeManager, Toast } from './utils.js';

const byId = id => document.getElementById(id);
const isImageFile = file => file.type?.startsWith('image/') || /\.(jpe?g|png|webp|bmp|tiff?)$/i.test(file.name);

const TAB_META = {
    overview: {
        title: 'Overview',
        subtitle: 'Monitor vector index health, storage composition, and recent actions.'
    },
    documents: {
        title: 'Knowledge Base',
        subtitle: 'Search, filter, and manage indexed content and versions.'
    },
    'chat-history': {
        title: 'Chat History',
        subtitle: 'Review saved conversations and delete chat history.'
    },
    ingest: {
        title: 'Add Content',
        subtitle: 'Upload files or index an approved HTTPS website.'
    },
    maintenance: {
        title: 'System & Reset',
        subtitle: 'Inspect active configuration and perform knowledge base resets.'
    }
};

export async function adminRequest(path, options = {}) {
    const response = await fetch('/admin/api/' + path, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: AbortSignal.timeout(30000),
        ...options
    });
    if (!response.ok) {
        const info = await response.json().catch(() => ({}));
        const err = new Error(typeof info.detail === 'string' ? info.detail : 'Request failed (' + response.status + ')');
        err.status = response.status;
        throw err;
    }
    return response.json();
}

export class AdminUI {
    constructor() {
        this.busy = false;
        this.documents = [];
        this.chatSessions = [];
        this.chatHistoryRequestId = 0;
        this.pendingDelete = null;
        this.activeTab = 'overview';
        this.activity = [];
        this.notifications = [];
        this.notificationsRefreshing = false;
        this.notificationsTimer = null;

        ThemeManager.init();
        globalThis.lucide?.createIcons();

        this.bindAuth();
        this.bindNavigation();
        this.bindNotifications();
        this.bindDocuments();
        this.bindChatHistory();
        this.bindIngest();
        this.bindModals();

        this.checkSession();
    }

    bindAuth() {
        byId('admin-login-form')?.addEventListener('submit', event => {
            event.preventDefault();
            this.login();
        });
        byId('admin-password-toggle')?.addEventListener('click', event => {
            const input = byId('admin-password');
            const button = event.currentTarget;
            if (!input || !button) return;
            const show = input.type === 'password';
            input.type = show ? 'text' : 'password';
            button.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
            button.setAttribute('aria-pressed', String(show));
            button.title = show ? 'Hide password' : 'Show password';
            button.innerHTML = `<i data-lucide="${show ? 'eye-off' : 'eye'}" aria-hidden="true"></i>`;
            globalThis.lucide?.createIcons();
        });
        byId('admin-logout')?.addEventListener('click', () => this.logout());
        byId('admin-refresh')?.addEventListener('click', () => this.refresh());
    }

    bindNotifications() {
        const toggle = byId('admin-notifications-toggle');
        const panel = byId('admin-notifications-panel');
        toggle?.addEventListener('click', event => {
            event.stopPropagation();
            const opening = panel?.hidden;
            if (panel) panel.hidden = !opening;
            toggle.setAttribute('aria-expanded', String(!!opening));
            if (opening) this.refreshNotifications();
        });
        byId('admin-notifications-mark-all')?.addEventListener('click', () => this.markAllNotificationsRead());
        document.addEventListener('click', event => {
            if (panel && !panel.hidden && !event.target.closest('.adm-notification-wrap')) {
                panel.hidden = true;
                toggle?.setAttribute('aria-expanded', 'false');
            }
        });
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape' && panel && !panel.hidden) {
                panel.hidden = true;
                toggle?.setAttribute('aria-expanded', 'false');
                toggle?.focus();
            }
        });
    }

    startNotificationPolling() {
        if (this.notificationsTimer) clearInterval(this.notificationsTimer);
        this.notificationsTimer = setInterval(() => {
            this.refreshNotifications();
            this.refreshStatus();
        }, 30000);
    }

    async refreshNotifications() {
        if (this.notificationsRefreshing) return;
        this.notificationsRefreshing = true;
        try {
            const rows = await adminRequest('notifications?limit=60');
            this.notifications = Array.isArray(rows) ? rows : [];
            this.renderNotifications();
        } catch (error) {
            if (error.status === 401) this.showLogin(true);
            else if (!this.notifications.length) {
                const list = byId('admin-notifications-list');
                if (list) list.textContent = 'Notifications are temporarily unavailable.';
            }
        } finally {
            this.notificationsRefreshing = false;
        }
    }

    renderNotifications() {
        const list = byId('admin-notifications-list');
        const badge = byId('admin-notification-count');
        const toggle = byId('admin-notifications-toggle');
        const unread = this.notifications.filter(item => !item.read).length;
        if (badge) {
            badge.textContent = unread > 9 ? '9+' : String(unread);
            badge.hidden = unread === 0;
        }
        const markAll = byId('admin-notifications-mark-all');
        if (markAll) markAll.disabled = unread === 0;
        toggle?.setAttribute('aria-label', unread ? `Open notifications, ${unread} unread` : 'Open notifications');
        if (!list) return;
        list.replaceChildren();
        if (!this.notifications.length) {
            const empty = document.createElement('p');
            empty.className = 'adm-empty-note';
            empty.textContent = 'You are all caught up.';
            list.appendChild(empty);
            return;
        }
        const icons = { indexing_success: 'circle-check', indexing_failed: 'triangle-alert', system: 'activity' };
        for (const item of this.notifications) {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = `adm-notification-item${item.read ? '' : ' is-unread'}`;
            row.setAttribute('aria-label', `${item.title}. ${item.message}${item.read ? '' : '. Mark as read.'}`);
            const iconWrap = document.createElement('span');
            iconWrap.className = `adm-notification-icon ${item.kind === 'indexing_failed' ? 'is-error' : item.kind === 'indexing_success' ? 'is-success' : ''}`;
            const icon = document.createElement('i');
            icon.setAttribute('data-lucide', icons[item.kind] || 'bell');
            icon.setAttribute('aria-hidden', 'true');
            iconWrap.appendChild(icon);
            const content = document.createElement('span');
            content.className = 'adm-notification-copy';
            const title = document.createElement('strong');
            title.textContent = item.title || 'Notification';
            const message = document.createElement('span');
            message.textContent = item.message || '';
            const time = document.createElement('time');
            time.className = 'adm-notification-time';
            time.textContent = this.formatNotificationTime(item.created_at);
            content.append(title, message, time);
            row.append(iconWrap, content);
            row.addEventListener('click', () => { if (!item.read) this.markNotificationRead(item.id); });
            list.appendChild(row);
        }
        globalThis.lucide?.createIcons();
    }

    formatNotificationTime(value) {
        if (!value) return '';
        const raw = String(value);
        const date = new Date(raw.includes('T') ? raw : `${raw.replace(' ', 'T')}Z`);
        return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
    }

    async markNotificationRead(id) {
        try {
            await adminRequest(`notifications/${encodeURIComponent(id)}/read`, {
                method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: '{}'
            });
            const item = this.notifications.find(row => String(row.id) === String(id));
            if (item) item.read = true;
            this.renderNotifications();
        } catch (error) {
            if (error.status === 401) this.showLogin(true);
            else this.message(error.message || 'Could not update notification.', true);
        }
    }

    async markAllNotificationsRead() {
        try {
            await adminRequest('notifications/read-all', {
                method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: '{}'
            });
            this.notifications.forEach(item => { item.read = true; });
            this.renderNotifications();
        } catch (error) {
            if (error.status === 401) this.showLogin(true);
            else this.message(error.message || 'Could not update notifications.', true);
        }
    }

    bindNavigation() {
        document.querySelectorAll('[data-admin-tab]').forEach(btn => {
            btn.addEventListener('click', () => {
                this.switchTab(btn.getAttribute('data-admin-tab'));
                this.closeMobileSidebar();
            });
        });
        document.querySelectorAll('[data-jump-tab]').forEach(btn => {
            btn.addEventListener('click', () => this.switchTab(btn.getAttribute('data-jump-tab')));
        });
        byId('admin-quick-upload')?.addEventListener('click', () => this.switchTab('ingest'));
        byId('admin-menu-toggle')?.addEventListener('click', () => this.openMobileSidebar());
        byId('admin-sidebar-close')?.addEventListener('click', () => this.closeMobileSidebar());
        byId('admin-sidebar-backdrop')?.addEventListener('click', () => this.closeMobileSidebar());
    }

    bindDocuments() {
        byId('admin-search')?.addEventListener('input', () => this.renderDocuments());
        byId('admin-filter-media')?.addEventListener('change', () => this.renderDocuments());
        byId('admin-filter-status')?.addEventListener('change', () => this.renderDocuments());
        byId('admin-sort')?.addEventListener('change', () => this.renderDocuments());
    }

    bindChatHistory() {
        byId('admin-chat-history-tbody')?.addEventListener('click', event => {
            const button = event.target.closest('[data-session-id]');
            if (button) this.deleteChatSession(button.dataset.sessionId, button);
        });
    }

    bindIngest() {
        const dropZone = byId('admin-drop-zone');
        const fileInput = byId('admin-files');
        if (dropZone && fileInput) {
            dropZone.addEventListener('dragover', e => {
                e.preventDefault();
                dropZone.classList.add('is-dragover');
            });
            dropZone.addEventListener('dragleave', e => {
                e.preventDefault();
                dropZone.classList.remove('is-dragover');
            });
            dropZone.addEventListener('drop', e => {
                e.preventDefault();
                dropZone.classList.remove('is-dragover');
                if (e.dataTransfer?.files?.length) {
                    this.setUploadFiles(e.dataTransfer.files);
                }
            });
            fileInput.addEventListener('change', () => this.setUploadFiles(fileInput.files));
        }
        byId('admin-clear-queue')?.addEventListener('click', () => {
            if (byId('admin-files')) byId('admin-files').value = '';
            this.renderUploadQueue();
        });
        byId('admin-upload-form')?.addEventListener('submit', event => {
            event.preventDefault();
            this.upload();
        });
        byId('admin-website-form')?.addEventListener('submit', event => {
            event.preventDefault();
            this.indexWebsite();
        });
    }

    bindModals() {
        const deleteModal = byId('admin-delete-modal');
        byId('admin-delete-cancel')?.addEventListener('click', () => deleteModal?.close());
        byId('admin-delete-confirm')?.addEventListener('click', () => this.confirmDeleteDocument());

        const clearModal = byId('admin-clear-modal');
        const clearInput = byId('admin-clear-confirm-input');
        const clearBtn = byId('admin-clear');
        byId('admin-open-clear')?.addEventListener('click', () => {
            if (clearInput) clearInput.value = '';
            if (clearBtn) clearBtn.disabled = true;
            clearModal?.showModal();
            clearInput?.focus();
        });
        byId('admin-clear-cancel')?.addEventListener('click', () => clearModal?.close());
        clearInput?.addEventListener('input', () => {
            if (clearBtn) clearBtn.disabled = clearInput.value.trim() !== 'CLEAR';
        });
        clearBtn?.addEventListener('click', () => this.clear());
    }

    openMobileSidebar() {
        byId('admin-sidebar')?.classList.add('is-open');
        const backdrop = byId('admin-sidebar-backdrop');
        if (backdrop) backdrop.hidden = false;
    }

    closeMobileSidebar() {
        byId('admin-sidebar')?.classList.remove('is-open');
        const backdrop = byId('admin-sidebar-backdrop');
        if (backdrop) backdrop.hidden = true;
    }

    switchTab(tab) {
        if (!TAB_META[tab]) return;
        this.activeTab = tab;
        document.querySelectorAll('[data-admin-tab]').forEach(btn => {
            btn.classList.toggle('is-active', btn.getAttribute('data-admin-tab') === tab);
        });
        document.querySelectorAll('[data-admin-panel]').forEach(panel => {
            panel.hidden = panel.getAttribute('data-admin-panel') !== tab;
        });
        const meta = TAB_META[tab];
        if (byId('admin-view-title')) byId('admin-view-title').textContent = meta.title;
        if (byId('admin-view-subtitle')) byId('admin-view-subtitle').textContent = meta.subtitle;
        if (tab === 'chat-history') this.refreshChatHistory();
    }

    logActivity(text) {
        const time = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        this.activity.unshift({ text, time });
        this.activity = this.activity.slice(0, 12);
        const container = byId('admin-activity-log');
        if (!container) return;
        container.replaceChildren();
        for (const item of this.activity) {
            const row = document.createElement('div');
            row.className = 'adm-activity-item';
            const label = document.createElement('span');
            label.textContent = item.text;
            const ts = document.createElement('span');
            ts.className = 'adm-activity-time';
            ts.textContent = item.time;
            row.append(label, ts);
            container.appendChild(row);
        }
    }

    showLogin(show) {
        const loginView = byId('admin-login-view');
        const dashView = byId('admin-dashboard-view');
        const navbar = byId('admin-navbar');
        const bootView = byId('admin-boot-state');
        if (bootView) bootView.hidden = true;
        if (loginView) loginView.hidden = !show;
        if (dashView) dashView.hidden = show;
        if (navbar) navbar.hidden = true;
        if (show && this.notificationsTimer) {
            clearInterval(this.notificationsTimer);
            this.notificationsTimer = null;
        }
        if (show) {
            byId('admin-username')?.focus();
        }
    }

    async checkSession() {
        try {
            const row = await adminRequest('status');
            this.applyStatus(row);
            this.showLogin(false);
            this.logActivity('Signed in to Admin Console');
            await this.refreshDocuments();
            await this.refreshNotifications();
            this.startNotificationPolling();
        } catch (error) {
            if (error.status === 401) {
                this.showLogin(true);
            } else {
                this.setNotificationHealth(false, 'System status is unavailable');
                this.showLogin(false);
                this.message(error.message, true);
            }
        }
    }

    async login() {
        const btn = byId('admin-login-btn');
        const errEl = byId('admin-login-error');
        const username = byId('admin-username')?.value.trim() || '';
        const password = byId('admin-password')?.value || '';
        if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
        if (btn) { btn.disabled = true; btn.textContent = 'Logging in...'; }
        try {
            await adminRequest('login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username, password })
            });
            if (byId('admin-password')) byId('admin-password').value = '';
            this.showLogin(false);
            this.logActivity('Authenticated as ' + username);
            await this.refresh();
            this.startNotificationPolling();
        } catch (error) {
            if (errEl) {
                errEl.textContent = error.message;
                errEl.hidden = false;
            }
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = 'Log In'; }
        }
    }

    async logout() {
        try {
            await adminRequest('logout', { method: 'POST' });
        } catch (error) {
            this.message(error.message || 'Could not sign out. Please try again.', true);
            return;
        }
        this.message('');
        this.chatSessions = [];
        this.documents = [];
        this.notifications = [];
        this.renderNotifications();
        if (byId('admin-password')) byId('admin-password').value = '';
        this.showLogin(true);
    }

    applyStatus(row) {
        const chunks = row.document_count ?? 0;
        const status = String(row.status || 'unknown').toUpperCase();
        const model = row.embedding_model || '—';
        const mode = String(row.vector_store || 'Pinecone').toUpperCase();

        if (byId('admin-count')) byId('admin-count').textContent = chunks;
        if (byId('admin-status')) byId('admin-status').textContent = status;
        if (byId('admin-model')) byId('admin-model').textContent = model;
        if (byId('admin-mode-foot')) byId('admin-mode-foot').textContent = `Vector store: ${mode}`;

        if (byId('admin-spec-mode')) byId('admin-spec-mode').textContent = mode;
        if (byId('admin-spec-model')) byId('admin-spec-model').textContent = model;
        if (byId('admin-spec-chunks')) byId('admin-spec-chunks').textContent = String(chunks);

        const pill = byId('admin-health-pill');
        const pillText = byId('admin-health-text');
        if (pill && pillText) {
            pill.classList.remove('is-online', 'is-offline');
            pill.classList.add(status === 'RUNNING' ? 'is-online' : 'is-offline');
            pillText.textContent = status === 'RUNNING' ? 'Pinecone Active' : 'Pinecone Unactive';
        }
        this.setNotificationHealth(status === 'RUNNING', status === 'RUNNING' ? 'System is online' : `System status: ${status}`);
    }

    setNotificationHealth(online, text) {
        const health = byId('admin-notification-health');
        if (!health) return;
        health.classList.toggle('is-online', online);
        health.classList.toggle('is-offline', !online);
        const label = health.querySelector('span:last-child');
        if (label) label.textContent = text;
    }

    message(text, error = false, type = null) {
        if (!text) {
            document.querySelector('.app-toast')?.remove();
            return;
        }
        Toast.show(text, type || (error ? 'error' : 'success'));
    }

    lock(busy) {
        this.busy = busy;
        for (const id of ['admin-open-clear', 'admin-upload', 'admin-files', 'admin-refresh', 'admin-clear-queue', 'admin-website-url', 'admin-website-submit']) {
            const el = byId(id);
            if (el) el.disabled = busy;
        }
    }

    async refresh() {
        const tasks = [this.refreshStatus(), this.refreshDocuments(), this.refreshNotifications()];
        if (this.activeTab === 'chat-history') tasks.push(this.refreshChatHistory());
        await Promise.all(tasks);
    }

    async refreshChatHistory() {
        const tbody = byId('admin-chat-history-tbody');
        if (!tbody) return;
        const requestId = ++this.chatHistoryRequestId;
        tbody.setAttribute('aria-busy', 'true');
        try {
            const sessions = await adminRequest('chat-history');
            if (requestId !== this.chatHistoryRequestId) return;
            this.chatSessions = Array.isArray(sessions) ? sessions : [];
            this.renderChatHistory();
        } catch (error) {
            if (requestId !== this.chatHistoryRequestId) return;
            if (error.status === 401) {
                this.showLogin(true);
                return;
            }
            tbody.replaceChildren();
            const row = document.createElement('tr');
            const cell = document.createElement('td');
            cell.colSpan = 4;
            cell.className = 'adm-table-empty';
            cell.textContent = error.message || 'Could not load chat history.';
            row.appendChild(cell);
            tbody.appendChild(row);
        } finally {
            if (requestId === this.chatHistoryRequestId) tbody.setAttribute('aria-busy', 'false');
        }
    }

    renderChatHistory() {
        const tbody = byId('admin-chat-history-tbody');
        if (!tbody) return;
        tbody.replaceChildren();
        if (!this.chatSessions.length) {
            const row = document.createElement('tr');
            const cell = document.createElement('td');
            cell.colSpan = 4;
            cell.className = 'adm-table-empty';
            cell.textContent = 'No saved chats yet.';
            row.appendChild(cell);
            tbody.appendChild(row);
            return;
        }

        const rows = document.createDocumentFragment();
        this.chatSessions.forEach((session, index) => {
            const row = document.createElement('tr');
            const serial = document.createElement('td');
            serial.textContent = String(index + 1);
            const name = document.createElement('td');
            name.className = 'adm-chat-history-name';
            name.textContent = session.title || 'Untitled chat';
            const created = document.createElement('td');
            const date = new Date(String(session.created_at || '').replace(' ', 'T'));
            created.textContent = Number.isNaN(date.getTime()) ? '—' : date.toLocaleString();
            const action = document.createElement('td');
            action.className = 'adm-td-right';
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'adm-table-del';
            button.dataset.sessionId = session.id;
            button.setAttribute('aria-label', `Delete chat ${session.title || 'Untitled chat'}`);
            button.textContent = 'Delete';
            action.appendChild(button);
            row.append(serial, name, created, action);
            rows.appendChild(row);
        });
        tbody.appendChild(rows);
    }

    async deleteChatSession(sessionId, button) {
        const session = this.chatSessions.find(item => item.id === sessionId);
        if (!session) return;
        const title = session.title || 'Untitled chat';
        const confirmed = await this.confirmChatHistoryDelete(
            `Delete "${title}" and all its messages? This cannot be undone.`
        );
        if (!confirmed) return;
        if (button) { button.disabled = true; button.textContent = 'Deleting...'; }
        try {
            await adminRequest('chat-history/' + encodeURIComponent(sessionId), { method: 'DELETE' });
            this.chatSessions = this.chatSessions.filter(item => item.id !== sessionId);
            this.renderChatHistory();
            this.logActivity(`Deleted chat history: ${title}`);
        } catch (error) {
            if (error.status === 401) { this.showLogin(true); return; }
            this.message(error.message || 'Could not delete chat history. Please try again.', true);
        } finally {
            if (button?.isConnected) { button.disabled = false; button.textContent = 'Delete'; }
        }
    }

    confirmChatHistoryDelete(message) {
        const modal = byId('admin-chat-history-modal');
        if (!modal) return Promise.resolve(window.confirm(message));
        byId('admin-chat-history-modal-copy').textContent = message;
        const cancel = byId('admin-chat-history-cancel');
        modal.returnValue = '';

        return new Promise(resolve => {
            modal.addEventListener('close', () => {
                resolve(modal.returnValue === 'delete');
            }, { once: true });
            modal.showModal();
            cancel.focus();
        });
    }

    async refreshStatus() {
        try {
            const row = await adminRequest('status');
            this.applyStatus(row);
        } catch (error) {
            if (error.status === 401) { this.showLogin(true); return; }
            this.setNotificationHealth(false, 'System status is unavailable');
            this.message(error.message, true);
        }
    }

    async refreshDocuments() {
        const tbody = byId('admin-documents-tbody');
        try {
            const res = await adminRequest('documents');
            this.documents = (res.documents || []).filter(d => d.status !== 'deleted');
            this.updateDocumentStats();
            this.populateMediaFilter();
            this.renderComposition();
            this.renderDocuments();
        } catch (error) {
            if (error.status === 401) { this.showLogin(true); return; }
            if (tbody) {
                tbody.innerHTML = '';
                tbody.setAttribute('aria-busy', 'false');
                const tr = document.createElement('tr');
                const td = document.createElement('td');
                td.colSpan = 6;
                td.className = 'adm-table-empty';
                td.textContent = error.message || 'Could not load documents.';
                tr.appendChild(td);
                tbody.appendChild(tr);
            }
        }
    }

    updateDocumentStats() {
        const total = this.documents.length;
        const currentCount = this.documents.filter(d => d.status === 'current').length;
        if (byId('admin-doc-total')) byId('admin-doc-total').textContent = String(total);
        if (byId('admin-doc-foot')) byId('admin-doc-foot').textContent = `${currentCount} current · ${total - currentCount} historical`;
        if (byId('admin-nav-doc-count')) byId('admin-nav-doc-count').textContent = String(total);
        if (byId('admin-spec-docs')) byId('admin-spec-docs').textContent = String(total);
    }

    populateMediaFilter() {
        const select = byId('admin-filter-media');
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

    renderComposition() {
        const container = byId('admin-composition');
        if (!container) return;
        container.replaceChildren();
        if (!this.documents.length) {
            const p = document.createElement('p');
            p.className = 'adm-empty-note';
            p.textContent = 'No documents indexed yet.';
            container.appendChild(p);
            return;
        }
        const counts = new Map();
        for (const doc of this.documents) {
            const key = doc.media_type || 'other';
            counts.set(key, (counts.get(key) || 0) + 1);
        }
        const entries = Array.from(counts.entries()).sort((a, b) => b[1] - a[1]);
        const total = this.documents.length;
        for (const [media, count] of entries) {
            const pct = Math.round((count / total) * 100);
            const row = document.createElement('div');
            row.className = 'adm-comp-row';

            const label = document.createElement('div');
            label.className = 'adm-comp-label';
            const left = document.createElement('span');
            left.textContent = media;
            const right = document.createElement('span');
            right.textContent = `${count} (${pct}%)`;
            label.append(left, right);

            const track = document.createElement('div');
            track.className = 'adm-comp-track';
            const fill = document.createElement('div');
            fill.className = 'adm-comp-fill';
            fill.style.width = `${pct}%`;
            track.appendChild(fill);

            row.append(label, track);
            container.appendChild(row);
        }
    }

    renderDocuments() {
        const tbody = byId('admin-documents-tbody');
        if (!tbody) return;

        const query = (byId('admin-search')?.value || '').trim().toLowerCase();
        const mediaFilter = byId('admin-filter-media')?.value || '';
        const statusFilter = byId('admin-filter-status')?.value || '';
        const sortBy = byId('admin-sort')?.value || 'name';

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

        tbody.replaceChildren();
        tbody.setAttribute('aria-busy', 'false');
        if (!filtered.length) {
            const tr = document.createElement('tr');
            const td = document.createElement('td');
            td.colSpan = 6;
            td.className = 'adm-table-empty';
            td.textContent = this.documents.length
                ? 'No documents match your active filters.'
                : 'No documents in the knowledge base yet.';
            tr.appendChild(td);
            tbody.appendChild(tr);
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
            subEl.textContent = [doc.knowledge_base_id || 'default', doc.folder || 'Root', doc.category || null].filter(Boolean).join(' · ');
            tdName.append(nameEl, subEl);

            const tdVer = document.createElement('td');
            tdVer.textContent = `v${doc.version || 1}`;

            const tdStatus = document.createElement('td');
            const pill = document.createElement('span');
            const status = doc.status || 'current';
            pill.className = 'adm-pill ' + (status === 'current' ? 'is-current' : 'is-historical');
            pill.textContent = status;
            tdStatus.appendChild(pill);

            const tdMedia = document.createElement('td');
            tdMedia.textContent = doc.media_type || '—';

            const tdChunks = document.createElement('td');
            tdChunks.textContent = doc.chunk_count != null ? String(doc.chunk_count) : '—';

            const tdActions = document.createElement('td');
            tdActions.className = 'adm-td-right';
            if (doc.catalog_id) {
                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'adm-table-del';
                delBtn.textContent = 'Delete';
                delBtn.addEventListener('click', () => this.openDeleteModal(doc));
                tdActions.appendChild(delBtn);
            }

            tr.append(tdName, tdVer, tdStatus, tdMedia, tdChunks, tdActions);
            rows.appendChild(tr);
        }
        tbody.appendChild(rows);
    }

    openDeleteModal(doc) {
        if (this.busy) return;
        this.pendingDelete = doc;
        const summary = byId('admin-delete-summary');
        if (summary) {
            summary.replaceChildren();
            const title = document.createElement('strong');
            title.textContent = doc.source_file || 'Untitled document';
            const details = document.createElement('div');
            details.className = 'adm-doc-sub';
            details.textContent = `Version ${doc.version || 1} · ${doc.chunk_count ?? 0} chunks · ${doc.media_type || 'document'}`;
            summary.append(title, details);
        }
        byId('admin-delete-modal')?.showModal();
    }

    async confirmDeleteDocument() {
        const doc = this.pendingDelete;
        if (!doc || this.busy) return;
        const confirmBtn = byId('admin-delete-confirm');
        if (confirmBtn) { confirmBtn.disabled = true; confirmBtn.textContent = 'Deleting...'; }
        try {
            await adminRequest('documents/' + encodeURIComponent(doc.catalog_id), { method: 'DELETE' });
            byId('admin-delete-modal')?.close();
            this.pendingDelete = null;
            this.message(`Deleted "${doc.source_file || 'document'}" (v${doc.version || 1}).`);
            this.logActivity(`Deleted ${doc.source_file || 'document'} (v${doc.version || 1})`);
            await this.refresh();
        } catch (error) {
            if (error.status === 401) { byId('admin-delete-modal')?.close(); this.showLogin(true); return; }
            this.message(error.message, true);
        } finally {
            if (confirmBtn) { confirmBtn.disabled = false; confirmBtn.textContent = 'Delete Permanently'; }
        }
    }

    async clear() {
        if (this.busy) return;
        const input = byId('admin-clear-confirm-input');
        const confirmation = input?.value.trim() || '';
        if (confirmation !== 'CLEAR') return;
        this.lock(true);
        this.message('Deleting indexed knowledge...', false, 'info');
        try {
            const result = await adminRequest('clear', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ confirmation }),
                signal: AbortSignal.timeout(120000)
            });
            byId('admin-clear-modal')?.close();
            this.message('Knowledge base cleared. ' + result.deleted_chunks + ' indexed chunks removed.');
            this.logActivity(`Cleared knowledge base (${result.deleted_chunks} chunks)`);
        } catch (error) {
            if (error.status === 401) { byId('admin-clear-modal')?.close(); this.showLogin(true); return; }
            this.message(error.message, true);
        } finally {
            await this.refresh();
            this.lock(false);
        }
    }

    renderUploadQueue(statuses = null) {
        const files = Array.from(byId('admin-files')?.files || []).filter(file => !isImageFile(file));
        const queue = byId('admin-upload-queue');
        const clearBtn = byId('admin-clear-queue');
        const label = byId('admin-file-text');
        if (label) {
            label.textContent = files.length
                ? `${files.length} file${files.length === 1 ? '' : 's'} ready to index`
                : 'Drop files here or click to browse';
        }
        if (clearBtn) clearBtn.hidden = !files.length;
        if (!queue) return;
        queue.hidden = !files.length;
        queue.replaceChildren();
        files.forEach((file, idx) => {
            const row = document.createElement('div');
            row.className = 'adm-queue-row';
            const name = document.createElement('span');
            name.textContent = `${file.name} (${Math.max(1, Math.round(file.size / 1024))} KB)`;
            const st = document.createElement('span');
            st.className = 'adm-queue-status';
            st.textContent = statuses?.[idx] || 'Queued';
            row.append(name, st);
            queue.appendChild(row);
        });
    }

    setUploadFiles(fileList) {
        const files = Array.from(fileList || []);
        const allowed = files.filter(file => !isImageFile(file));
        if (allowed.length !== files.length) Toast.show('Image uploads are not available here.', 'info');
        const transfer = new DataTransfer();
        allowed.forEach(file => transfer.items.add(file));
        const input = byId('admin-files');
        if (input) input.files = transfer.files;
        this.renderUploadQueue();
    }

    showIndexingEffect(title, detail) {
        const cards = byId('admin-ingest-grid');
        const visual = byId('admin-indexing-screen');
        if (!visual) return;
        if (cards) cards.hidden = true;
        visual.classList.remove('is-complete');
        visual.hidden = false;
        const titleElement = byId('admin-indexing-title');
        const detailElement = byId('admin-indexing-detail');
        if (titleElement) titleElement.textContent = title;
        if (detailElement) detailElement.textContent = detail;
    }

    hideIndexingEffect() {
        const visual = byId('admin-indexing-screen');
        const cards = byId('admin-ingest-grid');
        if (visual) {
            visual.hidden = true;
            visual.classList.remove('is-complete');
        }
        if (cards) cards.hidden = false;
    }

    showIndexingSuccess(count) {
        const visual = byId('admin-indexing-screen');
        if (!visual) return;
        visual.classList.add('is-complete');
        const title = byId('admin-indexing-title');
        const detail = byId('admin-indexing-detail');
        if (title) title.textContent = 'Indexed successfully';
        if (detail) detail.textContent = `${count} document${count === 1 ? '' : 's'} added to your library`;
    }

    async waitForUpload(jobId) {
        const deadline = Date.now() + 120000;
        while (Date.now() < deadline) {
            const job = await adminRequest('uploads/' + encodeURIComponent(jobId));
            if (job.status === 'indexed') return;
            if (job.status === 'failed') throw new Error(job.detail || 'Indexing failed.');
            await new Promise(resolve => setTimeout(resolve, 1000));
        }
        throw new Error('Indexing is still running. Refresh status later.');
    }

    async indexWebsite() {
        if (this.busy) return;
        const input = byId('admin-website-url');
        const url = input?.value.trim();
        if (!url) return;

        this.lock(true);
        this.message('Indexing website...', false, 'info');
        try {
            const result = await adminRequest('ingest-website', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url, knowledge_base_id: 'default', folder: '' }),
                signal: AbortSignal.timeout(60000)
            });
            await this.waitForUpload(result.job_id);
            input.value = '';
            const label = result.filename || url;
            this.message(`Website indexed: ${label}`);
            this.logActivity(`Indexed website ${label}`);
        } catch (error) {
            if (error.status === 401) { this.showLogin(true); return; }
            this.message(error.message, true);
        } finally {
            await this.refresh();
            this.lock(false);
        }
    }

    async upload() {
        if (this.busy) return;
        const files = Array.from(byId('admin-files')?.files || []).filter(file => !isImageFile(file));
        if (!files.length) {
            this.message('Select at least one file to upload.', true);
            return;
        }
        this.lock(true);
        const statuses = files.map(() => 'Queued');
        let done = 0;
        const failures = [];
        this.message('');
        this.showIndexingEffect('Preparing documents', `${files.length} file${files.length === 1 ? '' : 's'} selected`);
        try {
            for (let i = 0; i < files.length; i++) {
                const file = files[i];
                statuses[i] = 'Uploading...';
                this.renderUploadQueue(statuses);
                this.showIndexingEffect('Uploading document', `${i + 1} of ${files.length} - ${file.name}`);
                try {
                    const uploadLimit = Number(document.querySelector('meta[name="rag-upload-limit"]')?.content);
                    if (uploadLimit && file.size > uploadLimit) {
                        throw new Error(`File exceeds the ${uploadLimit / 1_000_000} MB upload limit.`);
                    }
                    const data = new FormData();
                    data.append('file', file);
                    data.append('knowledge_base_id', 'default');
                    const result = await adminRequest('upload', {
                        method: 'POST',
                        body: data,
                        signal: AbortSignal.timeout(600000)
                    });
                    statuses[i] = 'Indexing...';
                    this.renderUploadQueue(statuses);
                    this.showIndexingEffect('Indexing document', `${i + 1} of ${files.length} - ${file.name}`);
                    await this.waitForUpload(result.job_id);
                    statuses[i] = 'Indexed';
                    done++;
                    this.logActivity(`Indexed ${file.name}`);
                } catch (error) {
                    if (error.status === 401) { this.showLogin(true); return; }
                    statuses[i] = 'Failed';
                    failures.push(file.name + ': ' + error.message);
                }
                this.renderUploadQueue(statuses);
            }
            if (done > 0) {
                this.showIndexingSuccess(done);
                await new Promise(resolve => setTimeout(resolve, 1200));
            }
            if (failures.length) this.message(`${done} indexed. Failed: ${failures.join(' | ')}`, true);
        } finally {
            if (byId('admin-files')) byId('admin-files').value = '';
            this.renderUploadQueue();
            this.hideIndexingEffect();
            await this.refresh();
            this.lock(false);
        }
    }
}

if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', () => {
        if (byId('admin-login-form')) new AdminUI();
    });
}
