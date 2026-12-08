/**
 * The spectator mode's queue of diffs (requirement 110, agent/records/notes/spectator-mode-design.md).
 *
 * No `vscode` import: the time comes in as an argument, and every method returns what the
 * caller has to do (open a diff, close the one it opened, hold or release the sessions).
 *
 *     add(diff) ─► waiting ─► shown for >= minSeconds ─► closed when the next one opens
 *                    │                                    (the last one stays open)
 *                    └─ waiting >= maxQueue ─► hold        waiting empty ─► release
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

/** What the queue keeps of one `edit.diff` event. */
export interface SpectatorEntry {
  /** The `DiffStore` key of the diff (`diffKey`). */
  readonly diffKey: string;
  /** The `path` of the event: workspace-relative, or absolute outside the workspace. */
  readonly path: string;
  /** 1-based line to show: the event's `start_line`, else 1. */
  readonly line: number;
  /** The pane the event came from (its key), so the caller finds the folder. */
  readonly pane: string;
}

/** The settings `calu.spectator.*`. */
export interface SpectatorSettings {
  /** Seconds each diff is shown at least. */
  readonly minSeconds: number;
  /** Waiting diffs at which the sessions are held; 0 never holds. */
  readonly maxQueue: number;
}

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
export const SPECTATOR_DEFAULTS: SpectatorSettings = { minSeconds: 6, maxQueue: 20 };

/**
 * Read the settings with their bounds: at least 1 second, a queue limit of 0 or more.
 *
 * @param minSeconds The configured seconds (anything; a non-number takes the default).
 * @param maxQueue The configured limit (anything; a non-number takes the default).
 * @returns The settings.
 */
export function spectatorSettings(minSeconds: unknown, maxQueue: unknown): SpectatorSettings {
  const seconds = typeof minSeconds === 'number' && Number.isFinite(minSeconds) ? Math.max(1, minSeconds) : SPECTATOR_DEFAULTS.minSeconds;
  const limit = typeof maxQueue === 'number' && Number.isFinite(maxQueue) ? Math.max(0, Math.floor(maxQueue)) : SPECTATOR_DEFAULTS.maxQueue;
  return { minSeconds: seconds, maxQueue: limit };
}

/** The queue: the mode, the diff shown now, the diffs that wait, and whether it holds. */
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

  /** The diffs that wait to be shown, oldest first (a copy). */
  get pending(): readonly SpectatorEntry[] {
    return [...this.waiting];
  }

  /** The diff shown now, if any. */
  get current(): SpectatorEntry | undefined {
    return this.shown?.entry;
  }

  /** Whether the queue holds the sessions. */
  get held(): boolean {
    return this.holding;
  }

  /**
   * Change the mode. Off closes the diff shown, forgets the waiting ones and releases the
   * hold. Between Edits and Git diffs the waiting diffs stay and are shown the new way.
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
   * Queue a diff, and show it at once if nothing is shown or the shown one's time is up.
   *
   * In mode Git diffs a diff of a file that already waits replaces that one in its place:
   * the HEAD diff shows the file as it is when it opens. In mode Off nothing happens.
   *
   * @param entry The diff.
   * @param now The time in milliseconds.
   * @returns What to do.
   */
  add(entry: SpectatorEntry, now: number): SpectatorAction[] {
    if (this.modeNow === 'off') return [];
    const same = this.modeNow === 'git' ? this.waiting.findIndex((waiting) => waiting.path === entry.path) : -1;
    if (same >= 0) this.waiting[same] = entry;
    else this.waiting.push(entry);
    const actions = this.advance(now);
    const { maxQueue } = this.settings();
    if (!this.holding && maxQueue > 0 && this.waiting.length >= maxQueue) {
      this.holding = true;
      actions.push({ kind: 'hold', held: true });
    }
    return actions;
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
   * Tell the queue that the person closed the diff it showed: the next one opens at once.
   *
   * @param diffKey The closed diff's key.
   * @param now The time in milliseconds.
   * @returns What to do; nothing when the key is not the shown diff's.
   */
  closedByUser(diffKey: string, now: number): SpectatorAction[] {
    if (this.shown?.entry.diffKey !== diffKey) return [];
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
    return this.shown.since + this.settings().minSeconds * 1000;
  }

  /**
   * Show the next waiting diff if the shown one had its time; release when nothing waits.
   *
   * @param now The time in milliseconds.
   * @returns What to do.
   */
  private advance(now: number): SpectatorAction[] {
    const actions: SpectatorAction[] = [];
    const due = this.shown ? this.shown.since + this.settings().minSeconds * 1000 : now;
    if (this.waiting.length && now >= due) {
      if (this.shown) actions.push({ kind: 'close', entry: this.shown.entry });
      const entry = this.waiting.shift() as SpectatorEntry;
      this.shown = { entry, since: now };
      actions.push({ kind: 'open', entry });
    }
    if (!this.waiting.length) actions.push(...this.release());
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
