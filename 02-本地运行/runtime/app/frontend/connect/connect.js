const $ = (selector) => document.querySelector(selector);

function safeWorkerUrl(value) {
  try {
    const url = new URL(value);
    if (url.protocol !== 'http:' || url.pathname !== '/worker/' || url.search || url.hash) return null;
    const octets = url.hostname.split('.').map(Number);
    const privateIpv4 = octets.length === 4 && octets.every((part) => Number.isInteger(part) && part >= 0 && part <= 255)
      && (octets[0] === 10 || (octets[0] === 172 && octets[1] >= 16 && octets[1] <= 31)
        || (octets[0] === 192 && octets[1] === 168));
    if (!privateIpv4) return null;
    return url;
  } catch {
    return null;
  }
}

async function loadConnection() {
  $('#connect-loading').hidden = false;
  $('#connect-unavailable').hidden = true;
  $('#connect-ready').hidden = true;
  try {
    const response = await fetch('/api/connect-info', { cache: 'no-store' });
    const info = await response.json();
    const worker = info.available ? safeWorkerUrl(info.worker_url) : null;
    if (!response.ok || !worker) throw new Error('unavailable');
    const qr = $('#connect-qr');
    const ready = $('#connect-ready');
    qr.onload = () => {
      $('#connect-loading').hidden = true;
      ready.hidden = false;
    };
    qr.onerror = () => {
      $('#connect-loading').hidden = true;
      $('#connect-unavailable').hidden = false;
    };
    qr.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(info.qr_svg)}`;
    $('#connect-url').textContent = worker.href;
    $('#connect-open-worker').href = worker.href;
    $('#connect-copy-url').onclick = async () => {
      const status = $('#connect-copy-status');
      try {
        await navigator.clipboard.writeText(worker.href);
      } catch {
        const field = document.createElement('textarea');
        field.value = worker.href;
        field.setAttribute('readonly', '');
        field.style.position = 'fixed';
        field.style.opacity = '0';
        document.body.append(field);
        field.select();
        const copied = document.execCommand('copy');
        field.remove();
        if (!copied) {
          status.textContent = '复制未成功，请手动选择上方访问地址。';
          return;
        }
      }
      status.textContent = '访问地址已复制。';
    };
  } catch {
    $('#connect-loading').hidden = true;
    $('#connect-unavailable').hidden = false;
  }
}

$('#connect-retry')?.addEventListener('click', loadConnection);
loadConnection();
