#!/usr/bin/env node
import { chmodSync, copyFileSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { dirname, join, resolve } from "node:path";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const toolsDir = join(rootDir, ".tools");
const binDir = join(toolsDir, "bin");
const envDir = join(toolsDir, "readqraft-bio");
const cacheDir = join(toolsDir, "cache");
const lock = JSON.parse(readFileSync(join(rootDir, "scripts", "tools-lock.json"), "utf8"));
const windows = process.platform === "win32";
const micromambaName = windows ? "micromamba.exe" : "micromamba";
const micromambaPath = join(binDir, micromambaName);

function platformId() {
  const arch = process.arch;
  if (process.platform === "darwin" && arch === "arm64") return "osx-arm64";
  if (process.platform === "darwin" && arch === "x64") return "osx-64";
  if (process.platform === "win32" && arch === "x64") return "win-64";
  if (process.platform === "linux" && arch === "x64") return "linux-64";
  if (process.platform === "linux" && arch === "arm64") return "linux-aarch64";
  throw new Error(`Unsupported platform for bundled tool install: ${process.platform}/${arch}`);
}

function run(command, args, options = {}) {
  console.log(`$ ${command} ${args.join(" ")}`);
  // Never shell: true. With a shell, Node joins argv into a command string and
  // an unquoted path containing a space is split by cmd.exe (RQ-26).
  execFileSync(command, args, { stdio: "inherit", shell: false, ...options });
}

function commandOutput(command, args, options = {}) {
  return execFileSync(command, args, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], shell: false, ...options }).trim();
}

async function download(url, destination) {
  console.log(`Downloading ${url}`);
  const response = await fetch(url);
  if (!response.ok) throw new Error(`Download failed ${response.status}: ${url}`);
  const bytes = Buffer.from(await response.arrayBuffer());
  writeFileSync(destination, bytes);
  return bytes;
}

function sha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

async function ensureMicromamba() {
  mkdirSync(binDir, { recursive: true });
  mkdirSync(cacheDir, { recursive: true });
  if (existsSync(micromambaPath)) return;

  const platform = platformId();
  const expected = lock.micromamba.sha256[platform];
  if (!expected) {
    throw new Error(
      `No pinned micromamba SHA-256 for ${platform} in scripts/tools-lock.json. ` +
        "Add the digest published with the release before building for this platform."
    );
  }
  // A pinned release and the raw binary, not `latest` and a tar archive: the
  // version is recorded, the digest is verified before the file is ever made
  // executable, and nothing is extracted from a network archive (RQ-11).
  const assetName = `micromamba-${platform}${windows ? ".exe" : ""}`;
  const url = `${lock.micromamba.baseUrl}/${lock.micromamba.release}/${assetName}`;
  const staged = join(cacheDir, assetName);
  const bytes = await download(url, staged);
  const actual = sha256(bytes);
  if (actual !== expected) {
    rmSync(staged, { force: true });
    throw new Error(
      `micromamba checksum mismatch for ${platform}.\n  expected ${expected}\n  actual   ${actual}\n` +
        "Refusing to execute the downloaded binary."
    );
  }
  console.log(`micromamba ${lock.micromamba.release} verified (sha256 ${actual})`);
  copyFileSync(staged, micromambaPath);
  if (!windows) chmodSync(micromambaPath, 0o755);
}

function toolEnv() {
  const pathParts = windows
    ? [join(envDir, "Library", "bin"), join(envDir, "Scripts"), envDir, process.env.PATH || ""]
    : [join(envDir, "bin"), process.env.PATH || ""];
  const javaHome = windows ? join(envDir, "Library") : join(envDir, "lib", "jvm");
  return {
    ...process.env,
    PATH: pathParts.join(windows ? ";" : ":"),
    JAVA_HOME: existsSync(javaHome) ? javaHome : process.env.JAVA_HOME || "",
    READQRAFT_TOOL_ENV: envDir
  };
}

/** First existing path from a list, or null. */
function firstExisting(paths) {
  return paths.find((candidate) => existsSync(candidate)) || null;
}

