// The real page (src/App.jsx, built by Vite) in jsdom, with a fake backend behind
// fetch and XMLHttpRequest. It sees what is on the page and what is sent, not layout.
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test, { afterEach, before } from "node:test";
import { JSDOM } from "jsdom";
import { build } from "vite";

const frontend = fileURLToPath(new URL("..", import.meta.url));
let script;
let window;

before(async () => {
  const result = await build({
    root: frontend,
    logLevel: "silent",
    build: { write: false, minify: false, rollupOptions: { input: "src/App.jsx", output: { format: "iife" } } }
  });
  script = result.output.find((item) => item.type === "chunk").code;
});

afterEach(() => window?.close());

/** Open the page. `calls` lists the requests, `uploads` the uploads still waiting for an answer. */
async function openPage(engine = "fastp") {
  const dom = new JSDOM('<div id="root"></div>', { url: "http://127.0.0.1/", runScripts: "outside-only" });
  window = dom.window;
  const calls = [];
  const uploads = [];
  const projects = new Map();

  window.fetch = async (url, { method = "GET" } = {}) => {
    const path = new URL(url).pathname;
    calls.push(`${method} ${path}`);
    let body;
    if (path === "/api/health") body = { version: "test" };
    else if (path === "/api/tools") body = { tools: [{ name: engine, available: true }], required_missing: [] };
    else if (method === "POST" && path === "/api/projects") {
      body = { project_id: `project${projects.size + 1}` };
      projects.set(body.project_id, []);
    } else throw new Error(`Unexpected request: ${method} ${path}`);
    return { ok: true, json: async () => body };
  };

  window.XMLHttpRequest = class {
    upload = {};
    setRequestHeader() {}
    open(method, url) {
      this.path = new URL(url).pathname;
      calls.push(`${method} ${this.path}`);
    }
    send(form) {
      this.names = form.getAll("files").map((file) => file.name);
      uploads.push(this);
    }
    progress(loaded, total) {
      this.upload.onprogress({ lengthComputable: true, loaded, total });
    }
    finish() {
      const project = this.path.split("/")[3];
      const names = projects.get(project);
      names.push(...this.names);
      const samples = names.map((name) => ({ sample_id: name.split(".")[0], r1_file: name, r2_file: null, status: "single-end", warnings: [] }));
      this.status = 200;
      this.responseText = JSON.stringify({ project_id: project, files: [], samples, warnings: [] });
      uploads.splice(uploads.indexOf(this), 1);
      this.onload();
    }
    fail() {
      uploads.splice(uploads.indexOf(this), 1);
      this.onerror();
    }
  };

  window.eval(script);
  await until(() => text().includes("Connected"));
  return { calls, uploads };
}

const text = () => window.document.body.textContent;
const button = (label) => [...window.document.querySelectorAll("button")].find((item) => item.textContent.trim() === label);
const files = (sizes) => Object.entries(sizes).map(([name, size]) => new window.File(["x".repeat(size)], name));
const samples = () => [...window.document.querySelectorAll("table tbody tr td:first-child")].map((cell) => cell.textContent);

const qualityBox = () => window.document.querySelector(".options input[type=number]");

function type(box, value) {
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(box, value);
  box.dispatchEvent(new window.Event("input", { bubbles: true }));
}

