import { cp, copyFile, mkdir, readFile, writeFile, stat } from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { resolve, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';
import { BaseDisk, FileBase, createKernel, decodeSnapshot, encodeSnapshot, fetchDistro, wispBackend } from 'unkernel';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '../..');
const output = resolve(process.argv[2] || join(root, '_site/vm'));
const cache = resolve(process.env.ABXPKG_VM_BUILD_DIR || join(tmpdir(), 'abxpkg-vm-build'));
await mkdir(output, { recursive: true });
await mkdir(cache, { recursive: true });
// A native Docker build prepares the actual guest filesystem. Keep the large
// artifacts outside the checkout; Pages receives them only as build outputs.
if (process.env.ABXPKG_VM_SKIP_IMAGE_BUILD !== '1') {
  // CI fills the SDK's release cache through GitHub's authenticated asset API,
  // avoiding stale public redirects. The SDK still verifies size and SHA-256.
  const distro = await fetchDistro('debian', { cacheDir: join(cache, 'unkernel') });
  await copyFile(distro, join(cache, 'debian.erofs'));
  // Docker's predefined proxy arguments reach RUN steps without recording
  // the CI runner's proxy address in the guest filesystem.
  const result = spawnSync('docker', ['buildx', 'build', '--platform', 'linux/arm64',
    '--build-arg', 'HTTP_PROXY', '--build-arg', 'HTTPS_PROXY', '--build-arg', 'NO_PROXY',
    '--file', join(here, 'Dockerfile'), '--build-context', `distro=${cache}`,
    '--output', `type=local,dest=${join(cache, 'image')}`, root], { stdio: 'inherit' });
  if (result.status !== 0) throw new Error('VM image build failed');
}
const image = join(cache, 'image/abxpkg.erofs');
const hash = createHash('sha256');
for await (const chunk of createReadStream(image)) hash.update(chunk);
const digest = hash.digest('hex');
// Pages' CDN can fail a cold range request against the entire large image.
// Publish bounded files without changing the disk bytes or snapshot identity;
// the browser still uses Unkernel's strict range reader inside each part.
const partSize = 16 * 1024 * 1024;
const imageSize = (await stat(image)).size;
for (let offset = 0; offset < imageSize; offset += partSize) {
  await writeFile(join(output, `abxpkg-${digest}.erofs.${offset / partSize}`),
    createReadStream(image, { start: offset, end: Math.min(offset + partSize, imageSize) - 1 }));
}
await cp(join(here, 'node_modules/unkernel/dist'), join(output, 'unkernel'), { recursive: true });
await copyFile(join(here, 'node_modules/@xterm/xterm/lib/xterm.mjs'), join(output, 'xterm.mjs'));
await copyFile(join(here, 'node_modules/@xterm/xterm/css/xterm.css'), join(output, 'xterm.css'));
await copyFile(join(here, 'node_modules/@xterm/addon-fit/lib/addon-fit.mjs'), join(output, 'addon-fit.mjs'));
for (const [name, path] of Object.entries({ unkernel: 'unkernel/LICENSE', 'unkernel-sdk': 'unkernel/LICENSE-MIT', xterm: '@xterm/xterm/LICENSE', 'xterm-fit': '@xterm/addon-fit/LICENSE' })) {
  await copyFile(join(here, 'node_modules', path), join(output, `${name}.LICENSE`));
}
// Match the browser's devices when saving: the same network MAC and read-only
// distro identity are required by Unkernel's snapshot validation.
// The browser sends the site origin automatically. The Node verification
// guest must supply it to use the same restricted Live relay.
const network = () => wispBackend('wss://vm.archivebox.io/runtime/wisp/', { headers: { Origin: 'https://abxpkg.archivebox.io' } });
// Filesystem mtimes and HTTP validators cannot be compared across hosts. The
// immutable, content-addressed image uses the same SHA-256 identity on both;
// Unkernel also checks its filesystem UUID, header, size and generation.
const base = new FileBase(image);
base.identity = `sha256:${digest}`;
const disk = new BaseDisk(base);
const vm = await createKernel({ distro: disk, memoryMiB: 1024, net: network() });
vm.onOutput((bytes) => process.stdout.write(bytes));
try {
  const help = await vm.exec('/opt/venv/bin/abxpkg', ['help']);
  if (help.exitCode !== 0 || !help.stdout.includes('install')) throw new Error(`Guest CLI failed: ${help.stderr}`);
  const providers = await vm.exec('/opt/venv/bin/python', ['-c', 'import abxpkg; print(",".join(p().name for p in abxpkg.ALL_PROVIDERS))']);
  if (providers.exitCode !== 0) throw new Error(providers.stderr);
  console.log('Installed providers:', providers.stdout.trim());
  const tools = await vm.exec('/bin/bash', ['--login', '-c', 'for tool in abxpkg pip uv apt-get brew npm node pnpm yarn bun deno cargo go gem nix docker playwright browsers pyinfra ansible; do command -v "$tool" || exit 1; done']);
  if (tools.exitCode !== 0) throw new Error(`Missing guest tool: ${tools.stdout} ${tools.stderr}`);
  // Preserve a real, completed terminal session. Unkernel's detachable PTY
  // replays its own output after restore, including history and the live prompt.
  const env = {
      PS1: '\\[\\e]133;A\\a\\]$ ',
      PROMPT_COMMAND: `printf '\\033]133;D;%s\\007' "$?"`,
      PATH: '/opt/venv/bin:/home/linuxbrew/.linuxbrew/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
      HOMEBREW_NO_AUTO_UPDATE: '1', HOMEBREW_NO_ANALYTICS: '1',
      COREPACK_HOME: '/usr/local/share/corepack',
      // Package managers with bundled roots must trust the same proxy CA as
      // system tools; retain certificate verification throughout the tunnel.
      SSL_CERT_FILE: '/etc/ssl/certs/ca-certificates.crt',
      REQUESTS_CA_BUNDLE: '/etc/ssl/certs/ca-certificates.crt',
      NODE_EXTRA_CA_CERTS: '/etc/ssl/certs/ca-certificates.crt',
      UV_SYSTEM_CERTS: 'true',
      // Playwright's real cold start takes ~27 s under guest emulation.
      ABXPKG_VERSION_TIMEOUT: '60', ABXPKG_BINPROVIDERS: providers.stdout.trim(),
  };
  const shell = await vm.spawn('/bin/bash', ['--noprofile', '--norc'], {
    detachable: true, cols: 120, rows: 40,
    env,
  });
  if (!shell.sessionId) throw new Error('Guest does not support detachable terminals');
  const commands = ['abxpkg --help'];
  let transcript = '', pending = '', status = 0;
  const decoder = new TextDecoder();
  let finish, fail;
  const complete = new Promise((resolve, reject) => { finish = resolve; fail = reject; });
  const outputStream = shell.output.pipeTo(new WritableStream({ async write(bytes) {
    process.stdout.write(bytes);
    const text = decoder.decode(bytes, { stream: true });
    transcript += text;
    pending += text;
    // Standard shell-integration markers avoid sending input before Bash is
    // ready, and carry each command's actual exit code without visible clutter.
    const markers = [...pending.matchAll(/\x1b\]133;([AD])(?:;(\d+))?\x07/g)];
    for (const marker of markers) {
      if (marker[1] === 'D') status = Number(marker[2]);
      else {
        if (status !== 0) throw new Error(`Startup command exited ${status}`);
        const command = commands.shift();
        if (command) await shell.write(`${command}\n`);
        else finish();
      }
    }
    const last = markers.at(-1);
    pending = last ? pending.slice(last.index + last[0].length) : pending.slice(-32);
  } })).catch(fail);
  await complete;
  if (!transcript.includes('Usage:') || !transcript.includes('install')) throw new Error('Incomplete help output');
  if (transcript.includes('❌')) throw new Error('A provider could not run; see the guest version report');
  // Complete provider initialization before freezing a prebooted environment.
  // This uses the same CLI/cache path as native users; the shell's saved
  // help transcript stays untouched by this separate verification.
  const initialized = await vm.exec('/opt/venv/bin/abxpkg', ['env'], { env });
  if (initialized.exitCode !== 0 || !initialized.stdout.includes('GOPATH=')) throw new Error(`Guest environment failed: ${initialized.stderr}`);
  // Setup touches every package manager. Retain only the cached CLI's working
  // set: otherwise the first visitor downloads Python files one range at a
  // time, even though the normal abxpkg env cache is already valid.
  const cleared = await vm.exec('/usr/bin/sudo', ['/bin/sh', '-c', 'sync; echo 3 > /proc/sys/vm/drop_caches']);
  if (cleared.exitCode !== 0) throw new Error(`Guest cache cleanup failed: ${cleared.stderr}`);
  const cached = await vm.exec('/opt/venv/bin/abxpkg', ['env'], { env });
  if (cached.exitCode !== 0 || cached.stdout !== initialized.stdout) throw new Error('Cached guest environment differs');
  await writeFile(join(output, `abxpkg-${digest}.ansi`), transcript);
  const snapshot = await vm.snapshot({ stop: true, dropCaches: false });
  await outputStream;
  if (snapshot.ttys?.length !== 1) throw new Error('Snapshot lost the terminal');
  const bytes = gzipSync(encodeSnapshot(snapshot));
  // Reserve room for the SDK and the rest of the site below Pages' 1 GB limit.
  if ((await stat(image)).size + bytes.length > 950_000_000) throw new Error('VM exceeds the GitHub Pages size budget');
  await writeFile(join(output, `abxpkg-${digest}.snap.gz`), bytes);
  console.log(`Snapshot: ${(bytes.length / 1048576).toFixed(1)} MiB; filesystem: ${((await stat(image)).size / 1048576).toFixed(1)} MiB`);
  // A successful save alone does not prove that a visitor can resume it.
  const restored = await createKernel({ distro: disk, restore: decodeSnapshot(encodeSnapshot(snapshot)), net: network() });
  try {
    // Verify the visitor's account after restore, with no saved sudo timestamp.
    // Build-time root access alone cannot detect a broken guest PAM/account state.
    const sudo = await restored.exec('/usr/bin/sudo', ['-k', '-n', '/usr/bin/id', '-u']);
    if (sudo.exitCode !== 0 || sudo.stdout.trim() !== '0') throw new Error(`Restored sudo failed: ${sudo.stderr}`);
    const started = performance.now();
    const firstEnv = await restored.exec('/opt/venv/bin/abxpkg', ['env'], { env });
    if (firstEnv.exitCode !== 0 || firstEnv.stdout !== cached.stdout) throw new Error('Restored guest environment differs');
    console.log(`First restored abxpkg env: ${(performance.now() - started).toFixed(0)} ms`);
    const terminal = await restored.attach(snapshot.ttys[0]);
    terminal.output.pipeTo(new WritableStream({ write() {} }));
    const result = await restored.exec('/opt/venv/bin/abxpkg', ['--help']);
    if (result.exitCode !== 0 || !result.stdout.includes('install')) throw new Error('Restored CLI failed');
    // Offline help cannot detect a broken browser tunnel or missing proxy CA.
    // Check unrelated registries through the same transport visitors receive.
    for (const url of ['https://pypi.org/pypi/yt-dlp/json', 'https://registry.npmjs.org/prettier/latest']) {
      const response = await restored.exec('/usr/bin/curl', ['--fail', '--silent', '--show-error', '--max-time', '30', url]);
      if (response.exitCode !== 0) throw new Error(`Guest registry request failed: ${url}: ${response.stderr}`);
      const metadata = JSON.parse(response.stdout);
      if (!(metadata.name || metadata.info?.name)) throw new Error(`Invalid guest registry response: ${url}`);
    }
  } finally { restored.stop(); }
  for (const name of ['worker.js', 'terminal.js']) {
    await writeFile(join(output, name), (await readFile(join(here, name), 'utf8')).replaceAll('__IMAGE_SHA256__', digest)
      .replaceAll('__IMAGE_BYTES__', String(imageSize))
      .replaceAll('__IMAGE_PART_BYTES__', String(partSize))
      .replaceAll('__ASSET_BASE_URL__', process.env.ABXPKG_VM_ASSET_URL || '')
      .replaceAll('__SNAPSHOT_BYTES__', String(bytes.length))
      .replaceAll('__KERNEL_BYTES__', String((await stat(join(output, 'unkernel/unkernel.wasm'))).size)));
  }
} finally { vm.stop(); base.close(); }
