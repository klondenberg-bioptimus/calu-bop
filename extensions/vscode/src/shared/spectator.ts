/**
 * The spectator mode's queue of diffs and reads (requirement 110,
 * agent/records/notes/spectator-mode-design.md).
 *
 * No `vscode` import: the time comes in as an argument, and every method returns what the
 * caller has to do (open an entry, close the one it opened, hold or release the sessions).
 *
 *     add(entry) ─► waiting ─► shown for >= minSeconds (a diff)  ─► closed when the next opens
 *                    │                   or readMinSeconds (a read)  (the last one stays open)
 *                    ├─ diffs waiting >= maxQueue ─► hold    no diff waiting ─► release
 *                    └─ reads waiting > readsKept ─► the oldest waiting read is dropped
 *
 * A read never holds the agents: it only shows where they looked.
 */

/** Off: nothing is shown. Edits: the edit diff the checkers saw. Git: HEAD against the file. */
export type SpectatorMode = 'off' | 'edits' | 'git';

/** The modes in the order the title-bar button goes through them. */
export const SPECTATOR_MODES: readonly SpectatorMode[] = ['off', 'edits', 'git'];

/**
 * Return the mode after `mode` in the button's order (Off -> Edits -> Git diffs -> Off).
 *
 * @param mode The current mode.
 * @returns The next mode.
 */
export function nextSpectatorMode(mode: SpectatorMode): SpectatorMode {
  return SPECTATOR_MODES[(SPECTATOR_MODES.indexOf(mode) + 1) % SPECTATOR_MODES.length];
}

/**
 * Name a mode for people.
 *
 * @param mode The mode.
 * @returns "Off", "Edits" or "Git diffs".
 */
export function spectatorModeLabel(mode: SpectatorMode): string {
  return mode === 'off' ? 'Off' : mode === 'edits' ? 'Edits' : 'Git diffs';
}

/** What the queue keeps of one `edit.diff` or `file.read` event. */
export interface SpectatorEntry {
  /** A diff is the `DiffStore` key (`diffKey`); a read is `read:` with the call, path and lines. */
  readonly key: string;
  /** The `path` of the event: workspace-relative, or absolute outside the workspace. */
  readonly path: string;
  /** 1-based line to show: the event's `start_line`, else 1. */
  readonly line: number;
  /** The pane the event came from (its key), so the caller finds the folder. */
  readonly pane: string;
  /** "diff" for `edit.diff` (the default), "read" for `file.read`. */
  readonly kind?: 'diff' | 'read';
  /** For a read: its last line, inclusive; `undefined` for the end of the file. */
  readonly endLine?: number;
}

/**
 * Build the key of a read entry.
 *
 * @param toolUseId The call's id.
 * @param path The file.
 * @param start Its first line.
 * @param end Its last line, or `null` for the end.
 * @returns A key no diff has.
 */
export function readKey(toolUseId: string, path: string, start: number, end: number | null | undefined): string {
  return `read:${toolUseId}:${path}:${start}:${end ?? ''}`;
}

/** The settings `calu.spectator.*`. */
export interface SpectatorSettings {
  /** Seconds each diff (a write) is shown at least. */
  readonly minSeconds: number;
  /** Waiting diffs at which the sessions are held; 0 never holds. */
  readonly maxQueue: number;
  /** Whether the files the agents read are shown too. */
  readonly showReads: boolean;
  /** Seconds each read is shown at least. */
  readonly readMinSeconds: number;
}

/** At most this many reads wait; a further read drops the oldest waiting one. */
export const READS_KEPT = 20;

/** The checkouts one pane's session knows: "." and its worktrees (`HonestyInfo.worktrees`). */
export interface PaneCheckouts {
  /** The pane's key. */
  readonly pane: string;
  /** The pane's folder name, to tell the panes apart in the choice. */
  readonly folder: string;
  /** The worktrees' names; the main checkout "." is added by `spectatorScopes`. */
  readonly worktrees: readonly string[];
}

/** One checkout the spectator can watch: a pane and the checkout's name ("." the main one). */
export interface SpectatorScope {
  readonly pane: string;
  readonly checkout: string;
  /** What the choice shows: the name, with the folder when several panes are attached. */
  readonly label: string;
}

/**
 * List the checkouts the spectator can be limited to.
 *
 * @param panes The attached panes with their sessions' worktrees.
 * @returns One scope per pane and checkout: the main checkout ("." shown as "main checkout")
 *   first, then the worktrees in their order. Labels carry the folder name only when there
 *   are several panes.
 */
