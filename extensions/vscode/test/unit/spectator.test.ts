// The spectator mode's queue (shared/spectator.ts, requirement 110): the order of the diffs,
// the time each one is shown, the merge of one file's diffs in mode Git diffs, the hold at the
// queue's limit and its release, and mode Off. Pure: no VSCode, no timers (the time is passed in).
import { describe, expect, it } from 'vitest';
import {
  SpectatorQueue,
  inSpectatorScope,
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
  return { diffKey: key, path, line: 1, pane: 'p' };
}

/**
 * Describe actions compactly for comparisons.
 *
 * @param actions What the queue returned.
 * @returns E.g. ["close a", "open b", "hold"].
 */
function show(actions: SpectatorAction[]): string[] {
  return actions.map((a) => (a.kind === 'hold' ? (a.held ? 'hold' : 'release') : `${a.kind} ${a.entry.diffKey}`));
}

/**
 * Make a queue in a mode.
 *
 * @param mode The mode.
 * @param settings The settings (default: 6 s, limit 3).
 * @returns The queue.
 */
function queue(mode: 'edits' | 'git', settings: SpectatorSettings = { minSeconds: 6, maxQueue: 3 }): SpectatorQueue {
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
    expect(edits.pending.map((e) => e.diffKey)).toEqual(['a1', 'a2']);
    const git = queue('git');
    git.add(entry('x'), 0);
    git.add(entry('a1', 'a'), 1);
    git.add(entry('b1', 'b'), 2);
    git.add(entry('a2', 'a'), 3);
    expect(git.pending.map((e) => e.diffKey)).toEqual(['a2', 'b1']);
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
    const q = queue('edits', { minSeconds: 6, maxQueue: 0 });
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

describe('the spectator mode and settings', () => {
  it('cycles Off, Edits, Git diffs and names each', () => {
    expect(nextSpectatorMode('off')).toBe('edits');
    expect(nextSpectatorMode('edits')).toBe('git');
    expect(nextSpectatorMode('git')).toBe('off');
    expect(['off', 'edits', 'git'].map((m) => spectatorModeLabel(m as 'off'))).toEqual(['Off', 'Edits', 'Git diffs']);
  });

  it('bounds the settings and takes the defaults for anything else', () => {
    expect(spectatorSettings(0.2, -3)).toEqual({ minSeconds: 1, maxQueue: 0 });
    expect(spectatorSettings('x', undefined)).toEqual({ minSeconds: 6, maxQueue: 20 });
    expect(spectatorSettings(10, 7.9)).toEqual({ minSeconds: 10, maxQueue: 7 });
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
