import { Terminal } from './xterm.mjs';
import { FitAddon } from './addon-fit.mjs';

const terminal = new Terminal({ cursorBlink: true, fontSize: 14, fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', screenReaderMode: true, theme: { background: '#15111c', foreground: '#f2edf5', cursor: '#d787b3' } });
const fit = new FitAddon();
terminal.loadAddon(fit);
terminal.open(document.getElementById('terminal'));
fit.fit();
let worker;
let bootId = 0;
let ready = false;
const status = document.getElementById('status');
const loading = document.getElementById('loading');
const progress = document.getElementById('progress');
const speed = document.getElementById('speed');
const eta = document.getElementById('eta');
function showStatus(text) {
  loading.hidden = true;
  status.hidden = false;
  status.textContent = text;
}
function boot() {
  const id = ++bootId;
  worker?.terminate();
  terminal.reset();
  ready = false;
  terminal.options.disableStdin = true;
  status.hidden = true;
  loading.hidden = false;
  progress.removeAttribute('value');
  speed.textContent = '— MB/s';
  eta.textContent = 'ETA —';
  let liveOutput = false;
  // This is the exact PTY output captured with the snapshot, so the completed
  // help session can paint while the larger VM downloads. Replace it
  // with the live PTY's replay before accepting any keyboard input.
  fetch(new URL('./abxpkg-__IMAGE_SHA256__.ansi', import.meta.url))
    .then((response) => { if (!response.ok) throw new Error('No saved terminal'); return response.text(); })
    .then((text) => { if (id === bootId && !liveOutput) terminal.write(text); })
    .catch(() => {});
  // A dedicated worker keeps emulated package-manager work off the homepage's
  // UI thread, without requiring isolation headers GitHub Pages cannot set.
  const workerUrl = new URL('./worker.js', import.meta.url);
  workerUrl.search = new URL(import.meta.url).search;
  worker = new Worker(workerUrl, { type: 'module' });
  worker.onmessage = ({ data }) => {
    if (id !== bootId) return;
    if (data.type === 'output') {
      if (!liveOutput) { terminal.reset(); liveOutput = true; }
      terminal.write(data.bytes);
    }
    if (data.type === 'progress') {
      // ETA describes the measured transfer. Restore/compilation has no byte
      // total, so use an indeterminate bar there instead of inventing an ETA.
      const rate = data.elapsed > 0 ? data.loaded / data.elapsed : 0;
      if (rate) speed.textContent = `${(rate / 1048576).toFixed(1)} MB/s`;
      if (data.total > 0 && !data.downloaded) {
        progress.value = Math.min(1, data.loaded / data.total);
        const seconds = rate ? Math.ceil((data.total - data.loaded) / rate) : null;
        eta.textContent = seconds === null ? 'ETA —' : `ETA ${seconds < 60 ? `${seconds}s` : `${Math.ceil(seconds / 60)}m`}`;
      } else {
        progress.removeAttribute('value');
        eta.textContent = 'ETA —';
      }
    }
    if (data.type === 'ready') { ready = true; terminal.options.disableStdin = false; showStatus('Linux · arm64'); }
    if (data.type === 'error') { showStatus('VM could not start'); terminal.writeln(`\r\n${data.message}`); }
  };
  worker.onerror = (event) => { showStatus('VM could not start'); terminal.writeln(`\r\n${event.message}`); };
  worker.postMessage({ type: 'boot', cols: terminal.cols, rows: terminal.rows });
}
terminal.onData((text) => { if (ready) worker.postMessage({ type: 'input', text }); });
new ResizeObserver(() => { fit.fit(); worker?.postMessage({ type: 'resize', cols: terminal.cols, rows: terminal.rows }); }).observe(document.getElementById('terminal'));
document.getElementById('restart').addEventListener('click', boot);
document.getElementById('fullscreen').addEventListener('click', async () => {
  if (window.frameElement?.classList.contains('expanded')) {
    window.frameElement.classList.remove('expanded');
    document.getElementById('fullscreen').textContent = 'Full screen';
    return;
  }
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    // App browsers can disable native fullscreen. This same-origin frame can
    // still occupy the parent viewport without restarting the guest.
    window.frameElement?.classList.add('expanded');
    document.getElementById('fullscreen').textContent = 'Exit full screen';
  }
});
document.addEventListener('fullscreenchange', () => { document.getElementById('fullscreen').textContent = document.fullscreenElement ? 'Exit full screen' : 'Full screen'; });
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && window.frameElement?.classList.contains('expanded')) {
    window.frameElement.classList.remove('expanded');
    document.getElementById('fullscreen').textContent = 'Full screen';
  }
});
boot();