export function spectatorScopes(panes: readonly PaneCheckouts[]): SpectatorScope[] {
  const several = panes.length > 1;
  return panes.flatMap((pane) =>
    ['.', ...pane.worktrees.filter((name) => name !== '.')].map((checkout) => {
      const name = checkout === '.' ? 'main checkout' : checkout;
      return { pane: pane.pane, checkout, label: several ? `${pane.folder}: ${name}` : name };
    }),
  );
}

/**
 * Tell whether a diff belongs to the watched checkout.
 *
 * @param scope The watched checkout; `undefined` watches every checkout.
 * @param pane The pane the diff came from.
 * @param checkout The diff's `checkout` ("." the main one; `null` or `undefined` outside
 *   every checkout, or from a calu that does not send it).
 * @returns True when every checkout is watched, or pane and checkout are the watched ones.
 */
export function inSpectatorScope(scope: SpectatorScope | undefined, pane: string, checkout: string | null | undefined): boolean {
  return !scope || (scope.pane === pane && (checkout ?? null) === scope.checkout);
}

/** One thing the caller has to do. */
export type SpectatorAction =
  | { readonly kind: 'open'; readonly entry: SpectatorEntry }
  | { readonly kind: 'close'; readonly entry: SpectatorEntry }
  | { readonly kind: 'hold'; readonly held: boolean };

/** The default settings, as in package.json. */
export const SPECTATOR_DEFAULTS: SpectatorSettings = { minSeconds: 6, maxQueue: 20, showReads: false, readMinSeconds: 3 };

/**
 * Read a number of seconds: at least 1, the default for anything that is not a number.
 *
 * @param value The configured value.
 * @param fallback The default.
 * @returns The seconds.
 */
function seconds(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? Math.max(1, value) : fallback;
}

/**
 * Read the settings with their bounds: at least 1 second, a queue limit of 0 or more.
 *
 * @param minSeconds The configured seconds of a diff (anything; a non-number takes the default).
 * @param maxQueue The configured limit (anything; a non-number takes the default).
 * @param showReads Whether reads are shown (anything but `true` is off).
 * @param readMinSeconds The configured seconds of a read (as `minSeconds`).
 * @returns The settings.
 */
export function spectatorSettings(minSeconds: unknown, maxQueue: unknown, showReads?: unknown, readMinSeconds?: unknown): SpectatorSettings {
  const limit = typeof maxQueue === 'number' && Number.isFinite(maxQueue) ? Math.max(0, Math.floor(maxQueue)) : SPECTATOR_DEFAULTS.maxQueue;
  return {
    minSeconds: seconds(minSeconds, SPECTATOR_DEFAULTS.minSeconds),
    maxQueue: limit,
    showReads: showReads === true,
    readMinSeconds: seconds(readMinSeconds, SPECTATOR_DEFAULTS.readMinSeconds),
  };
}

/**
 * Tell whether an entry is a read.
 *
 * @param entry The entry.
 * @returns True for a `file.read` entry.
 */
export function isRead(entry: SpectatorEntry): boolean {
  return entry.kind === 'read';
}

/** The queue: the mode, the entry shown now, the entries that wait, and whether it holds. */
export class SpectatorQueue {
  private modeNow: SpectatorMode = 'off';
  private shown: { entry: SpectatorEntry; since: number } | undefined;
  private readonly waiting: SpectatorEntry[] = [];
  private holding = false;

  /**
   * Make an empty queue in mode Off.
   *
   * @param settings Returns the settings in force; asked at every step, so a change applies
   *   at once.
   */
  constructor(private readonly settings: () => SpectatorSettings) {}

  /** The current mode. */
  get mode(): SpectatorMode {
    return this.modeNow;
  }

  /** The diffs and reads that wait to be shown, oldest first (a copy). */
  get pending(): readonly SpectatorEntry[] {
    return [...this.waiting];
  }

  /** The diff or read shown now, if any. */
  get current(): SpectatorEntry | undefined {
    return this.shown?.entry;
  }

  /** Whether the queue holds the sessions. */
  get held(): boolean {
    return this.holding;
  }

