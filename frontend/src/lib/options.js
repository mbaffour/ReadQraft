// Everything about the run options that is not drawing: no React, no browser, so
// it is tested with `node --test` (frontend/tests).

export function defaultOptions(cores = 4) {
  return {
    trimming_engine: "fastp",
    // Number boxes hold the text as typed; buildPayload turns it into numbers.
    phred_quality_threshold: "20",
    quality_trim_window: "4",
    minimum_read_length: "50",
    adapter_sequence: "",
    adapter_sequence_r2: "",
    auto_detect_adapters: true,
    // null = let fastp decide from the instrument signature.
    poly_g_trimming: null,
    poly_x_trimming: false,
    quality_encoding: "auto",
    unpaired_as_single_end: false,
    threads: String(Math.max(1, Math.min(8, cores || 4))),
    keep_intermediate_files: true,
    generate_methods_text: true,
    generate_checksums: true,
    checksum_read_files: false
  };
}

const preset = (quality, length, poly) => ({
  phred_quality_threshold: String(quality),
  quality_trim_window: "4",
  minimum_read_length: String(length),
  auto_detect_adapters: true,
  poly_g_trimming: poly ? true : null,
  poly_x_trimming: poly
});

export const PRESETS = [
  { name: "Illumina short-read default", help: "recommended for most short-read datasets", options: preset(20, 50, false) },
  { name: "Conservative trimming", help: "keeps more reads", options: preset(15, 30, false) },
  { name: "Strict trimming", help: "removes more low-quality sequence", options: preset(28, 75, true) },
  { name: "Light quality trimming", help: "adapters removed, only very poor quality trimmed, short reads kept", options: preset(10, 25, false) }
];

/** The preset the current settings are, so that an edited preset is no longer shown as chosen. */
export function matchingPreset(options) {
  const found = PRESETS.find((item) => Object.entries(item.options).every(([key, value]) => String(options[key]) === String(value)));
  return found ? found.name : null;
}

// The same limits as RunOptions in backend/app/models/schemas.py (checked by a test).
export const NUMBER_FIELDS = {
  phred_quality_threshold: { label: "Phred quality threshold", min: 0, max: 40 },
  minimum_read_length: { label: "Minimum read length", min: 1, max: 10000 },
  quality_trim_window: { label: "Quality trim window", min: 1, max: 1000 },
  threads: { label: "Thread count", min: 1, max: 128 }
};

// fastp exits on anything else (FASTP_QUALITY_MIN/MAX in backend/app/pipeline/commands.py, checked by a test).
export const FASTP_QUALITY = { min: 1, max: 30 };

/** The range of a number box for the engine that will run (REA-V1-01). */
export function numberLimits(key, engine) {
  return key === "phred_quality_threshold" && engine === "fastp" ? FASTP_QUALITY : NUMBER_FIELDS[key];
}

const ADAPTER_FIELDS = { adapter_sequence: "Adapter sequence", adapter_sequence_r2: "Read 2 adapter" };

/** One message per invalid setting, keyed by option name. */
export function validateOptions(options, engine) {
  const errors = {};
  for (const [key, { label, max: anyEngine }] of Object.entries(NUMBER_FIELDS)) {
    const { min, max } = numberLimits(key, engine);
    const text = String(options[key]).trim();
    if (!/^\d+$/.test(text) || Number(text) < min || Number(text) > max) {
      errors[key] = `${label} must be a whole number from ${min} to ${max}${max === anyEngine ? "" : " for fastp. Cutadapt (Advanced Mode) accepts 0 to 40"}.`;
    }
  }
  for (const [key, label] of Object.entries(ADAPTER_FIELDS)) {
    const text = options[key].trim().toUpperCase();
    if (!text) continue;
    if (!/^[ACGTN]+$/.test(text)) errors[key] = `${label} must contain only A, C, G, T or N.`;
    else if (text.length < 5 || text.length > 100) errors[key] = `${label} must be 5 to 100 bases long.`;
    else if (engine === "fastp" && text.includes("N")) errors[key] = `${label}: fastp does not accept N. Remove the N bases or choose Cutadapt.`;
  }
  if (options.adapter_sequence_r2.trim() && !options.adapter_sequence.trim()) {
    errors.adapter_sequence_r2 = "Give the read 1 adapter as well as the read 2 adapter.";
  }
  return errors;
}

