#!/usr/bin/env node
// Isolated, non-recording Google Meet guest participant. Never uses personal cookies.
import { chromium } from 'playwright';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { fileURLToPath } from 'node:url';
import { randomUUID } from 'node:crypto';

export const ASSISTANT_NAME = process.env.MN_ASSISTANT_NAME || "Meeting Notes Assistant";
export const OFF_LABELS = {
  microphone: /^Turn on microphone(?:\s*\(.*\))?$/i,
  camera: /^Turn on camera(?:\s*\(.*\))?$/i,
};
const ON_LABELS = {
  microphone: /^Turn off microphone(?:\s*\(.*\))?$/i,
  camera: /^Turn off camera(?:\s*\(.*\))?$/i,
};
export function validateTarget(url) {
  const target = new URL(url);
  if (target.origin !== 'https://meet.google.com' || !/^\/[a-z]{3}-[a-z]{4}-[a-z]{3}$/.test(target.pathname) || target.search || target.hash || target.username || target.password) {
    throw new Error('Only a canonical Google Meet meeting URL is supported');
  }
  return target.href;
}
export function validateTimes(start, end, now = Date.now()) {
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start || end - start > 4 * 3600000 || end <= now || start - now > 24 * 3600000) {
    throw new Error('Meeting must have a future cutoff and a bounded duration');
  }
}
function assertOrigin(page, expected = 'https://meet.google.com') {
  if (new URL(page.url()).origin !== expected) throw new Error('Unexpected main-frame origin; interaction stopped');
}
export async function disableMedia(page, expectedOrigin = 'https://meet.google.com') {
  assertOrigin(page, expectedOrigin);
  for (const kind of ['microphone', 'camera']) {
    const offControl = page.getByRole('button', { name: OFF_LABELS[kind] });
    if (await offControl.count() === 1 && await offControl.isVisible()) continue;
    const onControl = page.getByRole('button', { name: ON_LABELS[kind] });
    if (await onControl.count() !== 1 || !await onControl.isVisible()) throw new Error(`Cannot verify ${kind} control`);
    await onControl.click({ timeout: 3000 });
    await offControl.waitFor({ state: 'visible', timeout: 3000 });
  }
  await verifyMedia(page, expectedOrigin);
}
export async function verifyMedia(page, expectedOrigin = 'https://meet.google.com') {
  assertOrigin(page, expectedOrigin);
  for (const kind of ['microphone', 'camera']) {
    const control = page.getByRole('button', { name: OFF_LABELS[kind] });
    if (await control.count() !== 1 || !await control.isVisible()) throw new Error(`${kind} is not verifiably off`);
  }
}
export async function enterGuestName(page, expectedOrigin = 'https://meet.google.com') {
  assertOrigin(page, expectedOrigin);
  const input = page.getByRole('textbox', { name: /(?:your name|what.?s your name)/i });
  if (await input.count() !== 1 || !await input.isVisible()) throw new Error('Guest name entry unavailable; sign-in or unsupported prejoin flow');
  await input.fill(ASSISTANT_NAME);
}
export async function requestAdmission(page, expectedOrigin = 'https://meet.google.com', checkActive = () => {}) {
  checkActive();
  await verifyMedia(page, expectedOrigin);
  const name = page.getByRole('textbox', { name: /(?:your name|what.?s your name)/i });
  if (await name.count() !== 1 || await name.inputValue() !== ASSISTANT_NAME) throw new Error('Assistant disclosure not verified');
  const join = page.getByRole('button', { name: /^(?:Ask to join|Join now)$/i });
  if (await join.count() !== 1 || !await join.isVisible()) throw new Error('Admission control unavailable');
  // Recheck after asynchronous UI reads; never retry an uncertain click.
  assertOrigin(page, expectedOrigin);
  checkActive();
  await join.click({ timeout: 5000 });
}
export async function meetingState(page, expectedOrigin = 'https://meet.google.com') {
  assertOrigin(page, expectedOrigin);
  if (await page.getByRole('button', { name: /^(?:Leave call|Leave meeting)(?:\s*\(.*\))?$/i }).isVisible().catch(() => false)) return 'attending';
  if (await page.getByText(/(?:denied your request|can't join this (?:call|meeting)|not allowed to join|no one responded|meeting has ended|you were removed)/i).first().isVisible().catch(() => false)) return 'denied_or_ended';
  if (await page.getByText(/(?:asking to join|you'll join.*lets you in|someone.*let you in)/i).first().isVisible().catch(() => false)) return 'admission_pending';
  return 'unknown';
}
export async function blockedReason(page, expectedOrigin = 'https://meet.google.com') {
  assertOrigin(page, expectedOrigin);
  if (await page.getByText(/you can't join this video call/i).first().isVisible().catch(() => false)) return 'Google Meet rejected the isolated guest before name entry';
  return 'Guest name entry unavailable; sign-in or unsupported prejoin flow';
}
export function privateDirectory(directory) {
  // Reject symlinked ancestors as well as the directory itself.
  let ancestor = path.resolve(directory);
  while (ancestor !== path.dirname(ancestor)) {
    if (fs.existsSync(ancestor) && fs.lstatSync(ancestor).isSymbolicLink()) throw new Error('Symlinked runtime path');
    ancestor = path.dirname(ancestor);
  }
  fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
  const stat = fs.lstatSync(directory);
  if (!stat.isDirectory() || stat.uid !== process.getuid()) throw new Error('Runtime ownership invalid');
  fs.chmodSync(directory, 0o700);
}
export function atomicPrivateWrite(filename, content) {
  const temporary = filename + '.' + randomUUID() + '.tmp';
  try {
    fs.writeFileSync(temporary, content, { mode: 0o600, flag: 'wx' });
    fs.renameSync(temporary, filename);
  } finally { if (fs.existsSync(temporary)) fs.unlinkSync(temporary); }
}
export function activeGuard(end, cancelled) {
  if (cancelled() || Date.now() >= end) throw new Error('Worker cancelled or expired');
}
export async function leaveMeeting(page, expectedOrigin = 'https://meet.google.com') {
  assertOrigin(page, expectedOrigin);
  const leave = page.getByRole('button', { name: /^(?:Leave call|Leave meeting)(?:\s*\(.*\))?$/i });
  if (await leave.count() === 1 && await leave.isVisible()) await leave.click({ timeout: 3000 });
}

export async function installMediaGuards(context, page) {
  await context.addInitScript(() => {
    if (navigator.mediaDevices) {
      Object.defineProperty(navigator.mediaDevices, 'getUserMedia', { value: async () => { throw new DOMException('Assistant media capture disabled', 'NotAllowedError'); } });
      Object.defineProperty(navigator.mediaDevices, 'getDisplayMedia', { value: async () => { throw new DOMException('Assistant screen capture disabled', 'NotAllowedError'); } });
    }
  });
  const browserSession = await context.newCDPSession(page);
  for (const name of ['microphone', 'camera']) {
    await browserSession.send('Browser.setPermission', { permission: { name }, setting: 'denied', origin: 'https://meet.google.com' });
  }
}
async function main() {
  process.umask(0o077);
  const command = process.argv[2];
  const runtime = path.resolve(process.env.MN_PARTICIPANT_RUNTIME || path.join(os.homedir(), 'MeetingNotes', 'participant-test'));
  const repository = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
  if (runtime === '/' || runtime === repository || runtime.startsWith(repository + path.sep)) throw new Error('Runtime must be outside the repository');
  const statusFile = path.join(runtime, 'status.json');
  if (['status', 'leave'].includes(command)) privateDirectory(runtime);
  if (command === 'status') {
    const descriptor = fs.openSync(statusFile, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    try { console.log(fs.readFileSync(descriptor, 'utf8')); } finally { fs.closeSync(descriptor); }
    return;
  }
  if (command === 'leave') {
    const descriptor = fs.openSync(path.join(runtime, 'worker.lock'), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    let token;
    try { token = JSON.parse(fs.readFileSync(descriptor, 'utf8')).token; } finally { fs.closeSync(descriptor); }
    atomicPrivateWrite(path.join(runtime, 'leave.request'), token);
    console.log('Leave requested');
    return;
  }
  if (!['prepare', 'join'].includes(command)) throw new Error('Usage: meeting_participant.mjs prepare|join|status|leave');
  const url = validateTarget(process.env.MN_MEETING_URL || '');
  for (const timestamp of [process.env.MN_MEETING_START, process.env.MN_MEETING_END]) {
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})$/.test(timestamp || '')) throw new Error('Offset-aware meeting timestamps required');
  }
  const start = Date.parse(process.env.MN_MEETING_START || '');
  const end = Date.parse(process.env.MN_MEETING_END || '');
  validateTimes(start, end);
  privateDirectory(runtime);
  const lock = path.join(runtime, 'worker.lock');
  const lockFd = fs.openSync(lock, 'wx', 0o600);
  const token = randomUUID();
  fs.writeFileSync(lockFd, JSON.stringify({ pid: process.pid, token }));
  const runDirectory = path.join(runtime, 'run-' + token);
  let context;
  let page;
  let stopped = false;
  let terminal = false;
  const update = (state, detail = '') => {
    atomicPrivateWrite(statusFile, JSON.stringify({ state, detail, pid: process.pid, updated_at: new Date().toISOString(), cutoff: new Date(end).toISOString(), recording: false, assistant: ASSISTANT_NAME }, null, 2));
    console.log(`${new Date().toISOString()} ${state}${detail ? ': ' + detail : ''}`);
  };
  const leaveRequested = () => {
    try {
      const descriptor = fs.openSync(path.join(runtime, 'leave.request'), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
      try { return fs.readFileSync(descriptor, 'utf8') === token; } finally { fs.closeSync(descriptor); }
    } catch (error) { if (error.code === 'ENOENT') return false; throw error; }
  };
  let closePromise;
  const stop = () => {
    stopped = true;
    if (context && !closePromise) closePromise = context.close().catch(() => {});
  };
  const checkActive = () => activeGuard(end, () => stopped || leaveRequested());
  process.on('SIGINT', stop);
  process.on('SIGTERM', stop);
  let cutoff;
  let cancellationPoll;
  let phase = 'browser_launch';
  try {
    // Browser shutdown, independent of UI polling, enforces the hard deadline.
    privateDirectory(runDirectory);
    cutoff = setTimeout(stop, Math.max(0, end - Date.now()));
    cancellationPoll = setInterval(() => {
      try { if (leaveRequested() || Date.now() >= end) stop(); } catch { stop(); }
    }, 200);
    checkActive();
    update('launching');
    context = await chromium.launchPersistentContext(path.join(runDirectory, 'profile'), {
      channel: 'chrome', headless: false, permissions: [], timeout: 30000,
      args: ['--disable-sync', '--no-first-run'],
    });
    checkActive();
    phase = 'media_capture_guard';
    context.setDefaultTimeout(5000);
    page = context.pages()[0] || await context.newPage();
    await installMediaGuards(context, page);
    checkActive();
    phase = 'meeting_navigation';
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    assertOrigin(page);
    phase = 'guest_name_entry';
    await page.getByRole('textbox', { name: /(?:your name|what.?s your name)/i }).waitFor({ state: 'visible', timeout: 20000 });
    checkActive();
    await enterGuestName(page);
    phase = 'media_verification';
    await disableMedia(page);
    checkActive();
    update('prejoin_ready', 'Guest name set; microphone and camera verified off');
    if (command === 'prepare') {
      update('prepared', 'No admission requested');
      terminal = true;
      return;
    }
    phase = 'waiting_for_start';
    while (!stopped && Date.now() < start && !leaveRequested()) await page.waitForTimeout(Math.min(500, start - Date.now()));
    if (stopped || Date.now() >= end || leaveRequested()) return;
    await verifyMedia(page);
    phase = 'admission';
    update('admission_requesting');
    try { await requestAdmission(page, 'https://meet.google.com', checkActive); } catch {
      update('admission_uncertain', 'Single request may have been delivered; no retry');
    }
    const admissionDeadline = Math.min(end, Date.now() + 120000);
    let admitted = false;
    let lastState = '';
    while (!stopped && Date.now() < end && !leaveRequested()) {
      const state = await meetingState(page);
      if (state !== lastState) { update(state); lastState = state; }
      if (state === 'denied_or_ended') { terminal = true; return; }
      if (state === 'attending') {
        admitted = true;
        // Do not stay in a meeting if its media state changes unexpectedly.
        await verifyMedia(page);
      }
      if (!admitted && Date.now() >= admissionDeadline) { update('admission_timeout', 'No verified attendance within two minutes; closing browser'); terminal = true; return; }
      if (admitted && state !== 'attending') { update('attendance_lost', 'No automatic rejoin'); terminal = true; return; }
      await page.waitForTimeout(500);
    }
  } catch (error) {
    // Do not log browser errors: they can include the private meeting URL.
    let detail = `Failed at ${phase}; no further admission attempt`;
    if (page && !page.isClosed() && phase === 'guest_name_entry') detail = await blockedReason(page).catch(() => 'Unexpected or unavailable page; no diagnostic content collected');
    if (stopped || Date.now() >= end) detail = 'Cancelled or cutoff reached; closing isolated browser';
    terminal = true;
    update('blocked', error.message.startsWith('Unexpected') ? 'Unexpected origin; no interaction' : detail);
    process.exitCode = 1;
  } finally {
    try {
      if (!stopped && page && !page.isClosed()) await leaveMeeting(page).catch(() => {});
      stop();
      await closePromise;
      if (!terminal) update('left', 'Browser closed; no recording performed');
    } finally {
      clearTimeout(cutoff);
      clearInterval(cancellationPoll);
      process.off('SIGINT', stop);
      process.off('SIGTERM', stop);
      fs.closeSync(lockFd);
      fs.unlinkSync(lock);
    }
  }
}
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(() => { console.error('Participant could not start. Check configuration, deadline, and exclusive runtime lock.'); process.exitCode = 1; });
}
