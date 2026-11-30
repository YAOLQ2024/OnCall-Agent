// Exercise the shipped browser methods with controlled DOM/fetch; no external packages.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function appFixture() {
    const elements = new Map();
    const context = vm.createContext({
        console: {log() {}, error() {}, warn() {}}, TextDecoder, Headers, AbortController, setTimeout, clearTimeout,
        localStorage: {getItem() {return null;}, setItem() {}, removeItem() {}},
        crypto: require('node:crypto').webcrypto,
        document: {
            createElement: () => ({}), head: {appendChild() {}}, addEventListener() {},
            getElementById: id => elements.get(id),
        },
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8') +
        '\nglobalThis.App = OnCallAegntApp;', context);
    const app = Object.create(context.App.prototype);
    Object.assign(app, {
        apiBaseUrl: '/api', sessionId: 'original', isStreaming: false,
        accessToken: 'test-token', currentUser: {user_id: 'sre_alice'}, authVersion: 0,
        authBusy: false, pendingAuthRequests: new Set(),
        currentChatHistory: [], chatHistories: [], chatMessages: {innerHTML: ''},
        checkAndSetCentered() {}, renderChatHistory() {}, notifications: [],
        showNotification(message) {this.notifications.push(message);},
        addMessage() {},
    });
    return {app, context};
}

test('empty persisted session loads without referencing a missing local cache', async () => {
    const {app, context} = appFixture();
    context.fetch = async () => ({ok: true, json: async () => ({data: {messages: []}})});
    await app.loadChatHistory('empty');
    assert.equal(app.sessionId, 'empty');
    assert.equal(app.currentChatHistory.length, 0);
    assert.equal(app.notifications.length, 0);
});

test('history restores roles and full text from the server', async () => {
    const {app, context} = appFixture();
    const trace = [{type: 'route', data: {intent: 'aiops_diagnosis'}},
                   {type: 'aiops_progress', data: {type: 'plan', plan: ['Check metrics']}}];
    const messages = [{role: 'user', content: 'question'}, {role: 'assistant', content: 'report', execution_trace: trace}];
    context.fetch = async () => ({ok: true, json: async () => ({data: {messages}})});
    const rendered = [];
    app.addMessage = (type, content) => {
        rendered.push([type, content]);
        return content;
    };
    const rows = [];
    const accordion = {};
    app.createThoughtContainer = element => {
        assert.equal(element, 'report');
        return accordion;
    };
    app.addThoughtStep = (container, badge, label) => rows.push(label);
    app.updateThoughtSummary = () => {};
    app.escapeHtml = text => text;
    app.completeThoughtAccordion = (container, count) => {
        assert.equal(container, accordion);
        assert.equal(count, 2);
    };
    await app.loadChatHistory('saved');
    assert.deepEqual(rendered, [['user', 'question'], ['assistant', 'report']]);
    assert.deepEqual(rows, ['任务路由', '执行计划']);
    assert.equal(app.currentChatHistory.length, 2);
});

test('history errors retain the active conversation', async () => {
    const {app, context} = appFixture();
    context.fetch = async () => ({ok: false});
    await app.loadChatHistory('missing');
    assert.equal(app.sessionId, 'original');
    assert.equal(app.notifications.length, 1);
});

test('busy conversation blocks identity changes and history/delete requests', async () => {
    const {app, context} = appFixture();
    app.isStreaming = true;
    let calls = 0;
    context.fetch = async () => {calls++; throw Error('unexpected request');};
    app.loadCurrentUser = async () => {};
    await app.logout();
    await app.loadChatHistory('other');
    await app.deleteChatHistory('original');
    assert.equal(calls, 0);
    assert.equal(app.notifications.length, 1);
});

