import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import {
  FASTP_QUALITY, NUMBER_FIELDS, PRESETS, buildPayload, defaultOptions, describeApiError, formatBytes, hiddenSettings,
  matchingPreset, qualityHelp, resetHidden, runBlocker, validateOptions
} from "../src/lib/options.js";

const options = (change = {}) => ({ ...defaultOptions(4), ...change });

test("the defaults are valid and are sent as numbers", () => {
  assert.deepEqual(validateOptions(options(), "fastp"), {});
  const payload = buildPayload(options(), "simple");
  assert.equal(payload.phred_quality_threshold, 20);
  assert.equal(payload.threads, 4);
  assert.equal(payload.mode, "simple");
});

// REA-R1-16
test("out-of-range, empty and non-integer numbers are refused with the range", () => {
  for (const value of ["50", "", "-1", "2.5", "x"]) {
    const errors = validateOptions(options({ phred_quality_threshold: value }), "cutadapt");
    assert.equal(errors.phred_quality_threshold, "Phred quality threshold must be a whole number from 0 to 40.");
  }
});

// REA-V1-01
test("fastp takes a quality threshold of 1 to 30 only, Cutadapt 0 to 40", () => {
  const problem = (value, engine) => validateOptions(options({ phred_quality_threshold: value }), engine).phred_quality_threshold;
  for (const value of ["1", "30"]) assert.equal(problem(value, "fastp"), undefined);
  for (const value of ["0", "31", "40", "50"]) {
    assert.equal(problem(value, "fastp"), "Phred quality threshold must be a whole number from 1 to 30 for fastp. Cutadapt (Advanced Mode) accepts 0 to 40.");
  }
  for (const value of ["0", "40"]) assert.equal(problem(value, "cutadapt"), undefined);
  for (const preset of PRESETS) assert.deepEqual(validateOptions(options(preset.options), "fastp"), {});
  const commands = fs.readFileSync(new URL("../../backend/app/pipeline/commands.py", import.meta.url), "utf8");
  assert.match(commands, new RegExp(`FASTP_QUALITY_MIN = ${FASTP_QUALITY.min}\\nFASTP_QUALITY_MAX = ${FASTP_QUALITY.max}\\n`));
});

test("a 422 answer becomes a sentence, never [object Object]", () => {
  const detail = [{ type: "less_than_equal", loc: ["body", "phred_quality_threshold"], msg: "Input should be less than or equal to 40" }];
  assert.equal(describeApiError(detail), "Phred quality threshold must be less than or equal to 40.");
  assert.equal(
    describeApiError([{ loc: ["body", "adapter_sequence"], msg: "Value error, must contain only A, C, G, T or N." }]),
    "Adapter sequence must contain only A, C, G, T or N."
  );
  assert.equal(describeApiError("Project not found."), "Project not found.");
  assert.doesNotMatch(describeApiError({ a: 1 }), /object Object/);
});

test("the limits are the backend's", () => {
  const schema = fs.readFileSync(new URL("../../backend/app/models/schemas.py", import.meta.url), "utf8");
  for (const [key, { min, max }] of Object.entries(NUMBER_FIELDS)) {
    assert.match(schema, new RegExp(`${key}: int = Field\\(default=\\d+, ge=${min}, le=${max}\\)`));
  }
});

// REA-R1-18
test("adapters: N is only for Cutadapt, lower case is fine, read 2 needs read 1", () => {
  assert.match(validateOptions(options({ adapter_sequence: "ACGTNN" }), "fastp").adapter_sequence, /fastp does not accept N/);
  assert.deepEqual(validateOptions(options({ adapter_sequence: "ACGTNN" }), "cutadapt"), {});
  assert.deepEqual(validateOptions(options({ adapter_sequence: "agatcgg" }), "fastp"), {});
  assert.match(validateOptions(options({ adapter_sequence: "ACGU" }), "fastp").adapter_sequence, /only A, C, G, T/);
  assert.match(validateOptions(options({ adapter_sequence_r2: "ACGTA" }), "fastp").adapter_sequence_r2, /read 1/);
});

// REA-R1-33
test("Simple Mode shows, and can reset, settings made in Advanced Mode", () => {
  assert.deepEqual(hiddenSettings(options(), "fastp"), []);
  const changed = options({ trimming_engine: "cutadapt", adapter_sequence: "acgtacgtac", phred_quality_threshold: "25" });
  assert.deepEqual(hiddenSettings(changed, "cutadapt"), ["trimming engine cutadapt", "adapter ACGTACGTAC"]);
  const reset = resetHidden(changed);
  assert.deepEqual(hiddenSettings(reset, "fastp"), []);
  assert.equal(reset.phred_quality_threshold, "25");
});

// REA-R1-22
test("the Strict preset says what Cutadapt does not apply", () => {
  const strict = options(PRESETS.find((item) => item.name === "Strict trimming").options);
  assert.deepEqual(hiddenSettings(strict, "cutadapt"), [
    "poly-G trimming on (not applied by Cutadapt)", "poly-X trimming on (not applied by Cutadapt)"
  ]);
});

// REA-R1-39
test("a preset is shown as chosen only while its values are", () => {
  for (const preset of PRESETS) assert.equal(matchingPreset(options(preset.options)), preset.name);
  assert.equal(matchingPreset(options({ phred_quality_threshold: "21" })), null);
});

test("Run says why it is not available", () => {
  const ready = { connected: true, toolsReady: true, uploading: false, running: false, files: 1, runnable: 1, errors: {} };
  assert.equal(runBlocker(ready), null);
  assert.match(runBlocker({ ...ready, uploading: true }), /still being added/);
  assert.match(runBlocker({ ...ready, toolsReady: false }), /tools are missing/);
  assert.match(runBlocker({ ...ready, files: 0, runnable: 0 }), /Add FASTQ/);
  assert.match(runBlocker({ ...ready, runnable: 0 }), /missing mate/);
  assert.equal(runBlocker({ ...ready, errors: { a: "Bad value." } }), "Bad value.");
});

test("quality wording differs by engine", () => {
  assert.notEqual(qualityHelp("fastp"), qualityHelp("cutadapt"));
});

test("sizes", () => {
  assert.equal(formatBytes(512), "512 B");
  assert.equal(formatBytes(1_500_000), "1.5 MB");
  assert.equal(formatBytes(12_340_000_000), "12.3 GB");
});
