/* The hosted VMs own their terminal and networking. They expose no cross-origin
 * command API, so clipboard transfer keeps their supported runtime intact. */
const $ = (id) => document.getElementById(id);
const providers = {
  docker: { label: 'Docker image', example: 'hello-world', packages: ['hello-world', 'alpine', 'busybox', 'ubuntu', 'debian', 'python', 'node', 'nginx', 'redis', 'postgres', 'archivebox/archivebox'] },
  brew: { label: 'Homebrew formula', example: 'jq', packages: ['jq', 'wget', 'ripgrep', 'ffmpeg', 'git', 'python', 'node', 'htop', 'tree', 'yt-dlp'] },
  pip: { label: 'Python package', example: 'httpie', packages: ['abxpkg', 'archivebox', 'httpie', 'rich', 'requests', 'yt-dlp', 'black', 'ruff', 'ipython', 'numpy', 'pandas', 'flask', 'fastapi', 'pillow', 'beautifulsoup4'] },
  npm: { label: 'npm package', example: 'prettier', packages: ['prettier', 'typescript', 'http-server', 'eslint', 'tsx', 'vite', 'express', 'playwright', 'puppeteer', '@biomejs/biome'] },
};
const engines = {
  linux: { name: 'Unkernel', title: 'Linux · arm64', url: 'https://unkernel.dev/?distro=debian', home: 'https://unkernel.dev/' },
  mac: { name: 'Kido', title: 'Darwin · arm64', url: 'https://play.kido.sh/', home: 'https://play.kido.sh/' },
};
let provider = 'docker';
let platform = 'linux';
let active = -1;
let results = [];
let searchTimer;
let request;
let formulae;
const frames = new Map();
const values = Object.fromEntries(Object.entries(providers).map(([key, value]) => [key, value.example]));

