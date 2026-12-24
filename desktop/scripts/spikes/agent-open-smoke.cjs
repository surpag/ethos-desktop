/**
 * Agent 主动展开面板 + 首次导航的 E2E 验收（真实 Electron + 真实 Python 工具链）。
 *
 * 链路：`BrowserToolSet → BrowserService → BrowserRpcClient → HTTP → BrowserManager
 *      → WebContentsView → Chromium`，页面是本脚本自己起的固定测试页。
 *
 * 与 `e2e-smoke.cjs` 的区别：这里**初始状态是面板关闭、零标签页**，
 * 并且主窗口加载的是真实 `preload.js` + 一个模拟面板行为的 harness 页面
 * （收到 `browser:open-request` 后上报视口矩形，和真实 `BrowserPanel` 一致）。
 *
 * 覆盖：
 *   A1 零标签页起点（no_active_tab）
 *   A2 open_url 自动建页并导航
 *   A3 导航后取到真实快照
 *   A4 通过 ref 完成真实点击
 *   A5 面板关闭、已有标签页时复用
 *   A6 面板已打开时再次导航不产生重复标签页
 *   A7 目标打不开时返回真实错误
 *   控制权：用户接管后拒绝 Agent、释放后立即可用
 *   面板：open-request 到达时主进程里已有目标标签页（React 不会补空白页）
 *
 * 用法（先 `npm run build`）：
 *   npx electron scripts/spikes/agent-open-smoke.cjs
 */

const http = require("node:http");
const path = require("node:path");
const { spawn } = require("node:child_process");

const { app, BrowserWindow } = require("electron");
const { BrowserManager } = require("../../dist/main/browser/browser-manager");
const { registerBrowserIpc } = require("../../dist/main/browser/browser-ipc");
const { startBrowserRpcServer } = require("../../dist/main/browser/browser-rpc-server");

const PRELOAD = path.join(__dirname, "../../dist/preload.js");
const PYTHON = path.join(__dirname, "../../../backend-py/.venv/Scripts/python.exe");
const BACKEND_DIR = path.join(__dirname, "../../../backend-py");
const RUN_A = "agent-open-run";
const RUN_B = "agent-open-run-2";

const checks = [];
const timeout = setTimeout(() => report("timeout"), 240000);

function check(name, ok, detail) {
  checks.push({ name, ok: Boolean(ok), ...(detail === undefined ? {} : { detail }) });
}