async function until(condition) {
  for (let tries = 0; tries < 1000; tries += 1) {
    if (condition()) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.fail(`Timed out waiting for ${condition}`);
}

/** Press a button that opens the file dialog, and close the dialog with these files. */
function pick(label, sizes) {
  const picker = window.document.querySelector("#fastq-picker");
  let opened = false;
  picker.addEventListener("click", () => (opened = true), { once: true });
  button(label).click();
  assert.ok(opened, `"${label}" opens the file dialog`);
  Object.defineProperty(picker, "files", { configurable: true, value: files(sizes) });
  picker.dispatchEvent(new window.Event("change", { bubbles: true }));
}

function drop(sizes) {
  const event = new window.Event("drop", { bubbles: true, cancelable: true });
  event.dataTransfer = { files: files(sizes) };
  window.document.querySelector(".dropzone").dispatchEvent(event);
}

async function add(page, label, sizes) {
  pick(label, sizes);
  await until(() => page.uploads.length === 1);
  page.uploads[0].finish();
  await until(() => !button("Choose files").disabled);
}

// REA-R1-15
test("New analysis starts a separate project and keeps the old one", async () => {
  const page = await openPage();
  await add(page, "New analysis", { "PhageA.fastq": 10 });
  assert.deepEqual(samples(), ["PhageA"]);

  await add(page, "New analysis", { "PhageB.fastq": 10 });
  assert.deepEqual(samples(), ["PhageB"], "the samples of the old project are not mixed in");

  await add(page, "Choose files", { "PhageC.fastq": 10 });
  assert.deepEqual(samples(), ["PhageB", "PhageC"], "Choose files adds to the current project");

  assert.deepEqual(page.calls.filter((call) => !/health|tools/.test(call)), [
    "POST /api/projects", "POST /api/projects/project1/files",
    "POST /api/projects", "POST /api/projects/project2/files",
    "POST /api/projects/project2/files"
  ]);
});

// REA-R1-15
test("closing the New analysis dialog without files changes nothing", async () => {
  const page = await openPage();
  await add(page, "New analysis", { "PhageA.fastq": 10 });
  const calls = page.calls.length;
  pick("New analysis", {});
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(page.calls.length, calls);
  assert.deepEqual(samples(), ["PhageA"]);
  // Browsers may also send no event at all. Either way the cancelled "new" must
  // not stick to the files that are added next.
  button("New analysis").click();
  drop({ "PhageB.fastq": 10 });
  await until(() => page.uploads.length === 1);
  assert.equal(page.uploads[0].path, "/api/projects/project1/files");
});

// REA-R1-20
test("adding files shows how far the copy is, and holds the controls until it ends", async () => {
  const page = await openPage();
  await add(page, "Choose files", { "PhageA.fastq": 10 });
  assert.equal(button("Run").disabled, false);

  pick("Choose files", { "PhageB.fastq": 1500, "PhageC.fastq": 500 });
  await until(() => page.uploads.length === 1);
  const status = () => window.document.querySelector(".uploading")?.textContent;
  const bar = () => window.document.querySelector('.uploading [role="progressbar"]').getAttribute("aria-valuenow");
  await until(() => status() === "Copying 2 file(s), 2.0 kB: 0 %");
  page.uploads[0].progress(400, 1000);
  await until(() => status() === "Copying 2 file(s), 2.0 kB: 40 %");
  assert.equal(bar(), "40");
  for (const label of ["New analysis", "Choose files", "Run", "Remove these files and start over"]) {
    assert.equal(button(label).disabled, true, `${label} waits`);
  }
  assert.match(text(), /Files are still being added/);
  drop({ "PhageD.fastq": 10 });
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(page.uploads.length, 1, "a drop during a copy starts no second one");

  page.uploads[0].progress(1000, 1000);
  await until(() => status() === "Saving and checking 2 file(s), 2.0 kB...");
  page.uploads[0].finish();
  await until(() => !window.document.querySelector(".uploading"));
  assert.deepEqual(samples(), ["PhageA", "PhageB", "PhageC"]);
  assert.equal(button("Run").disabled, false);
});

// REA-R1-20
test("a copy that fails says so and gives the controls back", async () => {
  const page = await openPage();
  pick("Choose files", { "PhageA.fastq": 10 });
  await until(() => page.uploads.length === 1);
  page.uploads[0].fail();
  await until(() => window.document.querySelector('[role="alert"]'));
  assert.match(text(), /Could not add those files: the local backend did not answer/);
  assert.equal(window.document.querySelector(".uploading"), null);
  assert.equal(button("Choose files").disabled, false);
});

// REA-V1-01
test("the page refuses a quality threshold that fastp cannot use", async () => {
  const page = await openPage();
  await add(page, "Choose files", { "PhageA.fastq": 10 });
  const box = qualityBox();
  assert.deepEqual([box.min, box.max], ["1", "30"]);
  type(box, "35");
  await until(() => button("Run").disabled);
  assert.match(window.document.querySelector(".field-error").textContent, /from 1 to 30 for fastp/);
});

// REA-V2-01
test("the workflow summary does not promise quality trimming at threshold 0", async () => {
  const page = await openPage("cutadapt");
  await add(page, "Choose files", { "PhageA.fastq": 10 });
  assert.match(text(), /cutadapt -q 20 \(3' quality trim\)/);
  type(qualityBox(), "0");
  await until(() => text().includes("cutadapt -q 0"));
  assert.match(text(), /cutadapt -q 0 \(no quality trimming\)/);
});
