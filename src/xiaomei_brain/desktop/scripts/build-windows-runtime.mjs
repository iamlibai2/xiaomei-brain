import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { createReadStream, createWriteStream } from "node:fs";
import { cp, mkdir, readFile, readdir, realpath, rename, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { fileURLToPath } from "node:url";
import extract from "extract-zip";

if (process.platform !== "win32") {
  throw new Error("The Windows runtime builder must run on Windows");
}

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const desktopDir = path.resolve(scriptDir, "..");
const repoRoot = path.resolve(desktopDir, "../../..");
const stageRoot = path.resolve(desktopDir, "runtime-stage");
const runtimeDir = path.join(stageRoot, "runtime");
const runtimePackageDir = path.join(stageRoot, "package");
const runtimePythonDir = path.join(runtimeDir, "python");
const runtimePython = path.join(runtimePythonDir, "python.exe");
const runtimeNodeDir = path.join(runtimeDir, "node");
const runtimeArchive = path.join(runtimePackageDir, "agent-runtime.zip");
const runtimeRequirements = path.join(desktopDir, "runtime-requirements.txt");
const ripgrepVersion = "15.1.0";
const ripgrepDistribution = `ripgrep-${ripgrepVersion}-x86_64-pc-windows-msvc`;
const ripgrepArchiveSha256 = "124510b94b6baa3380d051fdf4650eaa80a302c876d611e9dba0b2e18d87493a";
const nodeVersion = "24.15.0";
const nodeDistribution = `node-v${nodeVersion}-win-x64`;
const nodeArchiveName = `${nodeDistribution}.zip`;
const buildCacheDir = path.resolve(
  process.env.XIAOMEI_BRAIN_BUILD_CACHE
    || path.join(process.env.LOCALAPPDATA || os.tmpdir(), "xiaomei-brain", "build-cache"),
);

if (path.dirname(stageRoot) !== desktopDir || path.basename(stageRoot) !== "runtime-stage") {
  throw new Error(`Unsafe runtime staging path: ${stageRoot}`);
}

function findBuildPython() {
  if (process.env.XIAOMEI_BRAIN_BUILD_PYTHON) {
    return process.env.XIAOMEI_BRAIN_BUILD_PYTHON;
  }
  if (process.env.VIRTUAL_ENV) {
    return path.join(process.env.VIRTUAL_ENV, "Scripts", "python.exe");
  }
  return "python.exe";
}

function run(executable, args, options = {}) {
  const result = spawnSync(executable, args, {
    cwd: repoRoot,
    env: { ...process.env, PYTHONUTF8: "1", UV_LINK_MODE: process.env.UV_LINK_MODE || "copy" },
    stdio: "inherit",
    windowsHide: true,
    ...options,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(`${executable} exited with code ${result.status}`);
  }
}

function readPythonInfo(executable) {
  const script = [
    "import json, platform, struct, sys",
    "print(json.dumps({",
    "  'base_prefix': sys.base_prefix,",
    "  'version': platform.python_version(),",
    "  'architecture': struct.calcsize('P') * 8,",
    "}))",
  ].join("\n");
  return JSON.parse(execFileSync(executable, ["-c", script], {
    cwd: repoRoot,
    encoding: "utf8",
    windowsHide: true,
  }));
}

async function directorySize(directory) {
  let total = 0;
  const entries = await (await import("node:fs/promises")).readdir(directory, { withFileTypes: true });
  for (const entry of entries) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) total += await directorySize(entryPath);
    else if (entry.isFile()) total += (await stat(entryPath)).size;
  }
  return total;
}

async function directoryFileCount(directory) {
  let total = 0;
  const entries = await readdir(directory, { withFileTypes: true });
  for (const entry of entries) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) total += await directoryFileCount(entryPath);
    else if (entry.isFile()) total += 1;
  }
  return total;
}

function hashFile(filePath) {
  return new Promise((resolve, reject) => {
    const hash = createHash("sha256");
    const input = createReadStream(filePath);
    input.on("error", reject);
    input.on("data", (chunk) => hash.update(chunk));
    input.on("end", () => resolve(hash.digest("hex")));
  });
}

async function downloadFile(url, destination) {
  const partial = `${destination}.partial`;
  await mkdir(path.dirname(destination), { recursive: true });
  await rm(partial, { force: true });
  const response = await fetch(url, { redirect: "follow" });
  if (!response.ok || !response.body) {
    throw new Error(`Download failed (${response.status}): ${url}`);
  }
  await pipeline(Readable.fromWeb(response.body), createWriteStream(partial));
  await rename(partial, destination);
}

