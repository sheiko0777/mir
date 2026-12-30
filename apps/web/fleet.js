const check = document.getElementById('fleet-check');
const statusLine = document.getElementById('fleet-status');
check.addEventListener('click', async () => {
  check.disabled = true;
  statusLine.textContent = 'جارٍ الاتصال…';
  try {
    const response = await fetch('/api/fleet');
    if (!response.ok) throw new Error('Unavailable');
    const { mode, running, total } = await response.json();
    statusLine.textContent = `الوضع: ${mode} · البوتات النشطة: ${running} من ${total}`;
  } catch {
    statusLine.textContent = 'تعذر الاتصال بخدمة MIR Bot المحلية على المنفذ 8050.';
  } finally {
    check.disabled = false;
  }
});
