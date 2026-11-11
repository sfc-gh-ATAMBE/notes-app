/* Focus-centred knowledge graph view: one focus node, neighbours grouped into category bubbles.
 * Pure layout helpers are exported for tests; mount() renders SVG into a host element.
 */
(function (root) {
  const CATEGORIES = [
    { key: 'resources', label: 'Resources', kinds: ['resource', 'page', 'document'], always: false, weight: 1.25 },
    { key: 'people', label: 'People', kinds: ['person'], always: true, weight: 1.25 },
    { key: 'meetings', label: 'Meetings', kinds: ['meeting'] },
    { key: 'todos', label: 'TODOs', kinds: ['todo'] },
    { key: 'workstreams', label: 'Workstreams', kinds: ['workstream'] },
    { key: 'clients', label: 'Customers', kinds: ['client'] },
    { key: 'concepts', label: 'Concepts', kinds: ['concept'] },
    { key: 'parts', label: 'Transcript & summary', kinds: ['transcript', 'summary'] },
    { key: 'other', label: 'Other', kinds: [] },
  ];
  const KIND_LABEL = { resource: 'Resource', page: 'Note', document: 'Document', person: 'Person', meeting: 'Meeting',
    todo: 'TODO', workstream: 'Workstream', client: 'Customer', concept: 'Concept', transcript: 'Transcript',
    summary: 'Summary', slack: 'Slack thread' };
  const W = 1000, CX = 500, INLINE_MAX = 3;

  function categoryOf(kind) {
    return CATEGORIES.find(category => category.kinds.includes(kind)) || CATEGORIES[CATEGORIES.length - 1];
  }

  /** Neighbours of focus, de-duplicated, with the relations linking them. */
  function neighbours(data, focus) {
    const nodes = new Map((data.nodes || []).map(node => [node.ref, node]));
    const found = new Map();
    for (const edge of data.edges || []) {
      if (edge.archived || edge.decision === 'rejected') continue;
      const other = edge.source_ref === focus ? edge.target_ref : edge.target_ref === focus ? edge.source_ref : null;
      if (!other || other === focus || !nodes.has(other)) continue;
      const entry = found.get(other) || { node: nodes.get(other), relations: new Set() };
      entry.relations.add(edge.relation);
      found.set(other, entry);
    }
    return [...found.values()].map(entry => ({ ...entry, relations: [...entry.relations] }));
  }

  function grouped(items) {
    const groups = new Map();
    for (const item of items) {
      const category = categoryOf(item.node.kind);
      if (!groups.has(category.key)) groups.set(category.key, { category, items: [] });
      groups.get(category.key).items.push(item);
    }
    for (const group of groups.values())
      group.items.sort((a, b) => (a.node.archived - b.node.archived) || String(a.node.title).localeCompare(String(b.node.title)));
    return CATEGORIES.filter(category => groups.has(category.key)).map(category => groups.get(category.key));
  }

  /** Positions for the collapsed view: bubbles or inline nodes around an ellipse. */
  function layoutOverview(groups) {
    const placed = [], H = 620, CY = H / 2, slots = groups.length || 1;
    groups.forEach((group, index) => {
      const angle = -Math.PI * 0.8 + (2 * Math.PI * index) / slots;
      const x = CX + 320 * Math.cos(angle), y = CY + 210 * Math.sin(angle);
      if (group.category.always || group.items.length > INLINE_MAX) {
        placed.push({ type: 'bubble', group, x, y, r: Math.min(70, 34 + 6 * Math.sqrt(group.items.length)) * (group.category.weight || 1) });
      } else {
        group.items.forEach((item, i) => {
          const spread = (i - (group.items.length - 1) / 2) * 0.22;
          placed.push({ type: 'node', item, group, x: CX + 330 * Math.cos(angle + spread), y: CY + 225 * Math.sin(angle + spread), r: 26 });
        });
      }
    });
    return { height: H, cy: CY, placed };
  }

  /** Expanded category: every item on concentric rings, full names shown. */
  function layoutExpanded(group) {
    const rings = [];
    let rest = group.items.length, ring = 0;
    while (rest > 0) { const size = Math.min(rest, 12 + ring * 8); rings.push(size); rest -= size; ring++; }
    const H = Math.max(620, 280 + rings.length * 190), CY = H / 2, placed = [];
    let offset = 0;
    rings.forEach((size, r) => {
      for (let i = 0; i < size; i++) {
        const angle = -Math.PI / 2 + (2 * Math.PI * i) / size + (r % 2 ? Math.PI / size : 0);
        placed.push({ type: 'node', item: group.items[offset + i], group,
          x: CX + (230 + r * 130) * 1.45 * Math.cos(angle) * 0.72, y: CY + (190 + r * 95) * Math.sin(angle), r: 20 });
      }
      offset += size;
    });
    return { height: H, cy: CY, placed };
  }

  const SVG = 'http://www.w3.org/2000/svg';
  function el(tag, attrs = {}, text) {
    const node = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text != null) node.textContent = text;
    return node;
  }
  function clip(text, n) { text = String(text || 'Untitled'); return text.length > n ? text.slice(0, n - 1) + '…' : text; }
  function words(value) { return String(value || '').replace(/_/g, ' '); }

  function mount(host, data, focus, options = {}) {
    const state = { focus, expanded: null, history: [] };
    const nodes = new Map((data.nodes || []).map(node => [node.ref, node]));
    const open = options.open || (node => node.href || node.navigation_url);

    function render() {
      const focusNode = nodes.get(state.focus);
      host.replaceChildren();
      host.classList.add('graph-view');
      if (!focusNode) { host.append(Object.assign(document.createElement('p'), { className: 'muted', textContent: 'Nothing to show for this item yet.' })); return; }
      const groups = grouped(neighbours(data, state.focus));
      const group = state.expanded && groups.find(g => g.category.key === state.expanded);
      if (!group) state.expanded = null;
      const layout = group ? layoutExpanded(group) : layoutOverview(groups);

      const bar = document.createElement('div'); bar.className = 'graph-view-bar';
      const back = document.createElement('button'); back.type = 'button'; back.textContent = '← Back';
      back.disabled = !state.history.length && !state.expanded;
      back.onclick = () => { if (state.expanded) state.expanded = null; else { const prev = state.history.pop(); state.focus = prev.focus; state.expanded = prev.expanded; } render(); };
      const crumb = document.createElement('span'); crumb.className = 'graph-view-crumb';
      crumb.textContent = [...state.history.slice(-3).map(h => clip(nodes.get(h.focus)?.title, 24)), clip(focusNode.title, 40)].join(' › ')
        + (group ? ' › ' + group.category.label : '');
      const link = document.createElement('a'); link.textContent = 'Open ' + (KIND_LABEL[focusNode.kind] || focusNode.kind).toLowerCase();
      link.href = open(focusNode) || '#'; link.className = 'graph-view-open';
      bar.append(back, crumb, link); host.append(bar);

      const svg = el('svg', { viewBox: `0 0 ${W} ${layout.height}`, class: 'graph-view-svg', role: 'img',
        'aria-label': `Connections of ${focusNode.title}` });
      const edges = el('g', { class: 'gv-edges' }), layer = el('g', { class: 'gv-nodes' });
      svg.append(edges, layer);
      const centre = { x: CX, y: layout.cy };

      for (const p of layout.placed) {
        const line = el('line', { x1: centre.x, y1: centre.y, x2: p.x, y2: p.y, class: 'gv-edge' + (p.type === 'bubble' ? ' gv-edge-bubble' : '') });
        edges.append(line);
        const g = el('g', { class: `gv-node gv-${p.type} gv-cat-${p.group.category.key}` + (p.item?.node.archived ? ' gv-archived' : ''),
          transform: `translate(${p.x.toFixed(1)},${p.y.toFixed(1)})`, tabindex: '0', role: 'button' });
        g.append(el('circle', { r: p.r.toFixed(1) }));
        if (p.type === 'bubble') {
          g.append(el('text', { class: 'gv-count', y: '-2' }, String(p.group.items.length)));
          g.append(el('text', { class: 'gv-bubble-label', y: '18' }, p.group.category.label));
          g.setAttribute('aria-label', `${p.group.category.label}: ${p.group.items.length}. Show all`);
          g.append(el('title', {}, `Show all ${p.group.items.length} ${p.group.category.label.toLowerCase()}`));
        } else {
          const node = p.item.node, below = p.y >= layout.cy;
          g.append(el('text', { class: 'gv-label', y: below ? p.r + 16 : -p.r - 8 }, clip(node.title, group ? 28 : 30)));
          g.append(el('title', {}, `${node.title} — ${KIND_LABEL[node.kind] || node.kind}${node.archived ? ' (archived)' : ''}; ${p.item.relations.map(words).join(', ')}`));
          g.setAttribute('aria-label', `${node.title} (${KIND_LABEL[node.kind] || node.kind}). Focus`);
        }
        const activate = () => {
          if (p.type === 'bubble') state.expanded = p.group.category.key;
          else { state.history.push({ focus: state.focus, expanded: state.expanded }); state.focus = p.item.node.ref; state.expanded = null; }
          render();
        };
        g.addEventListener('click', activate);
        g.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); activate(); } });
        const hover = on => { g.classList.toggle('gv-hover', on); line.classList.toggle('gv-hover', on); };
        g.addEventListener('mouseenter', () => hover(true)); g.addEventListener('mouseleave', () => hover(false));
        g.addEventListener('focus', () => hover(true)); g.addEventListener('blur', () => hover(false));
        layer.append(g);
      }
      const f = el('g', { class: `gv-node gv-focus gv-cat-${categoryOf(focusNode.kind).key}`, transform: `translate(${CX},${layout.cy})` });
      f.append(el('circle', { r: '48' }), el('text', { class: 'gv-focus-label', y: '4' }, clip(focusNode.title, 22)),
        el('text', { class: 'gv-focus-kind', y: '20' }, KIND_LABEL[focusNode.kind] || focusNode.kind), el('title', {}, focusNode.title));
      layer.append(f);
      if (!layout.placed.length) svg.append(el('text', { x: CX, y: layout.cy + 80, class: 'gv-empty' }, 'No connections yet'));
      host.append(svg);
      if (options.onFocus) options.onFocus(state.focus);
    }
    render();
    return { focus(ref) { if (ref !== state.focus) state.history.push({ focus: state.focus, expanded: state.expanded }); state.focus = ref; state.expanded = null; render(); },
             state };
  }

  const api = { mount, neighbours, grouped, layoutOverview, layoutExpanded, categoryOf, CATEGORIES };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.MNGraphView = api;
})(typeof window !== 'undefined' ? window : globalThis);
