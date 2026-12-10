/**
 * The spectator mode in VSCode (requirement 110, agent/records/notes/spectator-mode-design.md).
 *
 *     edit.diff, file.read of a pane's session (live, not replayed)
 *         └─► SpectatorQueue (shared/spectator.ts) ─► open / close / hold
 *                                                      │      │       └─ spectator.hold to every
 *                                                      │      │          pane's session
 *                                                      │      └─ only the tab it opened, while it
 *                                                      │         is still a preview tab
 *                                                      ├─ Edits: the DiffStore diff; Git diffs:
 *                                                      │  HEAD against the file (git extension)
 *                                                      └─ a read: the file, its lines selected
 *                                                         in the middle (`calu.spectator.showReads`)
 *
 * The mode lives in this object only: Off at every start, never stored. The context key
 * `calu.spectatorMode` ("off", "edits", "git") picks the title-bar button's icon.
 *
 * When the mode leaves Off and the attached sessions know more than one checkout (the main
 * one and their worktrees), a QuickPick asks which one to watch, or all of them; with one
 * checkout nothing is asked. Diffs and reads of other checkouts are then not shown.
 */

import * as vscode from 'vscode';
import { diffKey, type DiffStore } from './diffView';
import { gitApi } from './itemActions';
import type { EditDiff, FileRead } from './protocol.generated';
import {
  SpectatorQueue,
  inSpectatorScope,
  isRead,
  readKey,
  nextSpectatorMode,
  spectatorScopes,
  spectatorModeLabel,
  spectatorSettings,
  type SpectatorAction,
  type SpectatorEntry,
  type SpectatorMode,
  type PaneCheckouts,
  type SpectatorScope,
} from './shared/spectator';

/** The context key the title-bar button reads. */
export const SPECTATOR_CONTEXT_KEY = 'calu.spectatorMode';

/** What the spectator needs of the panes. */
export interface SpectatorDeps {
  /** The diffs of the sessions' edits (the same store "Show this edit" reads). */
  readonly diffs: DiffStore;
  /**
   * Return the folder of a pane, to resolve a workspace-relative path.
   *
   * @param pane The pane's key.
   * @returns The folder, or `undefined` for a pane without one.
   */
  folderOf(pane: string): vscode.Uri | undefined;
  /**
   * List the attached panes with the worktrees their sessions know.
   *
   * @returns One entry per attached pane.
   */
  checkouts(): PaneCheckouts[];
  /**
   * Hold or release every pane's session (`spectator.hold`).
   *
   * @param held True to hold.
   * @returns A promise that resolves when every request was answered or failed.
   */
  hold(held: boolean): Promise<void>;
  /**
   * Write a line to the output channel.
   *
   * @param line The line.
   */
  log(line: string): void;
}

/** One opened entry: the two documents of a diff's tab, or the one document of a read's. */
interface Opened {
  readonly key: string;
  readonly left?: vscode.Uri;
  readonly right: vscode.Uri;
}

/** An opened entry, and whether a tab with its documents was open before the spectator opened it. */
interface Shown extends Opened {
  /** True when the tab was there before: it is the person's, and the spectator never closes it. */
  readonly existed: boolean;
}

/** The spectator mode of one window. */
export class Spectator implements vscode.Disposable {
  private readonly queue = new SpectatorQueue(() => {
    const config = vscode.workspace.getConfiguration('calu.spectator');
    return spectatorSettings(config.get('minSeconds'), config.get('maxQueue'), config.get('showReads'), config.get('readMinSeconds'));
  });
  private shown: Shown | undefined;
  private timer: ReturnType<typeof setTimeout> | undefined;
  /** Actions run one after another, so a close never overtakes its open. */
  private chain: Promise<void> = Promise.resolve();
  private readonly subscriptions: vscode.Disposable[] = [];
  /** The watched checkout; `undefined` watches all of them. */
  private scope: SpectatorScope | undefined;

