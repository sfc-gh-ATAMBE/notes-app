/* Google Slides deck panel for presentation pages: the deck in Slides is the master copy.
 * Every edit sends the fingerprint of the slides it was made against; the server refuses
 * if the deck changed in Google Slides meanwhile.
 */
(function (root) {
  const icon = path => `<svg viewBox="0 0 24 24" aria-hidden="true">${path}</svg>`;
  const ICONS = { refresh: '<path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/>', trash: '<path d="M5 7h14M10 7V5h4v2M7 7l1 12h8l1-12"/>',
    plus: '<path d="M12 5v14M5 12h14"/>', open: '<path d="M14 5h5v5M19 5l-8 8M10 5H5v14h14v-5"/>', play: '<path d="M8 5l11 7-11 7z"/>' };

  function mount(host, pageId, api, esc, onLinked) {
    const base = `/api/note-pages/${encodeURIComponent(pageId)}/deck`;
    let deck = null, busy = false;
    const say = (text, error = false) => { const s = host.querySelector('.deck-status'); if (s) { s.textContent = text; s.classList.toggle('err', error); } };
    const run = async (label, action) => {
      if (busy) return; busy = true; say(label + '…');
      try { deck = await action(); render(); say(deck.linked ? 'Up to date with Google Slides' : ''); onLinked?.(!!deck.linked); }
      catch (error) { say(error.message, true); } finally { busy = false; }
    };
    const edit = operations => run('Saving to Google Slides', () => api(base + '/edit', { method: 'POST', body: { fingerprint: deck.fingerprint, operations } }));

    function render() {
      if (!deck?.linked) {
        host.innerHTML = `<div class="deck-empty"><p>This presentation lives in <strong>Google Slides</strong>. Create a Snowflake-styled deck from this outline (each heading becomes a slide), or link a deck you already have.</p>
          <div class="actions"><button class="primary" data-act="create">Create Google Slides deck</button><button data-act="link">Link existing deck</button></div><p class="deck-status muted" role="status"></p></div>`;
        return;
      }
      host.innerHTML = `<div class="deck-head"><strong>${esc(deck.title || 'Presentation')}</strong>
          <a class="icon-button" href="${esc(deck.url)}" target="_blank" rel="noopener noreferrer" aria-label="Open in Google Slides" title="Open in Google Slides">${icon(ICONS.open)}</a>
          <a class="icon-button" href="${esc(deck.url.replace(/\/edit$/, '/present'))}" target="_blank" rel="noopener noreferrer" aria-label="Present in Google Slides" title="Present">${icon(ICONS.play)}</a>
          <button class="icon-button" data-act="refresh" aria-label="Reload from Google Slides" title="Reload from Google Slides">${icon(ICONS.refresh)}</button>
          <button class="linkish" data-act="unlink">Unlink</button></div>
        <p class="deck-status muted" role="status"></p>
        <ol class="deck-slides">${deck.slides.map(slide => `<li class="deck-slide" data-id="${esc(slide.id)}">
          <div class="deck-thumb" data-thumb="${esc(slide.id)}"><span class="muted">Slide ${slide.index + 1}</span></div>
          <div class="deck-fields"><input class="deck-title" aria-label="Slide ${slide.index + 1} title" value="${esc(slide.title)}" ${slide.title_id ? '' : 'disabled'}>
            <textarea class="deck-body" rows="${Math.min(6, Math.max(2, slide.body.length))}" aria-label="Slide ${slide.index + 1} text, one bullet per line" ${slide.body_id ? '' : 'disabled'}>${esc(slide.body.join('\n'))}</textarea>
            ${slide.other_text.length ? `<p class="muted deck-other">Also on slide: ${esc(slide.other_text.join(' · ').slice(0, 200))}</p>` : ''}
            <div class="actions"><button class="primary" data-act="save" hidden>Save slide</button>
              <button class="icon-button" data-act="add" aria-label="Add slide after ${slide.index + 1}" title="Add slide after">${icon(ICONS.plus)}</button>
              <button class="icon-button danger" data-act="delete" aria-label="Delete slide ${slide.index + 1}" title="Delete slide">${icon(ICONS.trash)}</button></div></div></li>`).join('')}</ol>`;
      for (const thumb of host.querySelectorAll('[data-thumb]'))
        api(`${base}/thumbnail/${encodeURIComponent(thumb.dataset.thumb)}`).then(result => {
          if (!result.url || !thumb.isConnected) return;
          const img = document.createElement('img'); img.src = result.url; img.alt = ''; img.referrerPolicy = 'no-referrer'; thumb.replaceChildren(img);
        }).catch(() => {});
    }

    host.addEventListener('input', event => {
      const row = event.target.closest('.deck-slide'); if (row) row.querySelector('[data-act="save"]').hidden = false;
    });
    host.addEventListener('click', event => {
      const act = event.target.closest('[data-act]')?.dataset.act; if (!act) return;
      const row = event.target.closest('.deck-slide'), id = row?.dataset.id;
      if (act === 'create') run('Creating deck in Google Slides', () => api(base, { method: 'POST' }));
      else if (act === 'link') { const url = prompt('Paste the Google Slides link'); if (url) run('Linking deck', () => api(base + '/link', { method: 'POST', body: { url } })); }
      else if (act === 'unlink') { if (confirm('Unlink this deck? The deck stays in Google Slides; this page stops tracking it.')) run('Unlinking', () => api(base + '/link', { method: 'DELETE' })); }
      else if (act === 'refresh') run('Reloading from Google Slides', () => api(base));
      else if (act === 'save') edit([{ op: 'set_text', slide: id, title: row.querySelector('.deck-title').value,
        body: row.querySelector('.deck-body').value.split('\n').map(line => line.trim()).filter(Boolean) }]);
      else if (act === 'add') { const title = prompt('New slide title'); if (title) edit([{ op: 'add_slide', after: id, title, body: [] }]); }
      else if (act === 'delete') { if (confirm('Delete this slide from the Google Slides deck?')) edit([{ op: 'delete_slide', slide: id }]); }
    });
    run('Loading deck', () => api(base));
    return { reload: () => run('Reloading from Google Slides', () => api(base)) };
  }

  const exported = { mount };
  if (typeof module !== 'undefined' && module.exports) module.exports = exported;
  else root.MNDeck = exported;
})(typeof window !== 'undefined' ? window : globalThis);
