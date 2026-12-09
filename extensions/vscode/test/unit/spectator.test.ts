// The spectator mode's queue (shared/spectator.ts, requirement 110): the order of the diffs,
// the time each one is shown, the merge of one file's diffs in mode Git diffs, the hold at the
// queue's limit and its release, mode Off, and the reads: off by default, shown for their own
// time, never holding, the oldest dropped past READS_KEPT. Pure: no VSCode, no timers (the time
// is passed in).
import { describe, expect, it } from 'vitest';
import {
  READS_KEPT,
  SpectatorQueue,
  inSpectatorScope,
  readKey,
  nextSpectatorMode,
  spectatorScopes,
  spectatorModeLabel,
  spectatorSettings,
  type SpectatorAction,
  type SpectatorEntry,
  type SpectatorSettings,
} from '../../src/shared/spectator';

/**
 * Build a queue entry.
 *
 * @param key The diff key; also the path unless `path` is given.
 * @param path The file.
 * @returns The entry, from pane "p".
 */
function entry(key: string, path = key): SpectatorEntry {
  return { key, path, line: 1, pane: 'p' };
}

/**
 * Build a read entry.
 *
 * @param key The entry's key; also the path.
 * @returns The read of lines 5 to 9, from pane "p".
 */
function read(key: string): SpectatorEntry {
  return { key, path: key, line: 5, endLine: 9, pane: 'p', kind: 'read' };
}

/** Most tests use these settings: 6 s per diff, 2 s per read, a limit of 3, and reads shown. */
const WITH_READS: SpectatorSettings = { minSeconds: 6, maxQueue: 3, showReads: true, readMinSeconds: 2 };

/**
 * Describe actions compactly for comparisons.
 *
 * @param actions What the queue returned.
 * @returns E.g. ["close a", "open b", "hold"].
 */
function show(actions: SpectatorAction[]): string[] {
  return actions.map((a) => (a.kind === 'hold' ? (a.held ? 'hold' : 'release') : `${a.kind} ${a.entry.key}`));
}

/**
 * Make a queue in a mode.
 *
 * @param mode The mode.
 * @param settings The settings (default: `WITH_READS`).
 * @returns The queue.
 */
function queue(mode: 'edits' | 'git', settings: SpectatorSettings = WITH_READS): SpectatorQueue {
  const q = new SpectatorQueue(() => settings);
  q.setMode(mode);
  return q;
}

