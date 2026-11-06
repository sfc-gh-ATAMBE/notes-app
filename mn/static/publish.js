// Step 7 explicit Google Docs publish UI. Text nodes only; never innerHTML with server data.
(function () {
  const DOC_URL = /^https:\/\/docs\.google\.com\/document\/d\/[A-Za-z0-9_-]{20,200}(\/[A-Za-z0-9_\/-]{0,40})?$/;
  function key() {
    const bytes = new Uint8Array(12); (globalThis.crypto || window.crypto).getRandomValues(bytes);
    return 'pub-' + Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  }
  function attach({ document: doc, button, panel, ref, finish, request }) {
    const el = (tag, text, cls) => { const node = doc.createElement(tag); if (text != null) node.textContent = String(text); if (cls) node.className = cls; return node; };
    const docLink = (url, label) => {
      if (typeof url !== 'string' || !DOC_URL.test(url)) return el('span', 'Document URL unavailable');
      const a = el('a', label || url); a.href = url; a.target = '_blank'; a.rel = 'noopener noreferrer'; return a;
    };
    let busy = false;
    const describe = job => {
      const row = el('div', null, 'publish-receipt'); row.dataset.state = job.state;
      row.append(el('span', `${job.state} - revision ${job.revision} - ${job.images_included ? 'images included' : job.text_only ? 'text only (images omitted)' : 'no images'} `));
      if (job.url && ['published', 'partial', 'reconciled'].includes(job.state)) row.append(docLink(job.url, 'Open Google Doc'));
      if (job.state === 'unknown') row.append(el('p', `Outcome unknown: ${(job.detail && job.detail.reason) || 'no confirmed response'}. It will not be retried. Search your Drive for "${job.marker}"; publishing again creates a new Doc.`, 'muted'));
      if (job.state === 'failed' || job.state === 'not_dispatched') row.append(el('p', (job.detail && job.detail.reason) || job.state, 'muted'));
      return row;
    };
    async function receipts() {
      const list = el('div', null, 'publish-receipts');
      try {
        const data = await request('/api/publish/receipts?ref=' + encodeURIComponent(ref));
        if (data.receipts.length) list.append(el('h4', 'Published copies'));
        for (const job of data.receipts) list.append(describe(job));
      } catch (error) { list.append(el('p', 'Could not load publish receipts.', 'muted')); }
      return list;
    }
    async function show(nodes) { panel.replaceChildren(...nodes, await receipts()); panel.hidden = false; }
    async function confirm(review, textOnly, idempotency) {
      const status = el('p', 'Publishing...'); panel.replaceChildren(status);
      try {
        const job = await request('/api/publish/confirm', { method: 'POST', body: { review_token: review.review_token, idempotency_key: idempotency, allow_text_only: textOnly } });
        await show([el('h4', 'Publish result'), describe(job)]);
      } catch (error) { await show([el('p', 'Publish failed: ' + (error.message || error), 'error')]); }
    }
    button.onclick = async () => {
      if (busy) return; busy = true; button.disabled = true;
      try {
        if (!await finish()) { await show([el('p', 'Save or resolve your draft before publishing.', 'error')]); return; }
        const review = await request('/api/publish/review', { method: 'POST', body: { ref } });
        const idempotency = key();  // one key per reviewed confirmation; double clicks reuse it
        const box = el('div', null, 'publish-review');
        box.append(el('h4', 'Review Google Docs publish'));
        const facts = el('ul');
        for (const line of [`Title: ${review.title}`, `Local revision: ${review.revision}`, `Destination: ${review.destination}`,
          `Google account: ${review.account || review.account_note}`, `Citations: ${review.citations}`,
          `Images: ${review.images ? (review.image_status === 'included' ? review.images + ' included' : review.images + ' blocked (image publishing not verified)') : 'none'}`,
          `Connector: ${review.capability.text_publishing}`]) facts.append(el('li', line));
        box.append(facts);
        const limits = el('ul', null, 'muted'); for (const item of review.limitations) limits.append(el('li', item)); box.append(limits);
        let textOnly = false;
        if (review.image_status === 'blocked') {
          box.append(el('p', 'This document contains images that cannot be published yet. Publishing is blocked unless you choose text-only.', 'error'));
          const label = el('label'); const check = doc.createElement('input'); check.type = 'checkbox'; check.id = 'publishTextOnly';
          check.onchange = () => { textOnly = check.checked; go.disabled = !textOnly; };
          label.append(check, doc.createTextNode(' Publish text only; the images will be omitted')); box.append(label);
        }
        const go = el('button', 'Confirm publish'); go.id = 'publishConfirm';
        go.disabled = review.image_status === 'blocked';
        let sent = false;
        go.onclick = () => { if (sent) return; sent = true; go.disabled = true; confirm(review, textOnly, idempotency); };
        const cancel = el('button', 'Cancel'); cancel.onclick = () => { panel.hidden = true; panel.replaceChildren(); };
        box.append(go, cancel);
        await show([box]);
      } catch (error) {
        await show([el('p', 'Cannot publish: ' + ((error && error.message) || error), 'error')]);
      } finally { busy = false; button.disabled = false; }
    };
    return { receipts };
  }
  window.MNPublish = { attach, DOC_URL };
})();