  /**
   * Make the spectator, in mode Off, and set the context key.
   *
   * Side effects: listens for closed tabs, to show the next diff when the person closes one.
   *
   * @param deps The panes' parts.
   */
  constructor(private readonly deps: SpectatorDeps) {
    void vscode.commands.executeCommand('setContext', SPECTATOR_CONTEXT_KEY, 'off');
    this.subscriptions.push(
      vscode.window.tabGroups.onDidChangeTabs((change) => {
        const shown = this.shown;
        if (!shown || !change.closed.some((tab) => this.isShown(tab, shown))) return;
        this.shown = undefined;
        this.apply(this.queue.closedByUser(shown.key, Date.now()));
      }),
    );
  }

  /** The current mode. */
  get mode(): SpectatorMode {
    return this.queue.mode;
  }

  /** The watched checkout's label, or "all checkouts". */
  get watching(): string {
    return this.scope?.label ?? 'all checkouts';
  }

  /**
   * Set the mode. Leaving Off asks which checkout to watch when there are several
   * (`chooseScope`); a cancelled choice leaves the mode Off. Between Edits and Git diffs the
   * checkout stays. Off closes the entry it shows, forgets the waiting ones and releases the
   * sessions.
   *
   * Side effects: sets the context key and flashes the mode and the checkout in the status
   * bar.
   *
   * @param mode The new mode.
   * @returns A promise that resolves when the mode is set or the choice was cancelled.
   */
  async setMode(mode: SpectatorMode): Promise<void> {
    if (this.mode === 'off' && mode !== 'off') {
      const scope = await this.chooseScope();
      if (scope === null) return;
      this.scope = scope;
    }
    this.apply(this.queue.setMode(mode));
    void vscode.commands.executeCommand('setContext', SPECTATOR_CONTEXT_KEY, mode);
    const watched = mode === 'off' ? '' : ` (${this.watching})`;
    void vscode.window.setStatusBarMessage(`calu spectator mode: ${spectatorModeLabel(mode)}${watched}`, 3000);
  }

  /**
   * Go to the next mode (Off -> Edits -> Git diffs -> Off), as the title-bar button does.
   *
   * @returns A promise that resolves when the mode is set (`setMode`).
   */
  cycle(): Promise<void> {
    return this.setMode(nextSpectatorMode(this.mode));
  }

  /**
   * Ask which checkout to watch, when the attached sessions know more than one.
   *
   * @returns The chosen checkout; `undefined` for all of them, also without a question
   *   when there is at most one; `null` when the person cancelled.
   */
  private async chooseScope(): Promise<SpectatorScope | undefined | null> {
    const scopes = spectatorScopes(this.deps.checkouts());
    if (scopes.length <= 1) return undefined;
    const items: (vscode.QuickPickItem & { scope: SpectatorScope | undefined })[] = [
      { label: 'All checkouts', description: 'every edit of the attached sessions', scope: undefined },
      ...scopes.map((scope) => ({ label: scope.label, scope })),
    ];
    const chosen = await vscode.window.showQuickPick(items, {
      title: 'calu spectator mode: which checkout to watch',
      placeHolder: 'Only the diffs of this checkout are shown',
    });
    return chosen ? chosen.scope : null;
  }

  /**
   * Ask for the mode with a QuickPick and set it; a mode other than Off then asks for the
   * checkout as `setMode` does.
   *
   * @returns A promise that resolves when the person chose or cancelled.
   */
  async pick(): Promise<void> {
    const items = (['off', 'edits', 'git'] as const).map((mode) => ({
      label: spectatorModeLabel(mode),
      description: mode === this.mode ? 'current' : undefined,
      mode,
    }));
    const chosen = await vscode.window.showQuickPick(items, { title: 'calu spectator mode' });
    if (!chosen) return;
    // Choosing a mode again from the palette asks for the checkout again.
    if (chosen.mode !== 'off' && this.mode !== 'off') await this.setMode('off');
    await this.setMode(chosen.mode);
  }