// Quote even validated package names: a package specification must stay one shell
// argument, including npm scopes and Docker registry ports, tags and digests.
const quote = (value) => "'" + value.replaceAll("'", "'\\''") + "'";
function valid(value) {
  const patterns = {
    docker: /^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$/,
    brew: /^[a-zA-Z0-9][a-zA-Z0-9_+./@-]*$/,
    pip: /^[a-zA-Z0-9][a-zA-Z0-9._-]*(?:\[[a-zA-Z0-9,._-]+\])?(?:==[a-zA-Z0-9.*+_-]+)?$/,
    npm: /^(?:@[a-zA-Z0-9._-]+\/)?[a-zA-Z0-9][a-zA-Z0-9._-]*(?:@[a-zA-Z0-9.*^~+_-]+)?$/,
  };
  return value.length <= 240 && patterns[provider].test(value);
}
function command() {
  const value = $('package').value.trim();
  if (!valid(value)) return '';
  const pkg = quote(value);
  if (provider === 'docker') return `docker run --rm -it ${pkg}`;
  if (provider === 'brew') return `brew install ${pkg}`;
  if (provider === 'pip') {
    const setup = platform === 'linux'
      ? 'sudo apt-get update && sudo apt-get install -y python3-venv'
      : 'kl add python3';
    return `${setup} && python3 -m venv ~/playground-venv && . ~/playground-venv/bin/activate && python -m pip install ${pkg}`;
  }
  const setup = platform === 'linux' ? 'sudo apt-get update && sudo apt-get install -y nodejs npm && ' : '';
  return `${setup}npm install --prefix ~/playground ${pkg} && export PATH="$HOME/playground/node_modules/.bin:$PATH"`;
}
function updateCommand() {
  const cmd = command();
  $('command').textContent = cmd || 'Enter a package name to prepare its command.';
  $('copy').disabled = !cmd;
  $('package').setCustomValidity(cmd ? '' : 'Enter a package name, optionally with a version.');
}
function closeSuggestions() {
  clearTimeout(searchTimer);
  request?.abort();
  results = [];
  $('suggestions').hidden = true;
  $('package').setAttribute('aria-expanded', 'false');
  $('package').removeAttribute('aria-activedescendant');
  active = -1;
}
function setActive(index) {
  active = index;
  [...$('suggestions').children].forEach((item, i) => item.setAttribute('aria-selected', String(i === index)));
  if (index < 0) $('package').removeAttribute('aria-activedescendant');
  else {
    $('package').setAttribute('aria-activedescendant', `package-${index}`);
    $('suggestions').children[index].scrollIntoView({ block: 'nearest' });
  }
}
function selectPackage(index) {
  $('package').value = results[index].name;
  values[provider] = $('package').value;
  updateCommand();
  closeSuggestions();
  $('package').focus();
}
function showSuggestions(items) {
  results = [...new Map(items.map((item) => [item.name, item])).values()].slice(0, 10);
  $('suggestions').replaceChildren();
  results.forEach((item, index) => {
    const li = document.createElement('li');
    li.id = `package-${index}`;
    li.setAttribute('role', 'option');
    li.setAttribute('aria-selected', 'false');
    const name = document.createElement('strong');
    name.textContent = item.name;
    li.append(name);
    if (item.description) {
      const description = document.createElement('small');
      description.textContent = item.description;
      li.append(description);
    }
    li.addEventListener('mousedown', (event) => event.preventDefault());
    li.addEventListener('click', () => selectPackage(index));
    $('suggestions').append(li);
  });
  active = -1;
  $('package').removeAttribute('aria-activedescendant');
  $('suggestions').hidden = results.length === 0;
  $('package').setAttribute('aria-expanded', String(results.length > 0));
}
async function json(url, signal) {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(`Registry returned ${response.status}`);
  return response.json();
}
async function search() {
  request?.abort();
  request = new AbortController();
  const { signal } = request;
  const query = $('package').value.trim().toLowerCase();
  const selectedProvider = provider;
  let matches = providers[provider].packages.filter((name) => name.includes(query)).map((name) => ({ name }));
  showSuggestions(matches);
  try {
    if (provider === 'brew') {
      // Homebrew exposes its complete name index with CORS. Cache it for this page
      // rather than downloading formula metadata on every keystroke.
      formulae ??= await json('https://formulae.brew.sh/api/formula.json', signal);
      matches = formulae.filter((item) => item.name.includes(query)).map((item) => ({ name: item.name, description: item.desc }));
    } else if (provider === 'npm' && query) {
      const data = await json(`https://registry.npmjs.org/-/v1/search?text=${encodeURIComponent(query)}&size=10`, signal);
      matches = data.objects.map(({ package: pkg }) => ({ name: pkg.name, description: pkg.description }));
    } else if (provider === 'pip' && query && valid(query)) {
      // PyPI has a CORS JSON lookup but no public prefix-search API. Include exact
      // registry matches alongside common packages without downloading its huge index.
      const data = await json(`https://pypi.org/pypi/${encodeURIComponent(query)}/json`, signal);
      matches.unshift({ name: data.info.name, description: data.info.summary });
    }
    // A response from an old tab/query must not overwrite the current dropdown.
    if (!signal.aborted && provider === selectedProvider && document.activeElement === $('package')) showSuggestions(matches);
  } catch (error) {
    if (error.name !== 'AbortError' && !signal.aborted && document.activeElement === $('package')) showSuggestions(matches);
  }
}
function changeSystem() {
  platform = $('platform').value;
  const engine = engines[platform];
  $('engine-link').textContent = `${engine.name} ↗`;
  $('engine-link').href = engine.home;
  $('open-vm').href = engine.url;
  $('vm-title').textContent = engine.title;
  $('empty-copy').textContent = `Start a ${platform === 'linux' ? 'Linux' : 'Darwin'} VM to try your package.`;
  // Keep both guests mounted when changing tabs so installed packages and running
  // commands survive a round trip between Linux and Darwin.
  frames.forEach((frame, key) => { frame.hidden = key !== platform; });
  $('empty').hidden = frames.has(platform);
  $('stop').hidden = !frames.has(platform);
  $('start').textContent = frames.has(platform) ? 'Focus VM' : 'Start VM';
  $('status').textContent = '';
  updateCommand();
}
function selectProvider(next) {
  values[provider] = $('package').value;
  provider = next;
  request?.abort();
  clearTimeout(searchTimer);
  closeSuggestions();
  document.querySelectorAll('[role="tab"]').forEach((tab) => {
    const selected = tab.dataset.provider === provider;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
  });
  $('package-panel').setAttribute('aria-labelledby', `tab-${provider}`);
  document.querySelector('label[for="package"]').textContent = providers[provider].label;
  $('package').value = values[provider];
  $('platform').disabled = provider === 'docker' || provider === 'brew';
  if (provider === 'docker') $('platform').value = 'linux';
  if (provider === 'brew') $('platform').value = 'mac';
  changeSystem();
}
function start() {
  if (!frames.has(platform)) {
    const frame = document.createElement('iframe');
    frame.title = `${engines[platform].name} ${engines[platform].title} virtual machine`;
    frame.src = engines[platform].url;
    frame.allow = 'fullscreen; clipboard-read; clipboard-write';
    frame.allowFullscreen = true;
    $('vm-container').append(frame);
    frames.set(platform, frame);
    changeSystem();
  }
  frames.get(platform).focus();
}
document.querySelectorAll('[role="tab"]').forEach((tab, index, tabs) => {
  tab.addEventListener('click', () => selectProvider(tab.dataset.provider));
  tab.addEventListener('keydown', (event) => {
    const direction = { ArrowRight: 1, ArrowLeft: -1, Home: -index, End: tabs.length - 1 - index }[event.key];
    if (direction === undefined) return;
    event.preventDefault();
    const next = tabs[(index + direction + tabs.length) % tabs.length];
    selectProvider(next.dataset.provider);
    next.focus();
  });
});
$('platform').addEventListener('change', changeSystem);
$('package').addEventListener('input', () => {
  updateCommand();
  $('status').textContent = '';
  request?.abort();
  closeSuggestions();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(search, 200);
});
$('package').addEventListener('focus', search);
$('package').addEventListener('blur', closeSuggestions);
$('package').addEventListener('keydown', (event) => {
  if (event.key === 'Escape') { request?.abort(); closeSuggestions(); }
  if (['ArrowDown', 'ArrowUp'].includes(event.key) && results.length) {
    event.preventDefault();
    $('suggestions').hidden = false;
    $('package').setAttribute('aria-expanded', 'true');
    setActive((active + (event.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length);
  }
  if (event.key === 'Enter' && active >= 0 && !$('suggestions').hidden) { event.preventDefault(); selectPackage(active); }
});
$('package-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const cmd = command();
  if (!cmd) return;
  try {
    await navigator.clipboard.writeText(cmd);
    $('status').textContent = 'Copied. Paste into the VM terminal and press Enter.';
  } catch {
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents($('command'));
    selection.removeAllRanges();
    selection.addRange(range);
    $('status').textContent = 'Copy the selected command, then paste into the VM terminal.';
  }
});
$('start').addEventListener('click', start);
$('boot').addEventListener('click', start);
$('stop').addEventListener('click', () => {
  frames.get(platform)?.remove();
  frames.delete(platform);
  changeSystem();
});
$('fullscreen').addEventListener('click', async () => {
  const vm = document.querySelector('.vm');
  if (vm.classList.contains('expanded')) {
    vm.classList.remove('expanded');
    $('fullscreen').textContent = 'Full screen';
    return;
  }
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.querySelector('.vm').requestFullscreen();
  } catch {
    // Embedded app browsers may disable the Fullscreen API. A viewport-sized VM
    // still provides the same usable terminal with an explicit exit control.
    vm.classList.add('expanded');
    $('fullscreen').textContent = 'Exit full screen';
  }
});
document.addEventListener('fullscreenchange', () => { $('fullscreen').textContent = document.fullscreenElement ? 'Exit full screen' : 'Full screen'; });
selectProvider('docker');

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && document.querySelector('.vm').classList.contains('expanded')) {
    document.querySelector('.vm').classList.remove('expanded');
    $('fullscreen').textContent = 'Full screen';
  }
});
