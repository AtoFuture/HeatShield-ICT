/* Phase B compatibility entry. Formal product shells live in /worker and /supervisor. */
if (window.location.pathname === '/' || window.location.pathname === '') {
  window.location.replace('/supervisor');
}
