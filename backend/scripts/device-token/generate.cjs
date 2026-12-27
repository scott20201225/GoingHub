#!/usr/bin/env node
'use strict';
// External X-Device-Token feeder for workbuddy2api-hub.
// Calls the locally installed official WorkBuddy desktop client's native/turing-sdk
// to generate a real v3:... token, then atomically writes it to a file and/or pushes
// it to the gateway API (/settings/device-token).
//
// This repository does NOT bundle, download, or fake the official SDK, Node, or Wine.
//
// Usage:
//   node scripts/device-token/generate.cjs --sdk <turing-sdk-dir> --out <file>
//   node scripts/device-token/generate.cjs --sdk <turing-sdk-dir> --push http://127.0.0.1:8788 --api-key <key> [--uid <uid>] [--ttl 600]
//   node scripts/device-token/generate.cjs --sdk <turing-sdk-dir> --out <file> --push <url> --api-key <key>
//
// Optional flags: --channel 109144 --product WorkBuddy --version 5.13.2 --timeout-ms 15000
// Env fallbacks: WB_TURING_SDK_DIR, WB_TURING_CHANNEL, WB_TURING_PRODUCT, WB_TURING_VERSION
//
// Security: only prints token length, never the token value itself.
const fs = require('node:fs');
const path = require('node:path');

const MAX_LEN = 4096;

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const eq = a.indexOf('=');
    if (eq > 0) {
      out[a.slice(2, eq)] = a.slice(eq + 1);
    } else {
      const next = argv[i + 1];
      out[a.slice(2)] = next && !next.startsWith('--') ? (i++, next) : 'true';
    }
  }
  return out;
}

function isValidToken(tok) {
  if (typeof tok !== 'string') return false;
  const t = tok.trim();
  if (!t || t.length > MAX_LEN) return false;
  for (let i = 0; i < t.length; i++) {
    const code = t.charCodeAt(i);
    if (code < 0x21 || code > 0x7e) return false;
  }
  return true;
}

async function fetchToken({ sdkDir, channel, product, version, timeoutMs }) {
  const entry = path.join(sdkDir, 'index.cjs');
  if (!fs.existsSync(entry)) {
    throw new Error('SDK directory missing index.cjs: ' + sdkDir);
  }
  const binding = require(entry);
  if (typeof binding.isSupported === 'function' && !binding.isSupported()) {
    const why = typeof binding.getLoadError === 'function' ? binding.getLoadError() : 'unsupported';
    throw new Error('SDK does not support this platform: ' + why);
  }
  if (typeof binding.configure !== 'function' || typeof binding.fetchDeviceToken !== 'function') {
    throw new Error('SDK missing configure / fetchDeviceToken');
  }
  binding.configure(Number(channel), product, version);
  const raw = await binding.fetchDeviceToken({
    usingCachedMessage: true,
    includesOutdatedMessage: false,
    includesDeviceInfo: true,
    timeoutMs,
  });
  const tok = typeof raw === 'string' ? raw.trim() : '';
  if (!isValidToken(tok)) {
    throw new Error('SDK returned empty or invalid token (must be visible ASCII, <= 4096 bytes)');
  }
  return tok;
}

function writeAtomic(filePath, token) {
  const resolved = path.resolve(filePath);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  const tmp = `${resolved}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, token + '\n', { mode: 0o600 });
  fs.renameSync(tmp, resolved);
}

async function pushToken({ baseUrl, apiKey, uid, token, ttl, timeoutMs }) {
  const base = baseUrl.replace(/\/+$/, '');
  const endpoint = uid
    ? `${base}/settings/device-token/accounts/${encodeURIComponent(uid)}`
    : `${base}/settings/device-token`;
  const body = { token };
  if (ttl > 0) body.ttl_seconds = ttl;
  const res = await fetch(endpoint, {
    method: 'PUT',
    headers: {
      'Content-Type': 'application/json',
      Authorization: 'Bearer ' + apiKey,
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs),
  });
  const text = await res.text();
  if (!res.ok) {
    throw new Error(`gateway API HTTP ${res.status}: ${text.slice(0, 200)}`);
  }
  return text;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help || (!args.sdk && !args.out && !args.push && !process.env.WB_TURING_SDK_DIR)) {
    process.stdout.write(
      fs.readFileSync(__filename, 'utf8').split('\n').slice(1, 18).join('\n') + '\n'
    );
    return;
  }
  const sdkDir = args.sdk || process.env.WB_TURING_SDK_DIR;
  if (!sdkDir) throw new Error('missing --sdk (path to official native/turing-sdk)');
  if (!args.out && !args.push) throw new Error('specify at least one of --out or --push');
  if (args.push && !args['api-key']) throw new Error('--push requires --api-key');

  const timeoutMs = Number(args['timeout-ms'] || 15000);
  const token = await fetchToken({
    sdkDir,
    channel: args.channel || process.env.WB_TURING_CHANNEL || '109144',
    product: args.product || process.env.WB_TURING_PRODUCT || 'WorkBuddy',
    version: args.version || process.env.WB_TURING_VERSION || '5.13.2',
    timeoutMs,
  });

  const targets = [];
  if (args.out) {
    writeAtomic(args.out, token);
    targets.push('file:' + args.out);
  }
  if (args.push) {
    await pushToken({
      baseUrl: args.push,
      apiKey: args['api-key'],
      uid: args.uid || '',
      token,
      ttl: Number(args.ttl || 0),
      timeoutMs,
    });
    targets.push(args.uid ? 'push:' + args.uid : 'push:global');
  }
  // Never print token contents.
  process.stdout.write(`device token ok: len=${token.length} -> ${targets.join(', ')}\n`);
}

main().catch((err) => {
  process.stderr.write('device token failed: ' + (err && err.message ? err.message : String(err)) + '\n');
  process.exit(1);
});
