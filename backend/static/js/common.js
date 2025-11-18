/* ===== Modal + bulk upload + small utilities ===== */
const modal = document.getElementById('modal');
const btnBulk = document.getElementById('btnBulk');
const modalClose = document.getElementById('modalClose');
const bulkForm = document.getElementById('bulkForm');
const resBox = document.getElementById('bulkResult');
const fileInput = bulkForm ? bulkForm.querySelector('input[type="file"]') : null;

function openModal() {
  if (!modal) return;
  modal.classList.remove('hidden');
  if (bulkForm) bulkForm.reset();
  if (resBox) { resBox.innerHTML = ''; }
  setTimeout(() => {
    const first = bulkForm?.querySelector('input,button,select,textarea');
    first && first.focus();
  }, 0);
}
function closeModal() {
  if (modal) modal.classList.add('hidden');
}
btnBulk && btnBulk.addEventListener('click', openModal);
modalClose && modalClose.addEventListener('click', closeModal);
modal && modal.addEventListener('click', (e) => { if (e.target === modal) closeModal(); });
window.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });

if (bulkForm) {
  bulkForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!fileInput?.files?.length) {
      resBox.innerHTML = `<div class="alert error">Please choose a .zip file.</div>`;
      return;
    }
    const f = fileInput.files[0];
    if (!/\.zip$/i.test(f.name)) {
      resBox.innerHTML = `<div class="alert error">Upload a .zip that contains Excel + images.</div>`;
      return;
    }
    const submitBtn = bulkForm.querySelector('button[type="submit"]');
    submitBtn?.setAttribute('disabled', 'disabled');
    submitBtn?.classList.add('disabled');
    resBox.innerHTML = 'Uploading…';
    try {
      const fd = new FormData(bulkForm);
      const r = await fetch('/api/bulk_upload', { method: 'POST', body: fd });
      const js = await r.json().catch(() => ({ ok: false, error: 'Invalid server response' }));

      if (!js.ok) {
        resBox.innerHTML = `<div class="alert error">${js.error || 'Upload failed'}</div>`;
      } else {
        const proc = js.processed || [];
        const errs = js.errors || [];
        let html = `<p><b>Processed:</b> ${proc.length} &nbsp; <b>Errors:</b> ${errs.length}</p>`;
        if (errs.length) {
          html += `<div class="section-title">Errors</div><ul style="margin:6px 0 0 18px">` +
            errs.map(e => `<li>${(e.name || e.contact || 'Row')}: ${e.error}</li>`).join('') + `</ul>`;
        }
        resBox.innerHTML = html;
        if (window.loadPeople) window.loadPeople();
        if (window.loadVerifications) window.loadVerifications();
      }
    } catch (err) {
      resBox.innerHTML = `<div class="alert error">Network error</div>`;
    } finally {
      submitBtn?.removeAttribute('disabled');
      submitBtn?.classList.remove('disabled');
    }
  });
}

/* Sort indicators helper (used by users.js) */
window.setSortIndicator = function (tableId, key, dir) {
  const table = document.getElementById(tableId);
  if (!table) return;
  table.querySelectorAll('th[data-sort]').forEach(th => {
    th.classList.remove('sort-asc', 'sort-desc');
    if (th.getAttribute('data-sort') === key) {
      th.classList.add(dir === 'desc' ? 'sort-desc' : 'sort-asc');
    }
  });
};
/* End of common.js */