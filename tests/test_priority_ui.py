"""Exercise the real streamRow function without a browser dependency."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_priority_choice_is_exclusive_within_one_device():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js not installed")
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync('hub/ui/app.js', 'utf8');
const start = source.indexOf('function streamRow(');
const end = source.indexOf('\nfunction renderDrawer()', start);
class Element {
  constructor() { this.children = []; }
  setAttribute(name, value) { this[name] = value; }
  focus() { this.focused = true; }
  append(...items) { for (const item of items) { item.parent = this; this.children.push(item); } }
  prepend(item) { item.parent = this; this.children.unshift(item); }
  closest(name) { return this.className === name.slice(1) ? this : this.parent?.closest(name); }
  querySelectorAll(name) {
    return this.children.flatMap(item => [...(item.className === name.slice(1) ? [item] : []), ...item.querySelectorAll(name)]);
  }
}
const context = {
  document: {createElement: () => new Element()},
  el: (tag, className) => Object.assign(new Element(), {className}),
  streamHealthView: () => new Element(),
};
vm.createContext(context);
vm.runInContext(source.slice(start, end), context);
const playlist = Object.assign(new Element(), {className: 'playlist'});
const elsewhere = Object.assign(new Element(), {className: 'playlist'});
const make = priority => context.streamRow({id: 'test', url: 'rtsp://source/live', seconds: 30, enabled: true, priority});
playlist.append(make(true), make(false));
elsewhere.append(make(true));
const [first, second] = playlist.querySelectorAll('.stream-priority');
assert.equal(first.checked, true);
assert.equal(second.checked, false);
second.checked = true;
second.onchange();
assert.equal(first.checked, false);
assert.equal(second.checked, true);
assert.equal(elsewhere.querySelectorAll('.stream-priority')[0].checked, true);
second.checked = false;
second.onchange();
assert.equal(first.checked, false);
assert.equal(second.checked, false);
const fallback = playlist.querySelectorAll('.stream-fallback-enabled')[0];
const address = playlist.querySelectorAll('.stream-fallback-url')[0];
assert.equal(address.hidden, true);
fallback.checked = true; fallback.onchange();
assert.equal(address.hidden, false);
assert.equal(address.focused, true);
address.value = 'rtmp://backup/live';
fallback.checked = false; fallback.onchange();
assert.equal(address.hidden, true);
assert.equal(address.value, 'rtmp://backup/live');
console.log('priority UI selection passed');
'''
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([node, "-e", script], cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
