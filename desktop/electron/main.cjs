const { app, BrowserWindow, dialog, ipcMain, shell } = require("electron");
const { execFileSync, spawn, spawnSync } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const net = require("net");
const os = require("os");
const path = require("path");
const { classifyLink, isProjectId } = require("./links.cjs");

let backendProcess = null;
let backendPort = null;
// Per-launch shared secret so other local processes cannot drive the API (RQ-24).
const apiToken = crypto.randomBytes(24).toString("hex");

function findFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(address.port));
    });
    server.on("error", reject);
  });
}

function backendExecutable() {
  const resourceBackend = path.join(process.resourcesPath || "", "backend");
  const exe = process.platform === "win32" ? "readqraft-backend.exe" : "readqraft-backend";
  const candidate = path.join(resourceBackend, exe);
  return fs.existsSync(candidate) ? candidate : null;
}

function toolEnvironment() {
  const packagedArchive = path.join(process.resourcesPath || "", "tools", "readqraft-bio.tar.gz");
  const extracted = path.join(app.getPath("userData"), "tools", "readqraft-bio");
  const development = path.resolve(__dirname, "../../.tools/readqraft-bio");
  if (fs.existsSync(extracted)) return extracted;
  if (fs.existsSync(packagedArchive)) {
    const extractRoot = path.join(app.getPath("userData"), "tools");
    fs.mkdirSync(extractRoot, { recursive: true });
    execFileSync("tar", ["-xzf", packagedArchive, "-C", extractRoot], { stdio: "ignore" });
    return extracted;
  }
  if (fs.existsSync(development)) return development;
  return null;
}

function backendLogPath() {
  return path.join(app.getPath("userData"), "logs", "backend.log");
}

function backendLogTail(lines = 20) {
  try {
    return fs.readFileSync(backendLogPath(), "utf8").split(/\r?\n/).slice(-lines).join("\n");
  } catch {
    return "(no backend log was written)";
  }
}

function startBackend(port) {
  const toolEnv = process.env.READQRAFT_TOOL_ENV || toolEnvironment();
  const env = {
    ...process.env,
    READQRAFT_PORT: String(port),
    READQRAFT_API_TOKEN: apiToken,
    // Never turn mock mode on for an end user. A missing tool environment must
    // surface as a clear "required tool not found" error, not as fabricated output.
    // Only a developer who exported READQRAFT_ALLOW_MOCK_TOOLS=1 gets mock mode.
    READQRAFT_ALLOW_MOCK_TOOLS: process.env.READQRAFT_ALLOW_MOCK_TOOLS === "1" ? "1" : "0"
  };
  if (toolEnv) {
    env.READQRAFT_TOOL_ENV = toolEnv;
  }
  const executable = backendExecutable();
  if (executable) {
    backendProcess = spawn(executable, ["--host", "127.0.0.1", "--port", String(port)], { env, stdio: "pipe" });
  } else {
    const backendDir = path.resolve(__dirname, "../../backend");
    backendProcess = spawn(process.env.PYTHON || "python3", ["-m", "app.serve", "--host", "127.0.0.1", "--port", String(port)], {
      cwd: backendDir,
      env,
      stdio: "pipe"
    });
  }
  // console=False in the PyInstaller spec means a backend that fails to start
  // would otherwise produce no diagnostics at all (RQ-29).
  try {
    fs.mkdirSync(path.dirname(backendLogPath()), { recursive: true });
    fs.writeFileSync(backendLogPath(), `ReadQraft backend started ${new Date().toISOString()}\n`);
    const append = (chunk) => {
      try {
        fs.appendFileSync(backendLogPath(), chunk);
      } catch {
        // logging must never break the app
      }
    };
    backendProcess.stdout?.on("data", append);
    backendProcess.stderr?.on("data", append);
  } catch {
    // logging must never break the app
  }
  backendProcess.on("exit", (code) => {
    if (code !== 0 && !app.isQuitting) {
      console.error(`ReadQraft backend exited with code ${code}`);
    }
  });
}

async function waitForBackend(port) {
  const url = `http://127.0.0.1:${port}/api/health`;
  for (let attempt = 0; attempt < 80; attempt += 1) {
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch {
      // wait and retry
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error("Backend did not become ready.");
}

// The same rule as data_root() in backend/app/config.py.
function dataRoot() {
  const configured = process.env.READQRAFT_DATA_DIR;
  if (configured) return path.resolve(configured.replace(/^~(?=$|[\\/])/, os.homedir()));
  return path.join(os.homedir(), ".readqraft", "projects");
}

ipcMain.handle("readqraft:show-project-folder", (_event, projectId) => {
  if (!isProjectId(projectId)) return false;
  const folder = path.join(dataRoot(), projectId, "trimmed");
  if (!fs.existsSync(folder)) return false;
  shell.showItemInFolder(folder);
  return true;
});

// A report is somebody else's HTML: its own window, without the preload or the
// arguments that carry the API token.
function openReport(url, apiOrigin) {
  const report = new BrowserWindow({
    width: 1200,
    height: 860,
    title: "ReadQraft report",
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true }
  });
  guardNavigation(report, apiOrigin);
  report.loadURL(url);
}

// Links must never replace the app window: there is no Back button (REA-R1-13).
function guardNavigation(win, apiOrigin) {
  const follow = (url) => {
    const kind = classifyLink(url, apiOrigin);
    if (kind === "report") openReport(url, apiOrigin);
    else if (kind === "download") win.webContents.downloadURL(url);
    else if (kind === "external") shell.openExternal(url);
  };
  win.webContents.setWindowOpenHandler(({ url }) => {
    follow(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, url) => {
    // Reloading the page itself is fine.
    if (url.split("#")[0] === win.webContents.getURL().split("#")[0]) return;
    event.preventDefault();
    follow(url);
  });
}

async function createWindow() {
  // Opening a second window (macOS Dock) uses the backend that is already running.
  const port = backendPort || (await findFreePort());
  if (!backendPort) startBackend(port);
  backendPort = port;
  try {
    await waitForBackend(port);
  } catch (error) {
    dialog.showErrorBox(
      "ReadQraft backend did not start",
      `${error.message}\n\nLast lines of ${backendLogPath()}:\n${backendLogTail()}\n\nOpen docs/troubleshooting.md for setup help.`
    );
  }

  const win = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 980,
    minHeight: 700,
    title: "ReadQraft",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      additionalArguments: [`--readqraft-api=http://127.0.0.1:${port}`, `--readqraft-token=${apiToken}`]
    }
  });

  guardNavigation(win, `http://127.0.0.1:${port}`);

  if (process.argv.includes("--dev")) {
    await win.loadURL(process.env.READQRAFT_FRONTEND_URL || "http://127.0.0.1:5173");
  } else {
    await win.loadFile(path.join(process.resourcesPath, "frontend", "index.html"));
  }
}

app.whenReady().then(createWindow);

app.on("activate", () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow();
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("before-quit", () => {
  app.isQuitting = true;
  if (!backendProcess || backendProcess.exitCode !== null) return;
  if (process.platform === "win32") {
    // kill() ends only the backend on Windows and would leave a running tool behind.
    spawnSync("taskkill", ["/PID", String(backendProcess.pid), "/T", "/F"], { stdio: "ignore" });
  } else {
    // The backend stops its tools when it is told to terminate.
    backendProcess.kill();
  }
});
