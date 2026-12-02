#!/usr/bin/env node
// Post-upgrade task of the Renovate run: after Renovate has bumped a pinned version, puts the checksums of the new files in place of the old ones.
//   node pin-checksums.mjs url <depName> <currentValue> <newValue>
//     For every "checksum: <depName> <url>" annotation in the tracked files ({{version}} in the url stands for the version), the old file is
//     downloaded and its SHA-256 must be found in the repository, then every occurrence of it (any file, either case) gets the new file's SHA-256.
//   node pin-checksums.mjs pypi <depName> <currentValue> <newValue>
//     The "<depName>==<newValue> --hash=sha256:..." lines get the SHA-256 of every file PyPI publishes for that release.
// Runs from the root of the repository Renovate has checked out; exits non-zero (failing the update) when a checksum cannot be verified or found.
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const [mode, depName, currentValue, newValue] = process.argv.slice(2);
const SAFE = /^[A-Za-z0-9._\/+-]+$/;

function fail(message) {
  console.error(`pin-checksums: ${message}`);
  process.exit(1);
}

if (!["url", "pypi"].includes(mode) || ![depName, currentValue, newValue].every((value) => value && SAFE.test(value))) {
  fail("usage: pin-checksums.mjs url|pypi <depName> <currentValue> <newValue> (letters, digits and ._/+- only)");
}

// Only files under version control are read or changed, never build output or the .git folder
const trackedFiles = () => execFileSync("git", ["ls-files", "-z"], { encoding: "utf8", maxBuffer: 64 * 1024 * 1024 }).split("\0").filter(Boolean);

function readText(file) {
  try {
    const buffer = readFileSync(file);
    return buffer.includes(0) ? null : buffer.toString("utf8");
  } catch {
    return null;
  }
}

async function download(url) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      const response = await fetch(url, { redirect: "follow", signal: AbortSignal.timeout(600_000) });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return Buffer.from(await response.arrayBuffer());
    } catch (error) {
      if (attempt >= 3) fail(`cannot download ${url}: ${error.message}`);
      await new Promise((resolve) => setTimeout(resolve, 5000 * attempt));
    }
  }
}

const sha256 = (buffer) => createHash("sha256").update(buffer).digest("hex");

// A version used in several places runs this task once per place, so each file is downloaded once per Renovate run
const CACHE = join(tmpdir(), "pin-checksums-cache");
async function sha256OfUrl(url) {
  const entry = join(CACHE, sha256(Buffer.from(url)));
  try {
    return readFileSync(entry, "utf8");
  } catch {
    const hash = sha256(await download(url));
    mkdirSync(CACHE, { recursive: true });
    writeFileSync(entry, hash);
    return hash;
  }
}

async function updateUrlChecksums() {
  const files = trackedFiles();
  const escaped = depName.replace(/[.*+?^${}()|[\]\\\/]/g, "\\$&");
  const annotation = new RegExp(`checksum:\\s+${escaped}\\s+(\\S+)`, "g");
  const templates = new Set();
  for (const file of files) {
    const text = readText(file);
    if (text === null || !text.includes("checksum:")) continue;
    for (const match of text.matchAll(annotation)) templates.add(match[1]);
  }
  // Every pinned download names its files, so a missing annotation would leave the old checksum next to the new version
  if (templates.size === 0) fail(`no "checksum: ${depName} <url>" annotation in the tracked files, so its checksums cannot be updated`);
  for (const template of templates) {
    const oldUrl = template.replaceAll("{{version}}", currentValue);
    const newUrl = template.replaceAll("{{version}}", newValue);
    const [oldHash, newHash] = [await sha256OfUrl(oldUrl), await sha256OfUrl(newUrl)];
    const patterns = [[oldHash, newHash], [oldHash.toUpperCase(), newHash.toUpperCase()]];
    let replaced = 0;
    let alreadyNew = false;
    for (const file of files) {
      const text = readText(file);
      if (text === null) continue;
      let updated = text;
      for (const [from, to] of patterns) updated = updated.split(from).join(to);
      if (updated !== text) {
        writeFileSync(file, updated);
        replaced += 1;
        console.log(`pin-checksums: ${file}: ${oldUrl} -> ${newUrl}`);
      } else if (text.toLowerCase().includes(newHash)) {
        alreadyNew = true;
      }
    }
    // A version used in several places runs this task once per place; the first run has already swapped the checksum
    if (replaced === 0 && !alreadyNew) fail(`the checksum of ${oldUrl} (${oldHash}) is in no tracked file, so the old pin cannot be verified`);
  }
}

async function updatePypiHashes() {
  const response = await fetch(`https://pypi.org/pypi/${depName}/${newValue}/json`, { signal: AbortSignal.timeout(120_000) });
  if (!response.ok) fail(`PyPI has no ${depName} ${newValue} (HTTP ${response.status})`);
  const release = await response.json();
  const hashes = [...new Set(release.urls.map((file) => file.digests.sha256))].sort();
  if (hashes.length === 0) fail(`PyPI lists no files for ${depName} ${newValue}`);
  const line = new RegExp(`^(${depName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}==${newValue.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})((?:\\s+--hash=sha256:[0-9a-f]{64})+)(\\r?)$`, "gim");
  let replaced = 0;
  for (const file of trackedFiles()) {
    const text = readText(file);
    if (text === null || !text.includes("--hash=")) continue;
    const updated = text.replace(line, (whole, requirement, oldHashes, carriageReturn) => {
      replaced += 1;
      return `${requirement} ${hashes.map((hash) => `--hash=sha256:${hash}`).join(" ")}${carriageReturn}`;
    });
    if (updated !== text) {
      writeFileSync(file, updated);
      console.log(`pin-checksums: ${file}: ${depName}==${newValue} with ${hashes.length} hashes`);
    }
  }
  if (replaced === 0) fail(`no "${depName}==${newValue} --hash=..." line found`);
}

await (mode === "url" ? updateUrlChecksums() : updatePypiHashes());
