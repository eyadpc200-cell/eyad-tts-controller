// Drive the landing page's render() with a stub DOM: the studio button and the auto-redirect must follow
// the controller's own status response, and only a fresh https address may trigger a redirect.
//   node controller/manual_checks/check_landing_page.js
const fs = require('fs');
const path = require('path');

const els = {};
function el(id) {
  if (!els[id]) {
    const cls = new Set();
    els[id] = {id, textContent: '', style: {}, classList: {
      toggle: (c, on) => { on ? cls.add(c) : cls.delete(c); },
      contains: c => cls.has(c)
    }};
  }
  return els[id];
}
global.document = {getElementById: el};
global.localStorage = {getItem: () => null, setItem: () => {}, removeItem: () => {}};
global.setInterval = () => 0;
global.setTimeout = fn => { fn(); return 0; };      // run the 700 ms redirect immediately
global.clearTimeout = () => {};
global.fetch = async () => { throw new Error('no network in this test'); };
global.location = {href: '', replaced: '', replace(u) { this.replaced = u; }};

const appPy = fs.readFileSync(path.join(__dirname, '..', 'app.py'), 'utf8');
eval(appPy.split('<script>')[1].split('</script>')[0]);

const cases = [];
function check(name, cond, extra) { cases.push([name, cond, extra]); }
function resetNav() { location.href = ''; location.replaced = ''; }

// 1. still starting: nothing to do, no redirect
resetNav();
render({state: 'starting', stage: 2, gateway_offline: false, gateway_url: 'https://static.example'});
check('starting: progress message', el('message').textContent.includes('جاري تجهيز'), el('message').textContent);
check('starting: no studio button yet', el('open').classList.contains('hide'), el('open').classList);
check('starting: no redirect', location.replaced === '', location.replaced);

// 2. stale report: offline notice, no redirect even though the status carries an https url
resetNav();
render({state: 'ready', stage: 5, gateway_offline: true, gateway_url: 'https://stale.example'});
check('offline: message says the session is offline', el('message').textContent.includes('الجلسة مش متصلة'), el('message').textContent);
check('offline: no redirect even when the status says ready', location.replaced === '', location.replaced);
check('offline: studio button hidden', el('open').classList.contains('hide'), el('open').classList);
check('offline: key form offered as the escape hatch', !el('form').classList.contains('hide'), el('form').classList);

// 3. ready but a non-https address: no redirect, the manual button still works
resetNav();
render({state: 'ready', stage: 5, gateway_offline: false, gateway_url: 'http://insecure.example',
        gpu_status: 'ready', gpu_devices: [{name: 'Tesla T4', vram_allocated_mb: 7340}], gpu_count: 1,
        gateway_latency_ms: 184, lifecycle: {busy: false, seconds_left: 252}});
check('ready over http: no auto redirect', location.replaced === '', location.replaced);
check('ready: studio button visible as the fallback', !el('open').classList.contains('hide'), el('open').classList);
check('ready: latency rendered', el('latency').textContent === '184 ms', el('latency').textContent);
el('open').onclick();
check('ready: the manual button still opens the studio', location.href === 'http://insecure.example', location.href);

// 4. ready with no url in the status: no redirect
resetNav();
render({state: 'ready', stage: 5, gateway_offline: false});
check('ready without a url: no redirect', location.replaced === '', location.replaced);

// 5. ready with a fresh https report: redirect once, to that exact url
resetNav();
render({state: 'ready', stage: 5, gateway_offline: false, gateway_url: 'https://live.ngrok-free.app'});
check('ready: auto redirect to the reported https url', location.replaced === 'https://live.ngrok-free.app', location.replaced);
check('ready: message announces the redirect', el('message').textContent.includes('جاري تحويلك للاستوديو'), el('message').textContent);

// 6. the next poll on the same page load must not redirect again
location.replaced = '';
render({state: 'ready', stage: 5, gateway_offline: false, gateway_url: 'https://live.ngrok-free.app'});
check('only one redirect per page load', location.replaced === '', location.replaced);

let bad = 0;
for (const [n, ok, extra] of cases) { console.log((ok ? 'PASS ' : 'FAIL ') + n + (ok ? '' : '  ' + extra)); if (!ok) bad++; }
console.log('\nFAILURES:', bad ? bad : 'none');
process.exit(bad ? 1 : 0);
