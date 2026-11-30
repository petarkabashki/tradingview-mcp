import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, lstatSync, mkdtempSync, readdirSync, readFileSync, realpathSync, mkdirSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const skills = readdirSync(join(root, 'skills')).filter((n) => existsSync(join(root, 'skills', n, 'SKILL.md')));
const posix = process.platform !== 'win32';

describe('cross-harness setup', () => {
  it('keeps one copy of the instructions', () => {
    assert.equal(readFileSync(join(root, 'CLAUDE.md'), 'utf8').trim(), '@AGENTS.md');
    assert.ok(readFileSync(join(root, 'AGENTS.md')).length < 32 * 1024);
  });

  it('gives every skill portable front matter', () => {
    for (const name of skills) {
      const front = readFileSync(join(root, 'skills', name, 'SKILL.md'), 'utf8').split('---')[1];
      assert.equal(front.match(/^name: (.+)$/m)?.[1].trim(), name);
      const description = front.match(/^description: (.+)$/m)?.[1] ?? '';
      assert.ok(description.length > 0 && description.length <= 1024, name);
      assert.ok(!description.includes(': '), `${name}: a colon breaks strict YAML`);
    }
  });

  it('links every skill into .agents/skills', { skip: !posix }, () => {
    assert.deepEqual(readdirSync(join(root, '.agents', 'skills')).sort(), [...skills].sort());
    for (const name of skills) {
      assert.equal(realpathSync(join(root, '.agents', 'skills', name)), realpathSync(join(root, 'skills', name)));
    }
  });

  it('links user skills without overwriting', { skip: !posix }, () => {
    const home = mkdtempSync(join(tmpdir(), 'agent-setup-'));
    mkdirSync(join(home, '.claude', 'skills', skills[0]), { recursive: true });
    const run = () => execFileSync(join(root, 'scripts', 'agent-setup.sh'), ['skills', '--user'], { env: { ...process.env, HOME: home }, encoding: 'utf8' });
    const first = run();
    assert.match(first, /skipped/);
    assert.ok(!lstatSync(join(home, '.claude', 'skills', skills[0])).isSymbolicLink());
    assert.ok(lstatSync(join(home, '.agents', 'skills', skills[0])).isSymbolicLink());
    assert.doesNotMatch(run(), /^linked/m);
  });
});
