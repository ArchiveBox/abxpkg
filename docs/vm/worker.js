import { BaseDisk, HttpBase, createKernel, decodeSnapshot, fetchRoutes } from './unkernel/web.mjs';
let vm;
let shell;
self.onmessage = async ({ data }) => {
  try {
    if (data.type === 'input') { if (shell) await shell.write(data.text); return; }
    if (data.type === 'resize') { shell?.resize(data.cols, data.rows); return; }
    if (data.type !== 'boot') return;
    self.postMessage({ type: 'progress', loaded: 0 });
    const started = performance.now();
    const response = await fetch(new URL('./abxpkg-__IMAGE_SHA256__.snap.gz', import.meta.url));
    if (!response.ok) throw new Error(`Snapshot download failed (${response.status})`);
    let loaded = 0, lastProgress = 0;
    const total = Number(response.headers.get('content-length'));
    // Count compressed bytes actually received, so a cold download never
    // looks like a frozen restore and progress is meaningful on slow links.
    const progress = new TransformStream({ transform(chunk, controller) {
      loaded += chunk.byteLength;
      if (performance.now() - lastProgress > 100) {
        self.postMessage({ type: 'progress', loaded, total, elapsed: (performance.now() - started) / 1000 });
        lastProgress = performance.now();
      }
      controller.enqueue(chunk);
    } });
    const bytes = await new Response(response.body.pipeThrough(progress).pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
    self.postMessage({ type: 'progress', loaded, total, elapsed: (performance.now() - started) / 1000, downloaded: true });
    // Content identity survives publication, unlike a local file's mtime. Strict
    // HTTP validators still prevent mixing ranges from different deployments.
    const base = await HttpBase.open(new URL('./abxpkg-__IMAGE_SHA256__.erofs', import.meta.url).href, { strict: true });
    base.identity = 'sha256:__IMAGE_SHA256__';
    const snapshot = decodeSnapshot(new Uint8Array(bytes));
    vm = await createKernel({
      kernel: new URL('./unkernel/unkernel.wasm', import.meta.url),
      distro: new BaseDisk(base),
      restore: snapshot,
      net: fetchRoutes(undefined, { 'deb.debian.org': 'https://mirror.unkernel.dev/deb' }),
    });
    if (snapshot.ttys?.length !== 1) throw new Error('Snapshot has no terminal session');
    shell = await vm.attach(snapshot.ttys[0], { cols: data.cols, rows: data.rows });
    // The guest replays its actual PTY history, then resumes the same shell.
    shell.output.pipeTo(new WritableStream({ write(bytes) {
      self.postMessage({ type: 'output', bytes });
    } })).catch((error) => self.postMessage({ type: 'error', message: error.message }));
    self.postMessage({ type: 'ready' });

  } catch (error) { self.postMessage({ type: 'error', message: error.message }); }
};
