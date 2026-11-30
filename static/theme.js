(() => {
    const storageKey = 'oncall_theme';
    const root = document.documentElement;

    function applyTheme(value) {
        const theme = value === 'light' ? 'light' : 'dark';
        root.dataset.theme = theme;
        const isDark = theme === 'dark';
        for (const button of document.querySelectorAll('[data-theme-toggle]')) {
            button.setAttribute('aria-pressed', String(isDark));
            button.title = isDark ? '切换到浅色模式' : '切换到深色模式';
        }
        return theme;
    }

    try {
        applyTheme(localStorage.getItem(storageKey));
    } catch {
        applyTheme('dark');
    }

    document.addEventListener('DOMContentLoaded', () => {
        applyTheme(root.dataset.theme);
        for (const button of document.querySelectorAll('[data-theme-toggle]')) {
            button.addEventListener('click', () => {
                const theme = applyTheme(root.dataset.theme === 'dark' ? 'light' : 'dark');
                try {
                    localStorage.setItem(storageKey, theme);
                } catch {
                    // The current page can still switch themes when storage is unavailable.
                }
            });
        }
    });

    window.addEventListener('storage', event => {
        if (event.key === storageKey || event.key === null) applyTheme(event.newValue);
    });
})();
