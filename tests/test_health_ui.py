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
const { formatAge, issueText, attentionIssues, deviceIssue, clockText, playerStatusLabel } = context;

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
console.log('health UI wording passed');
'''
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, "-e", script], cwd=root, capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
