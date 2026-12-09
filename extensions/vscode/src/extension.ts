/**
 * Entry point of the calu extension: creates the parts and wires them together.
 *
 *     activate
 *       ├─ PaneGroup               paneGroup.ts: one pane per root folder (requirement 85)
 *       │    └─ Pane
 *       │         ├─ Bridge (calu ide)       host/bridgeCore.ts + a child process (bridge.ts)
 *       │         ├─ ChatHost                host/chatHost.ts: what the chat's messages and the
 *       │         │                          bridge's events do (shared with `calu web`)
 *       │         ├─ ChatViewProvider        the view state; the first pane's in the view calu.chat
 *       │         ├─ HostUi                  VSCode's dialogs, editors, diff views (below)
 *       │         └─ Sessions                host/sessions.ts with VSCode's QuickPick and terminal
 *       ├─ SettingsPanel, CheckerFileSystem, ContextDocuments, DiffStore, Installer
 *       ├─ Spectator               spectator.ts: the spectator mode, the window's diffs one by one
 *       └─ commands calu.* (package.json); they act on the pane in front (`PaneGroup.front`)
 *
 * The extension starts these processes:
 *   - `calu ide`, as a child process (the bridge), one per root folder.
 *   - `calu serve`, only when the user chooses to start the server; the command is typed into
 *     an integrated terminal.
 *   - The uv installer and `uv tool install`, only after the user confirmed them in a modal.
 * Sessions run in `calu serve`; they keep running when the editor closes.
 */

import * as vscode from 'vscode';
import { Installer } from './bootstrap';
import { errorText, type Bridge } from './bridge';
import type { AnyChecker, IdeStatusResult } from './bridgeProtocol';
import type { ChatViewProvider } from './chatView';
import { CHECKER_SCHEME, CHECKER_STORED_SCHEME, CheckerFileSystem, pickChecker } from './checkerFs';
import { addCommentCommand, inputBoxProvider } from './comment';
import { normaliseRelativePath } from './commentPayload';
import { CONTEXT_SCHEME, ContextDocuments } from './contextDoc';
import { DIFF_SCHEME, DiffStore } from './diffView';
import type { HostUi } from './host/chatHost';
import type { Sessions } from './host/sessions';
import { watchSaves } from './humanDiffs';
import { runItemAction } from './itemActions';
import { PaneGroup, type Pane } from './paneGroup';
import type { EditDiff, FileRead } from './protocol.generated';
import { QuestionThreads, readQuestionSettings } from './question';
import { vscodeInput } from './sessions';
import { SettingsPanel } from './settingsPanel';
import { Spectator } from './spectator';
import { CLAUDE_DOCS_URL } from './shared/bootstrap';
import { statusBarEntry } from './shared/chatModel';
import { ARC_VIEW_ID, ArcViewProvider } from './arc/arcView';
import type { ChatSettings, WebviewMessage } from './shared/messages';
import { rootInstallCommand } from './shared/serverCommand';
import type { FixAction } from './shared/settingsModel';
import { isSourceRef, splitLine } from './shared/sourceRefs';
import { isAttached, isKnownFile, own, type ViewState } from './shared/viewState';

/** What `activate` returns, for the integration tests. Each member belongs to the pane in front. */
export interface CaluApi {
  readonly bridge: Bridge;
  readonly chat: ChatViewProvider;
  readonly sessions: Sessions;
  /**
   * Handle a message as if the chat webview had posted it (the integration tests send chat
   * messages and decisions this way).
   *
   * @param message The message.
   * @returns A promise that resolves when the message was handled.
   */
  handleWebviewMessage(message: WebviewMessage): Promise<void>;
}

/**
 * Activate the extension (called by VSCode once, after start-up): create the parts, register
 * views, providers and commands, and start one bridge per root folder in the background
 * (`PaneGroup`).
 *
 * @param context The extension context; everything created here is disposed with it.
 * @returns The parts of the pane in front, for tests.
 */
