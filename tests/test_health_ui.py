"""Exercise the panel's health wording without a browser dependency."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_panel_words_the_hub_verdict_and_counts_only_real_problems():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js not installed")
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync('hub/ui/app.js', 'utf8');
const start = source.indexOf('function formatAge(');
const end = source.indexOf('\nfunction deviceName(', start);
assert.ok(start > 0 && end > start);
const context = {};
vm.createContext(context);
vm.runInContext(source.slice(start, end), context);
const { formatAge, issueText, attentionIssues, deviceIssue, clockText, playerStatusLabel, commandReason, commandLine, copyPayload, sourceVerdict, updateDeviceLine, formatBytes } = context;

assert.equal(formatAge(null), '—');
assert.equal(formatAge(3.4), '3 sn');
assert.equal(formatAge(600), '10 dk');
assert.equal(formatAge(3 * 3600), '3 sa');
assert.equal(formatAge(148 * 86400), '148 gün');
assert.equal(formatAge(-5), '0 sn');

assert.equal(clockText(null), '—');
assert.equal(clockText(-40), 'Doğru');
assert.equal(clockText(-32 * 86400), '32 gün geride');
assert.equal(clockText(7200), '2 sa ileride');

assert.equal(issueText({code: 'not_playing', detail: 'reconnecting'}), 'Yeniden bağlanıyor');
assert.equal(issueText({code: 'not_playing', detail: 'something-new'}), 'something-new');
assert.equal(issueText({code: 'resources', detail: 'disk, temperature'}), 'Disk dolu, sıcaklık yüksek');
assert.equal(issueText({code: 'sources_failing', detail: 'Yayin3'}), 'Kaynak yanıt vermiyor');
assert.equal(issueText({code: 'future_code'}), 'future_code');
assert.equal(playerStatusLabel(undefined), 'Durum bilinmiyor');

const device = (approved, issues) => ({approved, health: {issues}});
// Information (wrong clock, waiting for approval) is shown but is not a problem.
assert.equal(deviceIssue(device(true, [{code: 'clock', level: 'info'}])), null);
assert.equal(deviceIssue(device(false, [{code: 'pending_approval', level: 'info'}])), 'pending');
assert.equal(deviceIssue(device(true, [{code: 'clock', level: 'info'}, {code: 'on_fallback', level: 'warn'}])), 'on_fallback');
assert.equal(deviceIssue(device(false, [{code: 'pending_approval', level: 'info'}, {code: 'offline', level: 'bad'}])), 'offline');
assert.equal(attentionIssues({}).length, 0);
assert.equal(deviceIssue({approved: true}), null);

assert.equal(commandReason('', '  '), null);
assert.equal(commandReason('Siyah ekran', ''), 'Siyah ekran');
assert.equal(commandReason('', ' kasa üstü '), 'kasa üstü');
assert.equal(commandReason('Ses yok', 'USB kart'), 'Ses yok: USB kart');
assert.equal(commandReason('', 'x'.repeat(300)).length, 200);

const expired = commandLine({command: 'reboot', status: 'expired', age_seconds: 900, reason: 'Bakım', result_message: 'expired: no result'});
assert.equal(expired.title, 'Reboot · 15 dk önce');
assert.deepEqual([expired.statusText, expired.kind, expired.note], ['Süresi doldu', 'warn', 'Bakım · Cihaz komutu zamanında almadı']);
assert.equal(commandLine({command: 'reboot', status: 'expired', age_seconds: 1, result_message: 'expired: the device never reported a result'}).note, 'Cihaz komutu aldı ama sonucu bildirmedi');
assert.equal(commandLine({command: 'reboot', status: 'failed', age_seconds: 1, result_message: 'sudo failed'}).note, 'sudo failed');

const counts = (ok, failing, standby) => ({ok, failing, standby, stale: 0, unknown: 0, offline: 0});
assert.equal(sourceVerdict({verdict: 'down', counts: counts(0, 1, 0)})[0], 'Ulaşılamıyor');
assert.equal(sourceVerdict({verdict: 'down', counts: counts(0, 3, 0)})[0], 'Hiçbir cihaz ulaşamıyor');
assert.equal(sourceVerdict({verdict: 'partial', counts: counts(2, 1, 0)})[1], 'warn');
assert.equal(sourceVerdict({verdict: 'later', counts: counts(0, 0, 0)})[0], 'later');
const done = commandLine({command: 'player_restart', status: 'completed', age_seconds: 20, reason: null, result_message: 'ok'});
assert.deepEqual([done.statusText, done.note], ['Tamamlandı', '']);
assert.equal(commandLine({command: 'new_thing', status: 'odd', age_seconds: 1}).statusText, 'odd');

// A copied list never carries the source device's audio settings.
const streams = [{id: 'a', url: 'rtmp://x/a', seconds: 30}];
const body = copyPayload({default_seconds: 45, audio: {enabled: true, volume: 80, output: 'usb'}}, streams);
assert.deepEqual(body.audio, {enabled: true, volume: 80, output: 'usb'});
assert.equal(body.default_seconds, 45);
assert.equal(JSON.stringify(body.streams), JSON.stringify(streams));
assert.notEqual(body.streams[0], streams[0]);
assert.equal(JSON.stringify(copyPayload({}, streams).audio), JSON.stringify({enabled: false, volume: 50, output: 'auto'}));

assert.equal(issueText({code: 'player_frozen', detail: 'silent'}), 'Oynatıcı yanıt vermiyor');
assert.equal(issueText({code: 'player_frozen', detail: 'stalled'}), 'Görüntü ilerlemiyor');
assert.equal(commandLine({command: 'update', update: {version: '0.1.15'}, status: 'completed', age_seconds: 120}).title, 'Güncelleme 0.1.15 · 2 dk önce');

const dev = extra => ({agent_version: '0.1.14', online: true, capable: true, on_version: false, command_status: null, command_message: null, ...extra});
const line = extra => { const view = updateDeviceLine(dev(extra)); return [view.text, view.kind, view.selectable]; };
assert.deepEqual(line({}), ['Sürüm 0.1.14', '', true]);
assert.deepEqual(line({on_version: true, command_status: 'completed'}), ['Bu sürümde', 'ok', false]);
assert.deepEqual(line({command_status: 'queued'}), ['Kuyrukta', 'info', false]);
assert.deepEqual(line({command_status: 'delivered'}), ['Kuruluyor', 'info', false]);
assert.deepEqual(line({command_status: 'failed', command_message: 'back on 0.1.14'}), ['Başarısız', 'bad', true]);
assert.equal(updateDeviceLine(dev({command_status: 'failed', command_message: 'back on 0.1.14'})).note, 'back on 0.1.14');
assert.deepEqual(line({command_status: 'expired'}), ['Süresi doldu', 'warn', true]);
assert.deepEqual(line({capable: false, agent_version: '0.1.13'}), ['Uzaktan güncellenemez', '', false]);
assert.ok(updateDeviceLine(dev({capable: false, agent_version: '0.1.13'})).note.includes('SSH'));
assert.equal(updateDeviceLine(dev({online: false})).note, 'Çevrimdışı');
assert.equal(updateDeviceLine(dev({online: false, command_status: 'queued'})).note, 'Cihaz çevrimdışı; açılınca alır');
assert.equal(formatBytes(61234), '60 KB');
assert.equal(formatBytes(3 * 1048576), '3.0 MB');
console.log('health UI wording passed');
'''
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, "-e", script], cwd=root, capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
