const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const STATIC_DIR = path.join(__dirname, '../static');
const THEME_JS = fs.readFileSync(path.join(STATIC_DIR, 'theme.js'), 'utf8');
const INDEX_HTML = fs.readFileSync(path.join(STATIC_DIR, 'index.html'), 'utf8');
const STYLES_CSS = fs.readFileSync(path.join(STATIC_DIR, 'styles.css'), 'utf8');

function createToggleButton() {
    const listeners = new Map();
    const attrs = new Map([['aria-pressed', 'true']]);
    return {
        title: '切换到浅色模式',
        setAttribute(name, value) { attrs.set(name, String(value)); },
        getAttribute(name) { return attrs.get(name); },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        click() {
            for (const fn of listeners.get('click') || []) fn();
        },
    };
}

function loadThemeRuntime({ stored = null, throwGet = false, throwSet = false } = {}) {
    const store = new Map();
    if (stored !== null) store.set('oncall_theme', stored);

    const docListeners = new Map();
    const winListeners = new Map();
    const buttons = [createToggleButton(), createToggleButton()];
    const documentElement = { dataset: { theme: 'dark' } };

    const context = vm.createContext({
        localStorage: {
            getItem(key) {
                if (throwGet) throw new Error('storage blocked');
                return store.has(key) ? store.get(key) : null;
            },
            setItem(key, value) {
                if (throwSet) throw new Error('quota exceeded');
                store.set(key, String(value));
            },
        },
        document: {
            documentElement,
            querySelectorAll(selector) {
                return selector === '[data-theme-toggle]' ? buttons : [];
            },
            addEventListener(type, fn) {
                if (!docListeners.has(type)) docListeners.set(type, []);
                docListeners.get(type).push(fn);
            },
        },
        window: {
            addEventListener(type, fn) {
                if (!winListeners.has(type)) winListeners.set(type, []);
                winListeners.get(type).push(fn);
            },
        },
    });

    vm.runInContext(THEME_JS, context);

    return {
        store,
        buttons,
        documentElement,
        triggerDomReady() {
            for (const fn of docListeners.get('DOMContentLoaded') || []) fn();
        },
        triggerStorage(event) {
            for (const fn of winListeners.get('storage') || []) fn(event);
        },
    };
}

test('defaults to dark mode when storage is empty, invalid, or throws', () => {
    for (const opts of [{}, { stored: 'sepia' }, { throwGet: true }]) {
        const rt = loadThemeRuntime(opts);
        assert.equal(rt.documentElement.dataset.theme, 'dark');
        rt.triggerDomReady();
        for (const btn of rt.buttons) {
            assert.equal(btn.getAttribute('aria-pressed'), 'true');
            assert.equal(btn.title, '切换到浅色模式');
        }
    }
});

test('restores persisted light mode and syncs all toggle buttons on DOMContentLoaded', () => {
    const rt = loadThemeRuntime({ stored: 'light' });
    assert.equal(rt.documentElement.dataset.theme, 'light');
    rt.triggerDomReady();
    for (const btn of rt.buttons) {
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.title, '切换到深色模式');
    }
});

test('clicking either toggle switches themes, persists to localStorage, and syncs both buttons', () => {
    const rt = loadThemeRuntime({ stored: null });
    rt.triggerDomReady();

    rt.buttons[1].click();
    assert.equal(rt.documentElement.dataset.theme, 'light');
    assert.equal(rt.store.get('oncall_theme'), 'light');
    for (const btn of rt.buttons) {
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(btn.title, '切换到深色模式');
    }

    rt.buttons[0].click();
    assert.equal(rt.documentElement.dataset.theme, 'dark');
    assert.equal(rt.store.get('oncall_theme'), 'dark');
    for (const btn of rt.buttons) {
        assert.equal(btn.getAttribute('aria-pressed'), 'true');
        assert.equal(btn.title, '切换到浅色模式');
    }
});

test('still switches theme in-memory when localStorage.setItem throws', () => {
    const rt = loadThemeRuntime({ throwSet: true });
    rt.triggerDomReady();
    rt.buttons[0].click();
    assert.equal(rt.documentElement.dataset.theme, 'light');
    assert.equal(rt.buttons[0].getAttribute('aria-pressed'), 'false');
});

test('syncs theme across tabs on storage events including storage clear', () => {
    const rt = loadThemeRuntime({ stored: 'dark' });
    rt.triggerDomReady();

    rt.triggerStorage({ key: 'unrelated_key', newValue: 'light' });
    assert.equal(rt.documentElement.dataset.theme, 'dark');

    rt.triggerStorage({ key: 'oncall_theme', newValue: 'light' });
    assert.equal(rt.documentElement.dataset.theme, 'light');
    assert.equal(rt.buttons[0].getAttribute('aria-pressed'), 'false');

    rt.triggerStorage({ key: null, newValue: null });
    assert.equal(rt.documentElement.dataset.theme, 'dark');
    assert.equal(rt.buttons[1].getAttribute('aria-pressed'), 'true');
});

test('index.html defaults to dark theme, loads theme.js before styles.css, and renders two toggles', () => {
    assert.match(INDEX_HTML, /<html\s+lang="zh-CN"\s+data-theme="dark">/);
    const themeScriptIdx = INDEX_HTML.indexOf('/static/theme.js');
    const stylesLinkIdx = INDEX_HTML.indexOf('/static/styles.css');
    assert.ok(themeScriptIdx !== -1 && stylesLinkIdx !== -1 && themeScriptIdx < stylesLinkIdx);

    const toggleMatches = INDEX_HTML.match(/data-theme-toggle/g) || [];
    assert.equal(toggleMatches.length, 2);
});

test('styles.css defines dark tokens, readable code surfaces in both modes, and highlight.js rules', () => {
    assert.match(STYLES_CSS, /:root\[data-theme="dark"\]\s*\{[\s\S]*?color-scheme:\s*dark;/);
    assert.match(STYLES_CSS, /--bg-app:\s*#141414;/);
    assert.match(STYLES_CSS, /--bg-sidebar:\s*#0e0e0e;/);
    assert.match(STYLES_CSS, /--bg-code:\s*#f6f8fa;/);
    assert.match(STYLES_CSS, /--text-code:\s*#1f2328;/);
    assert.match(STYLES_CSS, /--bg-code:\s*#0d0d0d;/);
    assert.match(STYLES_CSS, /--text-code:\s*#e5e5e5;/);

    const preBlock = STYLES_CSS.match(/\.message-content pre\s*\{[^}]*\}/);
    assert.ok(preBlock, 'missing .message-content pre rule');
    assert.match(preBlock[0], /background:\s*var\(--bg-code\)/);
    assert.match(preBlock[0], /color:\s*var\(--text-code\)/);

    const mcpEditorBlock = STYLES_CSS.match(/\.mcp-json-editor\s*\{[^}]*\}/);
    assert.ok(mcpEditorBlock, 'missing .mcp-json-editor rule');
    assert.match(mcpEditorBlock[0], /background:\s*var\(--bg-code\)/);
    assert.match(mcpEditorBlock[0], /color:\s*var\(--text-code\)/);

    assert.match(STYLES_CSS, /\.hljs-keyword[\s\S]*?var\(--hljs-keyword\)/);
    assert.match(STYLES_CSS, /\.hljs-string[\s\S]*?var\(--hljs-string\)/);
});
