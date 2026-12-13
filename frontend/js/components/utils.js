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

