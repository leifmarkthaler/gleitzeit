// One agent, opened (the run page's Agents tab, the Agents page): what it was
// asked (prompt or conversation, system, tools offered), the tool calls it made,
// its answer - in the result view (text / tree, copy, open) - stderr, error.
// The data: GET /workflows/{id}/agents or /tasks/{id}/agent (core/agents.py).

const whereOf = scope => (scope || []).map(s => s.kind === 'map' ? `item ${s.item_index} of ${s.task}`
                                                                : `round ${s.iteration} of ${s.task}`).join(', ');
const tokenText = t => t ? [t.in != null ? `${t.in} in` : '', t.out != null ? `${t.out} out` : ''].filter(Boolean).join(' / ') : '';
const callText = c => `${c.name}(${typeof c.arguments === 'string' ? c.arguments
    : Object.entries(c.arguments || {}).map(([k, v]) => `${k}: ${typeof v === 'string' ? v : JSON.stringify(v)}`).join(', ')})`;

function textBlock(label, cut, cls = '') {
    if (!cut || !cut.text) return '';
    return `<div class="ag-block"><div class="ag-label">${esc(label)}${cut.cut ? ` <span class="rd-muted">(the first ${cut.text.length.toLocaleString()} of ${cut.size.toLocaleString()} characters - the whole on the task page)</span>` : ''}</div>
            <pre class="code-block scroll-block ${cls}">${esc(cut.text)}</pre></div>`;
}

function agentDetailHtml(a) {
    let body = '';
    if (a.added) body += `<p class="rd-muted">Added while the run ran - by ${esc(a.added.author || '?')} (version ${esc(a.added.version)}).</p>`;
    if (a.system) body += textBlock('System', a.system);
    if (a.messages) body += `<div class="ag-block"><div class="ag-label">Conversation</div>` + a.messages.map(m =>
        `<div class="ag-msg"><span class="ag-role">${esc(m.role)}</span><pre class="code-block scroll-block">${esc((m.content || {}).text || '')}</pre></div>`).join('') + '</div>';
    if (a.prompt) body += textBlock('Prompt', a.prompt);
    if ((a.tools_offered || []).length) body += `<p class="rd-muted">Tools offered: ${a.tools_offered.map(t => `<code>${esc(t)}</code>`).join(', ')}</p>`;
    if ((a.tool_calls || []).length) body += `<div class="ag-block"><div class="ag-label">Tool calls</div>${a.tool_calls.map(c => `<div><code>${esc(callText(c))}</code></div>`).join('')}</div>`;
    if (a.answer && a.answer.text) body += '<div class="ag-block"><div class="ag-answer-box"></div></div>';   // "Answer": in its header strip
    if (a.stderr && a.stderr.text) body += textBlock('stderr', a.stderr);
    if (a.error) body += `<div class="ag-block"><div class="ag-label">Error</div><pre class="code-block error">${esc(a.error)}</pre></div>`;
    return body || '<p class="rd-muted">Nothing recorded yet.</p>';
}

// the answer in the result box - after agentDetailHtml is in the page
function fillAgentAnswer(container, a) {
    const box = container.querySelector('.ag-answer-box');
    if (!box) return;
    const text = a.answer.text, data = jsonOf(text);
    if (data !== undefined) codeView(box, JSON.stringify(data, null, 2));
    else box.innerHTML = `<pre class="code-block success scroll-block">${esc(text)}</pre>`;
    const exit = a.exit_code !== undefined && a.exit_code !== null ? ` · exit code ${esc(a.exit_code)}` : '';
    collapsible(box, {label: `<strong>Answer</strong>${exit}`, copy: text, tree: data, link: `/tasks/${encodeURIComponent(a.task_id)}/result/view`});
}
