// Settings page (#/settings): AI provider, integrations, identity, recording and advanced options.
// Values are rendered with textContent/value only; secrets are write-only (the API never returns them).
(function () {
  const PROVIDER_HELP = {
    snowflake: 'Uses your Snowflake connection (AI_COMPLETE). Sign in to Snowflake from Home.',
    ollama: 'Runs models on this Mac. Install Ollama, then e.g. `ollama pull qwen3:32b`.',
    custom: 'Any OpenAI-compatible endpoint (Azure, vLLM, LM Studio, a company gateway).',
  };

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key.startsWith('on')) node[key] = value;
      else if (value !== undefined && value !== null && value !== false) node.setAttribute(key, value === true ? '' : value);
    }
    node.append(...children.filter(Boolean));
    return node;
  }
  function field(label, input, help) {
    return el('label', { class: 'settings-field' }, el('span', { text: label }), input, help ? el('small', { class: 'muted', text: help }) : null);
  }
  function input(value, props = {}) { const node = el('input', { type: 'text', ...props }); node.value = value ?? ''; return node; }
  function check(value) { const node = el('input', { type: 'checkbox' }); node.checked = !!value; return node; }
  function select(options, value) {
    const node = el('select');
    for (const [id, label] of options) node.append(el('option', { value: id, text: label }));
    node.value = value ?? '';
    return node;
  }
  function list(value) { return (value || []).join(', '); }
  function parseList(text) { return text.split(',').map(s => s.trim()).filter(Boolean); }
  function status(node, text, ok) { node.textContent = text; node.className = 'muted settings-status' + (ok === false ? ' error' : ''); }

  async function call(path, opts) {
    const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts, body: opts?.body ? JSON.stringify(opts.body) : undefined });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      const detail = Array.isArray(data.detail) ? data.detail.map(d => `${(d.loc || []).slice(-1)[0]}: ${d.msg}`).join('; ') : data.detail;
      throw new Error(detail || r.statusText);
    }
    return data;
  }

  function section(title, intro, ...body) {
    return el('section', { class: 'card settings-section' }, el('h2', { text: title }), intro ? el('p', { class: 'muted', text: intro }) : null, ...body);
  }
  function saveRow(onSave) {
    const note = el('span', { class: 'muted settings-status', role: 'status', 'aria-live': 'polite' });
    const button = el('button', { class: 'primary', text: 'Save' });
    button.onclick = async () => {
      button.disabled = true; status(note, 'Saving...');
      try { await onSave(); status(note, 'Saved.'); } catch (error) { status(note, error.message, false); } finally { button.disabled = false; }
    };
    return el('div', { class: 'row settings-actions' }, button, note);
  }

  function aiSection(data, refresh) {
    const v = data.values, providers = data.ai.providers;
    const byId = Object.fromEntries(providers.map(p => [p.id, p]));
    const providerSel = select(providers.map(p => [p.id, p.label]), v.llm_provider);
    const modelList = el('datalist', { id: 'settingsModels' });
    const model = input(v.llm_model, { list: 'settingsModels', placeholder: 'Model ID', autocomplete: 'off' });
    const baseUrl = input(v.llm_base_url, { placeholder: 'Default for this provider' });
    const key = input('', { type: 'password', autocomplete: 'off' });
    const keyNote = el('small', { class: 'muted' });
    const help = el('p', { class: 'muted' });
    const testNote = el('span', { class: 'muted settings-status', role: 'status', 'aria-live': 'polite' });
    const fillModels = (ids) => { modelList.replaceChildren(...ids.map(id => el('option', { value: id }))); };
    const saveKey = el('button', { text: 'Save key' }), removeKey = el('button', { text: 'Remove key' });
    const keyField = field('API key', el('div', { class: 'row' }, key, saveKey, removeKey));
    const baseField = field('Base URL', baseUrl, 'Leave empty for the provider default. Local servers may use http://127.0.0.1.');
    const showProvider = () => {
      const p = byId[providerSel.value];
      fillModels(p.suggested_models);
      const usesKey = p.needs_key || providerSel.value === 'custom';
      keyField.hidden = !usesKey; keyNote.hidden = !usesKey;
      baseField.hidden = providerSel.value === 'snowflake';
      removeKey.hidden = !p.has_key;
      key.placeholder = p.has_key ? 'Saved in Keychain (type to replace)' : p.needs_key ? 'API key' : 'Not needed';
      keyNote.textContent = p.needs_key ? (p.has_key ? 'Key stored in your macOS Keychain.' : 'No key yet. It is stored in your macOS Keychain, never in a file.') : '';
      baseUrl.placeholder = p.default_base_url || (providerSel.value === 'custom' ? 'https://your-gateway/v1 (required)' : 'Not used');
      help.textContent = [PROVIDER_HELP[providerSel.value], p.supports_tools ? '' : 'No function calling here: tasks use a JSON tool protocol.',
        p.supports_embeddings ? '' : 'No embeddings: choose another provider for semantic search below, or search stays keyword-only.'].filter(Boolean).join(' ');
    };
    providerSel.onchange = () => { model.value = byId[providerSel.value].suggested_models[0] || ''; baseUrl.value = ''; showProvider(); };
    showProvider();

    const refreshModels = el('button', { text: 'Refresh models' });
    refreshModels.onclick = async () => {
      status(testNote, 'Listing models...');
      try {
        const result = await call(`/api/settings/ai-models?provider=${encodeURIComponent(providerSel.value)}&base_url=${encodeURIComponent(baseUrl.value.trim())}`);
        fillModels(result.models.length ? result.models : byId[providerSel.value].suggested_models);
        status(testNote, result.error ? `Could not list models: ${result.error}` : `${result.models.length} models available.`, !result.error);
      } catch (error) { status(testNote, error.message, false); }
    };
    saveKey.onclick = async () => {
      try { await call('/api/settings/ai-key', { method: 'PUT', body: { provider: providerSel.value, key: key.value } }); key.value = ''; await refresh(); }
      catch (error) { status(testNote, error.message, false); }
    };
    removeKey.onclick = async () => {
      if (!confirm('Remove the stored API key for this provider?')) return;
      try { await call('/api/settings/ai-key', { method: 'PUT', body: { provider: providerSel.value, key: '' } }); await refresh(); }
      catch (error) { status(testNote, error.message, false); }
    };
    const test = el('button', { text: 'Test connection' });
    test.onclick = async () => {
      test.disabled = true; status(testNote, 'Testing...');
      try {
        if (key.value) { await call('/api/settings/ai-key', { method: 'PUT', body: { provider: providerSel.value, key: key.value } }); key.value = ''; }
        const r = await call('/api/settings/ai-test', { method: 'POST', body: { provider: providerSel.value, model: model.value.trim(), base_url: baseUrl.value.trim() } });
        status(testNote, r.ok ? `Works (${r.latency_ms} ms${r.tools === true ? ', tool calls supported' : r.tools === false ? ', no tool calls' : ''}).` : (r.error || `Unexpected reply: ${r.reply}`), !!r.ok);
      } catch (error) { status(testNote, error.message, false); } finally { test.disabled = false; }
    };

    const providerOptions = [['', 'Same as default'], ...providers.map(p => [p.id, p.label])];
    const overrides = el('div', { class: 'settings-grid' });
    const featureInputs = {};
    for (const [feature, label] of Object.entries(data.ai.features)) {
      const current = v.llm_features?.[feature] || {};
      const fp = select(providerOptions, current.provider || ''), fm = input(current.model, { placeholder: 'Default model', list: 'settingsModels' });
      featureInputs[feature] = [fp, fm];
      overrides.append(el('span', { text: label }), fp, fm);
    }
    const embedSel = select([['', 'Same as AI provider (if it has embeddings)'], ['none', 'Off (keyword search only)'],
      ...providers.filter(p => p.supports_embeddings).map(p => [p.id, p.label])], v.embed_provider || '');
    const embedModel = input(v.embed_model, { placeholder: 'Provider default' });
    const backend = select([['native', 'Built in (uses the AI provider above)'], ['cortex_acp', 'Cortex Code CLI (ACP)']], v.task_backend || 'native');

    return section('AI provider', `Every AI feature (summaries, chat, prep, knowledge graph, TODOs, tasks) uses this model. Now: ${data.ai.describe}.`,
      field('Provider', providerSel), help,
      field('Model', el('div', { class: 'row' }, model, refreshModels), 'Pick a suggestion or type any model ID your provider offers.'), modelList,
      keyField, keyNote, baseField,
      el('div', { class: 'row' }, test, testNote),
      el('details', {}, el('summary', { text: 'Use a different model for some features' }), overrides),
      field('Semantic search embeddings', el('div', { class: 'row' }, embedSel, embedModel), `Current vector space: ${data.ai.embeddings}. Changing it re-embeds your notes in the background.`),
      field('Task execution engine', backend),
      saveRow(async () => {
        const llm_features = {};
        for (const [feature, [fp, fm]] of Object.entries(featureInputs)) if (fp.value || fm.value.trim()) llm_features[feature] = { provider: fp.value, model: fm.value.trim() };
        await call('/api/settings', { method: 'PUT', body: { values: { llm_provider: providerSel.value, llm_model: model.value.trim(), llm_base_url: baseUrl.value.trim(),
          llm_features, embed_provider: embedSel.value, embed_model: embedModel.value.trim(), task_backend: backend.value } } });
        if (key.value) { await call('/api/settings/ai-key', { method: 'PUT', body: { provider: providerSel.value, key: key.value } }); key.value = ''; }
        await refresh();
      }));
  }

  const TYPE_LABELS = { google: 'Google (native)', ics: 'Calendar feed (ICS link)', nova: 'Nova (Snowflake internal)', mcp: 'MCP server', none: 'Off' };

  function integrationsSection(data, refresh) {
    const ints = data.integrations;
    const clientId = input('', { placeholder: ints.google_client ? 'Saved (type to replace)' : '123-abc.apps.googleusercontent.com' });
    const clientSecret = input('', { type: 'password', placeholder: 'Client secret (from the same OAuth client)', autocomplete: 'off' });
    const clientNote = el('span', { class: 'muted settings-status' });
    const saveClient = el('button', { text: 'Save Google client' });
    saveClient.onclick = async () => {
      try { await call('/api/settings/google-client', { method: 'PUT', body: { client_id: clientId.value.trim(), client_secret: clientSecret.value.trim() } }); await refresh(); }
      catch (error) { status(clientNote, error.message, false); }
    };
    const cards = Object.entries(ints).filter(([, value]) => value && value.label).map(([service, info]) => {
      const type = select(info.types.filter(t => t !== 'nova' || ints.nova_available || info.type === 'nova').map(t => [t, TYPE_LABELS[t]]), info.type);
      const url = input(info.url, { placeholder: 'https://.../mcp' });
      const mcpClient = input(info.client_id, { placeholder: 'OAuth client ID (if the server has no self-registration)' });
      const mcpSecret = input('', { type: 'password', placeholder: 'Client secret (optional, stored in Keychain)', autocomplete: 'off' });
      const ics = input('', { placeholder: data.secrets.ics_url ? 'Saved (paste a new address to replace)' : 'https://calendar.google.com/calendar/ical/.../basic.ics' });
      const mcpBox = el('div', {}, field('Server URL', url), field('OAuth client ID', mcpClient), field('Client secret', mcpSecret));
      const icsBox = el('div', {}, field('Secret calendar address', ics, 'Google Calendar: Settings > your calendar > "Secret address in iCal format". Outlook: Publish calendar > ICS.'));
      const note = el('span', { class: 'muted settings-status', role: 'status', 'aria-live': 'polite' });
      const show = () => { mcpBox.hidden = type.value !== 'mcp'; icsBox.hidden = type.value !== 'ics'; };
      type.onchange = show; show();
      const save = el('button', { class: 'primary', text: 'Save' });
      save.onclick = async () => {
        try {
          await call(`/api/settings/integrations/${service}`, { method: 'PUT', body: { type: type.value, url: url.value.trim(), client_id: mcpClient.value.trim(),
            ...(mcpSecret.value ? { client_secret: mcpSecret.value } : {}) } });
          if (type.value === 'ics' && ics.value.trim()) await call('/api/settings', { method: 'PUT', body: { values: { ics_url: ics.value.trim() } } });
          await refresh();
        } catch (error) { status(note, error.message, false); }
      };
      const connect = el('button', { text: info.connected ? 'Reconnect' : 'Connect' });
      connect.hidden = !['google', 'mcp', 'nova'].includes(info.type);
      connect.onclick = async () => {
        try {
          const r = await call(`/api/settings/integrations/${service}/connect`, { method: 'POST' });
          status(note, r.status === 'busy' ? 'Another sign-in is in progress.' : 'Finish signing in in your browser, then come back.', true);
          setTimeout(refresh, 4000);
        } catch (error) { status(note, error.message, false); }
      };
      const disconnect = el('button', { text: 'Disconnect' });
      disconnect.hidden = !info.connected || info.type === 'ics';
      disconnect.onclick = async () => {
        if (!confirm(`Disconnect ${info.label}? Stored sign-in tokens are removed from your Keychain.`)) return;
        try { await call(`/api/settings/integrations/${service}/disconnect`, { method: 'POST' }); await refresh(); } catch (error) { status(note, error.message, false); }
      };
      const state = info.state === 'signing_in' ? 'Signing in...' : info.state === 'error' ? 'Sign-in failed' : info.connected ? 'Connected' : 'Not connected';
      return el('div', { class: 'settings-integration' },
        el('div', { class: 'row' }, el('strong', { text: info.label }), el('span', { class: 'muted', text: `${TYPE_LABELS[info.type]} - ${state}` })),
        el('small', { class: 'muted', text: info.help }),
        field('Source', type), mcpBox, icsBox, el('div', { class: 'row' }, save, connect, disconnect, note));
    });
    return section('Integrations', 'Connect your own accounts. Meeting audio is always captured and transcribed on this Mac; none of these are required to record.',
      el('details', { open: !ints.google_client || undefined },
        el('summary', { text: 'Google OAuth client (for native Calendar, Drive and Gmail)' }),
        el('p', { class: 'muted', text: 'Create one in Google Cloud Console > APIs & Services > Credentials > Create OAuth client ID > Desktop app, and enable the Calendar, Drive, Docs, Sheets, Slides and Gmail APIs. See the README.' }),
        el('div', { class: 'row' }, clientId, clientSecret, saveClient, clientNote)),
      ...cards);
  }

  function identitySection(data, refresh) {
    const v = data.values;
    const names = input(list(v.my_names)), email = input(v.my_email, { type: 'email' }), label = input(v.my_label);
    const office = input(v.office_location), streams = input(list(v.workstreams));
    return section('You', 'Used to recognize you in transcripts, assign TODOs and sign documents.',
      field('Names you go by', names, 'Comma-separated, e.g. "Alex, Alex Rivera".'), field('Work email', email), field('Short label', label),
      field('Office location', office, 'Optional. With an employee directory configured, detects in-room meetings.'),
      field('Starter workstreams', streams, 'Created for a new workspace only. Comma-separated.'),
      saveRow(async () => { await call('/api/settings', { method: 'PUT', body: { values: { my_names: parseList(names.value), my_email: email.value.trim(),
        my_label: label.value.trim(), office_location: office.value.trim(), workstreams: parseList(streams.value) } } }); await refresh(); }));
  }

  function recordingSection(data, refresh) {
    const v = data.values;
    const whisper = input(v.whisper_model), lang = input(v.whisper_language), live = check(v.live_transcription !== false);
    const remind = input(v.remind_minutes_before, { type: 'number', min: 0, max: 60 }), keep = input(v.audio_retention_days, { type: 'number', min: 0, max: 365 });
    const stop = check(v.stop_when_call_ends);
    return section('Recording and transcription', 'Transcription runs locally with Whisper (MLX) on this Mac.',
      field('Whisper model', whisper), field('Language', lang, 'Forced language code, e.g. en. Auto-detect tends to hallucinate on silence.'),
      field('Live transcription while recording', live), field('Remind me before meetings (minutes)', remind),
      field('Keep raw audio (days)', keep), field('Stop when the call ends', stop),
      saveRow(async () => { await call('/api/settings', { method: 'PUT', body: { values: { whisper_model: whisper.value.trim(), whisper_language: lang.value.trim(),
        live_transcription: live.checked, remind_minutes_before: +remind.value, audio_retention_days: +keep.value, stop_when_call_ends: stop.checked } } }); await refresh(); }));
  }

  function advancedSection(data, refresh) {
    const v = data.values;
    const keys = [['snowflake_connection', 'Snowflake connection name', 'From ~/.snowflake/connections.toml'], ['snowflake_role', 'Snowflake role', 'Empty = connection default'],
      ['snowflake_warehouse', 'Snowflake warehouse', 'Empty = connection default'], ['zoom_role', 'Zoom transcript role'],
      ['zoom_transcript_view', 'Zoom transcript view', 'Optional DB.SCHEMA.VIEW; not needed to record'], ['zoom_summary_view', 'Zoom summary view'],
      ['employee_directory_table', 'Employee directory table'], ['nova_base_url', 'Nova gateway URL', 'Snowflake-internal; leave empty otherwise'],
      ['cortex_binary', 'Cortex Code CLI path', 'For the Cortex Code task engine; empty = `cortex` on PATH'], ['cortex_connection', 'Cortex Code connection']];
    const inputs = Object.fromEntries(keys.map(([k]) => [k, input(v[k])]));
    return el('details', { class: 'card settings-section' }, el('summary', { text: 'Advanced: Snowflake and organization-specific sources' }),
      ...keys.map(([k, label, help]) => field(label, inputs[k], help)),
      saveRow(async () => { await call('/api/settings', { method: 'PUT', body: { values: Object.fromEntries(keys.map(([k]) => [k, inputs[k].value.trim()])) } }); await refresh(); }));
  }

  async function settingsPage(view) {
    const host = el('div', { class: 'settings-page' }, el('h2', { text: 'Settings' }), el('p', { class: 'muted', text: 'Loading...' }));
    view.replaceChildren(host);
    const refresh = async () => {
      const open = [...host.querySelectorAll('details')].map(d => d.open);
      const data = await call('/api/settings');
      if (!host.isConnected) return;
      host.replaceChildren(el('h2', { text: 'Settings' }), aiSection(data, refresh), integrationsSection(data, refresh),
        identitySection(data, refresh), recordingSection(data, refresh), advancedSection(data, refresh));
      host.querySelectorAll('details').forEach((d, i) => { if (open[i]) d.open = true; });
    };
    await refresh();
  }

  window.MNSettings = { settingsPage };
})();