async function installRipgrep() {
  const archiveName = `${ripgrepDistribution}.zip`;
  const archive = path.join(buildCacheDir, archiveName);
  if (await hashFile(archive).catch(() => "") !== ripgrepArchiveSha256) {
    console.log(`[runtime] downloading ripgrep ${ripgrepVersion}`);
    await downloadFile(
      `https://github.com/BurntSushi/ripgrep/releases/download/${ripgrepVersion}/${archiveName}`,
      archive,
    );
    if (await hashFile(archive) !== ripgrepArchiveSha256) {
      throw new Error(`ripgrep checksum mismatch: ${archive}`);
    }
  }
  const temp = path.join(stageRoot, "ripgrep-extract");
  await extract(archive, { dir: temp });
  const destination = path.join(runtimeDir, "ripgrep");
  await mkdir(destination, { recursive: true });
  for (const file of ["rg.exe", "COPYING", "LICENSE-MIT", "UNLICENSE"]) {
    await cp(path.join(temp, ripgrepDistribution, file), path.join(destination, file));
  }
  const version = execFileSync(path.join(destination, "rg.exe"), ["--version"], {
    encoding: "utf8", windowsHide: true,
  }).split(/\s+/)[1];
  if (version !== ripgrepVersion) throw new Error(`Unexpected ripgrep version: ${version}`);
  console.log(`[runtime] bundled ripgrep ${version}`);
}

async function installNodeRuntime() {
  const releaseRoot = `https://nodejs.org/dist/v${nodeVersion}`;
  const archivePath = path.join(buildCacheDir, nodeArchiveName);
  const checksumsResponse = await fetch(`${releaseRoot}/SHASUMS256.txt`, { redirect: "follow" });
  if (!checksumsResponse.ok) {
    throw new Error(`Unable to download Node.js checksums (${checksumsResponse.status})`);
  }
  const checksums = await checksumsResponse.text();
  const checksumLine = checksums.split(/\r?\n/).find((line) => line.trim().endsWith(`  ${nodeArchiveName}`));
  const expectedSha256 = checksumLine?.trim().split(/\s+/)[0];
  if (!expectedSha256 || !/^[a-f0-9]{64}$/i.test(expectedSha256)) {
    throw new Error(`Node.js checksum was not found for ${nodeArchiveName}`);
  }

  if (!await stat(archivePath).then((entry) => entry.isFile()).catch(() => false)) {
    console.log(`[runtime] downloading Node.js v${nodeVersion} LTS`);
    await downloadFile(`${releaseRoot}/${nodeArchiveName}`, archivePath);
  }
  let actualSha256 = await hashFile(archivePath);
  if (actualSha256.toLowerCase() !== expectedSha256.toLowerCase()) {
    await rm(archivePath, { force: true });
    await downloadFile(`${releaseRoot}/${nodeArchiveName}`, archivePath);
    actualSha256 = await hashFile(archivePath);
  }
  if (actualSha256.toLowerCase() !== expectedSha256.toLowerCase()) {
    throw new Error(`Node.js checksum mismatch: ${archivePath}`);
  }

  const extractionRoot = path.join(stageRoot, "node-extract");
  await rm(extractionRoot, { recursive: true, force: true });
  await mkdir(extractionRoot, { recursive: true });
  await extract(archivePath, { dir: extractionRoot });
  await cp(path.join(extractionRoot, nodeDistribution), runtimeNodeDir, { recursive: true });
  await rm(extractionRoot, { recursive: true, force: true });

  const nodeExecutable = path.join(runtimeNodeDir, "node.exe");
  const npmCli = path.join(runtimeNodeDir, "node_modules", "npm", "bin", "npm-cli.js");
  const npxCli = path.join(runtimeNodeDir, "node_modules", "npm", "bin", "npx-cli.js");
  const installedVersion = execFileSync(nodeExecutable, ["--version"], { encoding: "utf8", windowsHide: true }).trim();
  execFileSync(nodeExecutable, [npmCli, "--version"], { encoding: "utf8", windowsHide: true });
  execFileSync(nodeExecutable, [npxCli, "--version"], { encoding: "utf8", windowsHide: true });
  if (installedVersion !== `v${nodeVersion}`) {
    throw new Error(`Unexpected bundled Node.js version: ${installedVersion}`);
  }
  console.log(`[runtime] bundled Node.js ${installedVersion} with npm and npx`);
}

async function removeNamedDirectories(directory, names) {
  const entries = await readdir(directory, { withFileTypes: true });
  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    const entryPath = path.join(directory, entry.name);
    if (names.has(entry.name.toLowerCase())) {
      await rm(entryPath, { recursive: true, force: true });
    } else {
      await removeNamedDirectories(entryPath, names);
    }
  }
}

async function pruneRuntime() {
  const removableDirectories = [
    path.join(runtimePythonDir, "Include"),
    path.join(runtimePythonDir, "tcl"),
    path.join(runtimePythonDir, "Lib", "tkinter"),
    path.join(runtimePythonDir, "Lib", "site-packages", "pyarrow", "include"),
    path.join(runtimePythonDir, "Lib", "site-packages", "numpy", "_core", "include"),
  ];
  for (const directory of removableDirectories) {
    await rm(directory, { recursive: true, force: true });
  }

  await removeNamedDirectories(runtimePythonDir, new Set(["__pycache__", "test", "tests"]));
}