test('identity switch clears old identity cache before starting a new conversation', async () => {
    const {app, context} = appFixture();
    app.currentChatHistory = [{content: 'private'}];
    app.chatHistories = [{id: 'private'}];
    context.fetch = async () => ({ok: true, json: async () => ({code: 200, data: {
        access_token: 'bob-token', user: {user_id: 'dev_bob', display_name: 'Bob'}
    }})});
    app.loadToolStatus = async () => {};
    app.loadChatHistories = async () => {};
    app.newChat = () => {
        assert.equal(app.currentChatHistory.length, 0);
        assert.equal(app.chatHistories.length, 0);
    };
    await app.handleLoginSubmit('bob', '123456');
});

test('AIOps SSE keeps plans and step progress in the accordion and displays the final report', async () => {
    const {app, context} = appFixture();
    const sse = [{type: 'aiops_progress', data: {type: 'plan', plan: ['Read logs', 'Check metrics']}},
                 {type: 'aiops_progress', data: {type: 'step_complete', current_step: 'Read logs', remaining_steps: 1}},
                 {type: 'done', data: {answer: 'final persisted report'}}];
    context.fetch = async () => new Response(sse.map(e => 'data: ' + JSON.stringify(e) + '\r\n\r\n').join(''),
                                              {headers: {'Content-Type': 'text/event-stream'}});
    const body = {innerHTML: ''};
    const rows = [];
    const accordion = {hasAttribute: () => false};
    app.addMessage = () => ({querySelector: () => body});
    app.createThoughtContainer = () => accordion;
    app.updateThoughtSummary = () => {};
    app.escapeHtml = text => text;
    app.addThoughtStep = (container, badgeClass, label, text) => {
        assert.equal(container, accordion);
        assert.equal(body.innerHTML, '');
        rows.push([label, text]);
    };
    let completedRows;
    app.completeThoughtAccordion = (container, count) => {completedRows = count;};
    app.renderMarkdown = text => text;
    app.highlightCodeBlocks = () => {};
    app.scrollToBottom = () => {};
    let answer;
    app.handleStreamComplete = (element, text) => {answer = text;};
    await app.sendStreamMessage('aiops diagnose');
    assert.match(rows[0][1], /<details[^>]*>.*<ol><li>Read logs<\/li><li>Check metrics<\/li><\/ol>/);
    assert.deepEqual(rows[1], ['步骤结束', 'Read logs']);
    assert.equal(completedRows, 2);
    assert.equal(answer, 'final persisted report');
});

function safeTextElement() {
    return {
        children: [],
        textContent: '',
        get innerHTML() {
            return this.textContent.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
        },
        appendChild(node) { this.children.push(node); },
    };
}

