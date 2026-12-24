const assert = require("node:assert/strict");
const test = require("node:test");
const { classifyLink, isProjectId } = require("../electron/links.cjs");

const API = "http://127.0.0.1:5123";
const kind = (url) => classifyLink(url, API);

test("reports open in their own window and files are downloaded", () => {
  assert.equal(kind(`${API}/api/projects/rq_0123456789ab/reports/multiqc/multiqc_report.html?token=x`), "report");
  assert.equal(kind(`${API}/api/projects/rq_0123456789ab/files/trimmed/A.trimmed.fastq.gz?token=x`), "download");
  assert.equal(kind(`${API}/api/projects/rq_0123456789ab/download?token=x`), "download");
});

test("web links go to the browser, never with the token", () => {
  assert.equal(kind("https://multiqc.info/"), "external");
  assert.equal(kind("https://example.org/?token=x"), "blocked");
});

test("everything else is blocked", () => {
  for (const url of [`${API}/api/tools?token=x`, "http://127.0.0.1:9999/", "http://localhost:1/", "file:///etc/passwd", "javascript:alert(1)", "nonsense"]) {
    assert.equal(kind(url), "blocked", url);
  }
});

test("only real project ids become a folder", () => {
  assert.ok(isProjectId("rq_0123456789ab"));
  for (const value of ["../x", "rq_../../etc", "", null, "rq_0123456789ab/.."]) assert.ok(!isProjectId(value));
});
