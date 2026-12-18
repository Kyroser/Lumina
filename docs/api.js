/* Lumina dashboard — static config, encrypted bundle fetch, GitHub command API.
 *
 * The dashboard is a static page on GitHub Pages. It cannot run GitHub Actions
 * directly. Instead, every admin action writes a small JSON "command file":
 *
 *   PUT https://api.github.com/repos/{repo}/contents/{commands_dir}/cmd_<ts>_<rand>.json
 *
 * with a fine-grained Personal Access Token that has "Contents: Read and write"
 * on this repository only. The workflow ".github/workflows/commands.yml" runs
 * on push to data/commands/*.json and applies the command.
 *
 * The token lives ONLY in this browser's localStorage (key: lumina_token). It
 * is never committed and never embedded in the built site.
 */
(function (global) {
  'use strict';

  var TOKEN_KEY = 'lumina_token';
  var REPO_KEY = 'lumina_repo';
  var BRANCH_KEY = 'lumina_branch';
  var API_BASE = 'https://api.github.com';

  var DEFAULT_CONFIG = {
    repo: '',
    branch: 'main',
    bundle: 'data/lumina.enc.json',
    commands_dir: 'data/commands'
  };

  function safeGet(key) {
    try {
      return global.localStorage.getItem(key) || '';
    } catch (err) {
      return '';
    }
  }

  function safeSet(key, value) {
    try {
      if (value) {
        global.localStorage.setItem(key, value);
      } else {
        global.localStorage.removeItem(key);
      }
      return true;
    } catch (err) {
      return false;
    }
  }

  function getToken() {
    return safeGet(TOKEN_KEY).trim();
  }

  function setToken(value) {
    return safeSet(TOKEN_KEY, String(value || '').trim());
  }

  function getRepo(config) {
    var stored = safeGet(REPO_KEY).trim();
    if (stored) {
      return stored;
    }
    return String((config && config.repo) || '').trim();
  }

  function setRepo(value) {
    return safeSet(REPO_KEY, String(value || '').trim());
  }

  function getBranch(config) {
    var stored = safeGet(BRANCH_KEY).trim();
    if (stored) {
      return stored;
    }
    var fromConfig = String((config && config.branch) || '').trim();
    return fromConfig || 'main';
  }

  function setBranch(value) {
    return safeSet(BRANCH_KEY, String(value || '').trim());
  }

  function clearOverrides() {
    safeSet(REPO_KEY, '');
    safeSet(BRANCH_KEY, '');
  }

  /** Load config.json sitting next to index.html, then apply localStorage overrides. */
  async function loadConfig() {
    var config = {
      repo: DEFAULT_CONFIG.repo,
      branch: DEFAULT_CONFIG.branch,
      bundle: DEFAULT_CONFIG.bundle,
      commands_dir: DEFAULT_CONFIG.commands_dir
    };
    try {
      var response = await global.fetch('config.json?t=' + Date.now(), { cache: 'no-store' });
      if (response.ok) {
        var loaded = await response.json();
        if (loaded && typeof loaded === 'object') {
          if (loaded.repo) { config.repo = String(loaded.repo); }
          if (loaded.branch) { config.branch = String(loaded.branch); }
          if (loaded.bundle) { config.bundle = String(loaded.bundle); }
          if (loaded.commands_dir) { config.commands_dir = String(loaded.commands_dir); }
        }
      }
    } catch (err) {
      // config.json missing (local dev) -> defaults are fine
    }
    config.repo_effective = getRepo(config);
    config.branch_effective = getBranch(config);
    return config;
  }

  /** Fetch the encrypted bundle JSON. Throws a Persian Error with a hint. */
  async function fetchBundle(config) {
    var bundlePath = String((config && config.bundle) || DEFAULT_CONFIG.bundle);
    var response;
    try {
      response = await global.fetch(bundlePath + '?t=' + Date.now(), { cache: 'no-store' });
    } catch (err) {
      throw new Error('ارتباط با سرور برای خواندن بستهٔ داده برقرار نشد. اتصال اینترنت و آدرس صفحه را بررسی کن.');
    }
    if (response.status === 404) {
      throw new Error('بستهٔ رمزگذاری‌شده پیدا نشد. باید گردش‌کار Pages با کلید DASHBOARD_PASSPHRASE اجرا شده باشد.');
    }
    if (!response.ok) {
      throw new Error('خواندن بستهٔ داده ناموفق بود (کد ' + response.status + ').');
    }
    try {
      return await response.json();
    } catch (err) {
      throw new Error('فایل بستهٔ داده JSON معتبر نیست.');
    }
  }

  function utf8ToBase64(text) {
    var bytes = new TextEncoder().encode(String(text));
    var binary = '';
    for (var i = 0; i < bytes.length; i += 1) {
      binary += String.fromCharCode(bytes[i]);
    }
    return global.btoa(binary);
  }

  function randomToken(length) {
    var alphabet = 'abcdefghijklmnopqrstuvwxyz0123456789';
    var bytes = new Uint8Array(length);
    if (global.crypto && global.crypto.getRandomValues) {
      global.crypto.getRandomValues(bytes);
    } else {
      for (var j = 0; j < length; j += 1) {
        bytes[j] = Math.floor(Math.random() * 256);
      }
    }
    var out = '';
    for (var i = 0; i < length; i += 1) {
      out += alphabet.charAt(bytes[i] % alphabet.length);
    }
    return out;
  }

  function compactTimestamp(date) {
    // 2026-12-16T12:40:05.123Z -> 20261216T124005Z
    return date.toISOString().replace(/[-:]/g, '').replace(/\..*$/, 'Z');
  }

  function httpErrorMessage(status) {
    if (status === 401) {
      return 'توکن گیت‌هاب نامعتبر یا منقضی شده است (۴۰۱). در تنظیمات توکن جدید وارد کن.';
    }
    if (status === 403) {
      return 'توکن اجازهٔ نوشتن ندارد یا به محدودیت نرخ خورده است (۴۰۳). دسترسی Contents: Read and write را بررسی کن.';
    }
    if (status === 404) {
      return 'مخزن، شاخه یا مسیر پیدا نشد (۴۰۴). نام repo و branch را در تنظیمات بررسی کن.';
    }
    if (status === 409) {
      return 'فایل هم‌زمان تغییر کرد؛ دوباره تلاش کن (۴۰۹).';
    }
    if (status === 422) {
      return 'درخواست به گیت‌هاب نامعتبر بود (۴۲۲).';
    }
    return 'درخواست به گیت‌هاب ناموفق بود (کد ' + status + ').';
  }

  async function githubFetch(method, path, token, body) {
    var headers = {
      'Accept': 'application/vnd.github+json',
      'Authorization': 'Bearer ' + token,
      'X-GitHub-Api-Version': '2022-11-28'
    };
    var options = { method: method, headers: headers, cache: 'no-store' };
    if (body !== undefined && body !== null) {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    var response;
    try {
      response = await global.fetch(API_BASE + path, options);
    } catch (err) {
      throw new Error('ارتباط با GitHub برقرار نشد. اتصال اینترنت را بررسی کن.');
    }
    var data = null;
    try {
      data = await response.json();
    } catch (err) {
      data = null;
    }
    return { status: response.status, ok: response.ok, data: data };
  }

  /**
   * Commit one command file into the repository via the GitHub Contents API.
   * Throws a Persian Error on failure; resolves to { ok, file, path, commit }.
   */
  async function putCommand(config, action, params) {
    var token = getToken();
    if (!token) {
      throw new Error('توکن گیت‌هاب ثبت نشده است. به تب «تنظیمات» برو و یک توکن با دسترسی نوشتن وارد کن.');
    }
    var repo = getRepo(config);
    if (!repo || repo.indexOf('/') === -1) {
      throw new Error('نام مخزن (owner/repo) مشخص نیست. آن را در تب «تنظیمات» وارد کن.');
    }
    var branch = getBranch(config);
    var commandsDir = String((config && config.commands_dir) || DEFAULT_CONFIG.commands_dir).replace(/\/+$/, '');
    var now = new Date();
    var commandId = 'cmd_' + compactTimestamp(now).replace(/[^0-9A-Za-z]/g, '') + '_' + randomToken(5);
    var fileName = commandId + '.json';
    var command = {
      schema_version: 1,
      id: commandId,
      action: action,
      params: params || {},
      created_at: now.toISOString(),
      source: 'dashboard'
    };
    var body = {
      message: 'dashboard command: ' + action + ' (' + commandId + ')',
      content: utf8ToBase64(JSON.stringify(command)),
      branch: branch
    };
    var path = '/repos/' + repo + '/contents/' + commandsDir + '/' + fileName;
    var result = await githubFetch('PUT', path, token, body);
    if (!result.ok) {
      throw new Error(httpErrorMessage(result.status));
    }
    var commit = '';
    if (result.data && result.data.commit && result.data.commit.sha) {
      commit = String(result.data.commit.sha).slice(0, 10);
    }
    return { ok: true, file: fileName, path: commandsDir + '/' + fileName, commit: commit, status: result.status };
  }

  /** Verify that the token can read the configured repository. */
  async function checkRepo(config) {
    var token = getToken();
    if (!token) {
      return { ok: false, message: 'اول توکن را وارد و ذخیره کن.' };
    }
    var repo = getRepo(config);
    if (!repo || repo.indexOf('/') === -1) {
      return { ok: false, message: 'نام مخزن را به شکل owner/repo وارد کن.' };
    }
    var result = await githubFetch('GET', '/repos/' + repo, token, null);
    if (result.ok && result.data) {
      var permissions = result.data.permissions || {};
      var pushHint = permissions.push === true ? 'دسترسی نوشتن تأیید شد.' : 'توکن دسترسی خواندن دارد؛ برای ثبت فرمان به دسترسی نوشتن (Contents: Read and write) نیاز است.';
      return { ok: true, message: 'اتصال به مخزن ' + repo + ' برقرار است. ' + pushHint };
    }
    return { ok: false, message: httpErrorMessage(result.status) };
  }

  global.LuminaApi = {
    loadConfig: loadConfig,
    fetchBundle: fetchBundle,
    getToken: getToken,
    setToken: setToken,
    getRepo: getRepo,
    setRepo: setRepo,
    getBranch: getBranch,
    setBranch: setBranch,
    clearOverrides: clearOverrides,
    putCommand: putCommand,
    checkRepo: checkRepo
  };
})(window);