function report(fatal) {
  clearTimeout(timeout);
  const failed = checks.filter((item) => !item.ok);
  process.stdout.write(
    "\nAGENT_OPEN_RESULT " +
      JSON.stringify({
        ok: !fatal && failed.length === 0,
        fatal: fatal || "",
        total: checks.length,
        failed: failed.length,
        checks,
      }) +
      "\n",
  );
  app.exit(!fatal && failed.length === 0 ? 0 : 1);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function waitFor(predicate, ms = 20000) {
  return new Promise((resolve) => {
    const deadline = Date.now() + ms;
    const tick = () => {
      if (predicate()) return resolve(true);
      if (Date.now() > deadline) return resolve(false);
      setTimeout(tick, 100);
    };
    tick();
  });
}

const START_PAGE = `<!doctype html><html><head><meta charset="utf-8"><title>Agent 打开测试页</title></head>
<body style="font:16px system-ui;padding:24px">
  <h1>Agent 打开测试页</h1>
  <p id="status">初始状态</p>
  <button id="act">点击我</button>
  <input id="q" placeholder="关键词">
  <a id="to-second" href="/second">去第二页</a>
  <script>
    document.getElementById('act').addEventListener('click', function () {
      document.getElementById('status').textContent = '已点击';
      document.title = '已点击-1';
    });
  </script>
</body></html>`;

const SECOND_PAGE = `<!doctype html><html><head><meta charset="utf-8"><title>Agent 第二页</title></head>
<body style="font:16px system-ui;padding:24px">
  <h1>Agent 第二页</h1>
  <a href="/start">回首页</a>
</body></html>`;

/**
 * 模拟真实 `BrowserPanel` 的两个关键行为：
 * 1. 收到 `browser:open-request` 就上报视口矩形（真实面板是量占位 div 的 rect）；
 * 2. 再去主进程要一份**权威状态**——这正是修复竞态后 React 会做的事，
 *    测试据此断言「展开时目标标签页已经存在」。
 */
const HARNESS_PAGE = `<!doctype html><html><head><meta charset="utf-8"><title>面板 harness</title></head>
<body style="font:14px system-ui;padding:16px">
  <p>browser panel harness</p>
  <script>
    window.__openRequests = 0;
    window.__stateAtOpen = null;
    window.__bridgeAvailable = Boolean(window.ethosBrowser && window.ethosBrowser.onOpenRequest);
    var bridge = window.ethosBrowser;
    if (bridge && typeof bridge.onOpenRequest === 'function') {
      bridge.onOpenRequest(function () {
        window.__openRequests += 1;
        bridge.command('state').then(function (res) {
          window.__stateAtOpen = res && res.ok ? res.result : null;
        });
        bridge.command('view.set', { bounds: { x: 620, y: 56, width: 460, height: 640 } });
      });
    }
  </script>
</body></html>`;

function startFixtureServer() {
  const server = http.createServer((req, res) => {
    const url = new URL(req.url || "/", "http://127.0.0.1");
    res.setHeader("content-type", "text/html; charset=utf-8");
    if (url.pathname === "/second") {
      res.end(SECOND_PAGE);
      return;
    }
    if (url.pathname === "/__harness") {
      res.end(HARNESS_PAGE);
      return;
    }
    res.end(START_PAGE);
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
}

/** 拿一个「立刻就会被拒绝」的地址：先占端口再关掉。 */
function deadUrl() {
  return new Promise((resolve) => {
    const server = http.createServer();
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      server.close(() => resolve(`http://127.0.0.1:${port}/nothing`));
    });
  });
}

function runProbe(env) {
  return new Promise((resolve) => {
    const child = spawn(PYTHON, ["scripts/browser_agent_open_probe.py"], {
      cwd: BACKEND_DIR,
      env: { ...process.env, PYTHONPATH: path.join(BACKEND_DIR, "src"), ...env },
      windowsHide: true,
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => (stdout += chunk.toString()));
    child.stderr.on("data", (chunk) => (stderr += chunk.toString()));
    child.on("close", (code) => {
      const line = stdout
        .split(/\r?\n/)
        .filter((item) => item.startsWith("AGENT_OPEN_PROBE "))
        .pop();
      let result = null;
      try {
        result = line ? JSON.parse(line.slice("AGENT_OPEN_PROBE ".length)) : null;
      } catch {
        result = null;
      }
      resolve({ code, result, stdout: stdout.slice(-3000), stderr: stderr.slice(-3000) });
    });
  });
}

async function expectProbe(name, env, expectedCount) {
  const probe = await runProbe(env);
  check(`${name}-exited`, probe.code === 0, probe.result?.error || probe.stderr);
  check(`${name}-ok`, probe.result?.ok === true, probe.result?.error || probe.stderr);
  const cases = probe.result?.cases || [];
  check(`${name}-case-count`, cases.length === expectedCount, cases.map((item) => item.id));
  for (const item of cases) {
    check(`${item.id} ${item.name}`, item.ok === true, item.detail);
  }
  return probe;
}

function rpcCall(rpc, method, params, requestId) {
  return fetch(`${rpc.url}/rpc`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${rpc.token}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ method, params: params || {}, request_id: requestId }),
  }).then((response) => response.json());
}

function readHarness(win) {
  return win.webContents.executeJavaScript(
    "({ requests: window.__openRequests, state: window.__stateAtOpen, bridge: window.__bridgeAvailable })",
    true,
  );
}

/** harness 里的 `__stateAtOpen` 是异步填的，轮询到条件满足再断言。 */
async function waitForHarness(win, predicate, ms = 5000) {
  const deadline = Date.now() + ms;
  let snapshot = await readHarness(win);
  while (Date.now() < deadline) {
    if (predicate(snapshot)) return snapshot;
    await sleep(100);
    snapshot = await readHarness(win);
  }
  return snapshot;
}