/** The request body for valid options. */
export function buildPayload(options, mode) {
  const payload = { ...options, mode };
  for (const key of Object.keys(NUMBER_FIELDS)) payload[key] = Number(String(options[key]).trim());
  return payload;
}

/** Settings that change the result but have no control in Simple Mode (REA-R1-33). */
export function hiddenSettings(options, engine) {
  const base = defaultOptions();
  const cutadapt = engine === "cutadapt";
  const fastpOnly = cutadapt ? " (not applied by Cutadapt)" : "";
  const list = [];
  if (options.trimming_engine !== base.trimming_engine) list.push(`trimming engine ${options.trimming_engine}`);
  if (options.adapter_sequence.trim()) list.push(`adapter ${options.adapter_sequence.trim().toUpperCase()}`);
  if (options.adapter_sequence_r2.trim()) list.push(`read 2 adapter ${options.adapter_sequence_r2.trim().toUpperCase()}`);
  if (!options.auto_detect_adapters && !options.adapter_sequence.trim()) list.push("adapter trimming off");
  if (String(options.quality_trim_window) !== base.quality_trim_window) list.push(`quality trim window ${options.quality_trim_window} bp${fastpOnly}`);
  if (options.poly_g_trimming !== null) list.push(`poly-G trimming ${options.poly_g_trimming ? "on" : "off"}${fastpOnly}`);
  if (options.poly_x_trimming) list.push(`poly-X trimming on${fastpOnly}`);
  if (options.quality_encoding !== base.quality_encoding) list.push(`quality encoding ${options.quality_encoding}`);
  if (!options.keep_intermediate_files) list.push("FastQC archives removed");
  if (!options.generate_methods_text) list.push("no methods text");
  if (!options.generate_checksums) list.push("no checksums");
  if (options.checksum_read_files) list.push("read files hashed");
  return list;
}

/** Put every setting without a Simple Mode control back to its default. */
export function resetHidden(options) {
  const { phred_quality_threshold, minimum_read_length, unpaired_as_single_end, threads } = options;
  return { ...defaultOptions(), phred_quality_threshold, minimum_read_length, unpaired_as_single_end, threads };
}

// What the quality threshold does is not the same on both engines (REA-R1-21).
export function qualityHelp(engine) {
  return engine === "cutadapt"
    ? "low-quality 3-prime ends are trimmed back; a short dip in the middle of a read is kept"
    : "each read is cut at the first place where the average quality in a sliding window drops below this value";
}

/** The `detail` of a failed API call as a sentence. FastAPI sends a list for invalid settings. */
export function describeApiError(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        const key = item.loc?.at(-1);
        const label = NUMBER_FIELDS[key]?.label || ADAPTER_FIELDS[key];
        const text = String(item.msg || "is not valid").replace(/^Value error, /, "").replace(/^Input should be/, "must be");
        const sentence = label ? `${label} ${text}` : text;
        return sentence.endsWith(".") ? sentence : `${sentence}.`;
      })
      .join(" ");
  }
  return "The request was not accepted.";
}

/** Why Run is not available, or null. */
export function runBlocker({ connected, toolsReady, uploading, running, files, runnable, errors }) {
  if (running) return "An analysis is running.";
  if (uploading) return "Files are still being added.";
  if (!connected) return "The local backend is not available yet.";
  if (!toolsReady) return "Required tools are missing; see Tool setup above.";
  if (!files) return "Add FASTQ files to start.";
  if (!runnable) return "No sample can be run yet: add the missing mate files, or tick 'Analyse files without a mate as single-end'.";
  const messages = Object.values(errors);
  return messages.length ? messages.join(" ") : null;
}

export function formatBytes(bytes) {
  const units = ["B", "kB", "MB", "GB", "TB"];
  let value = bytes;
  let index = 0;
  while (value >= 1000 && index < units.length - 1) {
    value /= 1000;
    index += 1;
  }
  return `${index && value < 100 ? value.toFixed(1) : Math.round(value)} ${units[index]}`;
}