  /**
   * Change the mode. Off closes the entry shown, forgets the waiting ones and releases the
   * hold. Between Edits and Git diffs the waiting entries stay; diffs are shown the new way,
   * reads as before.
   *
   * @param mode The new mode.
   * @returns What to do.
   */
  setMode(mode: SpectatorMode): SpectatorAction[] {
    this.modeNow = mode;
    if (mode !== 'off') return [];
    const actions: SpectatorAction[] = [];
    if (this.shown) actions.push({ kind: 'close', entry: this.shown.entry });
    this.shown = undefined;
    this.waiting.length = 0;
    return actions.concat(this.release());
  }

  /**
   * Queue a diff or a read, and show it at once if nothing is shown or the shown one's time
   * is up.
   *
   * In mode Git diffs a diff of a file whose diff already waits replaces that one in its
   * place: the HEAD diff shows the file as it is when it opens. A read is queued only with
   * `showReads` on; when more than `READS_KEPT` reads wait, the oldest waiting read is
   * dropped. Only waiting diffs count for the hold. In mode Off nothing happens.
   *
   * @param entry The diff or read.
   * @param now The time in milliseconds.
   * @returns What to do.
   */
  add(entry: SpectatorEntry, now: number): SpectatorAction[] {
    if (this.modeNow === 'off') return [];
    const read = isRead(entry);
    if (read && !this.settings().showReads) return [];
    const same =
      this.modeNow === 'git' && !read ? this.waiting.findIndex((waiting) => !isRead(waiting) && waiting.path === entry.path) : -1;
    if (same >= 0) this.waiting[same] = entry;
    else this.waiting.push(entry);
    if (read && this.waiting.filter(isRead).length > READS_KEPT) {
      this.waiting.splice(this.waiting.findIndex(isRead), 1);
    }
    const actions = this.advance(now);
    const { maxQueue } = this.settings();
    if (!this.holding && maxQueue > 0 && this.waitingDiffs() >= maxQueue) {
      this.holding = true;
      actions.push({ kind: 'hold', held: true });
    }
    return actions;
  }

  /**
   * Count the diffs that wait.
   *
   * @returns The number of waiting entries that are no reads.
   */
  private waitingDiffs(): number {
    return this.waiting.filter((waiting) => !isRead(waiting)).length;
  }

  /**
   * Give the time the shown entry is due to make room for the next one.
   *
   * @param shown The shown entry and when it opened.
   * @returns `since` plus the minimum time of its kind, in milliseconds.
   */
  private dueOf(shown: { entry: SpectatorEntry; since: number }): number {
    const settings = this.settings();
    return shown.since + (isRead(shown.entry) ? settings.readMinSeconds : settings.minSeconds) * 1000;
  }

  /**
   * Move on when the shown diff's time is up and another waits. Call it at `dueAt`.
   *
   * @param now The time in milliseconds.
   * @returns What to do.
   */
  tick(now: number): SpectatorAction[] {
    return this.advance(now);
  }

  /**
   * Tell the queue that the person closed the entry it showed: the next one opens at once.
   *
   * @param key The closed entry's key.
   * @param now The time in milliseconds.
   * @returns What to do; nothing when the key is not the shown entry's.
   */
  closedByUser(key: string, now: number): SpectatorAction[] {
    if (this.shown?.entry.key !== key) return [];
    this.shown = undefined;
    return this.advance(now);
  }

  /**
   * Return when `tick` has to be called next.
   *
   * @returns The time in milliseconds, or `undefined` when nothing waits.
   */
  dueAt(): number | undefined {
    if (!this.waiting.length || !this.shown) return undefined;
    return this.dueOf(this.shown);
  }

  /**
   * Show the next waiting entry if the shown one had its time; release when no diff waits.
   *
   * @param now The time in milliseconds.
   * @returns What to do.
   */
  private advance(now: number): SpectatorAction[] {
    const actions: SpectatorAction[] = [];
    const due = this.shown ? this.dueOf(this.shown) : now;
    if (this.waiting.length && now >= due) {
      if (this.shown) actions.push({ kind: 'close', entry: this.shown.entry });
      const entry = this.waiting.shift() as SpectatorEntry;
      this.shown = { entry, since: now };
      actions.push({ kind: 'open', entry });
    }
    if (!this.waitingDiffs()) actions.push(...this.release());
    return actions;
  }

  /**
   * End the hold, if the queue holds.
   *
   * @returns The release, or nothing.
   */
  private release(): SpectatorAction[] {
    if (!this.holding) return [];
    this.holding = false;
    return [{ kind: 'hold', held: false }];
  }
}
