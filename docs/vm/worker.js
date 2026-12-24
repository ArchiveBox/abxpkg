import { BaseDisk, HttpBase, createKernel, decodeSnapshot, wispBackend, loadKernelModule } from './unkernel/web.mjs';
let vm;
let shell;
self.onmessage = async ({ data }) => {
  try {
    if (data.type === 'input') { if (shell) await shell.write(data.text); return; }
    if (data.type === 'resize') { shell?.resize(data.cols, data.rows); return; }
    if (data.type !== 'boot') return;
    const started = performance.now();
    const parts = new Map();
    const partSize = __IMAGE_PART_BYTES__;
    // Reuse HttpBase's range cache, read-ahead and validator checks. Only the
    // byte offsets change: a read can span two independently served files.
    const base = {
      size: __IMAGE_BYTES__, identity: 'sha256:__IMAGE_SHA256__',
      async read(offset, length) {
        const result = new Uint8Array(length);
        for (let copied = 0; copied < length;) {
          const index = Math.floor((offset + copied) / partSize);
          if (!parts.has(index)) {
            // Production disks outlive Pages deployments; a tab may read a
            // previously untouched package manager long after opening it.
            parts.set(index, HttpBase.open(new URL(`./abxpkg-__IMAGE_SHA256__.erofs.${index}`, '__ASSET_BASE_URL__' || import.meta.url).href, { strict: true, prefetch: false }));
          }
          const part = await parts.get(index);
          if (part.size !== Math.min(partSize, this.size - index * partSize)) throw new Error('Incomplete VM disk part');
          const local = (offset + copied) % partSize;
          const count = Math.min(length - copied, part.size - local);
          result.set(await part.read(local, count), copied);
          copied += count;
        }
        return result;
      },
    };
    let loaded = 0, kernelLoaded = 0, lastProgress = 0;
    const total = __SNAPSHOT_BYTES__ + __KERNEL_BYTES__;
    const report = (force = false) => {
      if (force || performance.now() - lastProgress > 100) {
        self.postMessage({ type: 'progress', loaded: loaded + kernelLoaded, total, elapsed: (performance.now() - started) / 1000 });
        lastProgress = performance.now();
      }
    };
    report(true);
    // Probe the disk and compile the kernel alongside the snapshot transfer.
    // Previously the disk's HTTP failure was hidden until after the download.
    const [bytes, kernel] = await Promise.all([
      (async () => {
        const response = await fetch(new URL('./abxpkg-__IMAGE_SHA256__.snap.gz', import.meta.url));
        if (!response.ok) throw new Error(`Snapshot download failed (HTTP ${response.status})`);
        const progress = new TransformStream({
          transform(chunk, controller) {
            loaded += chunk.byteLength;
            report();
            controller.enqueue(chunk);
          },
          // The last chunk can fall inside the reporting throttle. Flush its
          // byte count before decompression/compilation finishes, otherwise
          // the UI keeps predicting download time during CPU-only startup.
          flush() { report(true); },
        });
        return new Response(response.body.pipeThrough(progress).pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
      })(),
      loadKernelModule(new URL('./unkernel/unkernel.wasm', import.meta.url), { onProgress(p) { kernelLoaded = p.loaded; report(p.done); } }),
      base.read(0, 4096),
    ]);
    self.postMessage({ type: 'progress', loaded: total, total, elapsed: (performance.now() - started) / 1000, downloaded: true });
    const snapshot = decodeSnapshot(new Uint8Array(bytes));
    vm = await createKernel({
      kernel,
      distro: new BaseDisk(base),
      restore: snapshot,
      // The local site preview runs Live's relay alongside Chromium.
      net: wispBackend(self.location.hostname === '127.0.0.1'
        ? 'ws://127.0.0.1:8128/runtime/wisp/'
        : 'wss://vm.archivebox.io/runtime/wisp/'),
    });
    if (snapshot.ttys?.length !== 1) throw new Error('Snapshot has no terminal session');
    shell = await vm.attach(snapshot.ttys[0], { cols: data.cols, rows: data.rows });
    // The guest replays its actual PTY history, then resumes the same shell.
    shell.output.pipeTo(new WritableStream({ write(bytes) {
      self.postMessage({ type: 'output', bytes });
    } })).catch((error) => self.postMessage({ type: 'error', message: error.message }));
    self.postMessage({ type: 'ready' });

  } catch (error) { vm?.stop(); self.postMessage({ type: 'error', message: error.message }); }
};
