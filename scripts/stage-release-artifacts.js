#!/usr/bin/env node
/**
 * Stage and verify multi-architecture release artifacts without silent overwrites.
 *
 * - Binary installers / archives / blockmaps: fails immediately if two matrix
 *   artifacts produce the same filename.
 * - Electron-updater manifests (latest*.yml): merges multi-arch `files` arrays
 *   deterministically by `url` instead of letting later architectures overwrite
 *   earlier ones.
 * - builder-debug.yml: preserved per matrix artifact directory to avoid clashes.
 */

const fs = require('fs');
const path = require('path');

const ALLOWED_EXTENSIONS = [
  '.dmg',
  '.zip',
  '.exe',
  '.AppImage',
  '.deb',
  '.tar.gz',
  '.blockmap',
  '.yml'
];

function isAllowedArtifact(filename) {
  return ALLOWED_EXTENSIONS.some((ext) => filename.endsWith(ext));
}

function isLatestManifest(filename) {
  return /^latest.*\.yml$/.test(filename);
}

function stripQuotes(val) {
  if (
    (val.startsWith("'") && val.endsWith("'")) ||
    (val.startsWith('"') && val.endsWith('"'))
  ) {
    return val.slice(1, -1);
  }
  return val;
}

function formatScalar(val) {
  const str = String(val);
  if (/^\d{4}-\d{2}-\d{2}T/.test(str)) {
    return `'${str}'`;
  }
  if (/[:#{}[\],&*?|<>=!%@`]/.test(str) || str === '' || /^\s|\s$/.test(str)) {
    return `'${str.replace(/'/g, "''")}'`;
  }
  return str;
}

/**
 * Minimal deterministic parser for electron-builder `latest*.yml` manifests.
 */
function parseUpdateManifest(content, sourceLabel) {
  const lines = content.split(/\r?\n/);
  const result = {
    version: '',
    files: [],
    extras: {}
  };

  let inFiles = false;
  let currentFile = null;

  for (const rawLine of lines) {
    if (!rawLine.trim() || rawLine.trim().startsWith('#')) {
      continue;
    }

    const topMatch = rawLine.match(/^([A-Za-z0-9_]+):(?:\s*(.*))?$/);
    if (topMatch) {
      inFiles = false;
      currentFile = null;
      const key = topMatch[1];
      const val = (topMatch[2] || '').trim();
      if (key === 'files') {
        inFiles = true;
      } else if (key === 'version') {
        result.version = stripQuotes(val);
      } else {
        result.extras[key] = stripQuotes(val);
      }
      continue;
    }

    if (inFiles) {
      const itemStart = rawLine.match(/^\s+-\s+([A-Za-z0-9_]+):\s*(.*)$/);
      if (itemStart) {
        currentFile = {};
        const key = itemStart[1];
        const val = stripQuotes(itemStart[2].trim());
        currentFile[key] = key === 'size' || key === 'blockMapSize' ? Number(val) : val;
        result.files.push(currentFile);
        continue;
      }

      const itemProp = rawLine.match(/^\s+([A-Za-z0-9_]+):\s*(.*)$/);
      if (itemProp && currentFile) {
        const key = itemProp[1];
        const val = stripQuotes(itemProp[2].trim());
        currentFile[key] = key === 'size' || key === 'blockMapSize' ? Number(val) : val;
        continue;
      }
    }

    throw new Error(`Unsupported YAML line in ${sourceLabel}: ${rawLine}`);
  }

  return result;
}

function serializeUpdateManifest(manifest) {
  const out = [];
  out.push(`version: ${manifest.version}`);
  out.push('files:');

  const preferredKeyOrder = ['url', 'sha512', 'size', 'blockMapSize', 'isAdminRightsRequired'];
  for (const file of manifest.files) {
    const keys = [
      ...preferredKeyOrder.filter((k) => Object.prototype.hasOwnProperty.call(file, k)),
      ...Object.keys(file).filter((k) => !preferredKeyOrder.includes(k))
    ];
    keys.forEach((key, idx) => {
      const prefix = idx === 0 ? '  - ' : '    ';
      const rawVal = file[key];
      const formatted = typeof rawVal === 'number' ? String(rawVal) : formatScalar(rawVal);
      out.push(`${prefix}${key}: ${formatted}`);
    });
  }

  const extraOrder = ['path', 'sha512', 'releaseDate'];
  const allExtras = [
    ...extraOrder.filter((k) => Object.prototype.hasOwnProperty.call(manifest.extras, k)),
    ...Object.keys(manifest.extras).filter((k) => !extraOrder.includes(k))
  ];
  for (const key of allExtras) {
    out.push(`${key}: ${formatScalar(manifest.extras[key])}`);
  }

  return out.join('\n') + '\n';
}

function mergeManifests(manifestItems, filename) {
  const parsedList = manifestItems.map(({ srcPath, content }) => ({
    srcPath,
    data: parseUpdateManifest(content, srcPath)
  }));

  const versions = new Set(parsedList.map((p) => p.data.version).filter(Boolean));
  if (versions.size > 1) {
    throw new Error(
      `Conflicting versions while merging ${filename}: ${Array.from(versions).join(', ')}`
    );
  }

  const version = parsedList[0].data.version;
  const fileMap = new Map();
  let latestReleaseDate = '';
  const pathCandidates = [];

  for (const { srcPath, data } of parsedList) {
    for (const entry of data.files) {
      if (!entry.url) {
        throw new Error(`Manifest entry missing url in ${srcPath}`);
      }
      if (fileMap.has(entry.url)) {
        const prev = fileMap.get(entry.url);
        if (prev.sha512 !== entry.sha512 || prev.size !== entry.size) {
          throw new Error(
            `Conflicting file entry for "${entry.url}" in ${filename} (source: ${srcPath})`
          );
        }
      } else {
        fileMap.set(entry.url, entry);
      }
    }

    if (data.extras.releaseDate && data.extras.releaseDate > latestReleaseDate) {
      latestReleaseDate = data.extras.releaseDate;
    }
    if (data.extras.path && data.extras.sha512) {
      pathCandidates.push({ path: data.extras.path, sha512: data.extras.sha512 });
    }
  }

  const mergedFiles = Array.from(fileMap.values()).sort((a, b) => a.url.localeCompare(b.url));
  pathCandidates.sort((a, b) => a.path.localeCompare(b.path));

  // Prefer x64 primary path when available for deterministic electron-updater fallback,
  // while keeping all architectures (arm64 + x64) inside `files`.
  const preferredCandidate =
    pathCandidates.find((c) => /-x64[.-]/.test(c.path)) || pathCandidates[0];

  const extras = {};
  if (preferredCandidate) {
    extras.path = preferredCandidate.path;
    extras.sha512 = preferredCandidate.sha512;
  }
  if (latestReleaseDate) {
    extras.releaseDate = latestReleaseDate;
  }

  return serializeUpdateManifest({
    version,
    files: mergedFiles,
    extras
  });
}

function collectFiles(dir, topBucket = null, results = []) {
  if (!fs.existsSync(dir)) return results;
  const entries = fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name));
  for (const entry of entries) {
    const fullPath = path.join(dir, entry.name);
    const bucket = topBucket || (entry.isDirectory() ? entry.name : 'root');
    if (entry.isDirectory()) {
      collectFiles(fullPath, bucket, results);
    } else if (entry.isFile() && isAllowedArtifact(entry.name)) {
      results.push({ fullPath, name: entry.name, bucket });
    }
  }
  return results;
}