app.whenReady().then(async () => {
  const fixture = await startFixtureServer();
  const origin = `http://127.0.0.1:${fixture.port}`;
  const unreachable = await deadUrl();

  const rpc = await startBrowserRpcServer();
  const win = new BrowserWindow({
    width: 1200,
    height: 820,
    show: false,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      preload: PRELOAD,
    },
  });
  await win.loadURL(`${origin}/__harness`);
  const manager = new BrowserManager(win);
  const disposeIpc = registerBrowserIpc(win, manager);
  rpc.attach(manager);

  const harness = await readHarness(win);
  check("harness-bridge-available", harness.bridge === true, harness);
  check("initial-zero-tabs", manager.state().tabs.length === 0, manager.state());
  check("initial-panel-closed", manager.state().visible === false, manager.state());

  const env = {
    ETHOS_BROWSER_RPC_URL: rpc.url,
    ETHOS_BROWSER_RPC_TOKEN: rpc.token,
    AGENT_OPEN_ORIGIN: origin,
    AGENT_OPEN_RUN_ID: RUN_A,
  };

  // ── A1~A4：面板关闭 + 零标签页，Agent 直接打开网页 ────────────────────
  await expectProbe("cold", { ...env, AGENT_OPEN_PHASE: "cold" }, 4);

  const afterCold = await waitFor(() => manager.state().visible === true, 5000);
  const coldState = manager.state();
  check("panel-opened-by-agent", afterCold, coldState);
  check("single-tab-created", coldState.tabs.length === 1, coldState.tabs);
  check(
    "tab-url-matches-target",
    String(coldState.tabs[0]?.url || "").includes("/start"),
    coldState.tabs[0],
  );

  const harnessAfterCold = await waitForHarness(
    win,
    (item) => item.requests >= 1 && item.state !== null,
  );
  check(
    "open-request-delivered",
    harnessAfterCold.requests === 1,
    harnessAfterCold.requests,
  );
  // 关键断言：收到展开请求的那一刻，主进程里**已经有**这个标签页（且已激活）。
  // 真实面板以「tabs.length」判断是否需要补默认页，因此不会再建一个空白页。
  // 此刻 URL 还是空的——导航紧接着才开始，所以这里只校验标签页本身。
  check(
    "authoritative-state-has-tab-at-open",
    Array.isArray(harnessAfterCold.state?.tabs) &&
      harnessAfterCold.state.tabs.length === 1 &&
      harnessAfterCold.state.activeTabId === harnessAfterCold.state.tabs[0]?.tabId,
    harnessAfterCold.state,
  );
  check(
    "no-blank-tab-after-open",
    manager.state().tabs.length === 1 &&
      !manager.state().tabs.some((tab) => !tab.url),
    manager.state().tabs,
  );

  // ── A5：面板关闭、已有标签页 → 复用，不新建 ──────────────────────────
  const tabBeforeReuse = manager.state().activeTabId;
  manager.setViewport(null);
  check("panel-closed-before-reuse", manager.state().visible === false, manager.state().visible);

  await expectProbe(
    "reuse",
    { ...env, AGENT_OPEN_PHASE: "reuse", AGENT_OPEN_EXPECT_TAB: String(tabBeforeReuse || "") },
    1,
  );

  const reuseState = manager.state();
  check("reuse-keeps-tab-id", reuseState.activeTabId === tabBeforeReuse, {
    before: tabBeforeReuse,
    after: reuseState.activeTabId,
  });
  check("reuse-does-not-add-tab", reuseState.tabs.length === 1, reuseState.tabs);
  const harnessAfterReuse = await waitForHarness(win, (item) => item.requests >= 2);
  check("open-request-emitted-again", harnessAfterReuse.requests === 2, harnessAfterReuse.requests);
  check("panel-reopened-on-reuse", manager.state().visible === true, manager.state().visible);

  // ── A6：面板已打开时再次导航，不产生重复标签页 ───────────────────────
  await expectProbe(
    "again",
    { ...env, AGENT_OPEN_PHASE: "again", AGENT_OPEN_EXPECT_TAB: String(tabBeforeReuse || "") },
    1,
  );
  check("again-keeps-single-tab", manager.state().tabs.length === 1, manager.state().tabs);

  // ── 控制权：用户接管 → 拒绝；释放 → 下一个 run 立即可用 ──────────────
  manager.userTakeover();
  const blocked = await rpcCall(rpc, "page.snapshot", {}, RUN_A);
  check(
    "user-takeover-blocks-agent",
    blocked.ok === false && blocked.error?.code === "user_took_control",
    blocked,
  );

  await sleep(1800);
  const regrant = await rpcCall(rpc, "page.snapshot", {}, RUN_A);
  check("agent-regrants-after-guard", regrant.ok === true, regrant);
  const released = await rpcCall(rpc, "control.release", {}, RUN_A);
  check(
    "release-acknowledged",
    released.ok === true && released.result?.released === true,
    released,
  );
  check("state-back-to-user", manager.state().control.owner === "user", manager.state().control);
  const nextRun = await rpcCall(rpc, "page.snapshot", {}, RUN_B);
  check(
    "next-run-operates-immediately",
    nextRun.ok === true && manager.state().control.requestId === RUN_B,
    { ok: nextRun.ok, control: manager.state().control },
  );

  // ── A7：导航失败返回真实错误（放在最后：目标页会变成错误页） ───────────
  await expectProbe(
    "fail",
    { ...env, AGENT_OPEN_PHASE: "fail", AGENT_OPEN_DEAD_URL: unreachable, AGENT_OPEN_RUN_ID: RUN_B },
    1,
  );

  check("still-single-tab", manager.state().tabs.length === 1, manager.state().tabs);

  try {
    rpc.dispose();
    disposeIpc();
    manager.dispose();
    win.destroy();
  } catch {
    /* 清理失败不影响结论 */
  }
  fixture.server.close();
  report("");
});