export function activate(context: vscode.ExtensionContext): CaluApi {
  const output = vscode.window.createOutputChannel('calu');
  const version = String((context.extension.packageJSON as { version?: unknown }).version ?? '0');
  const installer = new Installer(output);
  const diffs = new DiffStore();
  // The spectator mode (requirement 110): the live edit diffs of every pane, one after the other.
  const spectator = new Spectator({
    diffs,
    folderOf: (key) => group?.panes.find((pane) => pane.key === key)?.folder?.uri,
    checkouts: () =>
      (group?.panes ?? [])
        .filter((pane) => isAttached(pane.chat.state))
        .map((pane) => ({ pane: pane.key, folder: pane.folder?.name ?? '', worktrees: pane.chat.state.honesty?.worktrees ?? [] })),
    hold: async (held) => {
      await Promise.all(
        (group?.panes ?? [])
          .filter((pane) => isAttached(pane.chat.state))
          .map((pane) =>
            pane.bridge.session('spectator.hold', { held }).then(
              () => undefined,
              (error: unknown) => output.appendLine(`spectator: spectator.hold failed: ${errorText(error)}`),
            ),
          ),
      );
    },
    log: (line) => output.appendLine(line),
  });

  // Made below, after the parts its panes use. The callbacks that read it before then (a
  // pane's first state change) find `undefined`.
  let group: PaneGroup | undefined;

  /**
   * Return the pane the commands act on (`PaneGroup.front`).
   *
   * @returns The pane.
   * @throws Error if called before the pane group exists (only during activation).
   */
  function front(): Pane {
    if (!group) throw new Error('calu is still starting.');
    return group.front;
  }

  /**
   * Return every pane.
   *
   * @returns The panes; `[]` before the pane group exists.
   */
  function allPanes(): readonly Pane[] {
    return group?.panes ?? [];
  }

  // ---------------------------------------------------------------- status bar item

  // The "calu" item of the status bar is always visible, also while the view is hidden or folded
  // away behind the secondary side bar's "…". Clicking it opens the calu chat, which a new
  // profile does not show at first. It shows the state of the pane in front.
  const statusItem = vscode.window.createStatusBarItem('calu.status', vscode.StatusBarAlignment.Right, 100);
  statusItem.name = 'calu';
  statusItem.command = 'calu.openChat';
  let statusShown = '';

  /**
   * Show a view state in the status bar item, if it differs from what it shows.
   *
   * @param state The state of the pane in front.
   * @returns Nothing.
   */
  function showStatus(state: ViewState): void {
    const entry = statusBarEntry(state);
    const key = `${entry.text}\n${entry.tooltip}\n${entry.warning}`;
    if (key === statusShown) return;
    statusShown = key;
    statusItem.text = entry.text;
    statusItem.tooltip = entry.tooltip;
    statusItem.backgroundColor = entry.warning ? new vscode.ThemeColor('statusBarItem.warningBackground') : undefined;
  }
  context.subscriptions.push(statusItem);

  // ---------------------------------------------------------------- documents and panels

  const contextDocs = new ContextDocuments(
    () => front().bridge.session('context.get', {}),
    (escalationId) => front().bridge.session('escalation.context', { escalation_id: escalationId }),
    errorText,
  );
  const checkerFs = new CheckerFileSystem(() => front().bridge);

  /**
   * List the checkers: those of the session attached in the pane in front, else those of
   * calu's settings.
   *
   * @returns Name, route and model per checker.
   * @throws (rejects) Error if neither source can be asked.
   */
  async function listCheckers(): Promise<AnyChecker[]> {
    const { bridge, chat } = front();
    await bridge.ensureStarted();
    if (isAttached(chat.state)) {
      try {
        return (await bridge.session('checkers.get', {})).checkers ?? [];
      } catch (error) {
        output.appendLine(`[calu] the checkers of the session were not listed (calu's settings are asked instead): ${errorText(error)}`);
      }
    }
    return (await bridge.request('ide.settings.get', { project: null })).checkers ?? [];
  }

  /**
   * Open a checker's instructions in an editor. An editor that already has unsaved changes to
   * them keeps its text, so the editor can show text other than the stored one.
   *
   * @param name The checker's name; if missing, the user chooses among the checkers of
   *   `route` (among all checkers if `route` is missing or no checker has it).
   * @param route A checker route ("command", "edit", "changeset", "subagent").
   * @returns A promise that resolves when the editor is open or the user cancelled. Failures
   *   are shown to the user.
   */
  async function editChecker(name?: string, route?: string): Promise<void> {
    try {
      let chosen = name;
      if (!chosen) {
        const all = await listCheckers();
        const ofRoute = route ? all.filter((c) => c.route === route) : all;
        chosen = await pickChecker(ofRoute.length > 0 ? ofRoute : all);
        if (!chosen) {
          if (all.length === 0) void vscode.window.showInformationMessage('calu: no checkers are defined.');
          return;
        }
      }
      await checkerFs.open(chosen);
    } catch (error) {
      void vscode.window.showErrorMessage(`calu: the checker instructions could not be opened: ${errorText(error)}`);
    }
  }

  /**
   * Run a fix of the settings dialog's Setup card.
   *
   * @param action The fix.
   * @returns A promise that resolves when the fix is done.
   */
  async function fix(action: FixAction): Promise<void> {
    switch (action) {
      case 'installCalu':
        await installCalu();
        return;
      case 'updateCalu':
        await updateCalu();
        return;
      case 'startServer':
        front().host.sessions.startServer();
        return;
      case 'copyServerCommand':
        await vscode.env.clipboard.writeText(front().host.sessions.serverHelp().command);
        return;
      case 'copyRootInstall':
        await vscode.env.clipboard.writeText(rootInstallCommand(installer.source()));
        return;
      case 'openClaudeDocs':
        await vscode.env.openExternal(vscode.Uri.parse(CLAUDE_DOCS_URL, true));
        return;
      case 'restartBridge':
        await front().bridge.restart().catch(() => {});
        return;
    }
  }

  const settingsPanel = new SettingsPanel(context.extensionUri, () => front().bridge, {
    editChecker: (name) => editChecker(name),
    fix,
    serverHelp: () => front().host.sessions.serverHelp(),
    rootInstallCommand: () => {
      try {
        return rootInstallCommand(installer.source());
      } catch {
        return '';
      }
    },
    statusLoaded: (status: IdeStatusResult) => {
      const { host } = front();
      host.sessions.status = status;
      host.updateHints();
    },
  });

  // ---------------------------------------------------------------- installing

  /**
   * Restart the bridge of every pane, so that each runs the calu now installed.
   *
   * @returns A promise that resolves when every restart ended (in either way).
   */
  async function restartAll(): Promise<void> {
    await Promise.all(allPanes().map((pane) => pane.bridge.restart().catch(() => {})));
  }

  /**
   * Install calu after a confirmation, then restart the bridges and reload the settings panel.
   *
   * @returns A promise that resolves when the installation ended (in either way).
   */
  async function installCalu(): Promise<void> {
    if (await installer.install()) {
      await restartAll();
      void settingsPanel.reload();
    }
  }

  /**
   * Update calu with uv, then restart the bridges so they run the new version. Attached
   * sessions keep running in the server; the chats attach again.
   *
   * @returns A promise that resolves when the update ended (in either way).
   */
  async function updateCalu(): Promise<void> {
    if (await installer.update()) {
      await restartAll();
      void settingsPanel.reload();
    }
  }

  /**
   * Run the environment check with the bridge of the pane in front and show its result:
   * missing parts as a warning (with the address of Claude Code's instructions if `claude` is
   * missing), else a short confirmation. If calu is not installed, it offers the installation;
   * if the bridge cannot start, it checks only `claude`.
   *
   * @returns A promise that resolves when the result was shown.
   */
  async function checkSetup(): Promise<void> {
    const { bridge, host } = front();
    if (bridge.status === 'missing' || !(await bridge.ensureStarted().then(() => true, () => false))) {
      if (bridge.status === 'missing') {
        const choice = await vscode.window.showWarningMessage('calu is not installed on this machine.', 'Install calu');
        if (choice === 'Install calu') await installCalu();
      }
      const claude = await installer.checkClaude();
      if (!claude.found) await installer.reportClaudeMissing(claude);
      return;
    }
    const status = await host.sessions.refreshStatus();
    if (!status) {
      void vscode.window.showErrorMessage('calu: the setup could not be checked; see the log ("calu: Show Log").');
      return;
    }
    const missing = status.findings.filter((f) => !f.ok && f.level === 'missing');
    if (missing.some((f) => f.name === 'claude')) {
      const claude = await installer.checkClaude();
      if (!claude.found) await installer.reportClaudeMissing(claude);
    }
    const lines = missing.map((f) => `${f.name}: ${f.message}${f.advice ? ` ${f.advice}` : ''}`);
    if (!status.database.reachable) lines.push(`database: ${status.database.problem}`);
    if (lines.length === 0) {
      void vscode.window.showInformationMessage('calu: the setup is complete.');
      return;
    }
    const choice = await vscode.window.showWarningMessage(`calu: ${lines.join(' · ')}`, 'Open Settings');
    if (choice === 'Open Settings') settingsPanel.show();
  }

  // ---------------------------------------------------------------- settings of the editor

  /**
   * Read the display settings of the chat view.
   *
   * @returns The `calu.chat.*` settings.
   */
  function readChatSettings(): ChatSettings {
    const config = vscode.workspace.getConfiguration('calu');
    return {
      showThinking: config.get<boolean>('chat.showThinking', true) !== false,
      escalationSound: config.get<boolean>('chat.escalationSound', true) !== false,
    };
  }

  context.subscriptions.push(
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (event.affectsConfiguration('calu.chat')) {
        const settings = readChatSettings();
        for (const pane of allPanes()) pane.chat.setSettings(settings);
      }
      if (event.affectsConfiguration('calu.server')) for (const pane of allPanes()) pane.host.updateHints();
      if (event.affectsConfiguration('calu.command')) void restartAll();
    }),
  );

  // ---------------------------------------------------------------- opening files and links

  /**
   * Open a file in an editor.
   *
   * @param path Absolute path on the workspace machine.
   * @param line 1-based line to put the cursor on (clamped to the file); default: unchanged.
   * @returns A promise that resolves when the editor shows the file.
   * @throws (rejects) Error if the file cannot be opened.
   */
  async function openFile(path: string, line?: number): Promise<void> {
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(path));
    const at = line !== undefined ? new vscode.Position(Math.min(line, doc.lineCount) - 1, 0) : undefined;
    await vscode.window.showTextDocument(doc, { preview: false, ...(at ? { selection: new vscode.Range(at, at) } : {}) });
  }

  /**
   * Open the diff editor of an edit. If the diff is no longer held (the store keeps the newest
   * ones), the file is opened at the edited line instead and a notice says so.
   *
   * @param pane The pane whose chat shows the edit.
   * @param toolUseId The edit's tool call.
   * @returns A promise that resolves when an editor is shown.
   * @throws (rejects) Error if neither the diff nor the file can be opened.
   */
  async function openDiffOrFile(pane: Pane, toolUseId: string): Promise<void> {
    if (diffs.get(toolUseId)) {
      await diffs.open(toolUseId);
      return;
    }
    const folder = pane.folder;
    if (!folder) throw new Error('No workspace folder is open.');
    await runItemAction(own(pane.chat.state.tools, toolUseId), 'openFileAtEdit', folder, diffs);
    void vscode.window.setStatusBarMessage('calu: the diff of this edit is no longer held; the file was opened instead.', 5000);
  }

  /**
   * Open a link from rendered Markdown. http(s) links open in the browser. Relative links open
   * as files of the pane's root folder (a trailing ":<line>", "#L<line>" or "#<line>" puts the
   * cursor there, `splitLine`; a line below 1 leaves the cursor where it is). Other schemes and
   * paths outside the folder are ignored.
   *
   * @param pane The pane whose chat shows the link.
   * @param href The link target (untrusted).
   * @returns A promise that resolves when the link was handled (never rejects).
   */
  async function openLink(pane: Pane, href: string): Promise<void> {
    try {
      if (/^https?:\/\//i.test(href)) {
        await vscode.env.openExternal(vscode.Uri.parse(href, true));
        return;
      }
      if ((/^[a-z][a-z0-9+.-]*:/i.test(href) && !isSourceRef(href)) || href.startsWith('#')) return;
      const folder = pane.folder;
      if (!folder) return;
      const { path, line } = splitLine(decodeURIComponent(href.split('?')[0]));
      const rel = normaliseRelativePath(path.split('#')[0]);
      await openFile(vscode.Uri.joinPath(folder.uri, ...rel.split('/')).fsPath, line);
    } catch (error) {
      output.appendLine(`[calu] link not opened (${href}): ${errorText(error)}`);
    }
  }

  // ---------------------------------------------------------------- the platform of the host

  /**
   * Handle the chat messages that only VSCode can serve (`HostUi.handle`).
   *
   * @param pane The pane whose chat sent the message.
   * @param message The message.
   * @returns A promise that resolves when the message was handled.
   * @throws (rejects) Errors of opening a file or a diff; the host shows them as a notice.
   */
  async function handleVscodeMessage(pane: Pane, message: WebviewMessage): Promise<void> {
    const { chat, host } = pane;
    switch (message.type) {
      case 'why': {
        const escalation = own(chat.state.escalations, message.escalationId);
        if (escalation) await contextDocs.showEscalation(escalation.escalationId);
        return;
      }
      case 'copyServerCommand':
        await vscode.env.clipboard.writeText(host.sessions.serverHelp().command);
        void vscode.window.setStatusBarMessage('calu: server command copied.', 3000);
        return;
      case 'install':
        await installCalu();
        return;
      case 'openSettings':
        settingsPanel.show();
        return;
      case 'editChecker':
        await editChecker(message.name, message.route);
        return;
      case 'showContext':
        await contextDocs.show();
        return;
      case 'openFile':
        // Only paths that calu named as file links of a tool call are opened.
        if (isKnownFile(chat.state, message.path)) await openFile(message.path, message.line);
        return;
      case 'openToolFile': {
        const file = own(chat.state.tools, message.toolUseId)?.files?.[message.index];
        if (file) await openFile(file.path, message.line);
        return;
      }
      case 'openDiff':
        await openDiffOrFile(pane, message.toolUseId);
        return;
      case 'openLink':
        await openLink(pane, message.href);
        return;
      case 'showLog':
        output.show(true);
        return;
      case 'itemAction': {
        const folder = pane.folder;
        if (folder) await runItemAction(own(chat.state.tools, message.toolUseId), message.action, folder, diffs);
        return;
      }
      default:
        return;
    }
  }

  /**
   * Build the `HostUi` of one pane.
   *
   * @param pane The pane; used only when the returned functions are called.
   * @returns VSCode's dialogs and actions for the pane's host. The context documents follow
   *   only the pane in front.
   */
  function paneUi(pane: Pane): HostUi {
    return {
      log: (line) => output.appendLine(line),
      confirm: async (question, detail, button) =>
        (await vscode.window.showWarningMessage(question, { modal: true, detail }, button)) === button,
      input: vscodeInput,
      notify: async (level, text, ...buttons) => {
        const show =
          level === 'error' ? vscode.window.showErrorMessage : level === 'warning' ? vscode.window.showWarningMessage : vscode.window.showInformationMessage;
        return show(text, ...buttons);
      },
      flash: (text) => void vscode.window.setStatusBarMessage(text, 3000),
      focused: () => vscode.window.state.focused,
      notificationMode: () => {
        const mode = vscode.workspace.getConfiguration('calu').get<string>('notifications', 'decisions');
        return mode === 'all' || mode === 'off' ? mode : 'decisions';
      },
      activeFile: () => {
        const active = vscode.window.activeTextEditor?.document.uri;
        return active?.scheme === 'file' ? vscode.workspace.asRelativePath(active, false) : '';
      },
      settingsChanged: () => void settingsPanel.reload(),
      offerInstall: () =>
        void vscode.window
          .showInformationMessage('calu is not installed on this machine.', 'Install calu')
          .then((choice) => (choice === 'Install calu' ? installCalu() : undefined)),
      sessionEvent: (method, params) => {
        if (method === 'edit.diff') {
          const diff = params as unknown as EditDiff;
          if (diffs.record(diff) !== undefined) spectator.onEditDiff(pane.key, diff);
        }
        if (method === 'file.read') spectator.onFileRead(pane.key, params as unknown as FileRead);
        if (group?.front === pane) contextDocs.onEvent(method);
      },
      attached: (result) => {
        for (const event of result.events ?? []) {
          if (event?.method === 'edit.diff') diffs.record(event.params as unknown as EditDiff);
        }
        // Refreshed after the view took the attach over (the document reads the session).
        if (group?.front === pane) queueMicrotask(() => contextDocs.refresh());
      },
      handle: (message) => handleVscodeMessage(pane, message),
      paneName: () => group?.tabText(pane),
    };
  }

  // ---------------------------------------------------------------- the panes

  group = new PaneGroup({
    extensionUri: context.extensionUri,
    output,
    version,
    workspaceState: context.workspaceState,
    ui: paneUi,
    chatSettings: readChatSettings,
    onStateChange: (pane) => {
      if (group?.front === pane) showStatus(pane.chat.state);
    },
  });
  const panes = group;
  showStatus(panes.front.chat.state);
  statusItem.show();

  // "Ask Claude About This" makes question threads at the code. A read-only session of the
  // bridge of the file's folder answers them (`question.ts`).
  const questions = new QuestionThreads({
    paneOf: (uri) => {
      const pane = panes.paneOf(uri);
      return pane?.folder ? { folder: pane.folder, bridge: pane.bridge } : undefined;
    },
    settings: readQuestionSettings,
    log: (line) => output.appendLine(line),
  });

  // ARC shows the chat channels of agents and people in a panel of their own, through the bridge
  // of the folder whose chat is in front (`arc/arcView.ts`).
  const arc = new ArcViewProvider(context.extensionUri, () => (panes.front.folder ? panes.front.bridge : undefined));
  context.subscriptions.push(vscode.window.registerWebviewViewProvider(ARC_VIEW_ID, arc), arc);

  // ---------------------------------------------------------------- registrations

  /**
   * Register a command that reports a failure as an error message.
   *
   * @param id The command id from package.json.
   * @param handler The command's body. It gets the file a context menu was opened on, if any,
   *   and as second argument whatever VSCode passed: a comment thread's command gets the thread
   *   or the thread's reply there.
   * @returns The registration.
   */
  const command = (id: string, handler: (uri: vscode.Uri | undefined, arg: unknown) => unknown): vscode.Disposable =>
    vscode.commands.registerCommand(id, async (arg?: unknown) => {
      try {
        // A context menu passes the file it was opened on; a palette or a key binding nothing.
        await handler(arg instanceof vscode.Uri ? arg : undefined, arg);
      } catch (error) {
        void vscode.window.showErrorMessage(`calu: ${errorText(error)}`);
      }
    });

  context.subscriptions.push(
    output,
    panes,
    spectator,
    contextDocs,
    settingsPanel,
    // The user's saves, for the recorded human diffs (D253): each goes to the pane of its
    // folder, and that session decides whether to record.
    watchSaves(
      (uri) => {
        const pane = panes.paneOf(uri);
        return pane ? { bridge: pane.bridge, attached: isAttached(pane.chat.state) } : undefined;
      },
      (line) => output.appendLine(line),
    ),
    vscode.workspace.registerTextDocumentContentProvider(DIFF_SCHEME, diffs),
    vscode.workspace.registerTextDocumentContentProvider(CONTEXT_SCHEME, contextDocs),
    vscode.workspace.registerTextDocumentContentProvider(CHECKER_STORED_SCHEME, checkerFs),
    vscode.workspace.registerFileSystemProvider(CHECKER_SCHEME, checkerFs, { isCaseSensitive: true }),
    command('calu.openChat', () => panes.front.chat.reveal()),
    // The title-bar button has one command per mode, each with its own icon; all three move on.
    command('calu.spectatorOff', () => spectator.cycle()),
    command('calu.spectatorEdits', () => spectator.cycle()),
    command('calu.spectatorGit', () => spectator.cycle()),
    command('calu.spectatorMode', () => spectator.pick()),
    command('calu.newSession', () => panes.front.host.sessions.newSession()),
    command('calu.attach', () => panes.front.host.sessions.pick()),
    command('calu.switchSession', () => panes.front.host.sessions.pick()),
    command('calu.renameSession', () => {
      const { chat, host } = panes.front;
      const entry = chat.state.sessions.list.find((s) => s.id === host.sessions.attachedId);
      return host.sessions.rename(host.sessions.attachedId, entry?.name ?? '');
    }),
    command('calu.detach', () => panes.front.host.sessions.detach()),
    command('calu.forkConversation', () => panes.front.host.forkConversation()),
    command('calu.honestyTrustCommit', () => panes.front.host.trustHonesty({ type: 'honestyTrust', ask: 'rev' })),
    command('calu.honestyReview', () => panes.front.host.handle({ type: 'honestyReview' })),
    // From the explorer's or the editor's context menu the file comes as an argument; it goes
    // to the pane of its folder.
    command('calu.honestyTrustFile', (uri) => {
      const pane = (uri && panes.paneOf(uri)) || panes.front;
      const path = uri?.scheme === 'file' ? vscode.workspace.asRelativePath(uri, false) : undefined;
      return pane.host.trustHonesty(path ? { type: 'honestyTrust', path } : { type: 'honestyTrust', ask: 'file' });
    }),
    command('calu.unlock', () => panes.front.host.unlock()),
    command('calu.interrupt', () => panes.front.bridge.session('interrupt', {})),
    command('calu.addComment', async () => {
      // The comment goes to the pane of the edited file's folder, else to the pane in front.
      const active = vscode.window.activeTextEditor?.document.uri;
      const pane = (active && panes.paneOf(active)) || panes.front;
      // The session sends no event for an accepted comment: the chat shows it from the result.
      const sent = await addCommentCommand(pane.bridge, inputBoxProvider);
      if (sent) pane.host.commentSent(sent.result.comment);
      return sent;
    }),
    questions,
    command('calu.askAboutCode', () => questions.askAboutSelection()),
    // VSCode calls these from a question thread: with the thread's reply, or with the thread.
    command('calu.question.reply', (_uri, reply) => questions.reply(reply as vscode.CommentReply)),
    command('calu.question.stop', (_uri, thread) => questions.stop(thread as vscode.CommentThread)),
    command('calu.question.close', (_uri, thread) => questions.close(thread as vscode.CommentThread)),
    command('calu.editCheckerInstructions', () => editChecker()),
    command('calu.showCheckerContext', () => contextDocs.show()),
    command('calu.openSettings', () => settingsPanel.show()),
    command('calu.startServer', () => {
      panes.front.host.sessions.startServer();
    }),
    command('calu.showServerHelp', () => panes.front.host.sessions.showServerHelp('How to start the calu server.')),
    command('calu.showRootInstall', () => installer.showRootInstall()),
    command('calu.restartBridge', () => panes.front.bridge.restart()),
    command('calu.showLog', () => output.show(true)),
    command('calu.install', () => installCalu()),
    command('calu.update', () => updateCalu()),
    command('calu.checkSetup', () => checkSetup()),
  );

  return {
    get bridge() {
      return panes.front.bridge;
    },
    get chat() {
      return panes.front.chat;
    },
    get sessions() {
      return panes.front.host.sessions;
    },
    handleWebviewMessage: (message) => panes.front.host.handle(message),
  };
}

/**
 * Deactivate the extension. The parts are disposed through `context.subscriptions`; the bridge
 * processes are ended there, and the sessions keep running in the calu server.
 *
 * @returns Nothing.
 */
export function deactivate(): void {}
