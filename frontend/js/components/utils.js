export class ThemeManager {
    static init() {
        const saved = localStorage.getItem('theme') || 'dark';
        const isDark = saved !== 'light';

        if (isDark) {
            document.documentElement.classList.add('dark');
            document.documentElement.style.backgroundColor = '#171717';
            document.documentElement.style.colorScheme = 'dark';
        } else {
            document.documentElement.classList.remove('dark');
            document.documentElement.style.backgroundColor = '#ffffff';
            document.documentElement.style.colorScheme = 'light';
        }
    }

    static toggle() {
        const html = document.documentElement;
        const isDark = html.classList.toggle('dark');
        localStorage.setItem('theme', isDark ? 'dark' : 'light');
        html.style.backgroundColor = isDark ? '#171717' : '#ffffff';
        html.style.colorScheme = isDark ? 'dark' : 'light';
    }
}

export class Toast {
    static show(message, type = 'success') {
        // Keep success/info messages compact and make failures visible.
        const toast = document.createElement('div');
        toast.className = 'app-toast';
        toast.dataset.type = type;
        toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
        toast.textContent = message;
        document.querySelector('.app-toast')?.remove();
        document.body.appendChild(toast);
        setTimeout(() => toast.remove(), type === 'error' ? 6000 : 3000);
    }
}

export class Modal {
    static init() {
        document.querySelectorAll('[data-modal-target]').forEach(trigger => {
            trigger.addEventListener('click', (e) => {
                e.preventDefault();
                Modal.show(trigger.getAttribute('data-modal-target'));
            });
        });

        document.querySelectorAll('[data-modal-close], .modal-overlay').forEach(closer => {
            closer.addEventListener('click', (e) => {
                if (e.target !== closer && !closer.hasAttribute('data-modal-close')) return;
                e.preventDefault();
                const overlay = closer.closest('.modal-overlay');
                if (overlay) Modal.hide(overlay.id);
            });
        });
    }

    static show(id) {
        const modal = document.getElementById(id);
        if (modal) {
            modal.classList.remove('hidden');
            modal.classList.add('flex');
            // small trick to force reflow for opacity transition if needed
            requestAnimationFrame(() => {
                modal.classList.remove('opacity-0');
            });
        }
    }

    static hide(id) {
        const modal = document.getElementById(id);
        if (modal) {
            modal.classList.add('opacity-0');
            setTimeout(() => {
                modal.classList.add('hidden');
                modal.classList.remove('flex');
            }, 300);
        }
    }
}

export class ConfirmModal {
    static getOrCreateModal() {
        let modal = document.getElementById('confirm-delete-modal');
        if (!modal) {
            modal = document.createElement('div');
            modal.id = 'confirm-delete-modal';
            modal.className = 'modal-overlay fixed inset-0 z-[150] bg-black/50 hidden opacity-0 transition-opacity duration-200 items-center justify-center p-4 backdrop-blur-xs';
            modal.innerHTML = `
                <div class="relative w-full max-w-[320px] bg-white dark:bg-[#212121] rounded-2xl shadow-xl p-5 border border-neutral-200 dark:border-neutral-800 transform transition-all duration-200 scale-95"
                    onclick="event.stopPropagation()">
                    <div class="flex items-start gap-3.5 mb-4">
                        <div class="w-9 h-9 rounded-xl bg-red-500/10 text-red-500 flex items-center justify-center flex-shrink-0 mt-0.5">
                            <i data-lucide="trash-2" class="w-4.5 h-4.5"></i>
                        </div>
                        <div>
                            <h3 id="confirm-modal-title" class="text-sm font-bold text-neutral-900 dark:text-neutral-100">Delete chat?</h3>
                            <p id="confirm-modal-msg" class="text-xs text-neutral-500 dark:text-neutral-400 mt-1 leading-snug">
                                This action cannot be undone.
                            </p>
                        </div>
                    </div>
                    <div class="flex items-center justify-end gap-2 pt-3 border-t border-neutral-100 dark:border-neutral-800/80">
                        <button id="confirm-modal-cancel" type="button"
                            class="px-3.5 py-1.5 rounded-lg text-xs font-medium text-neutral-600 dark:text-neutral-400 hover:bg-neutral-100 dark:hover:bg-neutral-800 transition-colors">
                            Cancel
                        </button>
                        <button id="confirm-modal-submit" type="button"
                            class="px-3.5 py-1.5 rounded-lg text-xs font-semibold bg-red-600 hover:bg-red-500 text-white transition-colors shadow-sm flex items-center gap-1.5">
                            <span id="confirm-modal-submit-text">Delete</span>
                        </button>
                    </div>
                </div>
            `;
            document.body.appendChild(modal);
        }
        return modal;
    }

    static show({ title = 'Delete chat?', message = 'This action cannot be undone.', confirmText = 'Delete', cancelText = 'Cancel' } = {}) {
        return new Promise((resolve) => {
            const modal = this.getOrCreateModal();
            const titleEl = modal.querySelector('#confirm-modal-title');
            const messageEl = modal.querySelector('#confirm-modal-msg');
            const submitTextEl = modal.querySelector('#confirm-modal-submit-text');
            const cancelBtn = modal.querySelector('#confirm-modal-cancel');
            const submitBtn = modal.querySelector('#confirm-modal-submit');
            const modalCard = modal.firstElementChild;

            if (titleEl) titleEl.textContent = title;
            if (messageEl) messageEl.textContent = message;
            if (submitTextEl) submitTextEl.textContent = confirmText;
            if (cancelBtn) cancelBtn.textContent = cancelText;

            if (window.lucide) window.lucide.createIcons();

            // Show modal
            modal.classList.remove('hidden');
            modal.classList.add('flex');
            requestAnimationFrame(() => {
                modal.classList.remove('opacity-0');
                if (modalCard) {
                    modalCard.classList.remove('scale-95');
                    modalCard.classList.add('scale-100');
                }
            });

            const cleanup = () => {
                submitBtn.removeEventListener('click', onConfirm);
                cancelBtn.removeEventListener('click', onCancel);
                modal.removeEventListener('click', onBackdrop);
                document.removeEventListener('keydown', onKeyDown);
            };

            const hideModal = () => {
                modal.classList.add('opacity-0');
                if (modalCard) {
                    modalCard.classList.remove('scale-100');
                    modalCard.classList.add('scale-95');
                }
                setTimeout(() => {
                    modal.classList.add('hidden');
                    modal.classList.remove('flex');
                }, 200);
            };

            const onConfirm = () => {
                cleanup();
                hideModal();
                resolve(true);
            };

            const onCancel = () => {
                cleanup();
                hideModal();
                resolve(false);
            };

            const onBackdrop = (e) => {
                if (e.target === modal) {
                    onCancel();
                }
            };

            const onKeyDown = (e) => {
                if (e.key === 'Escape') {
                    onCancel();
                }
            };

            submitBtn.addEventListener('click', onConfirm);
            cancelBtn.addEventListener('click', onCancel);
            modal.addEventListener('click', onBackdrop);
            document.addEventListener('keydown', onKeyDown);
        });
    }
}