function stageArtifacts(rawDir, outDir) {
  if (!fs.existsSync(rawDir)) {
    throw new Error(`Raw artifact directory does not exist: ${rawDir}`);
  }

  fs.rmSync(outDir, { recursive: true, force: true });
  fs.mkdirSync(outDir, { recursive: true });

  const collected = collectFiles(rawDir);
  if (collected.length === 0) {
    throw new Error(`No release artifacts found under ${rawDir}`);
  }

  const binaryFiles = new Map();
  const manifestGroups = new Map();
  const debugFiles = new Map();

  for (const item of collected) {
    if (item.name === 'builder-debug.yml') {
      const debugName = `builder-debug-${item.bucket}.yml`;
      if (debugFiles.has(debugName)) {
        throw new Error(
          `Duplicate debug manifest "${debugName}":\n  1) ${debugFiles.get(debugName)}\n  2) ${item.fullPath}`
        );
      }
      debugFiles.set(debugName, item.fullPath);
      continue;
    }

    if (isLatestManifest(item.name)) {
      if (!manifestGroups.has(item.name)) {
        manifestGroups.set(item.name, []);
      }
      manifestGroups.get(item.name).push({
        srcPath: item.fullPath,
        bucket: item.bucket,
        content: fs.readFileSync(item.fullPath, 'utf8')
      });
      continue;
    }

    if (binaryFiles.has(item.name)) {
      throw new Error(
        `Artifact filename collision detected for "${item.name}":\n` +
          `  1) ${binaryFiles.get(item.name)}\n` +
          `  2) ${item.fullPath}\n` +
          `Refusing to overwrite one architecture's package with another.`
      );
    }
    binaryFiles.set(item.name, item.fullPath);
  }

  for (const [name, srcPath] of binaryFiles.entries()) {
    fs.copyFileSync(srcPath, path.join(outDir, name));
  }

  for (const [debugName, srcPath] of debugFiles.entries()) {
    fs.copyFileSync(srcPath, path.join(outDir, debugName));
  }

  for (const [manifestName, items] of manifestGroups.entries()) {
    const destPath = path.join(outDir, manifestName);
    if (items.length === 1) {
      fs.writeFileSync(destPath, items[0].content, 'utf8');
      console.log(`[stage] Copied ${manifestName} from ${items[0].bucket}`);
    } else {
      const merged = mergeManifests(items, manifestName);
      fs.writeFileSync(destPath, merged, 'utf8');
      console.log(
        `[stage] Merged ${items.length} ${manifestName} manifests (${items.map((i) => i.bucket).join(', ')})`
      );
    }
  }

  const staged = fs.readdirSync(outDir).sort();
  console.log(`[stage] Staged ${staged.length} release files in ${outDir}:`);
  for (const f of staged) {
    console.log(`  - ${f}`);
  }
}

if (require.main === module) {
  const rawDir = path.resolve(process.argv[2] || 'dist-raw');
  const outDir = path.resolve(process.argv[3] || 'dist');
  try {
    stageArtifacts(rawDir, outDir);
  } catch (err) {
    console.error(`[stage] ERROR: ${err.message}`);
    process.exit(1);
  }
}

module.exports = {
  parseUpdateManifest,
  serializeUpdateManifest,
  mergeManifests,
  stageArtifacts
};
