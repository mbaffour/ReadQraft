import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { Activity, Archive, Beaker, CheckCircle2, Copy, Download, FileDown, FolderOpen, Play, Square, Trash2, UploadCloud, Wrench } from "lucide-react";
import { api, apiBase, withToken } from "./api/client";
import {
  NUMBER_FIELDS, PRESETS, buildPayload, defaultOptions, formatBytes, hiddenSettings, matchingPreset, numberLimits,
  qualityHelp, resetHidden, runBlocker, validateOptions
} from "./lib/options";
import "./styles/main.css";

const CORES = navigator.hardwareConcurrency || 4;

// The current project survives a reload or an accidental navigation (REA-R1-13).
const SESSION_KEY = "readqraft.session";
const session = {
  read: () => {
    try {
      return JSON.parse(sessionStorage.getItem(SESSION_KEY)) || {};
    } catch {
      return {};
    }
  },
  write: (value) => {
    try {
      sessionStorage.setItem(SESSION_KEY, JSON.stringify(value));
    } catch {
      // without storage only the reload convenience is lost
    }
  }
};

const FINISHED = ["complete", "failed", "cancelled"];

function Term({ term, help }) {
  return (
    <span>
      {term} <span className="bracket">[{help}]</span>
    </span>
  );
}

function App() {
  const [backend, setBackend] = useState({ status: "Starting backend", health: null, tools: null, error: null });
  const [projectId, setProjectId] = useState(null);
  const [reads, setReads] = useState(null);
  const [uploading, setUploading] = useState(null);
  const [mode, setMode] = useState("simple");
  const [options, setOptions] = useState(() => defaultOptions(CORES));
  const [job, setJob] = useState(null);
  const [events, setEvents] = useState([]);
  const [results, setResults] = useState(null);
  // One message at a time, shown next to what it is about: "files" or "run".
  const [message, setMessage] = useState(null);
  const picker = useRef(null);
  const startFresh = useRef(false);

  const say = (where, level, text) => setMessage(text ? { where, level, text } : null);

  useEffect(() => {
    let stopped = false;
    async function poll() {
      try {
        const [health, tools] = await Promise.all([api.health(), api.tools()]);
        if (!stopped) setBackend({ status: tools.required_missing?.length ? "Tool check failed" : "Connected", health, tools, error: null });
      } catch (err) {
        if (!stopped) setBackend({ status: "Backend not available", health: null, tools: null, error: err.message });
        setTimeout(poll, 1200);
      }
    }
    poll();
    return () => {
      stopped = true;
    };
  }, []);

  // Pick up the project of this window again after a reload.
  useEffect(() => {
    const saved = session.read();
    if (!saved.projectId) return;
    (async () => {
      try {
        const files = await api.files(saved.projectId);
        setProjectId(saved.projectId);
        setReads(files);
        const active = saved.jobId ? await api.job(saved.jobId).catch(() => null) : null;
        if (active && !FINISHED.includes(active.status)) follow(saved.jobId, saved.projectId);
        else await loadResults(saved.projectId);
      } catch {
        session.write({});
      }
    })();
  }, []);

  async function loadResults(pid) {
    const loaded = await api.results(pid);
    setResults(FINISHED.includes(loaded.status) ? loaded : null);
    return loaded;
  }

  function choose(fresh) {
    startFresh.current = fresh;
    picker.current.click();
  }

  async function handleFiles(fileList, fresh = false) {
    // Copied now: clearing the input empties its live FileList.
    const files = Array.from(fileList);
    if (!files.length || uploading || job) return;
    say(null);
    setUploading({ count: files.length, bytes: files.reduce((sum, file) => sum + file.size, 0), fraction: 0 });
    try {
      let pid = fresh ? null : projectId;
      if (!pid) pid = (await api.createProject()).project_id;
      const response = await api.uploadFiles(pid, files, (fraction) => setUploading((current) => current && { ...current, fraction }));
      if (pid !== projectId) {
        // A new analysis is a new project; the previous one stays on disk (REA-R1-15).
        setProjectId(pid);
        setEvents([]);
        setResults(null);
        session.write({ projectId: pid });
      }
      setReads(response);
      if (response.warnings?.length) say("files", "warning", response.warnings.join(" "));
    } catch (err) {
      say("files", "error", `Could not add those files: ${err.message}`);
    } finally {
      setUploading(null);
    }
  }

  async function startOver() {
    if (results?.trimmed_files?.length && !window.confirm("This deletes the uploaded copies, the trimmed reads and the results of this project. Continue?")) return;
    say(null);
    try {
      if (projectId) await api.deleteProject(projectId);
    } catch (err) {
      say("files", "error", `Could not remove the project: ${err.message}`);
      return;
    }
    session.write({});
    setProjectId(null);
    setReads(null);
    setEvents([]);
    setResults(null);
  }

  async function runAnalysis() {
    say(null);
    let response;
    try {
      response = await api.run(projectId, buildPayload(options, mode));
    } catch (err) {
      say("run", "error", `Could not start the analysis: ${err.message}`);
      return;
    }
    setResults(null);
    session.write({ projectId, jobId: response.job_id });
    follow(response.job_id, projectId);
  }

  function follow(jobId, pid) {
    setJob({ job_id: jobId });
    setEvents([]);
    const source = new EventSource(`${apiBase()}${withToken(`/api/jobs/${jobId}/events`)}`);
    source.onmessage = async (received) => {
      const event = JSON.parse(received.data);
      setEvents((current) => [...current, event]);
      if (!FINISHED.includes(event.status)) return;
      source.close();
      setJob(null);
      let loaded;
      try {
        loaded = await loadResults(pid);
      } catch (err) {
        say("run", "error", `The analysis ended but its results could not be loaded: ${err.message}`);
        return;
      }
      if (event.status === "complete") say("run", /left out/.test(event.message) ? "warning" : "info", `${event.message} The results are below.`);
      else {
        // A run that is refused or stopped before its first tool replaces nothing.
        const kept = loaded.status === "complete" ? " The earlier results are unchanged." : "";
        if (event.status === "cancelled") say("run", "warning", `The analysis was cancelled.${kept}`);
        else say("run", "error", `${event.message}${kept}`);
      }
    };
    source.onerror = () => {
      source.close();
      setJob(null);
      say("run", "error", "Lost the connection to the local backend while the analysis was running.");
    };
  }

  // RQ-7: cancelling must actually stop the running tool.
  async function cancelAnalysis() {
    if (!job) return;
    setJob({ ...job, cancelling: true });
    try {
      await api.cancel(job.job_id);
      say("run", "info", "Cancelling: waiting for the running tool to stop.");
    } catch (err) {
      setJob((current) => current && { ...current, cancelling: false });
      say("run", "error", `Could not cancel the analysis: ${err.message}`);
    }
  }

  const last = events.at(-1);
  const progress = last?.progress || 0;
  const busy = Boolean(job || uploading);
  // A sample with a missing mate is skipped with a warning, not a hard block (RQ-9).
  const samples = reads?.samples || [];
  const unpaired = samples.filter((sample) => sample.status === "missing-pair");
  const runnable = options.unpaired_as_single_end ? samples.length : samples.length - unpaired.length;
  // Which trimmer will really run: the requested one if it is installed, otherwise
  // whichever is available. Shown before the run so the engine is never a surprise (RQ-3, RQ-17).
  const engineLabel = useMemo(() => {
    const available = (name) => backend.tools?.tools?.some((tool) => tool.name === name && tool.available);
    const requested = options.trimming_engine.toLowerCase();
    if (available(requested)) return requested;
    if (available("fastp")) return "fastp";
    if (available("cutadapt")) return "cutadapt";
    return requested;
  }, [backend, options.trimming_engine]);

  const errors = validateOptions(options, engineLabel);
  const hidden = mode === "simple" ? hiddenSettings(options, engineLabel) : [];
  const activePreset = matchingPreset(options);
  const blocker = runBlocker({
    connected: Boolean(backend.health),
    toolsReady: !backend.tools?.required_missing?.length || backend.tools?.mock_mode,
    uploading,
    running: Boolean(job),
    files: samples.length,
    runnable,
    errors
  });

  const commandPreview = useMemo(() => {
    if (!reads?.samples?.length) return "Upload FASTQ files to preview the selected workflow.";
    const quality = engineLabel === "cutadapt"
      ? `cutadapt -q ${options.phred_quality_threshold} (${/^0+$/.test(options.phred_quality_threshold.trim()) ? "no quality trimming" : "3' quality trim"})`
      : `fastp --cut_right --cut_right_window_size ${options.quality_trim_window} --cut_right_mean_quality ${options.phred_quality_threshold}`;
    const engineNote = engineLabel === options.trimming_engine.toLowerCase() ? "" : ` (${options.trimming_engine} is not installed, so ${engineLabel} will be used)`;
    return `FastQC raw reads -> ${quality}, minimum ${options.minimum_read_length} bp -> FastQC trimmed reads -> MultiQC -> reproducibility ZIP${engineNote}`;
  }, [reads, options, engineLabel]);

  return (
    <main className="app-shell">
      <section className="hero">
        <div>
          <div className="eyebrow"><Beaker size={16} /> Desktop FASTQ QC and trimming</div>
          <h1>ReadQraft</h1>
          <p>FASTQ QC and trimming without terminal fear.</p>
        </div>
        <div className={`status ${backend.status === "Connected" ? "ok" : backend.status === "Tool check failed" ? "warn" : "bad"}`}>
          <Activity size={18} />
          <div>
            <strong>{backend.status}</strong>
            <span>{backend.health ? `Local API ${backend.health.version} on 127.0.0.1` : backend.error || "Waiting for the local backend."}</span>
          </div>
        </div>
      </section>

      <section className="quick-actions">
        {/* Unimplemented controls are not rendered at all rather than shown disabled (RQ-30). */}
        <button disabled={busy} onClick={() => choose(true)}><UploadCloud size={18} /> New analysis</button>
        {reads ? <span className="hint">New analysis starts a separate project. This one is kept.</span> : null}
      </section>

      {backend.tools?.required_missing?.length ? (
        <section className="panel warning">
          <h2><Wrench size={18} /> Tool setup</h2>
          <p>Required tools were not found <span className="bracket">[FastQC, fastp, and MultiQC must be available for real analyses]</span>. Development mock mode can demonstrate the workflow, but publication analyses require real tools.</p>
          <div className="tool-grid">
            {backend.tools.tools.map((tool) => (
              <div className="tool" key={tool.name}>
                <strong>{tool.name}</strong>
                <span>{tool.available ? tool.version || "available" : tool.message}</span>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      <section className="grid">
        <div className="panel">
          <h2><UploadCloud size={18} /> Select reads</h2>
          <input
            id="fastq-picker" ref={picker} type="file" multiple hidden disabled={busy} accept=".fastq,.fq,.fastq.gz,.fq.gz,.gz"
            onChange={(event) => {
              handleFiles(event.target.files, startFresh.current);
              startFresh.current = false;
              event.target.value = ""; // so that the same file can be chosen again
            }}
          />
          <div className="dropzone" onDragOver={(event) => event.preventDefault()} onDrop={(event) => { event.preventDefault(); handleFiles(event.dataTransfer.files); }}>
            <UploadCloud size={34} />
            <strong><Term term="FASTQ files" help="raw sequencing read files" /></strong>
            <span>Drag files here or choose FASTQ/FASTQ.gz files from your computer. Files are added to this analysis.</span>
            <button disabled={busy} onClick={() => choose(false)}>Choose files</button>
          </div>
          {uploading ? (
            <div className="uploading" role="status">
              <span>
                {uploading.fraction < 1
                  ? `Copying ${uploading.count} file(s), ${formatBytes(uploading.bytes)}: ${Math.round(uploading.fraction * 100)} %`
                  : `Saving and checking ${uploading.count} file(s), ${formatBytes(uploading.bytes)}...`}
              </span>
              <Bar value={uploading.fraction * 100} label="Copying files" />
            </div>
          ) : null}
          <Message message={message} where="files" onClose={() => setMessage(null)} />
          {reads ? <SampleTable reads={reads} asSingle={options.unpaired_as_single_end} /> : null}
          {unpaired.length ? (
            <label className="check">
              <input type="checkbox" checked={options.unpaired_as_single_end} disabled={busy} onChange={(event) => setOptions((current) => ({ ...current, unpaired_as_single_end: event.target.checked }))} />
              Analyse files without a mate as single-end ({unpaired.length} sample{unpaired.length > 1 ? "s" : ""}; otherwise skipped)
            </label>
          ) : null}
          {reads ? (
            <button className="secondary" disabled={busy} onClick={startOver}>
              <Trash2 size={16} /> Remove these files and start over
            </button>
          ) : null}
        </div>

        <div className="panel">
          <h2>Workflow setup</h2>
          <div className="tabs">
            <button className={mode === "simple" ? "active" : ""} aria-pressed={mode === "simple"} onClick={() => setMode("simple")}>Simple Mode</button>
            <button className={mode === "advanced" ? "active" : ""} aria-pressed={mode === "advanced"} onClick={() => setMode("advanced")}>Advanced Mode</button>
          </div>
          <div className="preset-row">
            {PRESETS.map((preset) => (
              <button
                className={`preset${activePreset === preset.name ? " active" : ""}`}
                key={preset.name}
                aria-pressed={activePreset === preset.name}
                onClick={() => setOptions((current) => ({ ...current, ...preset.options }))}
              >
                {preset.name} <span className="bracket">[{preset.help}]</span>
              </button>
            ))}
          </div>
          <Options mode={mode} options={options} setOptions={setOptions} errors={errors} engine={engineLabel} />
          {hidden.length ? (
            <p className="hint">
              Also in use, set by a preset or in Advanced Mode: {hidden.join("; ")}.{" "}
              <button className="link" onClick={() => setOptions(resetHidden)}>Reset these</button>
            </p>
          ) : null}
          <div className="preview">
            <strong>Recommended workflow summary</strong>
            <span>{commandPreview}</span>
          </div>
          <div className="run-row">
            <button className="run" disabled={Boolean(blocker)} onClick={runAnalysis}><Play size={18} /> {results?.status === "complete" ? "Run again" : "Run"}</button>
            {job ? <button className="secondary" disabled={job.cancelling} onClick={cancelAnalysis}><Square size={16} /> Cancel</button> : null}
          </div>
          {blocker && !job ? <p className="hint" id="run-blocker">{blocker}</p> : null}
          {results?.status === "complete" && !blocker ? (
            <p className="hint">Running again replaces the trimmed reads and reports of this project. Download what you want to keep first.</p>
          ) : null}
          <Message message={message} where="run" onClose={() => setMessage(null)} />
        </div>
      </section>

      <section className="panel">
        <h2><Activity size={18} /> Progress</h2>
        <Bar value={progress} label="Analysis progress" state={last?.status} />
        <p className="hint" role="status">
          {last ? (last.status === "running" ? last.message : `${last.step}${last.status === "complete" ? "" : ` at ${progress} %`}`) : "Not started."}
        </p>
        <Steps last={last} engine={engineLabel} />
        {events.filter((event) => event.level !== "info").length ? (
          <ul className="event-problems">
            {events
              .filter((event) => event.level !== "info")
              .map((event, index) => (
                <li key={`${event.step}-${index}`} className={event.level}>
                  {event.step}: {event.message}
                </li>
              ))}
          </ul>
        ) : null}
        <details>
          <summary>View technical log</summary>
          <pre>{events.map((event) => `[${event.level}] ${event.step}: ${event.message}${event.detail ? `\n${event.detail}` : ""}`).join("\n")}</pre>
        </details>
      </section>

      {results ? <Results results={results} projectId={projectId} /> : null}
    </main>
  );
}

function Bar({ value, label, state = "" }) {
  return (
    <div className={`progress ${state}`} role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(value)}>
      <span style={{ width: `${value}%` }} />
    </div>
  );
}

function Message({ message, where, onClose }) {
  if (message?.where !== where) return null;
  return (
    <div className={`message ${message.level}`} role={message.level === "error" ? "alert" : "status"}>
      <span>{message.text}</span>
      <button className="link" onClick={onClose} aria-label="Dismiss message">Dismiss</button>
    </div>
  );
}

function Steps({ last, engine }) {
  const steps = [
    ["Validating FASTQ files", "reading the first records of each file"],
    ["Detecting read pairing", "matching R1 and R2 files"],
    ["Running raw FastQC", "quality check before trimming"],
    [`Running ${engine}`, "adapter and quality trimming"],
    ["Running post-trim FastQC", "quality check after trimming"],
    ["Running MultiQC", "combining reports"],
    ["Generating reproducibility package", "saving logs, commands, versions, and checksums"],
    ["Complete", ""]
  ];
  // The progress value says how far the run got, also after it failed or was cancelled.
  const starts = [5, 12, 22, 42, 62, 76, 88, 100];
  const current = last ? starts.filter((start) => last.progress >= start).length - 1 : -1;
  return (
    <div className="steps">
      {steps.map(([name, help], index) => {
        const done = index < current || last?.status === "complete";
        const state = done ? "done" : index === current && last.status === "running" ? "current" : "";
        return <div className={state} aria-current={state === "current" ? "step" : undefined} key={name}><CheckCircle2 size={16} /> <span>{name}{help ? ` [${help}]` : ""}</span></div>;
      })}
    </div>
  );
}

function SampleTable({ reads, asSingle }) {
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>Sample</th><th>R1 file</th><th>R2 file</th><th>Status</th></tr></thead>
        <tbody>
          {reads.samples.map((sample) => {
            const unpaired = sample.status === "missing-pair";
            return (
              <React.Fragment key={sample.sample_id}>
                <tr>
                  <td>{sample.sample_id}</td>
                  <td>{sample.r1_file || "-"}</td>
                  <td>{sample.r2_file || "-"}</td>
                  <td><span className={unpaired && !asSingle ? "pill bad" : "pill ok"}>{unpaired && asSingle ? "single-end (no mate)" : sample.status}</span></td>
                </tr>
                {sample.warnings.length && !(unpaired && asSingle) ? <tr className="row-note"><td colSpan={4}>{sample.warnings.join(" ")}</td></tr> : null}
              </React.Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const CHECKBOXES = {
  auto_detect_adapters: "auto detect adapters",
  poly_x_trimming: "poly-X trimming [fastp only]",
  keep_intermediate_files: "keep intermediate files",
  generate_methods_text: "generate methods text",
  generate_checksums: "generate checksums",
  checksum_read_files: "checksum read files"
};

function Options({ mode, options, setOptions, errors, engine }) {
  const update = (key, value) => setOptions((current) => ({ ...current, [key]: value }));
  const cutadapt = engine === "cutadapt";
  const field = (key) => ({ "aria-invalid": Boolean(errors[key]), "aria-describedby": errors[key] ? `${key}-error` : undefined });
  const problem = (key) => (errors[key] ? <span className="field-error" id={`${key}-error`}>{errors[key]}</span> : null);
  const numberRange = (key) => {
    const { min, max } = numberLimits(key, engine);
    return { min, max };
  };
  const number = (key, help, disabled = false) => (
    <label>
      <Term term={NUMBER_FIELDS[key].label} help={help} />
      <input type="number" {...numberRange(key)} step={1} value={options[key]} disabled={disabled} onChange={(e) => update(key, e.target.value)} {...field(key)} />
      {problem(key)}
    </label>
  );
  const adapter = (key, term, help) => (
    <label><Term term={term} help={help} /><input value={options[key]} spellCheck={false} onChange={(e) => update(key, e.target.value)} {...field(key)} />{problem(key)}</label>
  );
  return (
    <div className="options">
      {mode === "advanced" ? (
        <label><Term term="Trimming engine" help="software used to clean reads" /><select value={options.trimming_engine} onChange={(e) => update("trimming_engine", e.target.value)}><option value="fastp">fastp</option><option value="cutadapt">Cutadapt</option></select></label>
      ) : null}
      {number("phred_quality_threshold", qualityHelp(engine))}
      {number("minimum_read_length", "shortest read kept after trimming")}
      {mode === "advanced" ? (
        <>
          {adapter("adapter_sequence", "Adapter sequence", "read 1 or single-end; replaces automatic detection")}
          {adapter("adapter_sequence_r2", "Read 2 adapter", "paired-end only; blank uses the TruSeq partner of a TruSeq read 1 adapter, otherwise the same sequence")}
          {number("quality_trim_window", "sliding-window width in bases; fastp only", cutadapt)}
          {number("threads", "number of CPU cores used")}
          <label>
            <Term term="Poly-G trimming" help="NextSeq/NovaSeq two-colour artefact removal; fastp only" />
            <select value={String(options.poly_g_trimming)} disabled={cutadapt} onChange={(e) => update("poly_g_trimming", e.target.value === "null" ? null : e.target.value === "true")}>
              <option value="null">Automatic (let fastp detect the instrument)</option>
              <option value="true">Force on</option>
              <option value="false">Force off</option>
            </select>
          </label>
          <label>
            <Term term="Quality encoding" help="how base-quality characters are scored" />
            <select value={options.quality_encoding} onChange={(e) => update("quality_encoding", e.target.value)}>
              <option value="auto">Detect automatically, per sample</option>
              <option value="phred33">phred+33 (Illumina 1.8+)</option>
              <option value="phred64">phred+64 (pre-2011 Illumina)</option>
            </select>
          </label>
          {Object.entries(CHECKBOXES).map(([key, label]) => (
            <label className="check" key={key}>
              <input type="checkbox" checked={Boolean(options[key])} disabled={cutadapt && key === "poly_x_trimming"} onChange={(e) => update(key, e.target.checked)} />{" "}
              {key === "auto_detect_adapters" && cutadapt ? "remove TruSeq and Nextera adapters" : label}
            </label>
          ))}
          {cutadapt ? <p className="hint">Cutadapt has no poly-G, poly-X or sliding-window setting here, so these are not applied.</p> : null}
        </>
      ) : null}
    </div>
  );
}

function MockBanner() {
  return (
    <section className="panel mock-banner">
      <h2>MOCK RUN - NOT A REAL ANALYSIS</h2>
      <p>
        ReadQraft is running in development mock mode. No sequencing tool was executed, no reads were
        processed, and every number, report and file below is a placeholder. Trimmed read files are named
        <code>*.MOCK.fastq.gz</code> and contain no reads. Do not cite, publish, or submit any part of this
        output.
      </p>
    </section>
  );
}

const REPORT_KINDS = [
  ["multiqc", "All samples together"],
  ["reports", "Trimming"],
  ["qc_raw", "FastQC before trimming"],
  ["qc_trimmed", "FastQC after trimming"]
];

const count = (value) => (value == null ? "not parsed" : value.toLocaleString("en-US"));

function FileLink({ url, name, icon }) {
  return <a href={`${apiBase()}${withToken(url)}`}>{icon || <FileDown size={18} />} {name}</a>;
}

function Results({ results, projectId }) {
  const [copied, setCopied] = useState(false);
  const downloads = [
    ["reproducibility_zip", "Download full reproducibility ZIP"],
    ["methods_text", "Download methods text"],
    ["command_log", "Download command log"],
    ["version_log", "Download version log"],
    ["checksums", "Download checksums"]
  ].filter(([key]) => results.downloads[key]);

  if (results.status !== "complete") {
    return (
      <section className="panel results" id="results">
        <h2><Archive size={18} /> {results.status === "cancelled" ? "Cancelled run" : "Failed run"}</h2>
        <p>{results.error} No results were produced. The commands that ran, with their return codes, are kept.</p>
        <div className="downloads">{downloads.map(([key, label]) => <FileLink key={key} url={results.downloads[key]} name={label} />)}</div>
      </section>
    );
  }
  const old = results.samples.filter((sample) => sample.output_encoding === "phred+64").map((sample) => sample.sample_id);
  return (
    <section className="panel results" id="results">
      {results.mock_mode ? <MockBanner /> : null}
      <h2><Archive size={18} /> Results</h2>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Sample</th><th>Before trimming</th><th>After trimming</th><th>Counted in</th><th>Kept</th></tr></thead>
          <tbody>
            {results.samples.map((sample) => (
              <React.Fragment key={sample.sample_id}>
                {sample.outcome === "skipped" || sample.outcome === "failed" ? (
                  <tr><td>{sample.sample_id}</td><td colSpan={4}><span className="pill bad">not analysed</span></td></tr>
                ) : (
                  <tr>
                    <td>{sample.sample_id}</td><td>{count(sample.reads_before)}</td><td>{count(sample.reads_after)}</td>
                    <td>{sample.unit}</td><td>{sample.retention_percent == null ? "not parsed" : `${sample.retention_percent} %`}</td>
                  </tr>
                )}
                {sample.note ? <tr className="row-note"><td colSpan={5}>{sample.note}</td></tr> : null}
              </React.Fragment>
            ))}
          </tbody>
        </table>
      </div>
      {old.length ? <p className="hint warn">The trimmed files of {old.join(", ")} are still in the old phred+64 quality encoding. Tell the next program so, or convert them.</p> : null}

      <h3>Trimmed reads</h3>
      <div className="downloads">
        {results.trimmed_files.map((file) => <FileLink key={file.url} url={file.url} name={`${file.name} (${formatBytes(file.size_bytes)})`} />)}
      </div>
      <p className="hint path">
        Everything is in <code>{results.project_path}</code>
        <button className="secondary" onClick={() => navigator.clipboard.writeText(results.project_path).then(() => setCopied(true), () => setCopied(false))}><Copy size={16} /> {copied ? "Copied" : "Copy path"}</button>
        {window.readqraft?.showProjectFolder ? (
          <button className="secondary" onClick={() => window.readqraft.showProjectFolder(projectId)}><FolderOpen size={16} /> Show in folder</button>
        ) : null}
      </p>

      <h3>Record of this run</h3>
      <div className="downloads">
        {downloads.map(([key, label]) => <FileLink key={key} url={results.downloads[key]} name={label} icon={key === "reproducibility_zip" ? <Download size={18} /> : null} />)}
      </div>
      <h3>Methods text</h3>
      <p className="methods">{results.methods_text || "Methods text generation was turned off for this run."}</p>
      <h3>Reports</h3>
      {REPORT_KINDS.map(([folder, title]) => {
        const reports = results.reports.filter((report) => report.url.includes(`/reports/${folder}/`));
        return reports.length ? (
          <div key={folder}>
            <h4>{title}</h4>
            <div className="downloads">{reports.map((report) => <a key={report.url} href={`${apiBase()}${withToken(report.url)}`} target="_blank" rel="noreferrer">{report.name}</a>)}</div>
          </div>
        ) : null;
      })}
    </section>
  );
}

createRoot(document.getElementById("root")).render(<App />);
