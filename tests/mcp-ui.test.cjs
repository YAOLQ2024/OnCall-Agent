const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function createMinimalDom() {
    const listeners = {};
    const elements = {};

    function createElement(id, tag = 'div') {
        const el = {
            id,
            tagName: tag.toUpperCase(),
            hidden: false,
            attributes: {},
            innerHTML: '',
            value: '',
            classList: {
                classes: new Set(),
                add(c) { this.classes.add(c); },
                remove(c) { this.classes.delete(c); },
                toggle(c, force) {
                    if (force !== undefined) {
                        force ? this.classes.add(c) : this.classes.delete(c);
                    } else {
                        this.classes.has(c) ? this.classes.delete(c) : this.classes.add(c);
                    }
                },
                contains(c) { return this.classes.has(c); }
            },
            setAttribute(k, v) { this.attributes[k] = String(v); },
            getAttribute(k) { return this.attributes[k]; },
            removeAttribute(k) { delete this.attributes[k]; },
            addEventListener(event, fn) {
                listeners[`${id}:${event}`] = fn;
            },
            showModal() { this.open = true; },
            close() { this.open = false; },
            reset() { this.value = ''; }
        };
        elements[id] = el;
        return el;
    }

    // Required IDs for MCP Manager
    [
        'mcpConfigDialog', 'mcpConfigBtn', 'closeMcpConfigBtn',
        'mcpServersTab', 'mcpAddTab', 'mcpJsonTab', 'mcpToolsTab',
        'mcpServersPane', 'mcpAddPane', 'mcpJsonPane', 'mcpToolsPane',
        'mcpTransport', 'mcpStdioFields', 'mcpHttpFields',
        'mcpAddForm', 'mcpAddCancelBtn', 'mcpSaveJsonBtn',
        'mcpFormatJsonBtn', 'mcpResetJsonBtn', 'mcpRefreshAllBtn',
        'mcpToolSearchInput', 'mcpServersList', 'mcpJsonEditor',
        'mcpToolsList', 'mcpServerName', 'mcpCommand', 'mcpArgs', 'mcpUrl'
    ].forEach(id => createElement(id));

    const document = {
        getElementById(id) { return elements[id] || null; },
        addEventListener(event, fn) { listeners[`doc:${event}`] = fn; },
        readyState: 'complete'
    };

    return { document, elements, listeners };
}

test('MCP Manager initializes, switches tabs, and formats JSON', async () => {
    const { document, elements, listeners } = createMinimalDom();
    const scriptCode = fs.readFileSync(path.join(__dirname, '../static/mcp-manager.js'), 'utf-8');

    const context = {
        document,
        window: {
            authFetch: async (url, opts) => ({
                ok: true,
                json: async () => ({
                    code: 200,
                    data: {
                        raw: '{"mcpServers":{}}',
                        parsed: { mcpServers: {} },
                        status: { servers: [] }
                    }
                })
            })
        },
        console
    };

    vm.createContext(context);
    vm.runInContext(scriptCode, context);

    const mcpManager = context.window.McpManager;
    assert.ok(mcpManager, 'McpManager should be exposed on window');

    // Test tab switching
    mcpManager.switchTab('json');
    assert.equal(elements.mcpJsonPane.hidden, false);
    assert.equal(elements.mcpServersPane.hidden, true);

    mcpManager.switchTab('servers');
    assert.equal(elements.mcpServersPane.hidden, false);
    assert.equal(elements.mcpJsonPane.hidden, true);

    // Test JSON formatting
    elements.mcpJsonEditor.value = '{"mcpServers":{"test":{"command":"python"}}}';
    mcpManager.handleFormatJson();
    assert.ok(elements.mcpJsonEditor.value.includes('\n'), 'Formatted JSON should contain newlines');
});

test('MCP panel shows one card per service while keeping registry tools and observed Pi status', async () => {
    const { document, elements } = createMinimalDom();
    const status = {
        servers: [
            {name: 'cls', label: 'CLS 日志工具', status: 'available', tools: ['search_log']},
            {name: 'monitor', label: 'Monitor 监控工具', status: 'available', tools: ['list_active_alerts']},
            {name: 'my-local-ops', status: 'available', tools: ['query_cpu_metrics']},
            {name: 'weather', status: 'available', tools: ['get_current_weather']},
        ],
        pi: {servers: [
            {name: 'cls', status: 'pending', tools: []},
            {name: 'monitor', status: 'pending', tools: []},
        ]},
    };
    const context = vm.createContext({
        document,
        window: {
            authFetch: async url => url.endsWith('/status')
                ? {ok: true, json: async () => ({data: status})}
                : {ok: false, status: 403},
        },
        console,
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/mcp-manager.js'), 'utf-8'), context);
    const manager = context.window.McpManager;

    await manager.loadData();
    const html = () => elements.mcpServersList.innerHTML;
    const cards = () => (html().match(/class="mcp-server-card"/g) || []).length;
    assert.equal(cards(), 4);
    assert.match(html(), /search_log/);
    assert.doesNotMatch(html(), /Pi 排障 · 待探测/);

    status.pi.servers[0] = {name: 'cls', status: 'available', tools: ['mcp__cls__search_log']};
    status.pi.servers.push({name: 'pi-remote', status: 'available', tools: ['mcp__pi_remote__status']});
    await manager.loadData();
    assert.equal(cards(), 5);
    assert.equal((html().match(/>cls<\/span>/g) || []).length, 1);
    assert.match(html(), /title="mcp__cls__search_log">Pi 排障 · 就绪/);
    assert.match(html(), /mcp__pi_remote__status/);
});
