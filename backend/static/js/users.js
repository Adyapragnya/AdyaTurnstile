// Admin Users table (superadmin)
(() => {
  const userModalEl = document.getElementById('userModal');
  const userModalClose = document.getElementById('modalClose');
  const newUserBtn = document.getElementById('newUserBtn');
  const userForm = document.getElementById('userForm');
  const modalErrorBox = document.getElementById('modalError');

  const tableEl = document.getElementById('usersTable');
  const tableBody = tableEl ? tableEl.querySelector('tbody') : null;

  const refreshBtn = document.getElementById('refreshBtn');
  const searchBox = document.getElementById('searchBox');
  const exportXlsxBtn = document.getElementById('exportXlsx');
  const exportPdfBtn = document.getElementById('exportPdf');
  const pageSizeSel = document.getElementById('pageSize');
  const prevBtn = document.getElementById('prevPage');
  const nextBtn = document.getElementById('nextPage');
  const pageLabel = document.getElementById('pageLabel');
  const tableInfo = document.getElementById('tableInfo');

  if (!tableBody) return;

  // Toasts
  const Toast = Swal.mixin({
    toast: true, position: 'top-end', showConfirmButton: false,
    timer: 2600, timerProgressBar: true,
    didOpen: (t) => { t.onmouseenter = Swal.stopTimer; t.onmouseleave = Swal.resumeTimer; }
  });
  const toast = (icon, title) => Toast.fire({ icon, title });

  async function twoStepConfirm({ title, html, confirmText = 'Continue', verifyText = 'CONFIRM' }) {
    const s1 = await Swal.fire({
      icon: 'warning', title, html,
      showCancelButton: true, confirmButtonText: confirmText, cancelButtonText: 'Cancel', reverseButtons: true
    });
    if (!s1.isConfirmed) return false;
    const s2 = await Swal.fire({
      icon: 'question', title: 'Confirm again', input: 'text',
      inputLabel: `Type ${verifyText} to proceed`, inputPlaceholder: verifyText,
      showCancelButton: true, confirmButtonText: 'Do it', cancelButtonText: 'Back',
      inputValidator: (v) => v === verifyText ? undefined : `You must type ${verifyText}`
    });
    return s2.isConfirmed;
  }

  // state
  let allRows = [];
  let page = 1;
  let pageSize = parseInt(pageSizeSel.value, 10);
  let sortKey = 'username';
  let sortDir = 'asc';
  let serverQuery = '';

  const fmtDate = (s) => (s ? s.slice(0, 10) : '');
  const listModules = (mods) => (Array.isArray(mods) ? mods.join(', ') : '');

  function showUserModal(editing = false, data = null) {
    document.getElementById('modalTitle').textContent = editing ? 'Edit User' : 'New User';
    modalErrorBox.style.display = 'none'; modalErrorBox.textContent = '';
    userForm.reset(); userForm._id.value = '';
    userForm.password.required = !editing; userForm.confirm.required = !editing;

    if (editing && data) {
      userForm._id.value = data._id;
      userForm.username.value = data.username || '';
      userForm.email.value = data.email || '';
      userForm.contact.value = data.contact || '';
      userForm.role.value = data.role || 'user';
      // modules
      const sel = userForm.modules;
      const curr = new Set((data.modules || []).map(String));
      Array.from(sel.options).forEach(opt => { opt.selected = curr.has(opt.value); });
      userForm.sub_start.value = fmtDate(data.subscription_start);
      userForm.sub_end.value = fmtDate(data.subscription_end);
      userForm.active.checked = !!data.active;
      userForm.locked.checked = !!data.locked;
      userForm.bulk_enabled.checked = !!data.bulk_enabled;
    }

    userForm.sub_start.onchange = () => {
      if (userForm.sub_end.value && userForm.sub_end.value < userForm.sub_start.value) {
        userForm.sub_end.value = userForm.sub_start.value;
      }
      userForm.sub_end.min = userForm.sub_start.value || '';
    };
    userForm.sub_end.min = userForm.sub_start.value || '';

    userModalEl.classList.remove('hidden');
  }
  function hideUserModal() { userModalEl.classList.add('hidden'); }

  newUserBtn && (newUserBtn.onclick = () => showUserModal(false));
  userModalClose && (userModalClose.onclick = hideUserModal);
  window.addEventListener('keydown', (e) => { if (e.key === 'Escape') hideUserModal(); });

  async function fetchUsers() {
    tableBody.innerHTML = `<tr><td colspan="12">Loading…</td></tr>`;
    try {
      const q = serverQuery ? `?q=${encodeURIComponent(serverQuery)}` : '';
      const r = await fetch(`/api/users${q}`);
      const js = await r.json();
      if (!js.ok) throw new Error(js.error || 'Load failed');
      allRows = js.data || [];
      page = 1;
      applySortPaginate();
    } catch (err) {
      tableBody.innerHTML = `<tr><td colspan="12">Failed to load</td></tr>`;
      toast('error', 'Could not load users');
    }
  }

  function compare(a, b) {
    const A = (a === undefined || a === null) ? '' : a;
    const B = (b === undefined || b === null) ? '' : b;
    if (typeof A === 'boolean' && typeof B === 'boolean') return (A === B) ? 0 : (A ? 1 : -1);
    if (typeof A === 'number' && typeof B === 'number') return A - B;
    const sA = Array.isArray(A) ? A.join(',') : A.toString().toLowerCase();
    const sB = Array.isArray(B) ? B.join(',') : B.toString().toLowerCase();
    if (sA < sB) return -1;
    if (sA > sB) return 1;
    return 0;
  }

  function applySortPaginate() {
    const rows = [...allRows].sort((ra, rb) => {
      const diff = compare(ra[sortKey], rb[sortKey]);
      return sortDir === 'asc' ? diff : -diff;
    });

    const total = rows.length;
    const maxPage = Math.max(1, Math.ceil(total / pageSize));
    if (page > maxPage) page = maxPage;

    const start = (page - 1) * pageSize;
    renderRows(rows.slice(start, start + pageSize));

    pageLabel.textContent = `Page ${page} / ${maxPage}`;
    tableInfo.textContent = total ? `Showing ${start + 1}-${Math.min(start + pageSize, total)} of ${total}` : 'No results';
    prevBtn.disabled = page <= 1;
    nextBtn.disabled = page >= maxPage;

    window.setSortIndicator('usersTable', sortKey, sortDir);
  }

  function td(label, value) { return `<td data-label="${label}">${value ?? ''}</td>`; }

  function renderRows(rows) {
    tableBody.innerHTML = rows.map(u => `
      <tr>
        ${td('Name', u.username || '')}
        ${td('Email', u.email || '')}
        ${td('Contact', u.contact || '')}
        ${td('Role', (u.role || '').toUpperCase())}
        ${td('Modules', listModules(u.modules))}
        ${td('Active', u.active ? 'Yes' : 'No')}
        ${td('Locked', u.locked ? 'Yes' : 'No')}
        ${td('Sub Start', fmtDate(u.subscription_start))}
        ${td('Sub End', fmtDate(u.subscription_end))}
        ${td('Last Login', u.last_login_at || '')}
        ${td('Bulk', u.bulk_enabled ? 'Enabled' : 'Disabled')}
        <td data-label="Actions">
          <div class="row-actions" role="group" aria-label="Row actions">
            <button class="seg-mini" data-edit="${u._id}" title="Edit">
              <i class="fa-solid fa-pen"></i> <span>Edit</span>
            </button>
            <button class="seg-mini" data-role="${u._id}" title="Role/Modules">
              <i class="fa-solid fa-user-gear"></i><span>Role</span>
            </button>
            <button class="seg-mini" data-lock="${u._id}" title="${u.locked ? 'Unlock' : 'Lock'}">
              <i class="fa-solid ${u.locked ? 'fa-lock-open' : 'fa-lock'}"></i><span>${u.locked ? 'Unlock' : 'Lock'}</span>
            </button>
            <button class="seg-mini" data-bulk="${u._id}" title="${u.bulk_enabled ? 'Disable Bulk' : 'Enable Bulk'}">
              <i class="fa-solid fa-file-arrow-up"></i><span>${u.bulk_enabled ? 'Disable Bulk' : 'Enable Bulk'}</span>
            </button>
            <button class="seg-mini danger" data-del="${u._id}" title="Delete">
              <i class="fa-solid fa-trash"></i><span>Delete</span>
            </button>
          </div>
        </td>
      </tr>
    `).join('');

    // bind actions
    tableBody.querySelectorAll('[data-edit]').forEach(b => b.onclick = () => {
      const id = b.getAttribute('data-edit');
      const u = allRows.find(x => x._id === id);
      if (u) showUserModal(true, u);
    });

    tableBody.querySelectorAll('[data-role]').forEach(b => b.onclick = () => {
      const id = b.getAttribute('data-role');
      const u = allRows.find(x => x._id === id);
      if (u) showUserModal(true, u);
    });

    tableBody.querySelectorAll('[data-lock]').forEach(b => b.onclick = async () => {
      const id = b.getAttribute('data-lock');
      const row = allRows.find(r => r._id === id);
      const wantLocked = !row.locked;
      const ok = await twoStepConfirm({
        title: `${wantLocked ? 'Lock' : 'Unlock'} user`,
        html: `<b>${row.username || ''}</b>`,
        confirmText: wantLocked ? 'Lock' : 'Unlock',
        verifyText: wantLocked ? 'LOCK' : 'UNLOCK'
      });
      if (!ok) return;
      const r = await fetch(`/api/users/${id}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ locked: wantLocked })
      });
      const js = await r.json().catch(() => ({ ok: false }));
      if (!js.ok) { toast('error', js.error || 'Failed'); return; }
      toast('success', wantLocked ? 'User locked' : 'User unlocked');
      fetchUsers();
    });

    tableBody.querySelectorAll('[data-bulk]').forEach(b => b.onclick = async () => {
      const id = b.getAttribute('data-bulk');
      const row = allRows.find(r => r._id === id);
      const want = !row.bulk_enabled;
      const ok = await twoStepConfirm({
        title: `${want ? 'Enable' : 'Disable'} Bulk Upload`,
        html: `<b>${row.username || ''}</b>`,
        confirmText: want ? 'Enable' : 'Disable',
        verifyText: want ? 'ENABLE' : 'DISABLE'
      });
      if (!ok) return;
      const r = await fetch(`/api/users/${id}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ bulk_enabled: want })
      });
      const js = await r.json().catch(() => ({ ok: false }));
      if (!js.ok) { toast('error', js.error || 'Failed'); return; }
      toast('success', want ? 'Bulk enabled' : 'Bulk disabled');
      fetchUsers();
    });

    tableBody.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      const id = b.getAttribute('data-del');
      const row = allRows.find(r => r._id === id);
      const ok = await twoStepConfirm({
        title: 'Delete user',
        html: `<b>${row?.username || ''}</b>`,
        confirmText: 'Delete',
        verifyText: 'DELETE'
      });
      if (!ok) return;
      const r = await fetch(`/api/users/${id}`, { method: 'DELETE' });
      const js = await r.json().catch(() => ({ ok: false }));
      if (!js.ok) { toast('error', js.error || 'Failed'); return; }
      toast('success', 'User deleted');
      fetchUsers();
    });
  }

  // header sorting
  tableEl.querySelectorAll('th[data-sort]').forEach(th => {
    th.addEventListener('click', () => {
      const key = th.getAttribute('data-sort');
      if (sortKey === key) sortDir = (sortDir === 'asc' ? 'desc' : 'asc');
      else { sortKey = key; sortDir = 'asc'; }
      applySortPaginate();
    });
  });

  // controls
  refreshBtn && (refreshBtn.onclick = fetchUsers);
  if (searchBox) {
    let t;
    searchBox.addEventListener('input', () => {
      clearTimeout(t);
      t = setTimeout(() => {
        serverQuery = (searchBox.value || '').trim();
        fetchUsers();
      }, 250);
    });
  }
  pageSizeSel.addEventListener('change', () => {
    pageSize = parseInt(pageSizeSel.value, 10);
    page = 1;
    applySortPaginate();
  });
  prevBtn.addEventListener('click', () => { if (page > 1) { page--; applySortPaginate(); } });
  nextBtn.addEventListener('click', () => { page++; applySortPaginate(); });

  // submit (create/edit)
  userForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    modalErrorBox.style.display = 'none'; modalErrorBox.textContent = '';

    const id = userForm._id.value || '';
    const username = userForm.username.value.trim();
    const email = userForm.email.value.trim();
    const contact = userForm.contact.value.trim();
    const role = userForm.role.value || 'user';

    // modules multi-select
    const modules = Array.from(userForm.modules.options)
      .filter(o => o.selected)
      .map(o => o.value);

    const subStart = userForm.sub_start.value || null;
    const subEnd = userForm.sub_end.value || null;
    const password = userForm.password.value;
    const confirmP = userForm.confirm.value;

    const active = !!userForm.active.checked;
    const locked = !!userForm.locked.checked;
    const bulk_enabled = !!userForm.bulk_enabled.checked;

    if (!username) { modalErrorBox.textContent = 'Name is required.'; modalErrorBox.style.display = 'block'; return; }
    if (!id && !password) { modalErrorBox.textContent = 'Password is required.'; modalErrorBox.style.display = 'block'; return; }
    if (password && password !== confirmP) { modalErrorBox.textContent = 'Passwords do not match.'; modalErrorBox.style.display = 'block'; return; }
    if (subStart && subEnd && subEnd < subStart) { modalErrorBox.textContent = 'Subscription End must be after Start.'; modalErrorBox.style.display = 'block'; return; }

    const ok = await Swal.fire({
      icon: 'question', title: id ? 'Save changes?' : 'Create user?',
      showCancelButton: true, confirmButtonText: id ? 'Save' : 'Create'
    });
    if (!ok.isConfirmed) return;

    const payload = {
      username,
      email: email || null,
      contact: contact || null,
      role,
      modules,
      active,
      locked,
      bulk_enabled,
      subscription_start: subStart,
      subscription_end: subEnd
    };
    if (password) payload.password = password;

    try {
      let r;
      if (id) {
        r = await fetch(`/api/users/${id}`, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
      } else {
        r = await fetch('/api/users', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
      }
      const js = await r.json();
      if (!js.ok) throw new Error(js.error || 'Unable to save user.');
      hideUserModal();
      toast('success', id ? 'User updated' : 'User created');
      fetchUsers();
    } catch (err) {
      toast('error', err.message || 'Network error');
    }
  });

  // export stubs (wire server endpoints when ready)
  exportXlsxBtn && (exportXlsxBtn.onclick = () => {
    Swal.fire('Info', 'Implement /api/users_export?fmt=xlsx on server', 'info');
  });
  exportPdfBtn && (exportPdfBtn.onclick = () => {
    Swal.fire('Info', 'Implement /api/users_export?fmt=pdf on server', 'info');
  });

  // go
  fetchUsers();
})();
/* End of users.js */