const buildPython = findBuildPython();
const pythonInfo = readPythonInfo(buildPython);
const pythonBaseDir = await realpath(pythonInfo.base_prefix);
if (!pythonInfo.version.startsWith("3.11.")) {
  throw new Error(`Windows runtime requires Python 3.11, found ${pythonInfo.version}`);
}
if (pythonInfo.architecture !== 64) {
  throw new Error(`Windows runtime requires 64-bit Python, found ${pythonInfo.architecture}-bit`);
}

console.log(`[runtime] source Python: ${pythonBaseDir}`);
console.log(`[runtime] staging at: ${runtimeDir}`);

await rm(stageRoot, { recursive: true, force: true });
await mkdir(runtimeDir, { recursive: true });
await cp(pythonBaseDir, runtimePythonDir, {
  recursive: true,
  filter(source) {
    const normalized = source.replaceAll("\\", "/");
    return !normalized.includes("/__pycache__/")
      && !normalized.endsWith("/__pycache__")
      && !normalized.endsWith(".pyc");
  },
});

await installNodeRuntime();
await installRipgrep();

const uvExecutable = process.env.UV_EXE || "uv.exe";
run(uvExecutable, [
  "pip", "install",
  "--python", runtimePython,
  "--break-system-packages",
  "--strict",
  "--no-compile",
  "--requirements", runtimeRequirements,
]);
run(uvExecutable, [
  "pip", "install",
  "--python", runtimePython,
  "--break-system-packages",
  "--no-deps",
  "--no-compile",
  repoRoot,
]);

await pruneRuntime();

run(runtimePython, [
  "-c",
  [
    "import fastapi, lancedb, numpy, pip, psutil, pyarrow, xiaomei_brain",
    "import win32com.client",
    "from xiaomei_brain.cli.lifecycle import _build_restart_args",
    "from xiaomei_brain.tools.builtin._grep import _rg_executable",
    "from pathlib import Path",
    "import sys",
    "assert Path(_rg_executable()) == Path(sys.executable).parent.parent / 'ripgrep' / 'rg.exe'",
    "assert _build_restart_args('agent', ['--cli']) == ['agent']",
    "print('bundled runtime import check: ok')",
  ].join("; "),
], {
  env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1", PYTHONUTF8: "1" },
});

await mkdir(runtimePackageDir, { recursive: true });
run(runtimePython, [
  "-c",
  [
    "from pathlib import Path",
    "from zipfile import ZIP_DEFLATED, ZipFile",
    "import sys",
    "root = Path(sys.argv[1])",
    "destination = Path(sys.argv[2])",
    "with ZipFile(destination, 'w', compression=ZIP_DEFLATED, compresslevel=9, allowZip64=True) as archive:",
    "    for file in sorted(root.rglob('*')):",
    "        if file.is_file():",
    "            archive.write(file, file.relative_to(root))",
  ].join("\n"),
  runtimeDir,
  runtimeArchive,
], {
  env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1", PYTHONUTF8: "1" },
});

const runtimeSizeBytes = await directorySize(runtimeDir);
const runtimeFileCount = await directoryFileCount(runtimeDir);
const archiveSizeBytes = (await stat(runtimeArchive)).size;
const archiveSha256 = await hashFile(runtimeArchive);

const project = JSON.parse(await readFile(path.join(desktopDir, "package.json"), "utf8"));
const pyproject = await readFile(path.join(repoRoot, "pyproject.toml"), "utf8");
const agentVersion = pyproject.match(/^version\s*=\s*"([^"]+)"/m)?.[1];
if (!agentVersion) throw new Error("Unable to read Agent version from pyproject.toml");
let revision = "unknown";
try {
  revision = execFileSync("git", ["rev-parse", "--short", "HEAD"], {
    cwd: repoRoot,
    encoding: "utf8",
    windowsHide: true,
  }).trim();
} catch {
  // Source archives may not include Git metadata.
}

const manifest = {
  schemaVersion: 3,
  component: "agent-runtime",
  desktopVersion: project.version,
  agentVersion,
  pythonVersion: pythonInfo.version,
  nodeVersion,
  ripgrepVersion,
  architecture: `x${pythonInfo.architecture}`,
  revision,
  embeddingBundled: false,
  archive: path.basename(runtimeArchive),
  archiveSha256,
  archiveSizeBytes,
  runtimeSizeBytes,
  runtimeFileCount,
  builtAt: new Date().toISOString(),
};
await writeFile(path.join(runtimePackageDir, "runtime-manifest.json"), `${JSON.stringify(manifest, null, 2)}\n`, "utf8");

console.log(`[runtime] ready: ${(runtimeSizeBytes / 1024 / 1024).toFixed(1)} MiB across ${runtimeFileCount} files`);
console.log(`[runtime] archive: ${(archiveSizeBytes / 1024 / 1024).toFixed(1)} MiB (${archiveSha256})`);
console.log(`[runtime] manifest: ${path.join(runtimePackageDir, "runtime-manifest.json")}`);