  /**
   * Take a live `edit.diff` event of a pane's session. The `DiffStore` must have recorded it.
   * A diff of a checkout that is not watched is dropped.
   *
   * @param pane The pane's key.
   * @param diff The event's params.
   * @returns Nothing.
   */
  onEditDiff(pane: string, diff: EditDiff): void {
    if (this.mode === 'off' || !diff.tool_use_id) return;
    if (!inSpectatorScope(this.scope, pane, diff.checkout)) return;
    const line = typeof diff.start_line === 'number' && diff.start_line >= 1 ? diff.start_line : 1;
    this.apply(this.queue.add({ key: diffKey(diff), path: diff.path, line, pane }, Date.now()));
  }

  /**
   * Take a live `file.read` event of a pane's session. It is queued only with
   * `calu.spectator.showReads` on (`SpectatorQueue.add`); a read of a checkout that is not
   * watched is dropped.
   *
   * @param pane The pane's key.
   * @param read The event's params.
   * @returns Nothing.
   */
  onFileRead(pane: string, read: FileRead): void {
    if (this.mode === 'off' || !inSpectatorScope(this.scope, pane, read.checkout)) return;
    const line = typeof read.start_line === 'number' && read.start_line >= 1 ? read.start_line : 1;
    const end = typeof read.end_line === 'number' ? Math.max(read.end_line, line) : undefined;
    const key = readKey(read.tool_use_id, read.path, line, end);
    this.apply(this.queue.add({ key, path: read.path, line, endLine: end, pane, kind: 'read' }, Date.now()));
  }

  /**
   * Stop the timer and the listeners; releases a hold.
   *
   * @returns Nothing.
   */
  dispose(): void {
    if (this.timer) clearTimeout(this.timer);
    if (this.queue.held) void this.deps.hold(false);
    for (const subscription of this.subscriptions) subscription.dispose();
  }

  /**
   * Carry out the queue's actions in order, then set the timer for the next step.
   *
   * @param actions What the queue returned.
   * @returns Nothing; failures are written to the output channel.
   */
  private apply(actions: SpectatorAction[]): void {
    for (const action of actions) {
      this.chain = this.chain.then(() => this.run(action)).catch((error: unknown) => {
        this.deps.log(`spectator: ${error instanceof Error ? error.message : String(error)}`);
      });
    }
    if (this.timer) clearTimeout(this.timer);
    this.timer = undefined;
    const due = this.queue.dueAt();
    if (due !== undefined) {
      this.timer = setTimeout(() => this.apply(this.queue.tick(Date.now())), Math.max(0, due - Date.now()));
    }
  }

  /**
   * Carry out one action.
   *
   * @param action The action.
   * @returns A promise that resolves when it is done.
   */
  private async run(action: SpectatorAction): Promise<void> {
    if (action.kind === 'hold') {
      await this.deps.hold(action.held);
      return;
    }
    if (action.kind === 'close') {
      const shown = this.shown;
      this.shown = undefined;
      if (!shown || shown.key !== action.entry.key || shown.existed) return;
      for (const tab of vscode.window.tabGroups.all.flatMap((group) => group.tabs)) {
        // A tab the person kept (double click, an edit), pinned or has unsaved changes in stays open.
        if (this.isShown(tab, shown) && closable(tab)) await vscode.window.tabGroups.close(tab, true);
      }
      return;
    }
    const before = new Set(vscode.window.tabGroups.all.flatMap((group) => group.tabs).map(tabKey));
    const opened = await this.open(action.entry);
    this.shown = { ...opened, existed: before.has(openedKey(opened)) };
  }

