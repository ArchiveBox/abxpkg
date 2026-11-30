import { Terminal } from './xterm.mjs';
import { FitAddon } from './addon-fit.mjs';

const terminal = new Terminal({ cursorBlink: true, fontSize: 14, fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', screenReaderMode: true, theme: { background: '#15111c', foreground: '#f2edf5', cursor: '#d787b3' } });
const fit = new FitAddon();
terminal.loadAddon(fit);
terminal.open(document.getElementById('terminal'));
fit.fit();
let worker;
const status = document.getElementById('status');
function boot() {
  worker?.terminate();
  terminal.reset();
  status.textContent = 'Restoring VM…';
  // A dedicated worker keeps emulated package-manager work off the homepage's
  // UI thread, without requiring isolation headers GitHub Pages cannot set.
  worker = new Worker(new URL('./worker.js', import.meta.url), { type: 'module' });
  worker.onmessage = ({ data }) => {
    if (data.type === 'output') terminal.write(data.bytes);
    if (data.type === 'ready') status.textContent = 'Linux · arm64';
    if (data.type === 'error') { status.textContent = 'VM could not start'; terminal.writeln(`\r\n${data.message}`); }
  };
  worker.onerror = (event) => { status.textContent = 'VM could not start'; terminal.writeln(`\r\n${event.message}`); };
  worker.postMessage({ type: 'boot', cols: terminal.cols, rows: terminal.rows });
}
terminal.onData((text) => worker.postMessage({ type: 'input', text }));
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
