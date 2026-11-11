/* Presentation view for Documents flagged as presentations: landscape 16:9 slides.
 * A new slide starts at every top-level heading; content before the first heading is
 * the title slide. Rendering reuses the sanitized rich-document renderer (no raw HTML).
 */
(function (root) {
  function split(body) {
    const slides = [];
    let current = null;
    for (const node of (body && body.content) || []) {
      if (node.type === 'heading' || !current) {
        current = { type: 'doc', content: [] };
        slides.push(current);
      }
      current.content.push(node);
    }
    const hasText = node => (node.content || []).some(child => child.type === 'text' ? child.text.trim() : child.type !== 'hardBreak');
    return slides.filter(slide => slide.content.some(node => node.type !== 'paragraph' || hasText(node)));
  }

  function open(body, title, render) {
    const slides = split(body);
    const previous = document.activeElement;
    const overlay = document.createElement('div');
    overlay.className = 'slides-overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', 'Presentation: ' + title);
    overlay.innerHTML = `<div class="slides-bar"><span class="slides-title"></span><span class="slides-count" aria-live="polite"></span>
      <button type="button" class="icon-button" data-act="prev" aria-label="Previous slide" title="Previous slide (←)"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg></button>
      <button type="button" class="icon-button" data-act="next" aria-label="Next slide" title="Next slide (→)"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg></button>
      <button type="button" class="icon-button" data-act="close" aria-label="Close presentation" title="Close (Esc)"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
      <div class="slides-stage"><div class="slide-frame"></div></div>`;
    overlay.querySelector('.slides-title').textContent = title;
    const frame = overlay.querySelector('.slide-frame'), count = overlay.querySelector('.slides-count');
    let index = 0;
    const show = next => {
      index = Math.max(0, Math.min(slides.length - 1, next));
      frame.replaceChildren();
      if (!slides.length) frame.textContent = 'Add a heading to start the first slide.';
      else frame.append(render(slides[index]));
      frame.classList.toggle('slide-title-page', index === 0);
      count.textContent = slides.length ? `${index + 1} / ${slides.length}` : '0 / 0';
      overlay.querySelector('[data-act="prev"]').disabled = index === 0;
      overlay.querySelector('[data-act="next"]').disabled = index >= slides.length - 1;
    };
    const close = () => { document.removeEventListener('keydown', keys, true); overlay.remove(); previous?.focus?.(); };
    const keys = event => {
      if (event.key === 'Escape') { event.preventDefault(); close(); }
      else if (['ArrowRight', 'PageDown', ' '].includes(event.key)) { event.preventDefault(); show(index + 1); }
      else if (['ArrowLeft', 'PageUp'].includes(event.key)) { event.preventDefault(); show(index - 1); }
    };
    overlay.addEventListener('click', event => {
      const act = event.target.closest('[data-act]')?.dataset.act;
      if (act === 'prev') show(index - 1); else if (act === 'next') show(index + 1); else if (act === 'close') close();
      else if (event.target.closest('.slide-frame')) show(index + 1);
    });
    document.addEventListener('keydown', keys, true);
    document.body.append(overlay);
    show(0);
    overlay.querySelector('[data-act="close"]').focus();
    return { show, close, slides };
  }

  const api = { split, open };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.MNSlides = api;
})(typeof window !== 'undefined' ? window : globalThis);