  /**
   * Open one entry. A read opens its file as a preview tab with its lines selected and in the
   * middle of the editor. A diff opens the way the mode says; in mode Git diffs a file outside
   * a git repository, or one HEAD does not have, shows its edit diff instead.
   *
   * @param entry The diff or read.
   * @returns The opened tab's documents.
   */
  private async open(entry: SpectatorEntry): Promise<Opened> {
    if (isRead(entry)) {
      const file = this.fileOf(entry);
      if (!file) throw new Error(`no folder to open ${entry.path} in`);
      const document = await vscode.workspace.openTextDocument(file);
      const last = Math.min(entry.endLine ?? entry.line, document.lineCount) - 1;
      const first = Math.min(entry.line - 1, last);
      const range = new vscode.Range(first, 0, last, document.lineAt(Math.max(last, 0)).text.length);
      const editor = await vscode.window.showTextDocument(document, { preview: true, preserveFocus: true, selection: range });
      // The editor shows the whole read when it fits, otherwise its first line in the middle.
      const fits = editor.visibleRanges.length > 0 && last - first < editor.visibleRanges[0].end.line - editor.visibleRanges[0].start.line;
      editor.revealRange(fits ? range : new vscode.Range(first, 0, first, 0), vscode.TextEditorRevealType.InCenter);
      return { key: entry.key, right: file };
    }
    if (this.mode === 'git') {
      const file = this.fileOf(entry);
      const git = file && (await gitApi().catch(() => undefined));
      const repository = file && git ? git.getRepository(file) : null;
      // A file HEAD does not have (new, untracked) has no HEAD side: its edit diff instead.
      const inHead = file && repository ? await repository.show('HEAD', file.fsPath).then(() => true, () => false) : false;
      if (file && git && inHead) {
        const left = git.toGitUri(file, 'HEAD');
        const position = new vscode.Position(entry.line - 1, 0);
        await vscode.commands.executeCommand('vscode.diff', left, file, `${entry.path} (HEAD ↔ working tree)`, {
          preview: true,
          preserveFocus: true,
          selection: new vscode.Range(position, position),
        });
        return { key: entry.key, left, right: file };
      }
      // Outside a git repository, or a file HEAD does not have: the edit diff instead.
    }
    const opened = await this.deps.diffs.open(entry.key, { preserveFocus: true });
    return { key: entry.key, left: opened.before, right: opened.after };
  }

  /**
   * Resolve an entry's path to the file.
   *
   * @param entry The diff.
   * @returns The file's URI, or `undefined` for a relative path of a pane without a folder.
   */
  private fileOf(entry: SpectatorEntry): vscode.Uri | undefined {
    if (entry.path.startsWith('/')) return vscode.Uri.file(entry.path);
    const folder = this.deps.folderOf(entry.pane);
    return folder ? vscode.Uri.joinPath(folder, ...entry.path.split('/')) : undefined;
  }

  /**
   * Tell whether a tab shows an entry the spectator opened.
   *
   * @param tab Any tab.
   * @param shown The opened entry.
   * @returns True for a diff tab with the same two documents, or, for a read, a text tab
   *   of its file.
   */
  private isShown(tab: vscode.Tab, shown: Opened): boolean {
    return tabKey(tab) === openedKey(shown);
  }
}

/**
 * Name the documents of a tab, so that two tabs with the same documents get the same key.
 *
 * @param tab Any tab.
 * @returns `text <uri>` for a text tab, `diff <left> <right>` for a diff tab, "" for another kind.
 */
function tabKey(tab: vscode.Tab): string {
  const input = tab.input;
  if (input instanceof vscode.TabInputText) return `text ${input.uri.toString()}`;
  if (input instanceof vscode.TabInputTextDiff) return `diff ${input.original.toString()} ${input.modified.toString()}`;
  return '';
}

/**
 * Name the documents of an opened entry in the form of `tabKey`.
 *
 * @param opened The opened entry.
 * @returns The key a tab of it has.
 */
function openedKey(opened: Opened): string {
  return opened.left ? `diff ${opened.left.toString()} ${opened.right.toString()}` : `text ${opened.right.toString()}`;
}

/**
 * Tell whether the spectator may close a tab it showed.
 *
 * @param tab A tab with the shown entry's documents.
 * @returns True only for a preview tab that is not pinned and has no unsaved changes.
 */
function closable(tab: vscode.Tab): boolean {
  return tab.isPreview && !tab.isPinned && !tab.isDirty;
}