describe('the spectator queue', () => {
  it('shows each diff for at least the minimum time, in order, and keeps the last open', () => {
    const q = queue('edits');
    expect(show(q.add(entry('a'), 0))).toEqual(['open a']);
    expect(show(q.add(entry('b'), 1000))).toEqual([]);
    expect(q.dueAt()).toBe(6000);
    expect(show(q.tick(5999))).toEqual([]);
    expect(show(q.tick(6000))).toEqual(['close a', 'open b']);
    expect(q.dueAt()).toBeUndefined();
    expect(show(q.tick(60_000))).toEqual([]); // the last one stays
    expect(show(q.add(entry('c'), 60_000))).toEqual(['close b', 'open c']); // its time was up
  });

  it('keeps every edit of one file in mode Edits and merges them in mode Git diffs', () => {
    const edits = queue('edits');
    edits.add(entry('x'), 0);
    edits.add(entry('a1', 'a'), 1);
    edits.add(entry('a2', 'a'), 2);
    expect(edits.pending.map((e) => e.key)).toEqual(['a1', 'a2']);
    const git = queue('git');
    git.add(entry('x'), 0);
    git.add(entry('a1', 'a'), 1);
    git.add(entry('b1', 'b'), 2);
    git.add(entry('a2', 'a'), 3);
    expect(git.pending.map((e) => e.key)).toEqual(['a2', 'b1']);
  });

  it('holds when the waiting diffs reach the limit and releases when none waits', () => {
    const q = queue('edits');
    q.add(entry('shown'), 0);
    q.add(entry('1'), 1);
    q.add(entry('2'), 2);
    expect(show(q.add(entry('3'), 3))).toEqual(['hold']);
    expect(q.held).toBe(true);
    expect(show(q.add(entry('4'), 4))).toEqual([]); // held once
    expect(show(q.tick(6000))).toEqual(['close shown', 'open 1']);
    expect(show(q.tick(12_000))).toEqual(['close 1', 'open 2']);
    expect(show(q.tick(18_000))).toEqual(['close 2', 'open 3']);
    expect(show(q.tick(24_000))).toEqual(['close 3', 'open 4', 'release']);
    expect(q.held).toBe(false);
  });

  it('never holds with a limit of 0', () => {
    const q = queue('edits', { ...WITH_READS, maxQueue: 0 });
    const actions = Array.from({ length: 50 }, (_, i) => q.add(entry(String(i)), i)).flat();
    expect(actions.some((a) => a.kind === 'hold')).toBe(false);
  });

  it('opens the next diff at once when the person closed the shown one', () => {
    const q = queue('edits');
    q.add(entry('a'), 0);
    q.add(entry('b'), 1);
    expect(show(q.closedByUser('other', 2))).toEqual([]);
    expect(show(q.closedByUser('a', 2))).toEqual(['open b']);
  });

  it('closes, forgets and releases when switched off, and ignores diffs while off', () => {
    const q = queue('edits');
    q.add(entry('shown'), 0);
    for (const key of ['1', '2', '3']) q.add(entry(key), 1);
    expect(q.held).toBe(true);
    expect(show(q.setMode('off'))).toEqual(['close shown', 'release']);
    expect(q.pending).toEqual([]);
    expect(show(q.add(entry('late'), 2))).toEqual([]);
    expect(q.current).toBeUndefined();
  });
});

describe('the reads in the spectator queue', () => {
  it('queues no read while showReads is off, which is the default', () => {
    const q = queue('edits', { ...WITH_READS, showReads: false });
    expect(show(q.add(read('r'), 0))).toEqual([]);
    expect(q.current).toBeUndefined();
  });

  it('shows a read for its own minimum time and a diff for the diffs', () => {
    const q = queue('edits');
    expect(show(q.add(read('r1'), 0))).toEqual(['open r1']);
    q.add(entry('d'), 1);
    expect(q.dueAt()).toBe(2000); // the read's 2 s
    expect(show(q.tick(2000))).toEqual(['close r1', 'open d']);
    q.add(read('r2'), 2001);
    expect(q.dueAt()).toBe(8000); // the diff's 6 s
  });

  it('never holds for reads and releases when only reads wait', () => {
    const q = queue('edits');
    q.add(entry('shown'), 0);
    for (let n = 0; n < 10; n++) expect(show(q.add(read(`r${n}`), n + 1))).toEqual([]);
    expect(q.held).toBe(false);
    q.add(entry('1'), 20);
    q.add(entry('2'), 21);
    expect(show(q.add(entry('3'), 22))).toEqual(['hold']); // three diffs wait
    expect(show(q.tick(6000))).toContain('open r0');
    for (let t = 8000; !q.pending.every((e) => e.kind === 'read'); t += 6000) q.tick(t);
    expect(q.held).toBe(false);
  });

  it('drops the oldest waiting read past READS_KEPT and keeps the diffs', () => {
    const q = queue('git');
    q.add(entry('shown'), 0);
    q.add(entry('d'), 1);
    for (let n = 0; n <= READS_KEPT; n++) q.add(read(`r${n}`), n + 2);
    const pending = q.pending.map((e) => e.key);
    expect(pending.length).toBe(READS_KEPT + 1);
    expect(pending[0]).toBe('d');
    expect(pending).not.toContain('r0');
    expect(pending).toContain(`r${READS_KEPT}`);
  });

  it('does not merge a read with a waiting diff of the same file in mode Git diffs', () => {
    const q = queue('git');
    q.add(entry('shown'), 0);
    q.add(entry('a1', 'a'), 1);
    q.add({ ...read('ra'), path: 'a' }, 2);
    q.add(entry('a2', 'a'), 3);
    expect(q.pending.map((e) => e.key)).toEqual(['a2', 'ra']);
  });

  it('gives each read its own key', () => {
    expect(readKey('t1', 'a.py', 5, 9)).toBe('read:t1:a.py:5:9');
    expect(readKey('t1', 'a.py', 5, null)).toBe('read:t1:a.py:5:');
  });
});