function envExecutable(name) {
  const exe = windows ? `${name}.exe` : name;
  return firstExisting([
    join(envDir, "bin", exe),
    join(envDir, "Scripts", exe),
    join(envDir, "Library", "bin", exe),
    join(envDir, exe)
  ]);
}

function verifyTool(name, args) {
  const executable = envExecutable(name);
  if (!executable) throw new Error(`${name} was not installed into ${envDir}.`);
  const output = commandOutput(executable, args, { env: toolEnv() });
  console.log(`${name}: ${output.split(/\r?\n/)[0]}`);
  return output;
}

function verifyPythonModule(moduleName, args) {
  const python = envExecutable("python");
  if (!python) throw new Error(`No python interpreter in ${envDir}.`);
  const output = commandOutput(python, ["-m", moduleName, ...args], { env: toolEnv() });
  console.log(`${moduleName}: ${output.split(/\r?\n/)[0]}`);
  return output;
}

// FastQC on bioconda is a noarch package: a Perl launcher plus a Java jar, with
// no .exe/.bat shim on win-64. Calling plain `fastqc` from a Windows shell
// therefore fails even when the install succeeded. Try the launcher through
// Perl at the locations conda uses on Windows, passing explicit paths as
// separate argv entries so a checkout path containing a space still works.
// If none of them works the build now FAILS: shipping without FastQC used to
// hand the user an app that silently produced mock QC (RQ-1, RQ-26).
function verifyFastqcWindows() {
  const perl = envExecutable("perl");
  const launchers = [
    join(envDir, "bin", "fastqc"),
    join(envDir, "Library", "bin", "fastqc"),
    join(envDir, "Scripts", "fastqc")
  ];
  const direct = envExecutable("fastqc");
  if (direct) {
    try {
      const output = commandOutput(direct, ["--version"], { env: toolEnv() });
      console.log(`fastqc: ${output.split(/\r?\n/)[0]}`);
      return output;
    } catch {
      // fall through to the Perl launchers
    }
  }
  if (perl) {
    for (const launcher of launchers) {
      if (!existsSync(launcher)) continue;
      try {
        const output = commandOutput(perl, [launcher, "--version"], { env: toolEnv() });
        console.log(`fastqc: ${output.split(/\r?\n/)[0]}  (via perl)`);
        return output;
      } catch {
        // try the next launcher
      }
    }
  }
  throw new Error(
    "FastQC could not be verified on Windows. ReadQraft will not ship a build without FastQC: " +
      "the app requires it for a real analysis and must not fall back to mock output."
  );
}

async function main() {
  const platform = platformId();
  const isWindowsTarget = platform === "win-64";
  const condaPackages = [
    ...lock.condaPackages.common,
    ...(isWindowsTarget ? lock.condaPackages.windows : lock.condaPackages.posix)
  ];
  console.log(`Installing ReadQraft tools for ${platform}`);
  await ensureMicromamba();

  run(micromambaPath, ["create", "-y", "-p", envDir, "-c", "conda-forge", "-c", "bioconda", ...condaPackages], {
    env: { ...process.env, MAMBA_ROOT_PREFIX: join(toolsDir, "micromamba-root") }
  });
  if (isWindowsTarget) {
    const python = envExecutable("python");
    if (!python) throw new Error(`No python interpreter in ${envDir}.`);
    run(python, ["-m", "pip", "install", ...lock.windowsPipPackages], { env: toolEnv() });
  }

  const versions = {
    fastqc: isWindowsTarget ? verifyFastqcWindows() : verifyTool("fastqc", ["--version"]),
    trimmer: isWindowsTarget ? verifyPythonModule("cutadapt", ["--version"]) : verifyTool("fastp", ["--version"]),
    cutadapt: verifyPythonModule("cutadapt", ["--version"]),
    multiqc: verifyPythonModule("multiqc", ["--version"])
  };
  writeFileSync(
    join(toolsDir, "tools-manifest.json"),
    JSON.stringify(
      {
        platform,
        envDir,
        micromambaRelease: lock.micromamba.release,
        condaPackages,
        windowsPipPackages: isWindowsTarget ? lock.windowsPipPackages : [],
        versions,
        createdAt: new Date().toISOString()
      },
      null,
      2
    )
  );
  console.log(`\nReadQraft tools are ready in ${envDir}`);
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
