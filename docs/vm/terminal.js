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
let fitStartup = true;
const status = document.getElementById('status');
const loading = document.getElementById('loading');
const progress = document.getElementById('progress');
const speed = document.getElementById('speed');
const eta = document.getElementById('eta');
const error = document.getElementById('error');
let progressTimer;
function fitHelp() {
  // Size the embedded desktop window from xterm's actual rendered transcript,
  // including wrapped lines, leaving room beneath the shell prompt. Mobile
  // retains a scrollable terminal instead of stretching the page many screens.
  const frame = window.frameElement;
  if (frame?.parentElement.classList.contains('hero-vm') && window.innerWidth >= 800) {
    const buffer = terminal.buffer.active;
    const rowHeight = document.querySelector('.xterm-screen').clientHeight / terminal.rows;
    const height = (buffer.baseY + buffer.cursorY + 5) * rowHeight + 82;
    frame.parentElement.style.minHeight = `${Math.max(650, parseFloat(frame.parentElement.style.minHeight) || 0, Math.ceil(height))}px`;
    fit.fit();
  }
  terminal.scrollToBottom();
}
function fail(message) {
  ready = false;
  terminal.options.disableStdin = true;
  worker?.terminate();
  showStatus('VM could not start');
  // Errors belong outside scrollback: a saved help transcript can otherwise
  // leave the real failure out of view and look like an unresponsive shell.
  error.textContent = message;
  error.hidden = false;
}
function showStatus(text) {
  clearInterval(progressTimer);
  loading.hidden = true;
  status.hidden = false;
  status.textContent = text;
}
function boot() {
  const id = ++bootId;
  worker?.terminate();
  terminal.reset();
  ready = false;
  fitStartup = true;
  terminal.options.disableStdin = true;
  clearInterval(progressTimer);
  error.hidden = true;
  status.hidden = true;
  loading.hidden = false;
  progress.removeAttribute('value');
  speed.hidden = false;
  speed.textContent = '0 MB/s';
  eta.textContent = '';
  let transfer = { loaded: 0, total: 0, elapsed: 0 };
  let startupAt = 0;
  const samples = [{ at: performance.now(), loaded: 0 }];
  progressTimer = setInterval(() => {
    if (startupAt) {
      // Startup has no byte total. Show actual elapsed time instead of a
      // stale download rate or a made-up countdown after transfer completes.
      speed.hidden = true;
      eta.textContent = `${Math.floor((performance.now() - startupAt) / 1000)}s elapsed`;
      return;
    }
    const now = performance.now();
    samples.push({ at: now, loaded: transfer.loaded });
    // Include time without arriving bytes: a lifetime average can keep saying
    // "1s" for minutes after a fast transfer stalls near completion.
    while (samples.length > 1 && samples[1].at <= now - 3000) samples.shift();
    const elapsed = (now - samples[0].at) / 1000;
    const rate = elapsed > 0 ? (transfer.loaded - samples[0].loaded) / elapsed : 0;
    speed.textContent = `${(rate / 1048576).toFixed(1)} MB/s`;
    if (rate && transfer.total) {
      const seconds = Math.max(0, Math.ceil((transfer.total - transfer.loaded) / rate));
      eta.textContent = `ETA ${seconds < 60 ? `${seconds}s` : `${Math.ceil(seconds / 60)}m`}`;
    } else eta.textContent = 'ETA —';
  }, 250);
  let liveOutput = false;
  // This is the exact PTY output captured with the snapshot, so the completed
  // help session can paint while the larger VM downloads. Replace it
  // with the live PTY's replay before accepting any keyboard input.
  fetch(new URL('./abxpkg-__IMAGE_SHA256__.ansi', import.meta.url))
    .then((response) => { if (!response.ok) throw new Error('No saved terminal'); return response.text(); })
    .then((text) => { if (id === bootId && !liveOutput) terminal.write(text, fitHelp); })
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
      terminal.write(data.bytes, () => { if (fitStartup) fitHelp(); });
    }
    if (data.type === 'progress') {
      transfer = data;
      if (data.total > 0) progress.value = Math.min(1, data.loaded / data.total);
      if ((data.downloaded || data.loaded >= data.total) && data.total > 0) {
        if (!startupAt) startupAt = performance.now();
        // Download completion is not VM readiness; startup has no measurable
        // total, so keep the bar indeterminate until the shell is attached.
        progress.removeAttribute('value');
      }
    }
    if (data.type === 'ready') { ready = true; terminal.options.disableStdin = false; showStatus('Linux · arm64'); }
    if (data.type === 'error') fail(data.message);
  };
  worker.onerror = (event) => { if (id === bootId) fail(event.message); };
  worker.postMessage({ type: 'boot', cols: terminal.cols, rows: terminal.rows });
}
terminal.onData((text) => { if (ready) { fitStartup = false; worker.postMessage({ type: 'input', text }); } });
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