describe('the spectator mode and settings', () => {
  it('cycles Off, Edits, Git diffs and names each', () => {
    expect(nextSpectatorMode('off')).toBe('edits');
    expect(nextSpectatorMode('edits')).toBe('git');
    expect(nextSpectatorMode('git')).toBe('off');
    expect(['off', 'edits', 'git'].map((m) => spectatorModeLabel(m as 'off'))).toEqual(['Off', 'Edits', 'Git diffs']);
  });

  it('bounds the settings and takes the defaults for anything else', () => {
    expect(spectatorSettings(0.2, -3, true, 0)).toEqual({ minSeconds: 1, maxQueue: 0, showReads: true, readMinSeconds: 1 });
    expect(spectatorSettings('x', undefined)).toEqual({ minSeconds: 6, maxQueue: 20, showReads: false, readMinSeconds: 3 });
    expect(spectatorSettings(10, 7.9, 'yes', 4)).toEqual({ minSeconds: 10, maxQueue: 7, showReads: false, readMinSeconds: 4 });
  });
});

describe('the checkout the spectator watches', () => {
  it('lists the main checkout first, then the worktrees, with folders only for several panes', () => {
    expect(spectatorScopes([{ pane: 'a', folder: 'shop', worktrees: [] }]).map((s) => s.label)).toEqual(['main checkout']);
    const two = spectatorScopes([
      { pane: 'a', folder: 'shop', worktrees: ['agent-1'] },
      { pane: 'b', folder: 'docs', worktrees: [] },
    ]);
    expect(two.map((s) => [s.pane, s.checkout, s.label])).toEqual([
      ['a', '.', 'shop: main checkout'],
      ['a', 'agent-1', 'shop: agent-1'],
      ['b', '.', 'docs: main checkout'],
    ]);
  });

  it('keeps the diffs of the watched pane and checkout only, or every diff without a scope', () => {
    const [main, worktree] = spectatorScopes([{ pane: 'a', folder: 'shop', worktrees: ['agent-1'] }]);
    expect(inSpectatorScope(undefined, 'b', null)).toBe(true);
    expect(inSpectatorScope(main, 'a', '.')).toBe(true);
    expect(inSpectatorScope(main, 'a', 'agent-1')).toBe(false);
    expect(inSpectatorScope(worktree, 'a', 'agent-1')).toBe(true);
    expect(inSpectatorScope(main, 'b', '.')).toBe(false);
    expect(inSpectatorScope(main, 'a', undefined)).toBe(false); // outside every checkout
  });
});

describe('the strip that names held steps', () => {
  it('names the spectator, the pause, or an open decision as the reason', async () => {
    const { heldStripText, PAUSE_HOLD_REASON, SPECTATOR_HOLD_REASON } = await import('../../src/shared/chatModel');
    expect(heldStripText(1, [SPECTATOR_HOLD_REASON]).text).toBe('1 step held while the spectator shows the diffs');
    expect(heldStripText(2, [PAUSE_HOLD_REASON, PAUSE_HOLD_REASON]).text).toBe('2 steps held while the session is paused');
    expect(heldStripText(2, [SPECTATOR_HOLD_REASON, 'escalation 4']).text).toBe('2 steps held until you decide');
    expect(heldStripText(1, []).text).toBe('1 step held until you decide');
  });
});
