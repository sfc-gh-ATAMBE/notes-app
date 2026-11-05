import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { chromium } from 'playwright';
import { ASSISTANT_NAME, validateTarget, validateTimes, disableMedia, verifyMedia, enterGuestName, requestAdmission, meetingState, leaveMeeting, blockedReason, activeGuard, privateDirectory, atomicPrivateWrite, installMediaGuards } from '../scripts/meeting_participant.mjs';

test('strict meeting URL and deadline validation', () => {
  assert.equal(validateTarget('https://meet.google.com/abc-defg-hij'), 'https://meet.google.com/abc-defg-hij');
  for (const url of ['https://evil.example/abc-defg-hij', 'https://meet.google.com/abc-defg-hij?x=1', 'https://meet.google.com/', 'https://user@meet.google.com/abc-defg-hij']) assert.throws(() => validateTarget(url));
  const now = Date.now();
  validateTimes(now + 1000, now + 60000, now);
  assert.throws(() => validateTimes(now - 10000, now - 1000, now));
  assert.throws(() => validateTimes(now, now + 5 * 3600000, now));
  assert.throws(() => validateTimes(NaN, now + 1000, now));
});

test('expiry, cancellation and private atomic runtime writes', () => {
  assert.throws(() => activeGuard(Date.now() - 1, () => false));
  assert.throws(() => activeGuard(Date.now() + 10000, () => true));
  activeGuard(Date.now() + 10000, () => false);
  const temporary = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'mn-participant-test-'));
  try {
    const directory = path.join(temporary, 'runtime');
    privateDirectory(directory);
    assert.equal(fs.statSync(directory).mode & 0o777, 0o700);
    const file = path.join(directory, 'status.json');
    atomicPrivateWrite(file, 'one');
    atomicPrivateWrite(file, 'two');
    assert.equal(fs.readFileSync(file, 'utf8'), 'two');
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    const linked = path.join(temporary, 'linked');
    fs.symlinkSync(directory, linked);
    assert.throws(() => privateDirectory(linked));
    const victim = path.join(temporary, 'victim');
    fs.writeFileSync(victim, 'unchanged');
    fs.unlinkSync(file);
    fs.symlinkSync(victim, file);
    atomicPrivateWrite(file, 'safe replacement');
    assert.equal(fs.readFileSync(victim, 'utf8'), 'unchanged');
  } finally { fs.rmSync(temporary, { recursive: true, force: true }); }
});

test('synthetic Chrome prejoin, media guards, pending admission and leave', async () => {
  const server = http.createServer((_request, response) => {
    response.setHeader('Content-Type', 'text/html; charset=utf-8');
    response.end(`<input aria-label="Your name"><button aria-label="Turn off microphone" onclick="this.setAttribute('aria-label','Turn on microphone')">Mic</button><button aria-label="Turn off camera" onclick="this.setAttribute('aria-label','Turn on camera')">Camera</button><button onclick="document.querySelector('#state').textContent='Asking to join'; this.remove()">Ask to join</button><p id="state"></p>`);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    await installMediaGuards(context, page);
    await page.goto(origin);
    const capture = await page.evaluate(async () => {
      const results = [];
      for (const method of ['getUserMedia', 'getDisplayMedia']) {
        try { await navigator.mediaDevices[method]({ audio: true, video: true }); results.push('unexpected success'); }
        catch (error) { results.push(error.name); }
      }
      return results;
    });
    assert.deepEqual(capture, ['NotAllowedError', 'NotAllowedError']);
    await assert.rejects(() => verifyMedia(page, origin));
    await enterGuestName(page, origin);
    assert.equal(await page.getByRole('textbox').inputValue(), ASSISTANT_NAME);
    await disableMedia(page, origin);
    await verifyMedia(page, origin);
    await assert.rejects(() => requestAdmission(page, 'https://meet.google.com'));
    await page.getByRole('textbox').fill('Wrong name');
    await assert.rejects(() => requestAdmission(page, origin));
    await enterGuestName(page, origin);
    await assert.rejects(() => requestAdmission(page, origin, () => { throw new Error('Cancelled'); }));
    await requestAdmission(page, origin);
    assert.equal(await meetingState(page, origin), 'admission_pending');
    await assert.rejects(() => requestAdmission(page, origin));
    await page.setContent('<button aria-label="Turn on microphone">Mic</button><button aria-label="Turn on camera">Camera</button><button aria-label="Leave call" onclick="document.body.textContent=\'Left\'">Leave</button>');
    assert.equal(await meetingState(page, origin), 'attending');
    await leaveMeeting(page, origin);
    assert.equal(await page.locator('body').innerText(), 'Left');
    await page.setContent('<p>Someone denied your request</p>');
    assert.equal(await meetingState(page, origin), 'denied_or_ended');
    await page.setContent("<p>You can't join this video call</p>");
    assert.match(await blockedReason(page, origin), /rejected the isolated guest/);
    await assert.rejects(() => blockedReason(page));
    await page.setContent('<p>Unrecognized page</p>');
    assert.equal(await meetingState(page, origin), 'unknown');
    await page.setContent('<button aria-label="Turn on microphone">Mic</button>');
    await assert.rejects(() => disableMedia(page, origin));
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
