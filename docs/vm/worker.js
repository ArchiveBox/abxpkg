import { BaseDisk, HttpBase, createKernel, decodeSnapshot, fetchRoutes } from './unkernel/web.mjs';
let vm;
let shell;
self.onmessage = async ({ data }) => {
  try {
    if (data.type === 'input') { if (shell) await shell.write(data.text); return; }
    if (data.type === 'resize') { shell?.resize(data.cols, data.rows); return; }
    if (data.type !== 'boot') return;
    const response = await fetch(new URL('./abxpkg-__IMAGE_SHA256__.snap.gz', import.meta.url));
    if (!response.ok) throw new Error(`Snapshot download failed (${response.status})`);
    const bytes = await new Response(response.body.pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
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