test('history replay escapes Pi step names, blocked reasons and artifact paths', () => {
    const {app, context} = appFixture();
    context.document.createElement = safeTextElement;
    app.updateThoughtSummary = () => {};
    const rows = [];
    app.addThoughtStep = (_container, style, label, text) => rows.push({style, label, text});
    app.renderExecutionEvent({}, {type: 'aiops_progress', data: {
        type: 'step_complete', current_step: '<b>read</b>',
        blocked_code: 'HIGH_RISK_BLOCKED<img src=x onerror=alert(1)>',
        offloaded_artifact: 'artifacts/<svg onload=alert(1)>.log',
    }});
    app.renderExecutionEvent({}, {type: 'aiops_progress', data: {
        type: 'status', stage: 'harness_blocked', blocked: {reason: '<script>unsafe()</script>'},
    }});
    assert.match(rows[0].text, /&lt;b&gt;read&lt;\/b&gt;/);
    assert.match(rows[0].text, /badge-harness-blocked">已拦截: HIGH_RISK_BLOCKED&lt;img/);
    assert.match(rows[0].text, /badge-step">大日志已落盘: artifacts\/&lt;svg/);
    assert.equal(rows[1].text, '&lt;script&gt;unsafe()&lt;/script&gt;');
    assert.doesNotMatch(rows.map(row => row.text).join(''), /<(?:img|svg|script)\b/);
});

test('structured verdict badges are inserted above the report with fixed labels and styles', () => {
    const {app, context} = appFixture();
    context.document.createElement = safeTextElement;
    const report = {};
    const rows = [];
    const wrapper = {
        querySelector(selector) { return selector === '.message-content' ? report : null; },
        insertBefore(row, target) { assert.equal(target, report); rows.push(row); },
    };
    const message = {querySelector: () => wrapper};
    for (const level of ['confirmed', 'suspected', 'insufficient_evidence']) {
        app.renderAIOpsVerdict(message, {level, data_source_modes: ['mock_demo', '<img src=x>']});
    }
    app.renderAIOpsVerdict(message, {level: '<svg>', data_source_modes: []});
    assert.deepEqual(rows.map(row => row.children.map(tag => tag.textContent)), [
        ['已确认', '演示模拟数据'], ['疑似', '演示模拟数据'], ['证据不足', '演示模拟数据'],
    ]);
    assert.deepEqual(rows.map(row => row.children[0].className), [
        'step-badge badge-done', 'step-badge badge-tool', 'step-badge badge-harness-insufficient',
    ]);
});

test('standalone AIOps SSE shows blocked steps and both complete and partial verdicts', async () => {
    const {app, context} = appFixture();
    const rows = [];
    const terminals = [];
    const verdicts = [];
    const loadingMessage = {};
    app.createThoughtContainer = () => ({});
    app.renderAIOpsProgress = (_container, event) => { rows.push({...event}); return 1; };
    app.completeThoughtAccordion = () => {};
    app.updateThoughtSummary = () => {};
    app.updateAIOpsStreamContent = () => {};
    app.updateAIOpsMessage = (_element, content, _details, save) => { terminals.push({content, save}); };
    app.renderAIOpsVerdict = (element, verdict) => {
        assert.equal(element, loadingMessage);
        verdicts.push(verdict.level);
    };
    const events = [
        {type: 'status', stage: 'harness_blocked', message: '只读规则拦截'},
        {type: 'step_complete', current_step: 'read', offloaded_artifact: 'artifacts/request.log'},
    ];
    const response = items => new Response(items.map(data => 'data: ' + JSON.stringify(data)).join('\r\n\r\n'));
    context.fetch = async () => response([...events, {
        type: 'complete', diagnosis: {report: 'final', verdict: {level: 'confirmed'}},
    }]);
    await app.sendAIOpsRequest(loadingMessage);
    context.fetch = async () => response([{
        type: 'error', message: '超时', diagnosis: {report: 'partial', verdict: {level: 'insufficient_evidence'}},
    }]);
    await app.sendAIOpsRequest(loadingMessage);
    assert.deepEqual(rows, events);
    assert.deepEqual(verdicts, ['confirmed', 'insufficient_evidence']);
    assert.deepEqual(terminals, [{content: 'final', save: true}, {content: 'partial\n\n**运行中断：** 超时', save: false}]);
});

test('report Markdown escapes raw HTML and suppresses executable URL schemes', () => {
    const {app, context} = appFixture();
    context.URL = URL;
    context.window = {location: {href: 'https://test.invalid/'}};
    context.document.createElement = safeTextElement;
    context.marked = {
        Renderer: class {},
        parse: (_content, {renderer}) => renderer.html('<img src=x onerror=alert(1)>') +
            renderer.link('javascript:alert(1)', 'unsafe', 'ordinary link label'),
    };
    const html = app.renderMarkdown('# report');
    assert.equal(html, '&lt;img src=x onerror=alert(1)&gt;ordinary link label');
});

test('session ID generation also works on plain HTTP origins without randomUUID', () => {
    const {app, context} = appFixture();
    context.crypto = {getRandomValues: buffer => require('node:crypto').webcrypto.getRandomValues(buffer)};
    const first = app.generateSessionId();
    assert.match(first, /^session_/);
    assert.notEqual(first, app.generateSessionId());
});

test('401 clears private data and aborts all old authenticated requests', async () => {
    const {app, context} = appFixture();
    app.currentChatHistory = [{content: 'private'}];
    app.chatHistories = [{id: 'private'}];
    app.chatMessages.innerHTML = 'private';
    app.loginPassword = {value: 'password'};
    let shown = false;
    app.showLoginOverlay = () => {shown = true;};
    const pending = new AbortController();
    app.pendingAuthRequests.add(pending);
    context.fetch = async () => new Response('{}', {status: 401});
    const response = await app.authFetch('/api/sessions');
    assert.equal(response.status, 401);
    assert.equal(app.accessToken, '');
    assert.equal(app.currentUser, null);
    assert.equal(app.currentChatHistory.length, 0);
    assert.equal(app.chatHistories.length, 0);
    assert.equal(app.chatMessages.innerHTML, '');
    assert.equal(app.loginPassword.value, '');
    assert.equal(pending.signal.aborted, true);
    assert.equal(shown, true);
});

test('old 401 cannot sign out a newly logged-in identity', async () => {
    const {app, context} = appFixture();
    let complete;
    context.fetch = () => new Promise(resolve => {complete = resolve;});
    const pending = app.authFetch('/api/sessions');
    app.clearAuthState();
    app.accessToken = 'new-bob-token';
    app.currentUser = {user_id: 'dev_bob'};
    complete(new Response('{}', {status: 401}));
    await assert.rejects(pending, /登录身份已变化/);
    assert.equal(app.accessToken, 'new-bob-token');
    assert.equal(app.currentUser.user_id, 'dev_bob');
});

test('old history body cannot overwrite a new identity after JSON parsing', async () => {
    const {app, context} = appFixture();
    let complete;
    context.fetch = async () => ({status: 200, ok: true,
        json: () => new Promise(resolve => {complete = resolve;})});
    const response = await app.authFetch('/api/sessions');
    const json = response.json();
    app.clearAuthState();
    app.accessToken = 'bob';
    complete({data: {sessions: [{title: 'Alice private'}]}});
    await assert.rejects(json, /登录身份已变化/);
    assert.equal(app.chatHistories.length, 0);
});

test('cookie-only login is restored when localStorage has no token', async () => {
    const {app, context} = appFixture();
    app.accessToken = '';
    app.currentUser = null;
    context.fetch = async () => new Response(JSON.stringify({data: {user_id: 'sre_alice', display_name: 'Alice'}}));
    let hidden = false, loaded = false;
    app.hideLoginOverlay = () => {hidden = true;};
    app.loadChatHistories = async () => {loaded = true;};
    app.loadToolStatus = async () => {};
    await app.initAuth();
    assert.equal(app.currentUser.user_id, 'sre_alice');
    assert.equal(hidden, true);
    assert.equal(loaded, true);
});

test('double-click login only sends one authentication request', async () => {
    const {app, context} = appFixture();
    let complete, calls = 0;
    context.fetch = () => {calls++; return new Promise(resolve => {complete = resolve;});};
    app.loadChatHistories = async () => {};
    app.loadToolStatus = async () => {};
    app.newChat = () => {};
    const first = app.handleLoginSubmit('alice', '123456');
    await app.handleLoginSubmit('bob', '123456');
    assert.equal(calls, 1);
    complete(new Response(JSON.stringify({code: 200, data: {
        access_token: 'alice-token', user: {user_id: 'sre_alice', display_name: 'Alice'}
    }})));
    await first;
    assert.equal(app.currentUser.user_id, 'sre_alice');
    assert.equal(app.authBusy, false);
});

test('failed logout retains login so an uncleared HttpOnly cookie is not hidden', async () => {
    const {app, context} = appFixture();
    context.fetch = async () => new Response('{}', {status: 500});
    await app.logout();
    assert.equal(app.accessToken, 'test-token');
    assert.equal(app.currentUser.user_id, 'sre_alice');
    assert.equal(app.notifications.length, 1);
    assert.equal(app.authBusy, false);
});

test('late initAuth failure cannot reopen the login overlay for a new identity', async () => {
    const {app, context} = appFixture();
    let reject;
    context.fetch = () => new Promise((resolve, fail) => {reject = fail;});
    let shown = false;
    app.showLoginOverlay = () => {shown = true;};
    const pending = app.initAuth();
    app.clearAuthState();
    app.currentUser = {user_id: 'dev_bob'};
    app.accessToken = 'bob-token';
    reject(new Error('old request failed'));
    await pending;
    assert.equal(shown, false);
    assert.equal(app.currentUser.user_id, 'dev_bob');
});

test('authFetch preserves Headers instances and adds the Bearer token', async () => {
    const {app, context} = appFixture();
    let received;
    context.fetch = async (url, options) => {received = options.headers; return new Response('{}');};
    await app.authFetch('/api/sessions', {headers: new Headers({'X-Test': 'preserved'})});
    assert.equal(received.get('X-Test'), 'preserved');
    assert.equal(received.get('Authorization'), 'Bearer test-token');
});

function domTreeNode(tag = 'div') {
    return {
        tagName: String(tag).toUpperCase(),
        className: '',
        children: [],
        textContent: '',
        appendChild(node) { this.children.push(node); },
        replaceChildren(...nodes) { this.children = [...nodes]; },
    };
}

function collectText(node) {
    return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ');
}

function hasInnerHtml(node) {
    if (Object.hasOwn(node, 'innerHTML')) return true;
    return (node.children || []).some(hasInnerHtml);
}

test('loadWebhookEvents renders events safely without innerHTML and escapes XSS payloads', async () => {
    const {app, context} = appFixture();
    context.document.createElement = tag => domTreeNode(tag);
    app.webhookEventsStatus = {dataset: {}, textContent: ''};
    app.webhookEventsList = domTreeNode('div');
    app.refreshWebhookEventsBtn = {disabled: false};
    context.fetch = async (url) => {
        assert.equal(url, '/api/webhooks/events');
        return new Response(JSON.stringify({
            code: 200,
            data: {
                events: [{
                    event_id: 'evt-1',
                    source: 'alertmanager',
                    session_id: 'webhook_<img src=x onerror=alert(1)>',
                    alert_name: '<script>alert(1)</script>HighErrorRate',
                    service_name: 'payment-<svg onload=alert(1)>',
                    severity: 'critical',
                    status: 'completed',
                    verdict_level: 'confirmed',
                    notify_status: 'sent',
                    created_at: '2026-11-28T10:00:00Z',
                    report_preview: '根因：<img src=x onerror=alert(1)>',
                    error_message: '<b>err</b>',
                }],
            },
        }));
    };
    await app.loadWebhookEvents();
    assert.equal(app.webhookEventsStatus.dataset.state, 'success');
    assert.match(app.webhookEventsStatus.textContent, /1 条/);
    assert.equal(app.webhookEventsList.children.length, 1);
    assert.equal(hasInnerHtml(app.webhookEventsList), false);
    const renderedText = collectText(app.webhookEventsList);
    assert.match(renderedText, /Alertmanager/);
    assert.match(renderedText, /已确认/);
    assert.match(renderedText, /已完成/);
    assert.match(renderedText, /<script>alert\(1\)<\/script>HighErrorRate/);
    assert.match(renderedText, /payment-<svg onload=alert\(1\)>/);
});

test('loadWebhookEvents handles empty list and drops stale response after identity switch', async () => {
    const {app, context} = appFixture();
    context.document.createElement = tag => domTreeNode(tag);
    app.webhookEventsStatus = {dataset: {}, textContent: ''};
    app.webhookEventsList = domTreeNode('div');
    app.refreshWebhookEventsBtn = {disabled: false};

    context.fetch = async () => new Response(JSON.stringify({code: 200, data: {events: []}}));
    await app.loadWebhookEvents();
    assert.match(collectText(app.webhookEventsList), /暂无 Webhook 自动排障记录/);

    let complete;
    context.fetch = () => new Promise(resolve => { complete = resolve; });
    const pending = app.loadWebhookEvents();
    app.clearAuthState();
    app.currentUser = {user_id: 'dev_bob'};
    app.accessToken = 'bob-token';
    complete(new Response(JSON.stringify({
        code: 200,
        data: {events: [{event_id: 'alice-secret', source: 'im', alert_name: 'Alice Private Alert'}]},
    })));
    await pending;
    assert.equal(app.webhookEventsList.children.length, 0);
    assert.equal(app.webhookEventsStatus.textContent, '尚未加载记录');
});


function activityNode(tag) {
    const node = domTreeNode(tag);
    node.dataset = {};
    node.addEventListener = () => {};
    node.appendChild = child => {
        child.parentNode = node;
        node.children.push(child);
    };
    node.append = (...children) => children.forEach(child => node.appendChild(child));
    node.before = sibling => {
        const parent = node.parentNode;
        sibling.parentNode = parent;
        parent.children.splice(parent.children.indexOf(node), 0, sibling);
    };
    node.classList = {contains: name => node.className.split(' ').includes(name)};
    Object.defineProperties(node, {
        lastElementChild: {get: () => node.children.at(-1)},
        childElementCount: {get: () => node.children.length},
    });
    node.querySelector = selector => {
        if (selector.includes('[open]')) return null;
        return node.children.find(child => child.classList.contains(selector.slice(1)))
            || node.children.map(child => child.querySelector(selector)).find(Boolean);
    };
    node.removeAttribute = () => {};
    return node;
}

test('Pi round headers group real tool calls and history replays nested, escaped previews', () => {
    const {app, context} = appFixture();
    context.document.createElement = activityNode;
    const accordion = activityNode('details');
    const steps = activityNode('div');
    steps.className = 'agent-thought-steps';
    accordion.append(steps);
    let heading;
    app.updateThoughtSummary = (_container, title, isDone) => {
        if (isDone) heading = title;
    };
    app.createThoughtContainer = () => accordion;
    const events = [
        {type: 'status', stage: 'pi_turn_start', turn_index: 1},
        {type: 'status', stage: 'assistant_progress', turn_index: 1, message: '<img src=x onerror=alert(1)>'},
        {type: 'tool_start', turn_index: 1, tool_call_id: 'a', current_step: 'mcp__monitor__list_active_alerts'},
        {type: 'step_complete', turn_index: 1, tool_call_id: 'a', current_step: 'mcp__monitor__list_active_alerts',
            args_preview: '{"service":"<svg onload=alert(1)>"}', result_preview: 'HTTP 503'},
        {type: 'status', stage: 'pi_turn_end', turn_index: 1},
        {type: 'status', stage: 'pi_turn_start', turn_index: 2},
        {type: 'step_complete', turn_index: 2, tool_call_id: 'b', current_step: 'mcp__cls__search_log',
            result_preview: '<script>alert(1)</script>', offloaded_artifact: 'artifacts/log'},
        {type: 'status', stage: 'pi_turn_end', turn_index: 2},
        {type: 'status', stage: 'pi_turn_start', turn_index: 3},
        {type: 'status', stage: 'pi_turn_end', turn_index: 3},
    ].map(data => ({type: 'aiops_progress', data}));

    app.renderExecutionTrace({}, events);
    assert.equal(heading, '执行过程（3 轮 · 2 次工具）');
    assert.equal(steps.children.length, 4);
    const [progress, first, second, final] = steps.children;
    assert.equal(progress.className, 'pi-assistant-progress');
    assert.equal(progress.textContent, '<img src=x onerror=alert(1)>');
    assert.ok([first, second, final].every(node => node.tagName === 'DETAILS'));
    assert.match(collectText(first.children[0]), /第1轮.*查看告警.*1 次工具/);
    assert.match(collectText(second.children[0]), /第2轮.*检索日志.*1 次工具/);
    const firstList = first.querySelector('.activity-tool-list');
    assert.equal(firstList.childElementCount, 1);
    assert.equal(firstList.children[0].tagName, 'DETAILS');
    assert.match(collectText(firstList), /调用参数.*<svg onload=alert\(1\)>.*返回预览.*HTTP 503/);
    assert.match(collectText(second), /artifacts\/log.*<script>alert\(1\)<\/script>/);
    assert.match(collectText(final), /第3轮.*整理回复.*本轮未调用工具/);
    assert.equal(hasInnerHtml(steps), false);
});


test('Pi report preview renders before done and the copy action uses the verified answer', async () => {
    const {app, context} = appFixture();
    const makeElement = tag => {
        const node = activityNode(tag);
        const attributes = new Map();
        node.setAttribute = (key, value) => attributes.set(key, value);
        node.getAttribute = key => attributes.get(key);
        node.listeners = {};
        node.addEventListener = (name, listener) => {node.listeners[name] = listener;};
        return node;
    };
    context.document.createElement = makeElement;
    context.document.createElementNS = (_ns, tag) => makeElement(tag);
    const message = makeElement('article');
    const wrapper = makeElement('div');
    wrapper.className = 'message-content-wrapper';
    const body = makeElement('div');
    body.className = 'message-content';
    wrapper.append(body);
    message.append(wrapper);
    wrapper.insertBefore = node => {
        wrapper.children.unshift(node);
        node.remove = () => wrapper.children.splice(wrapper.children.indexOf(node), 1);
    };
    app.addMessage = () => message;
    app.renderMarkdown = text => text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
    app.handleStreamComplete = (_message, text) => {body.innerHTML = app.renderMarkdown(text);};
    app.renderAIOpsVerdict = () => {};

    let controller;
    const stream = new ReadableStream({start(value) {controller = value;}});
    const copied = [];
    app.copyReply = async content => {copied.push(content);};
    let sawPreview;
    app.scrollToBottom = () => sawPreview();
    const displayed = new Promise(resolve => {sawPreview = resolve;});
    const writes = [];
    context.fetch = async (url, options) => {
        if (url === '/api/chat_stream') return new Response(stream, {headers: {'Content-Type': 'text/event-stream'}});
        const payload = JSON.parse(options.body);
        writes.push([url, payload]);
        return Response.json({data: payload});
    };
    const encoder = new TextEncoder();
    const send = event => controller.enqueue(encoder.encode('data: ' + JSON.stringify(event) + '\n\n'));
    const running = app.sendStreamMessage('aiops diagnose');
    send({type: 'report_preview', text: '故障摘要 <img src=x onerror=alert(1)>'});
    await displayed;
    assert.equal(wrapper.querySelector('.aiops-report-preview-label').textContent, '结论生成中 · 待最终核验');
    assert.match(body.innerHTML, /&lt;img/);
    assert.equal(wrapper.querySelector('.message-actions'), undefined);
    send({type: 'done', data: {answer: '已核验报告', message_id: 88}});
    controller.close();
    await running;

    assert.equal(body.innerHTML, '已核验报告');
    assert.equal(wrapper.querySelector('.aiops-report-preview-label'), undefined);
    const [copy, up, down] = wrapper.querySelector('.message-actions').children;
    await copy.listeners.click();
    assert.deepEqual(copied, ['已核验报告']);
    await down.listeners.click();
    assert.equal(down.getAttribute('aria-pressed'), 'true');
    await up.listeners.click();
    assert.equal(down.getAttribute('aria-pressed'), 'false');
    assert.equal(up.getAttribute('aria-pressed'), 'true');
    await up.listeners.click();
    assert.equal(up.getAttribute('aria-pressed'), 'false');
    assert.deepEqual(writes, ['down', 'up', null].map(rating =>
        ['/api/sessions/original/messages/88/feedback', {rating}]));
});

test('Pi activity collapses for the provisional answer and reopens if tools resume', () => {
    const {app} = appFixture();
    const timeline = {
        open: true, inspecting: false,
        querySelector() {return this.inspecting ? {} : null;},
        removeAttribute(name) {if (name === 'open') this.open = false;},
    };
    app.renderReportPreview = (_message, text) => Boolean(text);
    app.updatePiReportPreview({}, timeline, 'first draft');
    assert.equal(timeline.open, false);
    app.updatePiReportPreview({}, timeline, '');
    assert.equal(timeline.open, true);
    timeline.inspecting = true;
    app.updatePiReportPreview({}, timeline, 'new draft');
    assert.equal(timeline.open, true);
});
