/**
 * Script of the chat webview (browser context, bundled by esbuild to `dist/webview.js`).
 *
 *     load: ui = vscode.getState() (tab, drafts, side mode); build the skeleton; post "ready"
 *     host "reset" {state}  -> view = state
 *     host "event" {event}  -> view = applyEvent(view, event)
 *     any change            -> scheduleRender() -> render() once per animation frame:
 *
 *         header   session button | settings          setSection(signature): rebuilt only on change
 *                  Checkers | Context | Honesty | Graph | level
 *         tabs     Main + one per subagent            (hidden while there is no subagent)
 *         setup    cards of the empty / error state   (setupCards)
 *         list     transcript of the visible tab      per-item cache keyed by object identity
 *         graph    the honesty graph, in the transcript's place while `ui.graph` (honestyGraph.ts)
 *         dock     escalations of other tabs | side questions | queue | activity | composer
 *
 *     clicks, keys, changes -> one delegated handler each, driven by `data-action`
 *
 * View-only state (visible tab, drafts per session, side mode, graph open) is saved with
 * `vscode.setState`; the view state itself comes from the host after every "ready". All text
 * from calu is inserted as text nodes or through `markdown()` (markdown-it with raw HTML
 * disabled).
 */

import { ACTIVITY_VERBS, FRAME_MS, activityLine, sessionPhase, waitingSince } from '../src/shared/activity';
import {
  buildFileIndex,
  checkImage,
  closableKeys,
  closeTabs,
  foldTabs,
  heldByAgent,
  hideClosed,
  MAX_CLOSED_TABS,
  pruneClosed,
  rememberClosed,
  reopenTabs,
  heldTools,
  heldStripText,
  newestItemIds,
  oneLine,
  otherOpenEscalations,
  parseImageDataUrl,
  sessionActionMessage,
  sessionLabel,
  sessionMenu,
  setupCards,
  tabList,
  usageMeter,
  waitingElsewhere,
  linkMessage,
  transcriptEnded,
  type FileIndex,
  type SessionMenuAction,
  type SetupCard,
  type TabView,
} from '../src/shared/chatModel';
import { FIX_MARKS_LABEL, fixMarksMessage } from '../src/shared/honestyFix';
import { fileClick, menuFor, rowClick, type ItemActionId } from '../src/shared/itemMenu';
import { LEVELS, PERMISSION_MODES, PERMISSION_MODE_TEXTS, levelLabel, levelOf, type LevelId, type PermissionModeId } from '../src/shared/levels';
import {
  CLAUDE_EFFORTS,
  CLAUDE_MODELS,
  HONESTY_JUDGINGS,
  HONESTY_MODES,
  MAX_TEXT,
  REPORT_VERBOSITIES,
  type ChatSettings,
  type ClaudeEffort,
  type ReportVerbosity,
  type HonestyJudging,
  type HonestyMode,
  type HostMessage,
  type OutgoingImage,
  type WebviewMessage,
} from '../src/shared/messages';
import { allCommands, completions, resolveSlash, type Completion, type SlashUiAction } from '../src/shared/slashCommands';
import { statusbarLine, statusbarTitle, toggleCommand } from '../src/shared/statusbar';
import {
  MAIN,
  applyEvent,
  formatAnswer,
  honestyChip,
  honestyStoredNote,
  honestyUncheckedNote,
  initialViewState,
  isAttached,
  messageTarget,
  openEscalationCount,
  own,
  type ViewState,
} from '../src/shared/viewState';
import { actionButton, actionLink, copyText, el, icon, iconButton, logo, reveal, sameChildren, setSection, shown } from './dom';
import { HonestyGraphView } from './honestyGraph';
import { draftOf, itemDeps, renderItem, renderSubagentHead, ruleToSend, subagentHeadDeps, type Ctx } from './items';
import { markdown } from './markdown';
import { usagePanelSections } from '../src/shared/usagePanel';
import { closePopup, closePopupIfOutside, openPopup, openPopupId, refreshPopup } from './popup';

/**
 * The API object that VSCode injects into webviews. The browser pane of `calu web` (`pane/`)
 * and the shell of the view `calu.chat` (`webview/shell.ts`, one frame per root folder) define
 * `acquireVsCodeApi` themselves and add `onHostMessage`: it hands the host's messages over
 * directly, so the chat listens to no `window` message event, which any other frame could send.
 * The shell also adds `isShown` and `onShown`: a frame that is not shown skips rendering.
 */
interface VsCodeApi {
  postMessage(message: WebviewMessage): void;
  getState(): unknown;
  setState(state: unknown): void;
  onHostMessage?(handler: (message: HostMessage) => void): void;
  /**
   * Tell whether this chat's frame is the one the shell shows. Provided by `paneApi` in
   * `webview/shell.ts`. Optional: VSCode's own API and the browser pane leave it out, and the
   * chat then counts as shown.
   *
   * @returns False while another folder's chat is shown.
   */
  isShown?(): boolean;
  /**
   * Register a function that the shell calls each time this chat's frame becomes the one
   * shown (`paneApi` and `setShown` in `webview/shell.ts`). Optional: without a shell nothing
   * is registered.
   *
   * @param handler Called each time the frame becomes the one shown.
   */
  onShown?(handler: () => void): void;
}
declare function acquireVsCodeApi(): VsCodeApi;

/** View-only state that survives reloads of the webview (`vscode.setState`). */
interface UiState {
  /** Visible tab: "main" or an agent id. */
  tab: string;
  /** Unsent composer text per session id ("_" while no session is attached). */
  drafts: Record<string, string>;
  /** Highest `ViewState.focus.seq` already handled (tab switch done). */
  focusSeq: number;
  /** True while the composer asks side questions. */
  side: boolean;
  /** Ids of the one-line hints the user dismissed (`SetupCard.compact`). */
  dismissed: string[];
  /** True while the honesty graph takes the transcript's place. */
  graph: boolean;
  /**
   * Keys of the subagent tabs the user closed, per session id (requirement 90); at most
   * `MAX_CLOSED_SESSIONS` sessions and `MAX_CLOSED_TABS` keys each (`loadUi`, `setClosed`).
   */
  closed: Record<string, string[]>;
}

/** Most drafts kept in `UiState.drafts`. */
const MAX_DRAFTS = 20;

/**
 * Read the saved closed tabs defensively.
 *
 * @param saved What the saved state holds under `closed`.
 * @returns Per session id the string keys, cut to `MAX_CLOSED_TABS` each and to the newest
 *   `MAX_CLOSED_SESSIONS` sessions; anything of another shape is left out.
 */
function loadClosed(saved: unknown): Record<string, string[]> {
  let store: Record<string, string[]> = Object.create(null) as Record<string, string[]>;
  if (!saved || typeof saved !== 'object') return store;
  for (const [session, keys] of Object.entries(saved as Record<string, unknown>)) {
    if (!Array.isArray(keys)) continue;
    const valid = keys.filter((k): k is string => typeof k === 'string');
    store = rememberClosed(store, session, valid.slice(Math.max(0, valid.length - MAX_CLOSED_TABS)));
  }
  return store;
}

const vscode = acquireVsCodeApi();

/**
 * Read the saved view-only state defensively (an older version may have saved another shape).
 *
 * @returns The saved state with defaults for missing or mistyped members.
 */
function loadUi(): UiState {
  const saved = (vscode.getState() ?? {}) as { ui?: Partial<UiState> };
  const ui = saved.ui ?? {};
  const drafts: Record<string, string> = Object.create(null) as Record<string, string>;
  if (ui.drafts && typeof ui.drafts === 'object') {
    for (const [k, v] of Object.entries(ui.drafts)) if (typeof v === 'string') drafts[k] = v;
  }
  return {
    tab: typeof ui.tab === 'string' ? ui.tab : MAIN,
    drafts,
    focusSeq: typeof ui.focusSeq === 'number' ? ui.focusSeq : 0,
    side: ui.side === true,
    dismissed: Array.isArray(ui.dismissed) ? ui.dismissed.filter((d): d is string => typeof d === 'string').slice(0, 20) : [],
    graph: ui.graph === true,
    closed: loadClosed(ui.closed),
  };
}

const ui = loadUi();
let view: ViewState = initialViewState();
let settings: ChatSettings = { showThinking: true, escalationSound: true };

let fileIndexFor: ViewState['tools'] | undefined;
let fileIndexCache: FileIndex = new Map();
/** The state `heldCache` was computed from (the held steps depend on these four maps). */
let heldFor: unknown[] = [];
let heldCache: { tools: Set<string>; byAgent: Record<string, number> } = { tools: new Set(), byAgent: {} };

/** The context of the item renderers (`items.ts`); `view`, `settings` and `attached` are kept current. */
const ctx: Ctx = {
  view,
  settings,
  attached: false,
  ended: false,
  expanded: new Set(),
  openTools: new Set(),
  escDrafts: Object.create(null) as Ctx['escDrafts'],
  fileIndex: () => {
    if (fileIndexFor !== view.tools) {
      fileIndexFor = view.tools;
      fileIndexCache = buildFileIndex(view.tools);
    }
    return fileIndexCache;
  },
  held: () => {
    const deps = [view.tools, view.escalations, view.held, view.agents, view.link, view.bridge];
    if (!sameDeps(heldFor, deps)) {
      heldFor = deps;
      heldCache = { tools: heldTools(view), byAgent: heldByAgent(view) };
    }
    return heldCache;
  },
};

/** Rendered item elements by item id, with the dependencies they were rendered from. */
const itemCache = new Map<number, { deps: unknown[]; el: HTMLElement }>();
let headCache: { deps: unknown[]; el: HTMLElement | undefined } | undefined;
/** The placeholder of an empty transcript, kept so that it is not rebuilt on every render. */
let emptyCache: { text: string; el: HTMLElement } | undefined;
/** Per tab the id of the newest item the user has seen. */
let seen: Record<string, number> = Object.create(null) as Record<string, number>;
/** Per tab the scroll position when the user left it ("bottom" = follow new output). */
const scrollPos = new Map<string, number | 'bottom'>();
/** True while the list follows new output (the user has not scrolled up). */
let stick = true;
let renderedTab = ui.tab;
let renderQueued = false;
/** Images attached to the message being written (not saved across reloads). */
let attachments: OutgoingImage[] = [];
/** Keys of the open escalations already announced to screen readers. */
let announced = new Set<string>();
/** True after a focus request of the state: the next render moves the focus to the new card. */
let focusNewCard = false;
/** The draft key the composer text currently belongs to. */
let draftKey = '_';

// ------------------------------------------------------------------ skeleton

let sessionSlot!: HTMLElement;
let quickSlot!: HTMLElement;
let bannerSlot!: HTMLElement;
let tabsSlot!: HTMLElement;
let setupSlot!: HTMLElement;
let transcriptWrap!: HTMLElement;
/** "Session ended" above the greyed transcript of a session that ended (`transcriptEnded`). */
let endedBanner!: HTMLElement;
let list!: HTMLElement;
/** The place of the honesty graph: a sibling of the transcript, hidden while the chat shows. */
let graphSlot!: HTMLElement;
let graph!: HonestyGraphView;
/** Where the transcript was when the graph opened ("bottom" = it followed new output). */
let chatScroll: number | 'bottom' = 'bottom';
let jumpButton!: HTMLButtonElement;
let stripSlot!: HTMLElement;
let sideSlot!: HTMLElement;
let queueSlot!: HTMLElement;
let activityEl!: HTMLElement;
let composer!: HTMLElement;
let completionBox!: HTMLElement;
let thumbsSlot!: HTMLElement;
let input!: HTMLTextAreaElement;
let footerSlot!: HTMLElement;
let sendButton!: HTMLButtonElement;
let interruptButton!: HTMLButtonElement;
let pauseButton!: HTMLButtonElement;
/** Renders the composer again when the shown pause ends by itself (`pausedNow`). */
let pauseTimer: ReturnType<typeof setTimeout> | undefined;
let attachButton!: HTMLButtonElement;
let sideButton!: HTMLButtonElement;
/** Switches the session's status bar on and off (`setStatusbar` "on" / "off"). */
let statusbarButton!: HTMLButtonElement;
/** The newest status text of the status bar, above the activity line. */
let statusbarEl!: HTMLElement;
let fileInput!: HTMLInputElement;
let hintEl!: HTMLElement;
let announcer!: HTMLElement;

/**
 * Build the static page skeleton (once).
 *
 * @returns Nothing. Side effect: fills `#app` and sets the slot variables.
 */
function buildSkeleton(): void {
  const app = document.getElementById('app')!;
  const header = el('header', 'header');
  const top = el('div', 'header-row');
  sessionSlot = el('div', 'session-slot');
  top.append(sessionSlot, iconButton('gear', 'Open settings', 'post', { class: 'quiet', 'data-type': 'openSettings', 'data-testid': 'header-settings' }));
  quickSlot = el('div', 'header-row quick');
  bannerSlot = el('div', 'banner-slot');
  header.append(top, quickSlot, bannerSlot);

  tabsSlot = el('div', 'tabs-slot');
  setupSlot = el('div', 'setup-slot');
  const wrap = el('div', 'transcript');
  list = el('main', 'list', undefined, { id: 'transcript', role: 'tabpanel', tabindex: '-1', 'data-testid': 'chat-list' });
  jumpButton = actionButton('', 'jump', { class: 'jump', title: 'Jump to latest', 'aria-label': 'Jump to latest' });
  jumpButton.append(icon('arrowDown'), el('span', '', 'Latest'));
  jumpButton.hidden = true;
  endedBanner = el('div', 'ended-banner', 'Session ended', { role: 'status', 'data-testid': 'session-ended' });
  endedBanner.hidden = true;
  wrap.append(endedBanner, list, jumpButton);
  transcriptWrap = wrap;
  graphSlot = el('div', 'honesty-graph', undefined, { role: 'region', 'aria-label': 'Honesty graph', 'data-testid': 'honesty-graph' });
  graphSlot.hidden = true;
  graph = new HonestyGraphView(graphSlot, (message) => vscode.postMessage(message));

  const dock = el('footer', 'dock');
  stripSlot = el('div', 'strip-slot');
  sideSlot = el('div', 'side-slot');
  queueSlot = el('div', 'queue-slot', undefined, { 'data-testid': 'queue' });
  activityEl = el('div', 'activity idle', undefined, { 'data-testid': 'activity', 'aria-hidden': 'true' });
  activityEl.append(el('span', 'activity-icon'), el('span', 'activity-label', 'Idle'), el('span', 'activity-elapsed'));
  statusbarEl = el('div', 'statusbar-line', undefined, { 'data-testid': 'statusbar-line', role: 'status' });
  statusbarEl.append(el('span', 'statusbar-time'), el('span', 'statusbar-text'));
  statusbarEl.hidden = true;

  composer = el('div', 'composer');
  completionBox = el('div', 'completions', undefined, { id: 'completions', role: 'listbox', 'aria-label': 'Commands' });
  completionBox.hidden = true;
  thumbsSlot = el('div', 'thumbs-slot');
  input = el('textarea', 'input', undefined, {
    rows: '1',
    'data-testid': 'input-text',
    'aria-label': 'Message',
    'aria-autocomplete': 'list',
    'aria-controls': 'completions',
    maxlength: String(MAX_TEXT),
  });
  const footer = el('div', 'composer-footer');
  footerSlot = el('div', 'footer-slot');
  fileInput = el('input', 'hidden', undefined, { type: 'file', accept: 'image/png,image/jpeg,image/gif,image/webp', multiple: '', tabindex: '-1', 'aria-hidden': 'true' });
  attachButton = iconButton('attach', 'Attach an image', 'attach', { class: 'quiet', title: 'Attach an image (PNG, JPEG, GIF, WebP); you can also paste or drop one' });
  sideButton = iconButton('side', 'Side question', 'toggleSide', {
    class: 'quiet',
    'data-testid': 'side-toggle',
    'aria-pressed': 'false',
    title: 'Side question: ask about the running work without becoming part of the conversation',
  });
  statusbarButton = iconButton('statusbar', 'Status bar', 'toggleStatusbar', {
    class: 'quiet',
    'data-testid': 'statusbar-toggle',
    'aria-pressed': 'false',
  });
  interruptButton = iconButton('stop', 'Interrupt', 'post', { class: 'secondary round', 'data-type': 'interrupt', 'data-testid': 'input-interrupt', title: "Interrupt Claude's running turn" });
  pauseButton = iconButton('pause', 'Pause', 'togglePause', { class: 'secondary round', 'data-testid': 'input-pause', title: PAUSE_TITLE });
  sendButton = iconButton('send', 'Send', 'send', { class: 'primary round', 'data-testid': 'input-send' });
  const buttons = el('div', 'composer-buttons');
  // Pause and interrupt come first. Pause shows while a session is attached; interrupt shows
  // only while Claude works. Placed first, interrupt moves no other button, so a click on the
  // side-question button never stops the turn.
  buttons.append(pauseButton, interruptButton, attachButton, statusbarButton, sideButton, sendButton);
  footer.append(footerSlot, buttons);
  composer.append(completionBox, thumbsSlot, input, footer, fileInput);
  hintEl = el('div', 'hint', undefined, { 'data-testid': 'input-hint' });
  dock.append(stripSlot, sideSlot, queueSlot, statusbarEl, activityEl, composer, hintEl);

  announcer = el('div', 'sr-only', undefined, { 'aria-live': 'polite', role: 'status' });
  app.append(header, tabsSlot, setupSlot, wrap, graphSlot, dock, announcer);
}

/**
 * Tell screen readers something (a polite live region).
 *
 * @param text One sentence.
 * @returns Nothing.
 */
function announce(text: string): void {
  announcer.textContent = shown(text);
}

// ------------------------------------------------------------------ header

/**
 * Build the session dropdown's button: state dot, the attached session's name, a badge with the
 * open escalations of other sessions, and a chevron.
 *
 * @returns The elements of the header slot: the button.
 */
function buildSessionButton(): HTMLElement[] {
  const label = sessionLabel(view);
  const b = actionButton('', 'sessionMenu', {
    class: 'session-button',
    'data-testid': 'session-dropdown',
    'aria-haspopup': 'menu',
    'aria-expanded': 'false',
    title: `${label.title}\nClick to switch, start, rename or leave sessions.`,
  });
  b.append(el('span', `dot ${label.dot}`), el('span', 'session-name', label.label));
  const elsewhere = waitingElsewhere(view);
  if (elsewhere > 0) {
    const tip = `${elsewhere} step${elsewhere === 1 ? ' waits' : 's wait'} for your decision in other sessions (not in this one). Open the menu to see where.`;
    b.title = shown(`${label.title}\n${tip}`);
    b.append(el('span', 'badge', String(elsewhere), { title: tip, 'aria-label': tip }));
  }
  b.append(icon('chevronDown'));
  return [b];
}

/**
 * Build the content of the session dropdown (see `sessionMenu`).
 *
 * @returns A `role="menu"` element.
 */
function buildSessionMenu(): HTMLElement {
  const menu = el('div', 'menu session-menu', undefined, { role: 'menu', 'aria-label': 'Sessions' });
  let footer: HTMLElement | undefined;
  for (const entry of sessionMenu(view)) {
    if (entry.kind === 'heading') menu.append(el('div', 'menu-heading', entry.label, { role: 'presentation' }));
    else if (entry.kind === 'note') menu.append(el('div', 'menu-note', entry.label, { role: 'presentation' }));
    else if (entry.kind === 'busy') {
      const line = el('div', 'menu-note busy-note', entry.label, { role: 'status', 'data-testid': 'session-menu-busy' });
      line.prepend(el('span', 'spinner', undefined, { 'aria-hidden': 'true' }));
      menu.append(line);
    } else if (entry.kind === 'session') {
      const b = actionButton('', 'switchSession', {
        class: 'menu-item session-entry',
        role: 'menuitemradio',
        'aria-checked': String(entry.attached),
        'data-id': entry.id,
        'data-testid': `session-entry-${entry.id}`,
        title: `${entry.directoryFull}\n${entry.state}${entry.stale ? ' (its process seems to be gone)' : ''}`,
      });
      const first = el('span', 'entry-line');
      first.append(el('span', `dot ${entry.stale ? 'off' : entry.phase}`), el('span', 'entry-title', entry.title));
      if (entry.openEscalations > 0) first.append(el('span', 'badge', String(entry.openEscalations), { title: `${entry.openEscalations} step(s) wait for a decision` }));
      if (entry.stale) first.append(el('span', 'chip', 'stale'));
      if (entry.attached) first.append(icon('check'));
      b.append(first, el('span', 'entry-directory', entry.directory));
      b.disabled = entry.blocked;
      menu.append(b);
    } else {
      if (!footer) {
        // The actions stay at the lower edge while a long list of sessions scrolls.
        footer = el('div', 'menu-footer', undefined, { role: 'presentation' });
        footer.append(el('div', 'menu-separator', undefined, { role: 'separator' }));
        menu.append(footer);
      }
      const b = actionButton(entry.label, 'sessionAction', { class: 'menu-item', role: 'menuitem', 'data-id': entry.id });
      b.disabled = !entry.enabled;
      footer.append(b);
    }
  }
  return menu;
}

/**
 * Open the session dropdown below its button (or close it if it is open) and ask the host for a
 * fresh list.
 *
 * @returns Nothing.
 */
function toggleSessionMenu(): void {
  if (openPopupId() === 'sessions') {
    closePopup();
    return;
  }
  const anchor = sessionSlot.querySelector('button');
  if (!anchor) return;
  openPopup('sessions', buildSessionMenu(), { anchor });
  vscode.postMessage({ type: 'refreshSessions' });
}

/**
 * Build a `<select>` of the header or the composer footer.
 *
 * @param name Value of `data-select` ("model", "effort" or "level").
 * @param testid Value of `data-testid`.
 * @param label Accessible name and start of the tooltip.
 * @param options `[value, text]` per option; an option with the value "" is disabled.
 * @param current The selected value.
 * @param disabled True to disable the control.
 * @returns The element.
 */
function buildSelect(name: string, testid: string, label: string, options: readonly (readonly [string, string])[], current: string, disabled: boolean): HTMLSelectElement {
  const select = el('select', 'pill', undefined, { 'data-select': name, 'data-testid': testid, 'aria-label': label, title: label });
  for (const [value, text] of options) {
    const option = el('option', '', text, { value });
    if (value === '') option.disabled = true;
    select.append(option);
  }
  select.value = current;
  select.disabled = disabled;
  return select;
}

/**
 * Build the quick row of calu's own features: Checkers, Context, the honesty chip, the switch
 * to the honesty graph, the supervision level and the Claude Code permission-mode selector.
 *
 * @returns The elements of the row.
 */
function buildQuickRow(): HTMLElement[] {
  const attached = isAttached(view);
  const checkers = actionButton('', 'post', { class: 'quiet-button', 'data-type': 'editChecker', title: "Edit a checker's instructions" });
  checkers.append(icon('checklist'), el('span', '', 'Checkers'));
  const context = actionButton('', 'post', { class: 'quiet-button', 'data-type': 'showContext', title: 'Show the conversation as the checkers see it' });
  context.append(icon('book'), el('span', '', 'Context'));
  context.disabled = !attached;
  const chip = honestyChip(view.honesty, view.reviewAsked);
  const stored = honestyStoredNote(view.honesty, view.honestyStored, view.conversation);
  const storedTip = stored
    ? ` calu's settings store the mode "${view.honestyStored}", which this session does not use (yet). A session reads a changed mode by itself within seconds; if it does not, its settings could not be reloaded (after an update of calu, restart calu serve). Sessions started from now on use it.`
    : '';
  const honesty = actionButton('', 'honestyMenu', {
    class: `quiet-button honesty ${chip.kind}`,
    'data-testid': 'header-honesty',
    'aria-haspopup': 'menu',
    'aria-expanded': 'false',
    title: `${chip.label ? `${chip.label} (mode "${view.honesty?.mode ?? ''}")` : 'Code honesty is off'}.${storedTip} Click for the mode, the open marks and a review.`,
  });
  honesty.append(icon('shield'), el('span', '', chip.kind === 'off' ? 'Honesty: off' : chip.label));
  if (stored) honesty.append(el('span', 'chip stored-mode', stored));
  // With the level "Unchecked" no checker and no review runs: the mode stops nothing.
  const unenforced = honestyUncheckedNote(view.honesty, view.autoEscalate.unchecked);
  if (unenforced) {
    honesty.append(el('span', 'chip stored-mode', unenforced, { 'data-testid': 'honesty-unenforced' }));
    honesty.title = `Not enforced: the supervision level is "Unchecked / Claude Code only", so no checker and no honesty review runs. ${honesty.title}`;
  }
  const graphButton = buildGraphButton(attached);
  const level = levelOf(view.autoEscalate);
  const options: [string, string][] = LEVELS.map((l) => [l.id, l.name]);
  if (level === 'custom') options.unshift(['', levelLabel(view.autoEscalate)]);
  const select = buildSelect('level', 'header-level', 'Supervision level: which steps wait for you', options, level === 'custom' ? '' : level, !attached);
  return [checkers, context, honesty, graphButton, select, permissionSelect(attached)];
}

/**
 * Build the switch between the chat and the honesty graph, next to the honesty chip. While the
 * graph is closed and cannot show anything (no attached session, or code honesty is off), the
 * button is disabled and its tooltip says why. While the graph is open it always leads back.
 *
 * @param attached Whether a session is attached.
 * @returns The button, with `data-testid="header-honesty-graph"`.
 */
function buildGraphButton(attached: boolean): HTMLButtonElement {
  const on = (view.honesty?.mode ?? 'off') !== 'off';
  const title = ui.graph
    ? 'Back to the chat'
    : !attached
      ? 'The honesty graph needs an attached session.'
      : !on
        ? 'The honesty graph needs code honesty: choose any mode but "off" in the Honesty menu.'
        : 'Show the honesty state as a graph: the units that are dishonest, changed or to judge again, and what uses them';
  const button = actionButton('', 'honestyGraph', {
    class: `quiet-button graph-toggle${ui.graph ? ' active' : ''}`,
    'data-testid': 'header-honesty-graph',
    'aria-pressed': String(ui.graph),
    title,
  });
  button.append(icon('graph'), el('span', '', 'Graph'));
  button.disabled = !ui.graph && (!attached || !on);
  return button;
}

/**
 * Show the honesty graph in the transcript's place, or the transcript again. The transcript
 * comes back where it was: a hidden element loses its scroll position.
 *
 * @param open True for the graph, false for the chat.
 * @returns Nothing. Side effect: if this changes what is shown, it sets `ui.graph`, closes an
 *   open popup and renders (the graph view then asks the host for the graph, or stops asking).
 */
function showGraph(open: boolean): void {
  if (ui.graph === open) return;
  if (open) chatScroll = stick ? 'bottom' : list.scrollTop;
  ui.graph = open;
  closePopup(false);
  render();
  if (open) return;
  stick = chatScroll === 'bottom';
  list.scrollTop = chatScroll === 'bottom' ? list.scrollHeight : chatScroll;
  jumpButton.hidden = stick || list.childElementCount === 0;
}

/**
 * Build the selector of Claude Code's permission mode, next to the supervision level. It shows
 * the mode the session reports; a mode calu does not offer (plan mode, entered by a tool call)
 * is shown as a disabled entry. A choice is sent, and the selector follows the event that
 * comes back.
 *
 * @param attached Whether a session is attached.
 * @returns The element.
 */
function permissionSelect(attached: boolean): HTMLSelectElement {
  const mode = view.permissionMode;
  const options: (readonly [string, string])[] = PERMISSION_MODES.map((m) => [m, `Mode: ${PERMISSION_MODE_TEXTS[m].name}`]);
  if (mode === null) options.unshift(['', 'Mode: not known yet']);
  else if (!(PERMISSION_MODES as readonly string[]).includes(mode)) options.unshift(['', `Mode: ${mode}`]);
  const known = mode !== null && (PERMISSION_MODES as readonly string[]).includes(mode);
  const select = buildSelect(
    'permission',
    'header-permission',
    "Claude Code's permission mode (its Shift+Tab); applies from Claude's next tool call",
    options,
    known ? mode : '',
    !attached || mode === null,
  );
  for (const option of select.options) {
    const text = PERMISSION_MODE_TEXTS[option.value as PermissionModeId];
    if (text) option.title = text.description;
  }
  return select;
}

/**
 * Build the content of the honesty menu: the mode, the open marks with "Clear", and the
 * actions "Review now", "Ask Claude to fix the marks", "Trust HEAD", "Trust a commit or branch"
 * and "Trust a file".
 *
 * @returns A `role="menu"` element.
 */
function buildHonestyMenu(): HTMLElement {
  const h = view.honesty;
  const mode = h?.mode && (HONESTY_MODES as readonly string[]).includes(h.mode) ? h.mode : 'off';
  const attached = isAttached(view);
  const menu = el('div', 'menu honesty-menu', undefined, { role: 'menu', 'aria-label': 'Code honesty' });
  menu.append(el('div', 'menu-heading', 'Code honesty mode', { role: 'presentation' }));
  const texts: Record<HonestyMode, string> = {
    off: 'Off',
    track: 'Track: record marks and unreviewed files',
    'enforce-commit': 'Enforce before commits: a git commit needs a clean state',
    enforce: 'Enforce: project code and commits need a clean state',
  };
  for (const m of HONESTY_MODES) {
    const item = actionButton(texts[m], 'honestyMode', { class: 'menu-item', role: 'menuitemradio', 'aria-checked': String(m === mode), 'data-id': m });
    item.disabled = !attached;
    menu.append(item);
  }
  menu.append(buildJudgingEntries(attached, mode === 'off'));
  const stored = honestyStoredNote(h, view.honestyStored, view.conversation);
  menu.append(buildCheckHumanEditsEntry(mode === 'off'));
  menu.append(
    el(
      'div',
      'menu-note',
      !attached
        ? "Attach a session to change its mode. The default for new sessions is in calu's Settings."
        : stored
          ? `calu's settings store "${view.honestyStored}"; this session still uses "${mode}". If that stays so for more than a few seconds, the session could not reload its settings (after an update of calu, restart calu serve).`
          : 'The mode and the way of judging apply to this session, its resumes and its forks. Other sessions keep the defaults in calu\'s Settings.',
      { role: 'presentation' },
    ),
  );
  if (h && mode !== 'off') {
    const chip = honestyChip(h, view.reviewAsked);
    menu.append(el('div', 'menu-separator', undefined, { role: 'separator' }), el('div', 'menu-heading', chip.label, { role: 'presentation' }));
    if (honestyUncheckedNote(h, view.autoEscalate.unchecked)) {
      menu.append(
        el(
          'div',
          'menu-note',
          'Not enforced now: with the supervision level "Unchecked / Claude Code only" calu runs no checker and no honesty review. Choose another level to enforce this mode.',
          { role: 'presentation', 'data-testid': 'honesty-unenforced-note' },
        ),
      );
    }
    for (const mark of h.marks ?? []) {
      const row = el('div', 'mark');
      const text = el('div', 'mark-text');
      text.append(el('div', 'mark-path', `${mark.path}${mark.symbol ? ` · ${mark.symbol}` : ''}`, { title: mark.path }), el('div', 'mark-reason', oneLine(mark.reason, 240)));
      const clear = actionButton('Clear', 'honestyClear', { class: 'text-button', role: 'menuitem', 'data-id': String(mark.id), title: 'Close this mark by hand' });
      clear.disabled = !attached;
      row.append(text, clear);
      menu.append(row);
    }
    // Code to judge again makes the state not clean without a mark, so it is named here.
    const recheck = h.recheck_count ?? 0;
    if (recheck > 0) {
      const named = (h.recheck ?? []).slice(0, 5).join('; ');
      menu.append(el('div', 'menu-note', `${recheck} to judge again (a unit it uses changed its contract): ${named}${recheck > 5 ? '; …' : ''}. "Review now" judges them.`, { role: 'presentation' }));
    }
    const unreviewed = h.unreviewed_all ? 'All files are unreviewed.' : (h.unreviewed_count ?? 0) > 0 ? `${h.unreviewed_count} unreviewed file(s): ${(h.unreviewed ?? []).slice(0, 5).join(', ')}${(h.unreviewed_count ?? 0) > 5 ? ', …' : ''}` : '';
    if (unreviewed) menu.append(el('div', 'menu-note', unreviewed, { role: 'presentation' }));
    // From the click on, the entry says that the review is on its way, and a second click does
    // nothing: the session reports `review_running` only once the review is planned.
    const reviewLabel = h.review_running ? 'Review running…' : view.reviewAsked ? 'Review starting…' : 'Review now';
    const review = actionButton(reviewLabel, 'post', { class: 'menu-item', role: 'menuitem', 'data-type': 'honestyReview' });
    review.disabled = !attached || h.review_running === true || view.reviewAsked;
    // A chat message with the open marks, sent like a typed one.
    const fix = actionButton(FIX_MARKS_LABEL, 'honestyFix', {
      class: 'menu-item',
      role: 'menuitem',
      title: 'Send Claude a chat message that lists the open marks and asks to fix them',
      'data-testid': 'honesty-fix-marks',
    });
    fix.disabled = !attached || (h.marks ?? []).length === 0;
    const trust = actionButton('Trust HEAD…', 'post', { class: 'menu-item', role: 'menuitem', 'data-type': 'honestyTrust', title: 'Record the current git HEAD as honest (asks first)' });
    trust.disabled = !attached;
    const trustCommit = actionButton('Trust a commit or branch…', 'post', { class: 'menu-item', role: 'menuitem', 'data-type': 'honestyTrust', 'data-ask': 'rev', title: 'A commit id, branch or tag (asks first)' });
    trustCommit.disabled = !attached;
    const trustFile = actionButton('Trust a file…', 'post', { class: 'menu-item', role: 'menuitem', 'data-type': 'honestyTrust', 'data-ask': 'file', title: "Record a file's present content as honest (asks first)" });
    trustFile.disabled = !attached;
    menu.append(el('div', 'menu-separator', undefined, { role: 'separator' }), review, fix, trust, trustCommit, trustFile);
  }
  return menu;
}

/**
 * Build the selector of the honesty menu for the way of judging (`honesty.judging` of the
 * attached conversation): "Units" and "Edits", with a note that recommends "Units" when a
 * language server for the project's language is installed. Whether one is installed is not
 * checked here. The user knows it.
 *
 * @param attached True if a session is attached (the entries are disabled otherwise).
 * @param modeOff True if the honesty mode is "off" (nothing is judged then; disabled).
 * @returns A group with a heading, one `menuitemradio` per way and the note.
 */
function buildJudgingEntries(attached: boolean, modeOff: boolean): HTMLElement {
  const current = view.conversation.honestyJudging;
  const texts: Record<HonestyJudging, string> = {
    units: 'Units: each changed function, method or class on its own',
    edits: 'Edits: each batch of changed files at once',
  };
  const group = el('div', 'menu-group', undefined, { role: 'group', 'aria-label': 'Way of judging', 'data-testid': 'honesty-judging' });
  group.append(el('div', 'menu-heading', 'Way of judging', { role: 'presentation' }));
  for (const judging of HONESTY_JUDGINGS) {
    const item = actionButton(texts[judging], 'honestyJudging', {
      class: 'menu-item',
      role: 'menuitemradio',
      'aria-checked': String(judging === current),
      'data-id': judging,
      'data-testid': `honesty-judging-${judging}`,
    });
    item.disabled = !attached || modeOff;
    group.append(item);
  }
  group.append(
    el(
      'div',
      'menu-note',
      'Recommended: "Units" if a language server for the project\'s language is installed (for Python, basedpyright or pyright). Without one, "Units" judges each file whole.',
      { role: 'presentation' },
    ),
  );
  return group;
}

/**
 * Build the checkbox "Check my own saves" of the honesty menu (`honesty.check_human_edits`).
 * It is disabled while the honesty mode is "off", because the setting has no effect then.
 *
 * @param modeOff True if the honesty mode is "off".
 * @returns A `menuitemcheckbox` button with a second line that explains it.
 */
function buildCheckHumanEditsEntry(modeOff: boolean): HTMLElement {
  const on = view.checkHumanEdits === true;
  const button = actionButton('', 'checkHumanEdits', {
    class: 'menu-item',
    role: 'menuitemcheckbox',
    'aria-checked': String(on),
    title: 'Each save in this editor is checked for honesty, like an edit of Claude\'s. Costs one checker call per save.',
    'data-testid': 'honesty-check-human-edits',
  });
  button.append(
    // A box that shows the state, as a checkbox does: the menu's other entries are choices.
    el('div', undefined, `${on ? '☑' : '☐'} Check my own saves`),
    el(
      'div',
      'menu-note',
      modeOff
        ? 'Needs an honesty mode other than "Off".'
        : "Each save in this editor is checked for honesty, like an edit of Claude's. Costs one checker call per save.",
    ),
  );
  button.disabled = modeOff;
  return button;
}

/**
 * Open the honesty menu below its chip, or close it if it is open.
 *
 * @returns Nothing.
 */
function toggleHonestyMenu(): void {
  if (openPopupId() === 'honesty') {
    closePopup();
    return;
  }
  const anchor = quickSlot.querySelector('[data-testid="header-honesty"]');
  if (anchor) openPopup('honesty', buildHonestyMenu(), { anchor });
}

/**
 * Build the banner below the header: the state of a connection that is not healthy.
 *
 * @returns One line while the bridge runs and the link reconnects; nothing otherwise.
 */
function buildBanner(): HTMLElement[] {
  if (view.bridge.status !== 'running' || view.link.status !== 'reconnecting') return [];
  return [el('div', 'banner warning', `Reconnecting to the session…${view.link.message ? ` — ${view.link.message}` : ''}`, { role: 'status' })];
}

/**
 * Update the header slots and an open session or honesty menu.
 *
 * @returns Nothing.
 */
function renderHeader(): void {
  // A rebuilt button is a new element: an open menu moves to it and shows the new entries.
  const sessionsSig = JSON.stringify([sessionLabel(view), view.sessions, view.session.claudeSessionId]);
  if (setSection(sessionSlot, sessionsSig, buildSessionButton)) {
    const anchor = sessionSlot.querySelector('button');
    if (anchor) refreshPopup('sessions', buildSessionMenu(), { anchor });
  }
  const quickSig = JSON.stringify([view.honesty, view.honestyStored, view.conversation, view.reviewAsked, view.checkHumanEdits, view.autoEscalate, view.permissionMode, isAttached(view), ui.graph]);
  if (setSection(quickSlot, quickSig, buildQuickRow)) {
    const anchor = quickSlot.querySelector('[data-testid="header-honesty"]');
    if (anchor) refreshPopup('honesty', buildHonestyMenu(), { anchor });
  }
  setSection(bannerSlot, JSON.stringify([view.bridge.status, view.link]), buildBanner);
}

// ------------------------------------------------------------------ tabs

/**
 * Name the session whose closed tabs `ui.closed` holds for this chat: the transcript's session.
 *
 * @returns Its id; "_" while the chat shows no session.
 */
function closedKey(): string {
  return view.session.sessionId ?? view.sessions.attachedId ?? '_';
}

/**
 * Read the keys of the tabs the user closed in the transcript's session (requirement 90).
 *
 * @returns The keys; empty for a session without closed tabs, so a new session starts with
 *   none.
 */
function closedNow(): readonly string[] {
  const key = closedKey();
  return Object.hasOwn(ui.closed, key) ? ui.closed[key] : [];
}

/**
 * Store the closed tabs of the transcript's session (`rememberClosed`: at most
 * `MAX_CLOSED_SESSIONS` sessions) and schedule a save of the view-only state.
 *
 * @param closed The keys.
 * @returns Nothing.
 */
function setClosed(closed: readonly string[]): void {
  ui.closed = rememberClosed(ui.closed, closedKey(), closed);
  persist();
}

/**
 * Build the tabs of the bar and the closed ones (`tabList`, `hideClosed`).
 *
 * @returns `all`: every tab; `tabs`: those not closed; `hidden`: the closed ones.
 */
function barTabs(): { all: TabView[]; tabs: TabView[]; hidden: TabView[] } {
  const all = tabList(view, ui.tab, seen);
  return { all, ...hideClosed(all, closedNow()) };
}

/**
 * Close tabs in this chat only: nothing is sent to the session. Tabs that are not `closable`
 * are left alone. If the visible tab is closed, Main becomes visible.
 *
 * @param keys The tabs to close.
 * @returns Nothing. Side effects: `ui.closed`, a save, a render.
 */
function closeTab(keys: readonly string[]): void {
  const { all } = barTabs();
  const closing = keys.filter((k) => all.some((t) => t.key === k && t.closable));
  if (closing.length === 0) return;
  setClosed(closeTabs(closedNow(), closing));
  if (closing.includes(ui.tab)) switchTab(MAIN);
  else render();
}

/**
 * Bring closed tabs back into the bar.
 *
 * @param keys The tabs to reopen.
 * @returns Nothing. Side effects: `ui.closed` and a save; no render (the caller renders).
 */
function reopenTab(keys: readonly string[]): void {
  const closed = closedNow();
  if (!keys.some((k) => closed.includes(k))) return;
  setClosed(reopenTabs(closed, keys));
}

/**
 * Build the tab bar (`role="tablist"`): Main and one tab per subagent with a status mark, a
 * background mark, the number of open escalations and a dot for unseen output. A `closable`
 * tab has a close button beside it. The tabs the user closed are left out (`hideClosed`).
 * Finished subagents beyond the room of the bar fold into one "N finished" button; while tabs
 * are closed, an "N closed" button at the end lists them.
 *
 * @returns The bar, or nothing while the session has no subagent.
 */
function buildTabs(): HTMLElement[] {
  const { all, tabs, hidden } = barTabs();
  if (all.length < 2) return [];
  const { shown: visible, folded } = foldTabs(tabs, ui.tab);
  const nav = el('div', 'tabs', undefined, { role: 'tablist', 'aria-label': 'Agents' });
  for (const t of visible) nav.append(tabButton(t));
  if (folded.length > 0) {
    const more = actionButton('', 'foldedTabs', {
      class: 'tab folded',
      'aria-haspopup': 'menu',
      'aria-expanded': 'false',
      'data-testid': 'tabs-folded',
      title: `${folded.length} finished subagent${folded.length === 1 ? '' : 's'}: click to open one`,
    });
    more.append(el('span', 'tab-label', `${folded.length} finished`), icon('chevronDown'));
    if (folded.some((t) => t.attention)) more.append(el('span', 'attention', undefined, { title: 'New output', 'aria-label': 'new output' }));
    nav.append(more);
  }
  if (hidden.length > 0) {
    const closed = actionButton('', 'closedTabs', {
      class: 'tab folded',
      'aria-haspopup': 'menu',
      'aria-expanded': 'false',
      'aria-label': 'Closed subagent tabs',
      'data-testid': 'tabs-closed',
      title: `${hidden.length} closed subagent tab${hidden.length === 1 ? '' : 's'}: click to restore`,
    });
    closed.append(el('span', 'tab-label', `${hidden.length} closed`), icon('chevronDown'));
    nav.append(closed);
  }
  return [nav];
}

/**
 * Build the close button of a `closable` tab (requirement 90). It is left out of the keyboard
 * order (`tabindex="-1"`, `data-nofocus`): the keyboard closes the focused tab with Delete.
 *
 * @param t The tab.
 * @returns The button with the action "closeTab".
 */
function closeButton(t: TabView): HTMLButtonElement {
  return iconButton('close', `Close the tab ${t.label}`, 'closeTab', {
    class: 'tab-close',
    tabindex: '-1',
    'data-nofocus': 'true',
    'data-tab': t.key,
    'data-testid': `tab-close-${t.key}`,
    title: `Close the tab ${t.label} (Delete)`,
  });
}

/**
 * Build one tab of the bar: label, status mark and chip, background mark, the number of open
 * escalations or "held", and a dot for unseen output. A `closable` tab is wrapped with its
 * close button beside it, so that neither covers the other.
 *
 * @param t The tab.
 * @returns The `role="tab"` button, or for a `closable` tab a `span.tab-wrap` that holds it
 *   and the close button (`closeButton`).
 */
function tabButton(t: TabView): HTMLElement {
  const b = tabElement(t);
  if (!t.closable) return b;
  const wrap = el('span', `tab-wrap${t.key === ui.tab ? ' active' : ''}`, undefined, { role: 'presentation' });
  wrap.append(b, closeButton(t));
  return wrap;
}

/**
 * Build the `role="tab"` button of one tab (see `tabButton`). A `closable` tab carries
 * `data-closable`, which Delete and the middle mouse button read.
 *
 * @param t The tab.
 * @returns The button.
 */
function tabElement(t: TabView): HTMLElement {
  const active = t.key === ui.tab;
  const what = t.key === MAIN ? 'The main agent' : `${t.label} (${t.status}${t.background ? ', background' : ''})`;
  const lines = [what];
  if (t.openEscalations) lines.push(`${t.openEscalations} step(s) wait for your decision`);
  if (t.held) lines.push(`${t.held} step(s) held until the open decision is made`);
  const b = actionButton('', 'tab', {
    class: `tab${active ? ' active' : ''}`,
    role: 'tab',
    'aria-selected': String(active),
    'aria-controls': 'transcript',
    tabindex: active ? '0' : '-1',
    'data-tab': t.key,
    'data-testid': t.key === MAIN ? 'tab-main' : `tab-${t.key}`,
    title: lines.join('\n'),
    ...(t.closable ? { 'data-closable': 'true' } : {}),
  });
  const status = t.status === 'running' && t.held > 0 && t.openEscalations === 0 ? 'held' : t.status;
  // A running subagent shows the pulsing mark in front of its name only. The word would cost a
  // tenth of a narrow bar. Behind the name, it looked like the dot of new output.
  if (status === 'running') b.append(el('span', 'status-mark running', undefined, { 'aria-hidden': 'true' }));
  b.append(el('span', 'tab-label', t.label));
  if (status && status !== 'running') b.append(el('span', `chip agent-status ${status}`, status));
  else if (t.held > 0 && t.openEscalations === 0) b.append(el('span', 'chip agent-status held', 'held'));
  if (t.background) b.append(el('span', 'chip', 'bg', { title: 'Runs in the background' }));
  if (t.openEscalations > 0) b.append(el('span', 'badge', String(t.openEscalations)));
  else if (t.attention) b.append(el('span', 'attention', undefined, { title: 'New output', 'aria-label': 'new output' }));
  return b;
}

/**
 * Build the menu of the finished subagents that `foldTabs` took out of the bar. Each entry has
 * a close button beside it (out of the keyboard order; Delete closes the focused entry), and
 * the menu ends with "Close all finished", which closes every `closable` tab.
 *
 * @returns A `role="menu"` element with one entry per folded tab and "Close all finished".
 */
function buildFoldedMenu(): HTMLElement {
  const menu = el('div', 'menu', undefined, { role: 'menu', 'aria-label': 'Finished subagents' });
  const { folded } = foldTabs(barTabs().tabs, ui.tab);
  menu.append(el('div', 'menu-heading', 'Finished subagents', { role: 'presentation' }));
  for (const t of folded) {
    const b = actionButton('', 'tab', {
      class: 'menu-item',
      role: 'menuitem',
      'data-tab': t.key,
      title: t.label,
      ...(t.closable ? { 'data-closable': 'true' } : {}),
    });
    const line = el('span', 'entry-line');
    line.append(el('span', 'entry-title', t.label), el('span', `chip agent-status ${t.status}`, t.status));
    if (t.attention) line.append(el('span', 'attention', undefined, { title: 'New output', 'aria-label': 'new output' }));
    b.append(line);
    const row = el('div', 'menu-row', undefined, { role: 'none' });
    row.append(b);
    if (t.closable) row.append(closeButton(t));
    menu.append(row);
  }
  menu.append(
    el('div', 'menu-separator', undefined, { role: 'separator' }),
    actionButton('Close all finished', 'closeAllFinished', { class: 'menu-item', role: 'menuitem', 'data-testid': 'tabs-close-all' }),
  );
  return menu;
}

/**
 * Build the menu of the closed tabs (the "N closed" button): one entry per closed tab, which
 * reopens it and makes it visible, and "Restore all".
 *
 * @returns A `role="menu"` element.
 */
function buildClosedMenu(): HTMLElement {
  const menu = el('div', 'menu', undefined, { role: 'menu', 'aria-label': 'Closed subagent tabs' });
  menu.append(el('div', 'menu-heading', 'Closed subagent tabs', { role: 'presentation' }));
  for (const t of barTabs().hidden) {
    const b = actionButton('', 'reopenTab', { class: 'menu-item', role: 'menuitem', 'data-tab': t.key, title: t.label });
    const line = el('span', 'entry-line');
    line.append(el('span', 'entry-title', t.label), el('span', `chip agent-status ${t.status}`, t.status));
    b.append(line);
    menu.append(b);
  }
  menu.append(
    el('div', 'menu-separator', undefined, { role: 'separator' }),
    actionButton('Restore all', 'reopenAll', { class: 'menu-item', role: 'menuitem', 'data-testid': 'tabs-restore-all' }),
  );
  return menu;
}

/**
 * Update the tab bar; a tab that had the keyboard focus keeps it. Before that, the closed tabs
 * that came back by themselves are dropped from `ui.closed` (`pruneClosed`), and a visible tab
 * that is closed gives way to Main. An open "N finished" or "N closed" menu is rebuilt, or
 * closed when its button is gone.
 *
 * @returns Nothing.
 */
function renderTabs(): void {
  if (ui.tab !== MAIN && !view.agents.some((a) => a.agent_id === ui.tab)) ui.tab = MAIN;
  const closed = closedNow();
  const pruned = pruneClosed(tabList(view, ui.tab, seen), closed);
  if (pruned !== closed) setClosed(pruned);
  const { all, hidden } = barTabs();
  if (hidden.some((t) => t.key === ui.tab)) ui.tab = MAIN;
  const focused = document.activeElement instanceof HTMLElement && tabsSlot.contains(document.activeElement);
  // The visible tab is part of the signature. `tabList` never marks the visible tab itself (its
  // `attention` is never set), so without it two lists could be equal and the strip would keep
  // the old highlight.
  const sig = JSON.stringify([ui.tab, all, closedNow()]);
  if (setSection(tabsSlot, sig, buildTabs)) {
    const active = tabsSlot.querySelector<HTMLElement>('[aria-selected="true"]');
    const strip = tabsSlot.querySelector<HTMLElement>('.tabs');
    if (strip) reveal(strip, active);
    if (focused) active?.focus({ preventScroll: true });
    for (const [id, build, testid] of [
      ['foldedTabs', buildFoldedMenu, 'tabs-folded'],
      ['closedTabs', buildClosedMenu, 'tabs-closed'],
    ] as const) {
      if (openPopupId() !== id) continue;
      const anchor = tabsSlot.querySelector(`[data-testid="${testid}"]`);
      if (anchor) refreshPopup(id, build(), { anchor });
      else closePopup();
    }
  }
  const selected = tabsSlot.querySelector('[aria-selected="true"]');
  if (selected) list.setAttribute('aria-label', `Transcript: ${selected.querySelector('.tab-label')?.textContent ?? ''}`);
  else list.setAttribute('aria-label', 'Transcript');
}

/**
 * Show another tab: remember the scroll position of the current one, then render. A tab shows
 * its transcript, so an open honesty graph is closed. A closed tab is reopened first (a link in
 * Main to the subagent, an entry of the "N closed" menu).
 *
 * @param tab `MAIN` or an agent id.
 * @returns Nothing.
 */
function switchTab(tab: string): void {
  // First back to the chat, so that the scroll position of the tab that is left is right.
  showGraph(false);
  reopenTab([tab]);
  if (tab === ui.tab) {
    renderTabs();
    return;
  }
  ui.tab = tab;
  render();
}

// ------------------------------------------------------------------ empty and error states

/**
 * Build one card of the empty / error state.
 *
 * @param card The card (see `setupCards`).
 * @returns The element, with `data-testid="hint-<id>"`.
 */
function buildSetupCard(card: SetupCard): HTMLElement {
  if (card.compact) return buildCompactCard(card);
  const box = el('section', `setup-card ${card.level}${card.busy ? ' busy' : ''}`, undefined, { 'data-testid': `hint-${card.id}`, ...(card.busy ? { role: 'status' } : {}) });
  const message = el('p', 'setup-message', card.message);
  if (card.busy) message.prepend(el('span', 'spinner', undefined, { 'aria-hidden': 'true' }));
  box.append(message);
  const help = view.serverHelp;
  if (card.serverHelp && help) {
    const code = el('div', 'code-block', undefined, { 'data-testid': 'server-help' });
    const copy = actionButton('', 'post', { class: 'copy-button', 'data-type': 'copyServerCommand', title: 'Copy command', 'aria-label': 'Copy command' });
    copy.append(icon('copy'));
    code.append(el('pre', '', help.command), copy);
    box.append(code, el('p', 'setup-note', `${help.note}${help.detach ? ` Detach with ${help.detach}.` : ''}`));
  }
  if (card.sessionList && view.sessions.list.some((s) => !s.stale)) {
    const pick = el('div', 'setup-sessions', undefined, { role: 'group', 'aria-label': 'Running sessions' });
    pick.append(el('div', 'label', 'Or attach to a running session'));
    // The sessions of this folder; those of other folders only if none runs here, and then at
    // most five: the dropdown lists everything.
    // Sessions whose process seems gone are left out here (the dropdown still lists them).
    const all = sessionMenu(view).flatMap((e) => (e.kind === 'session' && !e.stale ? [e] : []));
    const here = new Set(view.sessions.list.filter((s) => s.here).map((s) => s.id));
    const mine = all.filter((e) => here.has(e.id));
    const listed = mine.length > 0 ? mine : all.slice(0, 5);
    for (const entry of listed) {
      const b = actionButton('', 'switchSession', { class: 'menu-item session-entry', 'data-id': entry.id, title: entry.directoryFull });
      const first = el('span', 'entry-line');
      first.append(el('span', `dot ${entry.stale ? 'off' : entry.phase}`), el('span', 'entry-title', entry.title));
      if (entry.openEscalations > 0) first.append(el('span', 'badge', String(entry.openEscalations)));
      b.append(first, el('span', 'entry-directory', entry.directory));
      b.disabled = entry.blocked;
      pick.append(b);
    }
    const more = all.length - listed.length;
    if (more > 0) {
      pick.append(
        actionLink(`${more} more in other folders…`, 'sessionMenu', { title: 'Open the session list', 'data-testid': 'setup-more-sessions' }),
      );
    }
    box.append(pick);
  }
  const row = el('div', 'setup-actions');
  if (card.primary) {
    const b = actionButton(card.primary.label, 'postJson', { class: 'primary', 'data-message': JSON.stringify(card.primary.message), 'data-testid': `hint-action-${card.id}` });
    b.disabled = card.primary.disabled === true;
    row.append(b);
  }
  for (const action of card.secondary) {
    const b = actionButton(action.label, 'postJson', { class: 'secondary', 'data-message': JSON.stringify(action.message) });
    b.disabled = action.disabled === true;
    row.append(b);
  }
  if (row.childElementCount > 0) box.append(row);
  return box;
}

/**
 * Build a hint as one line: the start of its message (the whole text is the tooltip), its
 * action as a link, and "Dismiss". Used for hints that stay while a session is attached. A
 * busy card (`busyCard`) becomes a spinner and its text, without a link or "Dismiss".
 *
 * @param card The card (`compact`).
 * @returns The element, with `data-testid="hint-<id>"`.
 */
function buildCompactCard(card: SetupCard): HTMLElement {
  if (card.busy) {
    // A slow action: a spinner and its text, nothing to click or dismiss.
    const line = el('div', `setup-line ${card.level} busy`, undefined, { 'data-testid': `hint-${card.id}`, role: 'status' });
    line.append(el('span', 'spinner', undefined, { 'aria-hidden': 'true' }), el('span', 'setup-line-text', card.message, { title: card.message }));
    return line;
  }
  const box = el('div', `setup-line ${card.level}`, undefined, { 'data-testid': `hint-${card.id}`, role: 'note' });
  box.append(icon('warning'), el('span', 'setup-line-text', card.short ?? card.message, { title: card.message }));
  if (card.primary) {
    box.append(actionLink(card.primary.label, 'postJson', { 'data-message': JSON.stringify(card.primary.message), 'data-testid': `hint-action-${card.id}` }));
  }
  box.append(iconButton('close', 'Dismiss this notice', 'dismissHint', { class: 'quiet', 'data-id': card.id }));
  return box;
}

/**
 * Update the setup area above the transcript. With an empty transcript it fills the view and
 * shows calu's mark; otherwise it is a compact block above the transcript. One-line hints
 * (`SetupCard.compact`) never replace the transcript.
 *
 * @returns True if the transcript is empty and the setup area replaces it.
 */
function renderSetup(): boolean {
  const cards = setupCards(view, ui.dismissed);
  const empty = (own(view.items, MAIN) ?? []).length === 0 && view.agents.length === 0;
  const full = empty && cards.some((c) => !c.compact);
  setupSlot.className = `setup-slot${full ? ' full' : ''}`;
  setSection(setupSlot, JSON.stringify([cards, view.serverHelp, cards.some((c) => c.sessionList) ? view.sessions.list : 0, full]), () => [
    ...(full ? [logo()] : []),
    ...cards.map(buildSetupCard),
  ]);
  return full;
}

// ------------------------------------------------------------------ transcript

/**
 * Compare two dependency lists entry by entry.
 *
 * @param a A list of `itemDeps`.
 * @param b Another one.
 * @returns True if they have the same length and identical (`===`) entries.
 */
function sameDeps(a: readonly unknown[], b: readonly unknown[]): boolean {
  return a.length === b.length && a.every((x, i) => x === b[i]);
}

/**
 * Tell whether the list is scrolled to (nearly) its end.
 *
 * @returns True within 40 pixels of the end.
 */
function nearBottom(): boolean {
  return list.scrollHeight - list.scrollTop - list.clientHeight < 40;
}

/**
 * Update the transcript of the visible tab, reusing the elements of unchanged items.
 *
 *     for each item: deps = itemDeps(item)
 *        cached with identical deps      -> keep the element
 *        streaming text of a cached item -> swap the children in place (no reordering)
 *        else                            -> build a new element (an open <details> stays open)
 *
 * The list follows new output only while the user has not scrolled up (`stick`).
 *
 * Side effects: stores the scroll position of the tab that was shown and restores the one of
 * the new tab, sets `stick`, and writes `seen[ui.tab]` so that the new output counts as read.
 *
 * @param hidden True if the setup area or the honesty graph replaces the transcript.
 * @returns Nothing.
 */
function renderList(hidden: boolean): void {
  if (renderedTab !== ui.tab) {
    scrollPos.set(renderedTab, stick ? 'bottom' : list.scrollTop);
    renderedTab = ui.tab;
    const saved = scrollPos.get(ui.tab) ?? 'bottom';
    stick = saved === 'bottom';
    list.replaceChildren();
    requestAnimationFrame(() => {
      if (saved !== 'bottom') list.scrollTop = saved;
    });
  }
  transcriptWrap.hidden = hidden;
  endedBanner.hidden = !ctx.ended;
  list.classList.toggle('ended', ctx.ended);
  const items = (own(view.items, ui.tab) ?? []).filter((i) => i.kind !== 'launch' && (settings.showThinking || i.kind !== 'thinking'));
  const wanted: HTMLElement[] = [];
  const headDeps = subagentHeadDeps(ui.tab, ctx);
  if (!headCache || !sameDeps(headCache.deps, headDeps)) headCache = { deps: headDeps, el: renderSubagentHead(ui.tab, ctx) };
  if (headCache.el) wanted.push(headCache.el);
  for (const item of items) {
    const deps = itemDeps(item, ctx);
    let cached = itemCache.get(item.id);
    if (!cached || !sameDeps(cached.deps, deps)) {
      const fresh = renderItem(item, ctx);
      if (cached && (item.kind === 'assistant' || item.kind === 'thinking')) {
        cached.el.className = fresh.className;
        cached.el.replaceChildren(...fresh.childNodes);
        cached.deps = deps;
      } else {
        if (cached && cached.el instanceof HTMLDetailsElement && fresh instanceof HTMLDetailsElement) fresh.open = cached.el.open;
        const inner = cached?.el.querySelector('details.esc-literal');
        if (inner instanceof HTMLDetailsElement && inner.open) fresh.querySelector<HTMLDetailsElement>('details.esc-literal')?.setAttribute('open', '');
        const hadFocus = cached?.el.contains(document.activeElement) ? focusKey(document.activeElement) : undefined;
        cached = { deps, el: fresh };
        itemCache.set(item.id, cached);
        if (hadFocus) requestAnimationFrame(() => fresh.querySelector<HTMLElement>(hadFocus)?.focus());
      }
    }
    wanted.push(cached.el);
  }
  if (itemCache.size > items.length + 200) pruneItemCache();
  const hasContent = wanted.length > 0;
  if (!hasContent && isAttached(view)) {
    const text =
      ui.tab === MAIN
        ? 'Write a message to Claude. Checkers review its commands and edits; steps that need you appear here.'
        : 'This subagent has not produced output yet.';
    if (!emptyCache || emptyCache.text !== text) emptyCache = { text, el: emptyState(text) };
    wanted.push(emptyCache.el);
  }
  // Only touch the DOM order when items were added, removed or replaced.
  if (!sameChildren(list, wanted)) list.replaceChildren(...wanted);
  if (stick) list.scrollTop = list.scrollHeight;
  jumpButton.hidden = hidden || stick || !hasContent;
  // Output behind the honesty graph or the setup area was not seen.
  if (!document.hidden && !hidden && items.length > 0) seen[ui.tab] = items[items.length - 1].id;
}

/**
 * Build the quiet placeholder of an empty transcript.
 *
 * @param text One sentence.
 * @returns The element with calu's mark.
 */
function emptyState(text: string): HTMLElement {
  const box = el('div', 'empty');
  box.append(logo(), el('p', '', text));
  return box;
}

/**
 * Describe the focused element inside an item so that the same control can be focused again
 * after the item was rebuilt.
 *
 * @param node The focused element.
 * @returns A CSS selector relative to the item, or `undefined` if the element cannot be found again.
 */
function focusKey(node: Element | null): string | undefined {
  if (!(node instanceof HTMLElement)) return undefined;
  if (node.dataset.testid) return `[data-testid="${CSS.escape(node.dataset.testid)}"]`;
  if (node.dataset.action) return `[data-action="${CSS.escape(node.dataset.action)}"]`;
  return undefined;
}

/**
 * Drop cached elements of items that no longer exist in any tab.
 *
 * @returns Nothing.
 */
function pruneItemCache(): void {
  const all = new Set<number>();
  for (const key of Object.keys(view.items)) for (const item of view.items[key]) all.add(item.id);
  for (const id of [...itemCache.keys()]) if (!all.has(id)) itemCache.delete(id);
}

/**
 * After a focus request of the state (a new escalation): scroll its card into view and move
 * the keyboard focus to the card itself, so that Tab reaches Allow and Deny next.
 *
 * The focus never goes to a button and never leaves a text field. A key pressed for a message
 * the user was about to type (Space, Enter) must not decide a step that appeared in that
 * moment.
 *
 * @returns Nothing.
 */
function focusOpenCard(): void {
  if (!focusNewCard) return;
  focusNewCard = false;
  const cards = list.querySelectorAll<HTMLElement>('.esc.open');
  const card = cards[cards.length - 1];
  if (!card) return;
  reveal(list, card);
  const active = document.activeElement;
  const inField = active instanceof HTMLTextAreaElement || active instanceof HTMLInputElement || active instanceof HTMLSelectElement;
  if (!document.hasFocus() || inField) return;
  card.tabIndex = -1;
  card.focus({ preventScroll: true });
}

/**
 * Announce escalations that opened since the last render to screen readers.
 *
 * @returns Nothing.
 */
function announceEscalations(): void {
  const open = Object.values(view.escalations).filter((e) => e.status === 'open');
  const fresh = open.filter((e) => !announced.has(e.key));
  announced = new Set(open.map((e) => e.key));
  if (fresh.length === 0) return;
  const e = fresh[fresh.length - 1];
  announce(e.questions.length > 0 ? `Claude asks: ${oneLine(e.questions[0].question, 200)}` : `Approval needed: ${e.toolName}. ${oneLine(e.reason, 200)}`);
}

// ------------------------------------------------------------------ dock: strip, side, queue

/**
 * Build the strip of open escalations in tabs that are not visible.
 *
 * @returns The strip, or nothing if there is none.
 */
function buildStrip(): HTMLElement[] {
  const entries = otherOpenEscalations(view, ui.tab);
  const held = Object.values(ctx.held().byAgent).reduce((n, k) => n + k, 0);
  if (entries.length === 0 && held === 0) return [];
  const strip = el('div', 'strip', undefined, { role: 'group', 'aria-label': 'Steps that wait for your decision in other tabs' });
  strip.append(icon('pause'));
  if (entries.length > 0) {
    strip.append(el('span', 'strip-label', `${entries.length} waiting in other tabs:`));
    for (const e of entries) {
      strip.append(actionButton(e.label, 'jumpEsc', { class: 'chip-button', 'data-tab': e.tab, 'data-key': e.key, title: 'Show this step' }));
    }
  }
  if (held > 0) {
    const { text, title } = heldStripText(held, Object.values(view.heldReasons));
    strip.append(el('span', 'strip-held', text, { title }));
  }
  return [strip];
}

/**
 * Build the panel of side questions, kept apart from the conversation.
 *
 * @returns The panel while the side mode is on, else nothing.
 */
function buildSide(): HTMLElement[] {
  if (!ui.side) return [];
  const panel = el('section', 'side', undefined, { 'aria-label': 'Side questions' });
  const head = el('div', 'side-head');
  head.append(icon('side'), el('span', '', 'Side questions — not part of the conversation; Claude does not see them'));
  head.append(iconButton('close', 'Close side questions', 'toggleSide', { class: 'quiet' }));
  panel.append(head);
  const body = el('div', 'side-body');
  if (view.side.length === 0) body.append(el('div', 'side-empty', 'Ask about the running work without interrupting it.'));
  for (const s of view.side) {
    const q = el('div', 'side-question', s.question);
    body.append(q);
    if (s.error !== undefined) body.append(el('div', 'side-answer error', s.error));
    else if (s.answer !== undefined) body.append(markdown(s.answer || '(no answer)', 'md side-answer'));
    else body.append(el('div', 'side-answer waiting', 'Waiting for the answer…'));
  }
  panel.append(body);
  return [panel];
}

/**
 * Return the display name of a subagent.
 *
 * @param agentId The subagent's id.
 * @returns Its description, or the last 6 characters of the id.
 */
function agentName(agentId: string): string {
  return view.agents.find((a) => a.agent_id === agentId)?.description || agentId.slice(-6);
}

/**
 * Build the list of chat messages that Claude has not taken in yet.
 *
 * A message calu still holds (`QueuedView.held`, D283) gets two buttons: "Send now" sends it
 * at once (`sendQueuedNow`): the session stops the running turn for that, or, while a
 * background subagent runs, writes the message into the running turn (requirement 91).
 * "Retract" takes it out of the queue and back into an empty input field (`retractQueued`,
 * then `retracted`).
 *
 * @returns One pending entry per queued message (`data-testid="queue-<id>"`).
 */
function buildQueue(): HTMLElement[] {
  return view.queue.map((m) => {
    const when = m.delivery === 'inject' ? 'after the running tool calls' : 'for the next turn';
    const to = m.to === MAIN ? '' : ` · to ${agentName(m.to)}`;
    const entry = el('div', `queued ${m.delivery}`, undefined, { 'data-testid': `queue-${m.id}` });
    entry.append(el('span', 'queued-label', `Pending ${when}${to}`), el('span', 'queued-text', oneLine(m.text, 240)));
    if (m.held) {
      const actions = el('span', 'queued-actions');
      actions.append(
        actionButton('Send now', 'sendQueuedNow', {
          'data-id': m.id,
          title: 'Send this message now. The running turn is stopped for it, unless a background subagent runs: then Claude reads it after its running tool calls.',
          'data-testid': `queue-send-now-${m.id}`,
        }),
        actionButton('Retract', 'retractQueued', {
          'data-id': m.id,
          title: 'Take the message back; it goes into the input field if that is empty',
          'data-testid': `queue-retract-${m.id}`,
        }),
      );
      entry.append(actions);
    }
    return entry;
  });
}

// ------------------------------------------------------------------ activity line

/** Start (ms) of the current or last working period (busy or waiting). */
let activitySince = Date.now();
/** Length of the last finished working period; undefined before the first one in this view. */
let activityLastMs: number | undefined;
/** Selects the first verb of a working period. */
let activitySeed = 0;
let activityWasActive = false;
let activityKind = 'idle';
let activityTimer: ReturnType<typeof setInterval> | undefined;
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

/**
 * Update the activity line above the composer from the session state (`shared/activity.ts`).
 * "Waiting for you" counts from the oldest open escalation's `openedAt` (the session's time).
 * While Claude works a timer redraws it (spinner, verb, elapsed time); with "reduce motion" the
 * spinner stands still and the line is redrawn once per second. A change of its kind (working,
 * waiting for you, done) is announced to screen readers; the line itself is hidden from them
 * because it changes several times per second.
 *
 * @returns Nothing.
 */
function updateActivity(): void {
  const connected = isAttached(view);
  const state = view.session.state;
  const phase = sessionPhase(state);
  const active = connected && (phase === 'busy' || phase === 'waiting');
  const now = Date.now();
  if (active && !activityWasActive) {
    activitySince = now;
    activitySeed = Math.floor(Math.random() * ACTIVITY_VERBS.length);
  }
  if (!active && activityWasActive) activityLastMs = now - activitySince;
  if (phase === 'starting' || phase === 'stopped' || !connected) activityLastMs = undefined;
  activityWasActive = active;
  // "Waiting for you" counts from the time the session gives for the oldest open step, so
  // that a reload or a reattach does not start it again (`waitingSince`).
  const since =
    phase === 'waiting'
      ? waitingSince(Object.values(view.escalations).filter((e) => e.status === 'open').map((e) => e.openedAt), activitySince, now)
      : activitySince;
  const line = activityLine(connected, state, since, activityLastMs, now, activitySeed);
  const [iconEl, labelEl, elapsedEl] = Array.from(activityEl.children);
  const glyph = reducedMotion.matches && line.kind === 'busy' ? '✻' : line.icon;
  if (iconEl.textContent !== glyph) iconEl.textContent = glyph;
  if (labelEl.textContent !== line.label) labelEl.textContent = line.label;
  if (elapsedEl.textContent !== line.elapsed) elapsedEl.textContent = line.elapsed;
  activityEl.className = `activity ${line.kind}`;
  activityEl.hidden = !connected;
  if (line.kind !== activityKind) {
    activityKind = line.kind;
    if (line.kind === 'busy') announce('Claude is working.');
    else if (line.kind === 'done') announce('Claude finished the turn.');
  }
  const interval = reducedMotion.matches ? 1000 : FRAME_MS;
  if (line.active && !activityTimer) activityTimer = setInterval(updateActivity, interval);
  if (!line.active && activityTimer) {
    clearInterval(activityTimer);
    activityTimer = undefined;
  }
}

// ------------------------------------------------------------------ composer

/**
 * Build the left part of the composer footer: model, effort, reporting level and the context meter.
 *
 * @returns The controls.
 */
function buildFooterControls(): HTMLElement[] {
  const attached = isAttached(view);
  const model = view.session.model ?? 'default';
  const models: [string, string][] = CLAUDE_MODELS.map((m) => [m, m === 'default' ? 'model: default' : m]);
  if (!(CLAUDE_MODELS as readonly string[]).includes(model)) models.push([model, model]);
  // The effort the conversation chose for its next start, else the one it runs with.
  const running = view.session.effort ?? 'default';
  const effort = view.conversation.own['claude.effort'] ?? running;
  const efforts: [string, string][] = CLAUDE_EFFORTS.map((e) => [e, e === 'default' ? 'effort: default' : e]);
  if (!(CLAUDE_EFFORTS as readonly string[]).includes(effort)) efforts.push([effort, effort]);
  const effortTitle =
    effort === running
      ? 'Thinking effort of this conversation. A change applies when the conversation is resumed or forked; other sessions keep the default in Settings.'
      : `Thinking effort "${effort}" applies when this conversation is resumed or forked; it runs with "${running}" now.`;
  const reportings: [string, string][] = REPORT_VERBOSITIES.map((r) => [r, r === 'default' ? 'reporting: default' : r]);
  const reportTitle =
    'Report verbosity of this conversation: default (as for a product owner), technical (for a tech lead), detailed (for a pair programmer). The running session hears of a change at once; other sessions keep the default in Settings.';
  const phase = sessionPhase(view.session.state);
  const meter = usageMeter(view.usage, attached && (phase === 'busy' || phase === 'waiting'));
  const usage = actionButton('', 'usage', {
    class: `meter ${meter.level}`,
    'data-testid': 'header-usage',
    'aria-haspopup': 'dialog',
    'aria-label': `Context usage: ${meter.label}`,
    title: meter.title,
  });
  const bar = el('span', 'meter-bar');
  const fill = el('span', 'meter-fill');
  fill.style.width = `${meter.percent ?? 0}%`;
  bar.append(fill);
  usage.append(bar, el('span', 'meter-label', meter.label));
  usage.disabled = !attached;
  return [
    buildSelect('model', 'header-model', 'Model of the running session', models, model, !attached),
    buildSelect('effort', 'header-effort', effortTitle, efforts, effort, !attached),
    buildSelect('reporting', 'header-reporting', reportTitle, reportings, view.session.reportVerbosity, !attached),
    usage,
  ];
}

/**
 * Build the usage panel (`usage.panel`, opened by a click on the context chip): the context
 * meter, then the sections of `usagePanelSections` (subscription limits with when Claude Code
 * reported them, the plan's limits, Claude Code's `/usage` text, cost), and "Ask again".
 *
 * @returns A `role="dialog"` element.
 */
function buildUsagePopover(): HTMLElement {
  const box = el('div', 'menu usage usage-panel', undefined, { role: 'dialog', 'aria-label': 'Usage', 'data-testid': 'usage-panel' });
  const meter = usageMeter(view.usage);
  const bar = el('div', `meter-bar wide ${meter.level}`);
  const fill = el('span', 'meter-fill');
  fill.style.width = `${meter.percent ?? 0}%`;
  bar.append(fill);
  box.append(el('div', 'menu-heading', 'Context window'), bar);
  const panel = view.usagePanel;
  if (!panel || panel.phase === 'asking') box.append(el('div', 'usage-line muted', 'Asking the session…'));
  else if (panel.phase === 'failed') box.append(el('div', 'usage-line problem', `The session did not answer: ${panel.error ?? ''}`));
  else {
    for (const section of usagePanelSections(panel, Date.now())) {
      const head = el('div', 'menu-heading', section.title);
      if (section.note) head.append(el('span', 'usage-note', ` · ${section.note}`));
      box.append(head);
      for (const line of section.lines) box.append(el('div', `usage-line ${line.tone}`, line.text));
      if (section.preformatted !== null) box.append(el('pre', 'usage-text', section.preformatted));
    }
  }
  const footer = el('div', 'menu-footer');
  footer.append(actionButton('Ask again', 'post', { class: 'menu-item', 'data-type': 'usagePanel' }));
  box.append(footer);
  return box;
}

let noticeTimer: ReturnType<typeof setTimeout> | undefined;
let noticeText = '';

/**
 * Show a short message below the composer for a few seconds (e.g. why an image was refused).
 *
 * @param text One sentence.
 * @returns Nothing.
 */
function showNotice(text: string): void {
  noticeText = text;
  if (noticeTimer) clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    noticeText = '';
    renderComposer();
  }, 5000);
  announce(text);
  renderComposer();
}

/** Title of the pause button while the session is not paused. */
const PAUSE_TITLE = 'Pause: the next approved edit, command or subagent start of any agent waits until you resume (at most 10 minutes by default)';

/**
 * Tell whether the session is paused as far as this view knows: the session said so and the
 * end it named has not passed (a pause that ran out while no step waited sends no event).
 *
 * @returns True while paused.
 */
function pausedNow(): boolean {
  const { paused, until } = view.pause;
  return paused && (until === null || Date.parse(until) > Date.now());
}

/**
 * Show the status bar's toggle button as on or off, and its newest status text above the
 * activity line.
 *
 * The line shows only while a session is attached, the status bar is on and it has a text
 * (`statusbarLine`). It shows the local time of the text; its tooltip says how old the text was
 * at this render (`ageText`).
 *
 * @param attached Whether a session is attached.
 * @returns Nothing. Side effect: changes the button and the line in place.
 */
function renderStatusbar(attached: boolean): void {
  const s = view.statusbar;
  statusbarButton.disabled = !attached;
  statusbarButton.setAttribute('aria-pressed', String(s.enabled));
  statusbarButton.classList.toggle('on', s.enabled);
  const title = statusbarTitle(s);
  if (statusbarButton.title !== title) statusbarButton.title = title;
  const now = Date.now();
  const line = attached ? statusbarLine(s, now) : null;
  statusbarEl.hidden = line === null;
  if (line === null) return;
  const [timeEl, textEl] = Array.from(statusbarEl.children);
  // The bar's height follows the setting `statusbar.lines` (chat.css reads the variable).
  if (statusbarEl.style.getPropertyValue('--statusbar-lines') !== String(s.lines)) {
    statusbarEl.style.setProperty('--statusbar-lines', String(s.lines));
  }
  const at = s.at ? new Date(s.at) : null;
  const time = at && !Number.isNaN(at.getTime()) ? at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
  if (timeEl.textContent !== time) timeEl.textContent = time;
  // The status text is Claude's answer: shown as plain text, with bidirectional controls made visible.
  const text = shown(line.text);
  if (textEl.textContent !== text) textEl.textContent = text;
  const tip = `${line.age ? `Status from ${line.age}. ` : ''}A side question: not part of the conversation, Claude does not see it.`;
  if (statusbarEl.title !== tip) statusbarEl.title = tip;
}

/**
 * Show the pause button as pause or play, and schedule a render for when the shown pause
 * ends by itself (`pauseTimer`).
 *
 * @param attached Whether a session is attached; without one the button is hidden.
 * @returns Nothing.
 */
function renderPauseButton(attached: boolean): void {
  const paused = pausedNow();
  pauseButton.hidden = !attached;
  if (pauseButton.dataset.paused !== String(paused)) {
    pauseButton.dataset.paused = String(paused);
    pauseButton.replaceChildren(icon(paused ? 'play' : 'pause'));
    const label = paused ? 'Resume' : 'Pause';
    pauseButton.setAttribute('aria-label', label);
    pauseButton.classList.toggle('on', paused);
  }
  const until = view.pause.until ? new Date(view.pause.until) : null;
  const at = until ? until.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
  pauseButton.title = paused ? `Resume: paused${at ? ` until ${at}` : ''}; held steps go on` : PAUSE_TITLE;
  clearTimeout(pauseTimer);
  pauseTimer = paused && until ? setTimeout(renderComposer, Math.max(until.getTime() - Date.now(), 0) + 50) : undefined;
}

/**
 * Update the composer: placeholder, enabled state, buttons, the footer controls, the image
 * thumbnails and the delivery hint. A new placeholder changes the height of an empty field,
 * because `growInput` measures the placeholder.
 *
 * @returns Nothing.
 */
function renderComposer(): void {
  const attached = isAttached(view);
  const target = messageTarget(view, ui.tab);
  const phase = sessionPhase(view.session.state);
  const busy = attached && (phase === 'busy' || phase === 'waiting');
  const blocked = !ui.side && target.to === null;
  input.disabled = !attached || blocked;
  const placeholder = !attached
    ? 'No session is attached.'
    : ui.side
      ? 'Ask a side question…'
      : target.to === null
        ? target.reason
        : `Message ${target.label}…`;
  // The reason may name a subagent (text from Claude).
  if (input.placeholder !== shown(placeholder)) {
    input.placeholder = shown(placeholder);
    if (input.value === '') growInput();
  }
  composer.className = `composer${ui.side ? ' side-mode' : ''}${input.disabled ? ' disabled' : ''}`;
  const hasContent = input.value.trim() !== '' || attachments.length > 0;
  sendButton.disabled = input.disabled || !hasContent;
  sendButton.title = ui.side ? 'Ask (Enter)' : busy ? 'Send for the next turn (Enter); Ctrl+Enter sends into the running turn' : 'Send (Enter)';
  interruptButton.hidden = !busy;
  renderPauseButton(attached);
  const imagesAllowed = attached && !ui.side && target.to === MAIN;
  attachButton.disabled = !imagesAllowed;
  sideButton.disabled = !attached;
  sideButton.setAttribute('aria-pressed', String(ui.side));
  sideButton.classList.toggle('on', ui.side);
  const waiting = view.side.filter((s) => s.answer === undefined && s.error === undefined).length;
  sideButton.classList.toggle('has-waiting', waiting > 0);
  renderStatusbar(attached);

  setSection(
    footerSlot,
    JSON.stringify([view.session.model, view.session.effort, view.conversation.own, view.session.reportVerbosity, view.usage, attached, busy]),
    buildFooterControls,
  );
  if (openPopupId() === 'usage') refreshPopup('usage', buildUsagePopover());

  setSection(thumbsSlot, attachments.map((a) => a.data.length).join(','), () =>
    attachments.map((a, i) => {
      const box = el('span', 'thumb-box');
      const img = el('img', 'thumb', undefined, { alt: `Attached image ${i + 1}` });
      img.src = `data:${a.mediaType};base64,${a.data}`;
      box.append(img, iconButton('close', `Remove image ${i + 1}`, 'removeImage', { class: 'thumb-remove', 'data-index': String(i) }));
      return box;
    }),
  );

  const hint = noticeText
    ? noticeText
    : !attached
      ? ''
      : pausedNow()
        ? 'Paused: approved edits, commands and subagent starts wait · ▶ resumes'
        : ui.side
        ? 'Enter asks the side question · it does not become part of the conversation'
        : blocked
          ? ''
          : busy
            ? 'Enter: for the next turn · Ctrl+Enter: into the running turn · Shift+Enter: new line'
            : 'Enter: send · Shift+Enter: new line · /: commands';
  if (hintEl.textContent !== shown(hint)) hintEl.textContent = shown(hint);
  hintEl.className = `hint${noticeText ? ' notice' : ''}`;
}

/**
 * Fit the height of the composer's text field to its content, up to a limit of 40 % of the
 * view's height (the limit is never below 80 px).
 *
 * @returns Nothing. Side effects: sets the field's height through the CSSOM; measures an empty
 *   field with its placeholder.
 */
function growInput(): void {
  input.style.height = 'auto';
  const max = Math.max(80, Math.round(window.innerHeight * 0.4));
  // An empty field is measured with its placeholder, which may be a sentence that wraps (why
  // this tab takes no message); `scrollHeight` alone ignores the placeholder.
  const empty = input.value === '';
  if (empty) input.value = input.placeholder;
  const height = input.scrollHeight;
  if (empty) input.value = '';
  input.style.height = `${Math.min(height + 2, max)}px`;
}

/**
 * Replace the composer text (programmatically) and update everything that depends on it.
 *
 * @param text The new text.
 * @returns Nothing.
 */
function setInput(text: string): void {
  input.value = text;
  storeDraft();
  growInput();
  updateCompletions();
  renderComposer();
}

/**
 * Return the key under which the composer text is kept: the attached session's id.
 *
 * @returns The attached session's id; else the id of the session in view; else "_".
 */
function currentDraftKey(): string {
  return view.sessions.attachedId ?? view.session.sessionId ?? '_';
}

/**
 * Remember the composer text for the current session and schedule a save.
 *
 * @returns Nothing. Side effect: updates `ui.drafts` (at most `MAX_DRAFTS` non-empty entries).
 */
function storeDraft(): void {
  if (input.value) ui.drafts[draftKey] = input.value;
  else delete ui.drafts[draftKey];
  const keys = Object.keys(ui.drafts);
  for (const key of keys.slice(0, Math.max(0, keys.length - MAX_DRAFTS))) delete ui.drafts[key];
  persist();
}

/**
 * After the state changed: if the draft key changed, keep the text written for the previous key,
 * show the draft of the new key and drop the images attached to the previous key's message.
 * The key changes when another session is attached and also when the session in view changes
 * while none is attached (see `currentDraftKey`).
 *
 * @returns Nothing.
 */
function syncDraft(): void {
  const key = currentDraftKey();
  if (key === draftKey) return;
  storeDraft();
  draftKey = key;
  attachments = [];
  input.value = Object.hasOwn(ui.drafts, key) ? ui.drafts[key] : '';
  growInput();
  updateCompletions();
}

/**
 * Send what the composer holds.
 *
 *     side mode             -> sideAsk {question}
 *     text starts with "/"  -> resolveSlash(): a message to the host, a part of the view, an
 *                              error below the composer, or chat text for Claude Code
 *     otherwise             -> send {text, delivery, to: the tab's agent, images}
 *
 * @param delivery "queued" (Enter: for the next turn) or "inject" (Ctrl/Cmd+Enter: into the
 *   running turn).
 * @returns Nothing. Empty input is ignored; the composer is cleared after a send.
 */
function sendInput(delivery: 'queued' | 'inject'): void {
  const text = input.value.trim();
  if (!isAttached(view) && !text.startsWith('/')) return;
  if (ui.side) {
    if (!text) return;
    vscode.postMessage({ type: 'sideAsk', question: text });
    setInput('');
    return;
  }
  if (text.startsWith('/') && attachments.length === 0) {
    const result = resolveSlash(text, view.sessions.attachedId);
    if (result.kind === 'error') {
      showNotice(result.text);
      return;
    }
    if (result.kind === 'message') {
      vscode.postMessage(result.message);
      setInput('');
      if (result.message.type === 'sideAsk' && !ui.side) openUi('side'); // the answer shows there
      return;
    }
    if (result.kind === 'ui') {
      setInput('');
      openUi(result.action);
      return;
    }
  }
  const target = messageTarget(view, ui.tab);
  if (target.to === null) {
    showNotice(target.reason);
    return;
  }
  if (!text && attachments.length === 0) return;
  if (!isAttached(view)) {
    showNotice('No session is attached.');
    return;
  }
  vscode.postMessage({ type: 'send', text, delivery, to: target.to, images: target.to === MAIN ? attachments : [] });
  attachments = [];
  stick = true;
  setInput('');
}

/**
 * Open the part of the view a slash command asks for: a menu, a select, or the side
 * questions. "side" switches the composer to side mode, as the side-question button does.
 *
 * @param action The part.
 * @returns Nothing.
 */
function openUi(action: SlashUiAction): void {
  if (action === 'sessions') toggleSessionMenu();
  else if (action === 'honesty') toggleHonestyMenu();
  else if (action === 'side') {
    ui.side = true;
    updateCompletions();
    render();
    input.focus();
  } else {
    const select = document.querySelector<HTMLSelectElement>(`select[data-select="${action}"]`);
    select?.focus();
    try {
      select?.showPicker();
    } catch {
      // Not allowed without a user gesture, or not supported: the focused select is enough.
    }
  }
}

// ------------------------------------------------------------------ slash completion

let completionRows: Completion[] = [];
let completionIndex = 0;
/** The composer text for which the list was dismissed with Escape. */
let completionDismissedFor: string | undefined;
const commandTable = allCommands();

/**
 * Recompute and redraw the completion list for the composer text.
 *
 * @returns Nothing.
 */
function updateCompletions(): void {
  const text = input.value;
  if (completionDismissedFor !== undefined && completionDismissedFor !== text) completionDismissedFor = undefined;
  completionRows = ui.side || completionDismissedFor === text ? [] : completions(text, commandTable);
  // Nothing to complete once the text is exactly the only row's text.
  if (completionRows.length === 1 && completionRows[0].insert === text && completionRows[0].kind === 'value') completionRows = [];
  completionIndex = Math.min(completionIndex, Math.max(0, completionRows.length - 1));
  drawCompletions();
}

/**
 * Draw the completion list (`role="listbox"`); the composer's `aria-activedescendant` names
 * the highlighted row.
 *
 * @returns Nothing.
 */
function drawCompletions(): void {
  completionBox.hidden = completionRows.length === 0;
  input.setAttribute('aria-expanded', String(completionRows.length > 0));
  if (completionRows.length === 0) {
    completionBox.replaceChildren();
    input.removeAttribute('aria-activedescendant');
    return;
  }
  completionBox.replaceChildren(
    ...completionRows.map((row, i) => {
      const option = el('div', `completion${i === completionIndex ? ' active' : ''}`, undefined, {
        role: 'option',
        id: `completion-${i}`,
        'aria-selected': String(i === completionIndex),
        'data-action': 'completion',
        'data-index': String(i),
      });
      option.append(el('span', 'completion-label', row.label), el('span', 'completion-description', row.description));
      if (row.kind !== 'value') option.append(el('span', 'chip', row.kind === 'calu' ? 'calu' : 'Claude Code'));
      return option;
    }),
  );
  input.setAttribute('aria-activedescendant', `completion-${completionIndex}`);
  reveal(completionBox, completionBox.children[completionIndex]);
}

/**
 * Accept a row of the completion list.
 *
 * @param index The row.
 * @param submit True for Enter and a click: a row that needs nothing more is sent at once.
 *   False for Tab: the text is only completed.
 * @returns Nothing.
 */
function acceptCompletion(index: number, submit: boolean): void {
  const row = completionRows[index];
  if (!row) return;
  setInput(row.insert);
  input.focus();
  if (submit && row.submit) sendInput('queued');
}

/**
 * Keyboard shortcuts of the composer: with the completion list open, the arrow keys move in it,
 * Enter and Tab accept, Escape closes it. Otherwise Enter sends for the next turn,
 * Ctrl/Cmd+Enter into the running turn, Shift+Enter inserts a line break. Ignored during IME
 * composition.
 *
 * @param event The keydown event.
 * @returns Nothing.
 */
function onInputKeydown(event: KeyboardEvent): void {
  if (event.isComposing || event.keyCode === 229) return;
  if (completionRows.length > 0) {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const n = completionRows.length;
      completionIndex = (completionIndex + (event.key === 'ArrowDown' ? 1 : n - 1)) % n;
      drawCompletions();
      return;
    }
    if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey && !event.ctrlKey && !event.metaKey)) {
      event.preventDefault();
      acceptCompletion(completionIndex, event.key === 'Enter');
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      completionDismissedFor = input.value;
      updateCompletions();
      return;
    }
  }
  if (event.key !== 'Enter' || event.shiftKey) return;
  event.preventDefault();
  sendInput(event.ctrlKey || event.metaKey ? 'inject' : 'queued');
}

// ------------------------------------------------------------------ images

/**
 * Attach image files to the message being written, after `checkImage` accepted each.
 *
 * @param files Files from a paste, a drop or the file dialog; other files are refused with a
 *   message below the composer.
 * @returns Nothing. The thumbnails appear when the files are read.
 */
function addImages(files: readonly File[]): void {
  const toMain = !ui.side && messageTarget(view, ui.tab).to === MAIN;
  let pending = attachments.length;
  for (const file of files) {
    const problem = checkImage(file.type, file.size, pending, toMain);
    if (problem) {
      showNotice(problem);
      continue;
    }
    pending++;
    const reader = new FileReader();
    reader.onload = () => {
      const image = typeof reader.result === 'string' ? parseImageDataUrl(reader.result) : undefined;
      if (!image) {
        showNotice('The image could not be read.');
        return;
      }
      if (checkImage(image.mediaType, 0, attachments.length, true)) return;
      attachments = [...attachments, image];
      renderComposer();
    };
    reader.onerror = () => showNotice('The image could not be read.');
    reader.readAsDataURL(file);
  }
}

/**
 * Pick the image files of a paste or drop.
 *
 * @param data The event's `clipboardData` or `dataTransfer`.
 * @returns Its files whose type starts with "image/".
 */
function imageFiles(data: DataTransfer | null): File[] {
  return data ? [...data.files].filter((f) => f.type.startsWith('image/')) : [];
}

// ------------------------------------------------------------------ rendering

/**
 * Tell whether this chat is shown: always, except in a frame of the shell that shows another
 * folder's chat (`VsCodeApi.isShown`).
 *
 * @returns True if a render now would be seen.
 */
function frameShown(): boolean {
  return vscode.isShown?.() ?? true;
}

/**
 * Schedule a render for the next animation frame (several events -> one render). While the
 * frame is not shown, the render is only noted (`renderSkipped`). The handler registered with
 * `vscode.onShown` schedules it when the frame is shown again, and a `reportState` request
 * renders at once. The frames of the shell share one thread, so a hidden chat must not cost
 * time.
 *
 * @returns Nothing.
 */
function scheduleRender(): void {
  if (renderQueued) return;
  if (!frameShown()) {
    renderSkipped = true;
    return;
  }
  renderQueued = true;
  requestAnimationFrame(render);
}

/** True if a render was skipped while the frame was not shown. */
let renderSkipped = false;

/**
 * Re-render all dynamic parts and schedule saving the view-only state.
 *
 * @returns Nothing. Side effect: while the honesty graph is open, it may ask the host for the
 *   graph (`HonestyGraphView.update`); while it is closed it asks and draws nothing.
 */
function render(): void {
  renderQueued = false;
  ctx.view = view;
  ctx.settings = settings;
  ctx.attached = isAttached(view);
  ctx.ended = transcriptEnded(view);
  renderTabs();
  renderHeader();
  const setupOnly = renderSetup();
  // The setup area (no session, no server) comes before the graph: it says what to do first.
  const graphShown = ui.graph && !setupOnly;
  renderList(setupOnly || graphShown);
  graphSlot.hidden = !graphShown;
  // Counted only while the graph is shown: a finished tool call asks for the graph again.
  const steps = graphShown ? Object.values(view.tools).filter((tool) => tool.result !== undefined).length : 0;
  graph.update({ visible: graphShown, attached: ctx.attached, sessionId: view.sessions.attachedId, honesty: view.honesty, steps });
  setSection(stripSlot, JSON.stringify([otherOpenEscalations(view, ui.tab), ctx.held().byAgent, view.heldReasons]), buildStrip);
  setSection(sideSlot, JSON.stringify([ui.side, view.side]), buildSide);
  setSection(queueSlot, JSON.stringify(view.queue), buildQueue);
  renderComposer();
  updateActivity();
  // Once more after the dock was updated: its height changes the list's height.
  if (stick) list.scrollTop = list.scrollHeight;
  announceEscalations();
  focusOpenCard();
  persist();
}

/** Milliseconds between a change and the `setState` call that saves it. */
const PERSIST_DELAY_MS = 500;
let persistTimer: ReturnType<typeof setTimeout> | undefined;

/**
 * Schedule saving the view-only state with `vscode.setState` (survives hiding the view and
 * reloads). Calls within `PERSIST_DELAY_MS` are merged into one save.
 *
 * @returns Nothing.
 */
function persist(): void {
  if (persistTimer !== undefined) return;
  persistTimer = setTimeout(persistNow, PERSIST_DELAY_MS);
}

/**
 * Save the view-only state immediately (cancels a scheduled save).
 *
 * @returns Nothing.
 */
function persistNow(): void {
  if (persistTimer !== undefined) clearTimeout(persistTimer);
  persistTimer = undefined;
  vscode.setState({ ui });
}

// ------------------------------------------------------------------ escalation chime

let audio: AudioContext | undefined;
/** Outcome of each chime request ("played" / "blocked" / "error"), for tests and diagnostics. */
const bellLog: string[] = [];

/**
 * Create the audio context (once) and resume it; called on the first click or key press, so
 * that later chimes are allowed by the browser's autoplay rules.
 *
 * @returns Nothing.
 */
function unlockAudio(): void {
  try {
    audio ??= new AudioContext();
    if (audio.state === 'suspended') void audio.resume();
  } catch {
    // no audio in this environment
  }
}

/**
 * Play the escalation chime: two short sine tones (880 Hz, then 1320 Hz), quiet, about 0.4 s.
 * Generated with Web Audio, so no sound file and no extra content-security rule are needed.
 *
 * @returns Nothing. Side effects: appends the outcome to `bellLog`; when the audio context is not
 *   running, it asks the browser to resume it and plays nothing.
 */
function playBell(): void {
  try {
    audio ??= new AudioContext();
    const ac = audio;
    if (ac.state !== 'running') {
      // Not unlocked by a click or key press yet: skip this chime instead of playing it late.
      bellLog.push('blocked');
      void ac.resume().catch(() => undefined);
      return;
    }
    const start = ac.currentTime + 0.01;
    for (const [i, freq] of [880, 1320].entries()) {
      const osc = ac.createOscillator();
      const gain = ac.createGain();
      const t = start + i * 0.17;
      osc.type = 'sine';
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.exponentialRampToValueAtTime(0.18, t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.22);
      osc.connect(gain).connect(ac.destination);
      osc.start(t);
      osc.stop(t + 0.24);
    }
    bellLog.push('played');
  } catch {
    bellLog.push('error');
  }
}

// ------------------------------------------------------------------ context menu of tool rows

/**
 * Open the context menu of a tool row: information rows and actions (see `menuFor`).
 *
 * @param toolUseId The tool call.
 * @param place The button that opened it, or the pointer position.
 * @returns Nothing. Does nothing for tools without a menu.
 */
function openToolMenu(toolUseId: string, place: { anchor: Element } | { x: number; y: number }): void {
  const tool = own(view.tools, toolUseId);
  const menu = tool && menuFor(tool);
  if (!tool || !menu) return;
  const box = el('div', 'menu tool-menu', undefined, { role: 'menu', 'aria-label': `Actions for ${tool.name}` });
  const info = el('dl', 'menu-info');
  for (const [label, value] of menu.info) info.append(el('dt', '', label), el('dd', '', value));
  box.append(info);
  box.append(
    actionButton(ctx.openTools.has(toolUseId) ? 'Hide details' : 'Show details (decision, input, result)', 'toggleTool', {
      class: 'menu-item',
      role: 'menuitem',
      'data-id': toolUseId,
    }),
  );
  for (const action of menu.actions) {
    box.append(actionButton(action.label, 'menuAction', { class: 'menu-item', role: 'menuitem', 'data-id': toolUseId, 'data-menu-action': action.id }));
  }
  if (tool.check?.checkerRoute) {
    box.append(actionButton("Open this checker's instructions", 'editChecker', { class: 'menu-item', role: 'menuitem', 'data-route': tool.check.checkerRoute }));
  }
  openPopup('tool', box, place);
}

// ------------------------------------------------------------------ event handlers

/**
 * Toggle an entry of a set.
 *
 * @param set The set (modified).
 * @param key The entry.
 * @returns Nothing.
 */
function toggle(set: Set<string>, key: string): void {
  if (set.has(key)) set.delete(key);
  else set.add(key);
}

/**
 * Do what a click on a tool row means (`rowClick`): open the diff, the file or the subagent's
 * tab, or expand the row in place.
 *
 * @param toolUseId The tool call.
 * @returns Nothing.
 */
function onRowClick(toolUseId: string): void {
  const tool = own(view.tools, toolUseId);
  if (!tool) return;
  const click = rowClick(tool);
  if (click.kind === 'openDiff') vscode.postMessage({ type: 'openDiff', toolUseId });
  else if (click.kind === 'openFile') vscode.postMessage({ type: 'itemAction', toolUseId, action: click.action });
  else if (click.kind === 'openTab' && view.agents.some((a) => a.agent_id === click.tab)) switchTab(click.tab);
  else {
    toggle(ctx.openTools, toolUseId);
    render();
  }
}

/**
 * Send the decision or the answer of an escalation card and disable the card's buttons until
 * the host's state arrives. A decision carries the card's temporary rule (`rule`) only if the
 * user ticked "Create this temporary rule" and its field is not empty (`ruleToSend`); the chat
 * host (`ChatHost.handle`, case "decide") adds the rule first.
 *
 * @param key The escalation's key.
 * @param decision "allow" or "deny"; with `answer` true the answer text is built from the
 *   chosen options and sent instead.
 * @param answer True for "Send answer" on a question card.
 * @param card The card element.
 * @returns Nothing. Without a chosen option or text an answer is not sent.
 */
function decide(key: string, decision: 'allow' | 'deny', answer: boolean, card: Element | null): void {
  const esc = own(view.escalations, key);
  if (!esc || esc.status !== 'open') return;
  const draft = draftOf(ctx, esc);
  const note = draft.note.trim();
  if (answer) {
    const text = formatAnswer(esc.questions, draft.choices);
    if (!text) {
      showNotice('Choose an option or write an answer first.');
      return;
    }
    vscode.postMessage({ type: 'decide', escalationId: key, decision: 'allow', answer: text });
  } else {
    // A temporary rule goes with the decision only if the user ticked "Create this temporary
    // rule" and its field is not empty (design §5).
    const rule = ruleToSend(draft);
    vscode.postMessage({ type: 'decide', escalationId: key, decision, ...(note ? { note } : {}), ...(rule ? { rule } : {}) });
  }
  card?.querySelectorAll('button').forEach((b) => (b.disabled = true));
}

/**
 * Choose or unchoose an option of a question (single choice: at most one stays chosen).
 *
 * @param button The option button (`data-key`, `data-q`, `data-label`, `data-multi`).
 * @returns Nothing. Side effects: updates the card's draft and the `aria-checked` states.
 */
function chooseOption(button: HTMLElement): void {
  const esc = own(view.escalations, button.dataset.key ?? '');
  const q = Number(button.dataset.q);
  const label = button.dataset.label ?? '';
  if (!esc || !esc.questions[q]) return;
  const choice = draftOf(ctx, esc).choices[q];
  const had = choice.labels.includes(label);
  if (button.dataset.multi === 'true') choice.labels = had ? choice.labels.filter((l) => l !== label) : [...choice.labels, label];
  else choice.labels = had ? [] : [label];
  for (const sibling of button.parentElement?.querySelectorAll<HTMLElement>('.option') ?? []) {
    sibling.setAttribute('aria-checked', String(choice.labels.includes(sibling.dataset.label ?? '')));
  }
}

/**
 * Handle clicks for the whole page (delegated `data-action` handler). Links without an action
 * (rendered Markdown) never navigate; they are sent to the host.
 *
 * @param event The click event.
 * @returns Nothing.
 */
function onClick(event: MouseEvent): void {
  const target = event.target as HTMLElement;
  const actionEl = target.closest<HTMLElement>('[data-action]');
  if (!actionEl) {
    const anchor = target.closest('a');
    if (anchor) {
      event.preventDefault();
      const message = linkMessage(anchor.getAttribute('href'));
      if (message) vscode.postMessage(message);
    }
    return;
  }
  event.preventDefault();
  if (actionEl instanceof HTMLButtonElement && actionEl.disabled) return;
  const data = actionEl.dataset;
  const inPopup = actionEl.closest('.popup') !== null;
  switch (data.action) {
    case 'post':
      // `data-ask` (the honesty menu's trust entries) asks the host to ask for a commit or a file.
      vscode.postMessage({ type: data.type, ...(data.ask ? { ask: data.ask } : {}) } as WebviewMessage);
      if (inPopup && data.type !== 'refreshUsage' && data.type !== 'usagePanel') closePopup();
      return;
    case 'postJson':
      vscode.postMessage(JSON.parse(data.message ?? '{}') as WebviewMessage);
      return;
    case 'togglePause':
      vscode.postMessage({ type: 'setPause', paused: !pausedNow() });
      return;
    case 'toggleStatusbar':
      vscode.postMessage({ type: 'setStatusbar', command: toggleCommand(view.statusbar) });
      return;
    case 'sessionMenu':
      toggleSessionMenu();
      return;
    case 'switchSession':
      closePopup();
      if (data.id && data.id !== view.sessions.attachedId) vscode.postMessage({ type: 'switchSession', sessionId: data.id });
      return;
    case 'sessionAction': {
      closePopup();
      const message = sessionActionMessage(data.id as SessionMenuAction, view.sessions.attachedId);
      if (message) vscode.postMessage(message);
      return;
    }
    case 'honestyMenu':
      toggleHonestyMenu();
      return;
    case 'honestyMode':
      closePopup();
      vscode.postMessage({ type: 'setHonestyMode', mode: data.id as HonestyMode });
      return;
    case 'honestyJudging':
      closePopup();
      vscode.postMessage({ type: 'setHonestyJudging', judging: data.id as HonestyJudging });
      return;
    case 'checkHumanEdits':
      vscode.postMessage({ type: 'setCheckHumanEdits', value: actionEl.getAttribute('aria-checked') !== 'true' });
      return;
    case 'honestyClear':
      vscode.postMessage({ type: 'honestyClear', markId: Number(data.id) });
      return;
    case 'honestyFix': {
      // The marks as the view holds them now; the message waits in the queue while Claude works.
      const text = fixMarksMessage(view.honesty?.marks ?? []);
      closePopup();
      if (text && isAttached(view)) {
        vscode.postMessage({ type: 'send', text, delivery: 'queued', to: MAIN, images: [] });
        stick = true;
      }
      return;
    }
    case 'honestyGraph':
      showGraph(!ui.graph);
      return;
    case 'graphMenu':
      // An entry of a node's menu in the honesty graph.
      closePopup();
      graph.menuAction(data.op ?? '', data.id ?? '');
      return;
    case 'usage':
      if (openPopupId() === 'usage') closePopup();
      else {
        openPopup('usage', buildUsagePopover(), { anchor: actionEl });
        vscode.postMessage({ type: 'usagePanel' });
      }
      return;
    case 'tab':
      if (inPopup) closePopup();
      switchTab(data.tab ?? MAIN);
      return;
    case 'foldedTabs':
      if (openPopupId() === 'foldedTabs') closePopup();
      else openPopup('foldedTabs', buildFoldedMenu(), { anchor: actionEl });
      return;
    case 'closeTab':
      // In the menu, the focus moves to the entry beside the button, so the rebuilt menu keeps it.
      if (inPopup) (actionEl.previousElementSibling as HTMLElement | null)?.focus();
      closeTab([data.tab ?? '']);
      return;
    case 'closeAllFinished':
      closePopup();
      closeTab(closableKeys(barTabs().all));
      return;
    case 'closedTabs':
      if (openPopupId() === 'closedTabs') closePopup();
      else openPopup('closedTabs', buildClosedMenu(), { anchor: actionEl });
      return;
    case 'reopenTab':
      closePopup();
      if (data.tab) switchTab(data.tab);
      return;
    case 'reopenAll':
      closePopup();
      reopenTab(closedNow());
      render();
      return;
    case 'jump':
      stick = true;
      list.scrollTop = list.scrollHeight;
      jumpButton.hidden = true;
      return;
    case 'jumpEsc':
      focusNewCard = true;
      if (data.tab) switchTab(data.tab);
      requestAnimationFrame(() => reveal(list, list.querySelector(`[data-esc="${CSS.escape(data.key ?? '')}"]`), 'center'));
      render();
      return;
    case 'expand':
      if (data.id) toggle(ctx.expanded, data.id);
      render();
      return;
    case 'rowClick':
      if (data.id) onRowClick(data.id);
      return;
    case 'toggleTool':
      if (inPopup) closePopup();
      if (data.id) toggle(ctx.openTools, data.id);
      render();
      return;
    case 'toolMenu':
      if (data.id) openToolMenu(data.id, { anchor: actionEl });
      return;
    case 'fileClick': {
      const tool = own(view.tools, data.id ?? '');
      const file = tool && fileClick(tool);
      if (tool && file) vscode.postMessage({ type: 'itemAction', toolUseId: tool.toolUseId, action: file.action });
      return;
    }
    case 'menuAction':
      closePopup();
      if (data.id && data.menuAction) vscode.postMessage({ type: 'itemAction', toolUseId: data.id, action: data.menuAction as ItemActionId });
      return;
    case 'openDiff':
      if (inPopup) closePopup();
      if (data.id) vscode.postMessage({ type: 'openDiff', toolUseId: data.id });
      return;
    case 'openToolFile':
      if (data.id && data.index) vscode.postMessage({ type: 'openToolFile', toolUseId: data.id, index: Number(data.index) });
      return;
    case 'openFile':
      if (data.path) vscode.postMessage({ type: 'openFile', path: data.path, ...(data.line ? { line: Number(data.line) } : {}) });
      return;
    case 'editChecker':
      if (inPopup) closePopup();
      vscode.postMessage(data.route ? { type: 'editChecker', route: data.route } : { type: 'editChecker' });
      return;
    case 'copyCode': {
      const pre = actionEl.parentElement?.querySelector('pre');
      void copyText(pre?.textContent ?? '').then((ok) => {
        actionEl.classList.toggle('copied', ok);
        actionEl.title = ok ? 'Copied' : 'Copying failed';
        setTimeout(() => {
          actionEl.classList.remove('copied');
          actionEl.title = 'Copy';
        }, 1500);
      });
      return;
    }
    case 'decide':
      if (data.key && (data.decision === 'allow' || data.decision === 'deny')) decide(data.key, data.decision, false, actionEl.closest('.esc'));
      return;
    case 'answer':
      if (data.key) decide(data.key, 'allow', true, actionEl.closest('.esc'));
      return;
    case 'why':
      if (data.key) vscode.postMessage({ type: 'why', escalationId: data.key });
      return;
    case 'sendQueuedNow':
    case 'retractQueued':
      if (data.id) {
        (actionEl as HTMLButtonElement).disabled = true; // one click is enough; the queue update re-renders
        vscode.postMessage({ type: data.action === 'sendQueuedNow' ? 'sendQueuedNow' : 'retractQueued', id: data.id });
      }
      return;
    case 'escOption':
      chooseOption(actionEl);
      return;
    case 'rewind':
    case 'forkHere':
      vscode.postMessage({
        type: data.action === 'rewind' ? 'rewindBefore' : 'forkBefore',
        turn: Math.max(1, Number(data.turn) || 1),
        ...(data.uuid ? { uuid: data.uuid } : {}),
      });
      return;
    case 'send':
      sendInput('queued');
      input.focus();
      return;
    case 'attach':
      fileInput.click();
      return;
    case 'removeImage':
      attachments = attachments.filter((_, i) => i !== Number(data.index));
      renderComposer();
      input.focus();
      return;
    case 'toggleSide':
      ui.side = !ui.side;
      updateCompletions();
      render();
      input.focus();
      return;
    case 'completion':
      acceptCompletion(Number(data.index), true);
      return;
    case 'dismissHint':
      if (data.id && !ui.dismissed.includes(data.id)) ui.dismissed = [...ui.dismissed, data.id].slice(-20);
      render();
      return;
    case 'zoomImage': {
      const img = actionEl.querySelector('img');
      if (img) openLightbox(img.src, actionEl);
      return;
    }
    case 'closeLightbox':
      closeLightbox();
      return;
  }
}

// ------------------------------------------------------------------ image lightbox

/** The open lightbox and the element that gets the focus back when it closes. */
let lightbox: { box: HTMLElement; opener: HTMLElement } | undefined;

/**
 * Show an attached image large, over the whole view. A click anywhere or Escape closes it.
 *
 * @param src The image's `data:` URL (from a thumbnail of the transcript).
 * @param opener The thumbnail's button; it gets the keyboard focus back on close.
 * @returns Nothing. Side effect: appends the overlay to `#app` and moves the focus to its
 *   close button.
 */
function openLightbox(src: string, opener: HTMLElement): void {
  closeLightbox();
  if (!src.startsWith('data:image/')) return;
  const box = el('div', 'lightbox', undefined, { role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Attached image', 'data-action': 'closeLightbox' });
  const img = el('img', 'lightbox-image', undefined, { alt: 'Attached image, large' });
  img.src = src;
  const close = iconButton('close', 'Close (Escape)', 'closeLightbox', { class: 'lightbox-close' });
  box.append(img, close);
  document.getElementById('app')!.append(box);
  lightbox = { box, opener };
  close.focus();
}

/**
 * Close the lightbox, if one is open, and give the focus back to the thumbnail.
 *
 * @returns Nothing.
 */
function closeLightbox(): void {
  if (!lightbox) return;
  lightbox.box.remove();
  if (lightbox.opener.isConnected) lightbox.opener.focus();
  lightbox = undefined;
}

/**
 * Keyboard handling for the whole page: Escape closes the image lightbox; Enter or Space on a
 * focused row acts like a click; Shift+F10 or the ContextMenu key on a tool row opens its menu;
 * the arrow keys, Home and End move between tabs; Delete closes a closable tab or a closable
 * entry of the "N finished" menu.
 *
 * @param event The keydown event.
 * @returns Nothing.
 */
function onDocumentKeydown(event: KeyboardEvent): void {
  const target = event.target as HTMLElement;
  if (event.key === 'Escape' && lightbox) {
    event.preventDefault();
    closeLightbox();
    return;
  }
  if ((event.key === 'Enter' || event.key === ' ') && target.matches('[role="button"][data-action], [role="option"][data-action]')) {
    event.preventDefault();
    target.click();
    return;
  }
  if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
    const row = target.closest<HTMLElement>('[data-tool-id]');
    if (!row?.dataset.toolId) return;
    event.preventDefault();
    const rect = row.getBoundingClientRect();
    openToolMenu(row.dataset.toolId, { x: rect.left + 16, y: rect.top + 22 });
    return;
  }
  // Delete closes a closable tab of the bar, or a closable entry of the "N finished" menu
  // (requirement 90); the focus stays in the bar on the visible tab.
  if (event.key === 'Delete' && target.matches('[data-closable="true"][data-tab]')) {
    event.preventDefault();
    const inBar = tabsSlot.contains(target);
    closeTab([target.dataset.tab ?? '']);
    if (inBar) tabsSlot.querySelector<HTMLElement>('[aria-selected="true"]')?.focus();
    return;
  }
  if ((event.key === 'ArrowRight' || event.key === 'ArrowLeft' || event.key === 'Home' || event.key === 'End') && target.matches('[role="tab"]')) {
    const tabs = [...tabsSlot.querySelectorAll<HTMLElement>('[role="tab"]')];
    const index = tabs.indexOf(target);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length;
    event.preventDefault();
    switchTab(tabs[next].dataset.tab ?? MAIN);
    tabsSlot.querySelector<HTMLElement>('[aria-selected="true"]')?.focus();
  }
}

/**
 * Right-click on a tool row opens its context menu instead of the browser's.
 *
 * @param event The contextmenu event.
 * @returns Nothing.
 */
function onContextMenu(event: MouseEvent): void {
  const row = (event.target as HTMLElement).closest<HTMLElement>('[data-tool-id]');
  if (!row?.dataset.toolId) return;
  const tool = own(view.tools, row.dataset.toolId);
  if (!tool || !menuFor(tool)) return;
  event.preventDefault();
  openToolMenu(row.dataset.toolId, { x: event.clientX, y: event.clientY });
}

/**
 * Handle a change: a file picked in the image dialog is added as an image; a changed selector
 * (model, effort, reporting level, supervision level or permission mode) is sent to the host.
 * A permission mode selection sets the selector back to the mode the session reports at once;
 * the selector moves when the session confirms the change.
 *
 * @param event A `change` event anywhere in the document.
 * @returns Nothing.
 */
function onChange(event: Event): void {
  const target = event.target;
  if (target === fileInput) {
    addImages([...(fileInput.files ?? [])]);
    fileInput.value = '';
    return;
  }
  if (!(target instanceof HTMLSelectElement) || !target.dataset.select) return;
  const value = target.value;
  if (target.dataset.select === 'model' && value) vscode.postMessage({ type: 'setModel', model: value });
  else if (target.dataset.select === 'effort' && (CLAUDE_EFFORTS as readonly string[]).includes(value)) {
    vscode.postMessage({ type: 'setEffort', effort: value as ClaudeEffort });
  } else if (target.dataset.select === 'reporting' && (REPORT_VERBOSITIES as readonly string[]).includes(value)) {
    vscode.postMessage({ type: 'setReportVerbosity', level: value as ReportVerbosity });
  } else if (target.dataset.select === 'level' && value) vscode.postMessage({ type: 'setLevel', level: value as LevelId });
  else if (target.dataset.select === 'permission' && (PERMISSION_MODES as readonly string[]).includes(value)) {
    vscode.postMessage({ type: 'setPermissionMode', mode: value as PermissionModeId });
    // The selector shows the mode the session reports: it moves when `permission_mode.changed`
    // comes back, and stays on the reported mode when the switch is refused.
    target.value = view.permissionMode ?? '';
  }
}

/**
 * Handle typing and ticking: the composer (draft, height, completion list) and the fields of
 * escalation cards, including the box "Create this temporary rule" (their drafts).
 *
 * @param event An `input` event anywhere in the document.
 * @returns Nothing.
 */
function onInput(event: Event): void {
  const target = event.target;
  if (target === input) {
    storeDraft();
    growInput();
    completionIndex = 0;
    updateCompletions();
    renderComposer();
    return;
  }
  if (!(target instanceof HTMLInputElement) && !(target instanceof HTMLSelectElement)) return;
  const { escNote, escAnswer, escRule, escRuleOn, escRuleFor, escRuleScope } = target.dataset;
  const key = escNote ?? escAnswer ?? escRule ?? escRuleOn ?? escRuleFor ?? escRuleScope;
  const esc = key !== undefined ? own(view.escalations, key) : undefined;
  if (!esc) return;
  const draft = draftOf(ctx, esc);
  if (escNote !== undefined) draft.note = target.value;
  else if (escRule !== undefined) draft.rule = target.value;
  else if (escRuleOn !== undefined) draft.ruleOn = target instanceof HTMLInputElement && target.checked;
  else if (escRuleFor !== undefined) draft.ruleFor = target.value;
  else if (escRuleScope !== undefined) {
    draft.ruleScope = target.value === 'project' || target.value === 'global' ? target.value : 'session';
  }
  else if (draft.choices[Number(target.dataset.q)]) draft.choices[Number(target.dataset.q)].text = target.value;
}

/**
 * Align the view-only state with a state received in a "reset": tabs count as read, drafts of
 * cards that no longer exist are dropped, and a focus request with a lower number than the
 * handled one (the host restarted) is handled again.
 *
 * @returns Nothing.
 */
function syncUiWithState(): void {
  const hostSeq = view.focus?.seq ?? 0;
  if (hostSeq < ui.focusSeq) ui.focusSeq = hostSeq;
  seen = newestItemIds(view.items);
  for (const key of Object.keys(ctx.escDrafts)) {
    if (own(view.escalations, key)?.status !== 'open') delete ctx.escDrafts[key];
  }
  for (const id of [...ctx.openTools]) if (!own(view.tools, id)) ctx.openTools.delete(id);
  announced = new Set(Object.values(view.escalations).filter((e) => e.status === 'open').map((e) => e.key));
}

/**
 * Switch to the tab named by a new focus request of the state (an escalation arrived there).
 * Each request (`view.focus.seq`) is handled once, so the user can switch tabs afterwards.
 *
 * @returns Nothing. Side effect: may change `ui.tab`, `ui.focusSeq`, `focusNewCard`, and
 *   `ui.graph` with `stick` (an open honesty graph closes; the next render shows the chat).
 */
function applyFocus(): void {
  const focus = view.focus;
  if (!focus || focus.seq <= ui.focusSeq) return;
  ui.focusSeq = focus.seq;
  ui.tab = focus.tab;
  // The card that asks for the user is in the transcript: the honesty graph must not cover it.
  if (ui.graph) {
    ui.graph = false;
    stick = chatScroll === 'bottom';
  }
  focusNewCard = true;
}

/**
 * Handle a message from the extension host: `reset` and `event` change the view state, `settings`
 * changes the settings, `bell` plays the chime when the setting allows it (and plays nothing while
 * the audio context is not running), `restoreInput` and `retracted` put text into the
 * composer, `honestyGraph` goes to the graph, and `reportState` (used by tests) renders a pending
 * update and then sends the view state, the UI state, the bell log, the composer text and up to
 * 20000 characters of the transcript back to the host.
 *
 * @param message The message (the host is trusted; the state inside is data from calu).
 * @returns Nothing.
 */
function onHostMessage(message: HostMessage): void {
  switch (message.type) {
    case 'reset': {
      const wasAttached = isAttached(view);
      // The duration of the last turn belongs to the session shown before.
      if (view.session.sessionId !== message.state.session.sessionId) activityLastMs = undefined;
      view = message.state;
      itemCache.clear();
      headCache = undefined;
      scrollPos.clear();
      stick = true;
      syncUiWithState();
      applyFocus();
      syncDraft();
      scheduleRender();
      if (!wasAttached && isAttached(view) && document.hasFocus() && !focusNewCard) requestAnimationFrame(() => input.focus());
      return;
    }
    case 'event':
      view = applyEvent(view, message.event);
      applyFocus();
      syncDraft();
      scheduleRender();
      return;
    case 'settings':
      settings = { showThinking: message.settings.showThinking !== false, escalationSound: message.settings.escalationSound !== false };
      scheduleRender();
      return;
    case 'bell':
      if (settings.escalationSound) playBell();
      return;
    case 'restoreInput':
      setInput(input.value.trim() ? `${message.text}\n${input.value}` : message.text);
      return;
    case 'retracted':
      // Into an empty field only: what the user typed since is neither replaced nor mixed.
      if (!input.value.trim()) setInput(message.text);
      return;
    case 'honestyGraph':
      graph.receive(message);
      return;
    case 'reportState': {
      if (renderQueued || renderSkipped) {
        renderSkipped = false;
        render();
      }
      vscode.postMessage({
        type: 'stateReport',
        requestId: message.requestId,
        state: {
          view,
          ui,
          bell: bellLog,
          dom: {
            tab: ui.tab,
            itemCount: list.querySelectorAll(':scope > .item').length,
            openEscalations: openEscalationCount(view),
            input: input.value,
            text: list.innerText.slice(0, 20000),
          },
        },
      });
      return;
    }
  }
}

// Start of the page: build the skeleton, register the listeners, restore the composer draft,
// render the state so far and tell the host that the page is ready (`ready`).
buildSkeleton();
draftKey = currentDraftKey();
input.value = Object.hasOwn(ui.drafts, draftKey) ? ui.drafts[draftKey] : '';
document.addEventListener('click', onClick);
document.addEventListener('auxclick', (event) => {
  // A middle click on a link must not navigate either.
  if ((event.target as HTMLElement).closest('a')) event.preventDefault();
  // A middle click on a closable tab closes it (requirement 90).
  const tab = (event.target as HTMLElement).closest<HTMLElement>('[role="tab"][data-closable="true"]');
  if (tab && event.button === 1) {
    event.preventDefault();
    closeTab([tab.dataset.tab ?? '']);
  }
});
// The middle button on a closable tab must not start the browser's scrolling mode.
document.addEventListener('mousedown', (event) => {
  if (event.button === 1 && (event.target as HTMLElement).closest('[role="tab"][data-closable="true"]')) event.preventDefault();
});
document.addEventListener('contextmenu', onContextMenu);
document.addEventListener('pointerdown', (event) => closePopupIfOutside(event.target), { capture: true });
// Browsers start audio only after a user gesture; unlock it at the first one in the chat.
document.addEventListener('pointerdown', unlockAudio, { capture: true });
document.addEventListener('keydown', unlockAudio, { capture: true });
document.addEventListener('keydown', onDocumentKeydown);
document.addEventListener('change', onChange);
document.addEventListener('input', onInput);
input.addEventListener('keydown', onInputKeydown);
input.addEventListener('paste', (event) => {
  const files = imageFiles(event.clipboardData);
  if (files.length === 0) return;
  event.preventDefault();
  addImages(files);
});
composer.addEventListener('dragover', (event) => {
  event.preventDefault();
  composer.classList.add('dragging');
});
composer.addEventListener('dragleave', () => composer.classList.remove('dragging'));
composer.addEventListener('drop', (event) => {
  event.preventDefault();
  composer.classList.remove('dragging');
  addImages(imageFiles(event.dataTransfer));
});
list.addEventListener('scroll', () => {
  stick = nearBottom();
  jumpButton.hidden = stick || list.childElementCount === 0;
});
// The tab strip scrolls sideways and shows no scrollbar: the mouse wheel moves it, so that the
// tabs of many subagents can be reached with the mouse.
tabsSlot.addEventListener(
  'wheel',
  (event) => {
    const tabs = tabsSlot.querySelector<HTMLElement>('.tabs');
    if (!tabs || tabs.scrollWidth <= tabs.clientWidth || event.deltaY === 0 || event.shiftKey) return;
    tabs.scrollLeft += event.deltaY;
    event.preventDefault();
  },
  { passive: false },
);
// The dock grows and shrinks (queue, strip, composer): keep following the newest output.
new ResizeObserver(() => {
  if (stick) list.scrollTop = list.scrollHeight;
}).observe(list);
window.addEventListener('resize', () => {
  growInput();
  closePopup(false);
});
window.addEventListener('blur', () => closePopup(false));
if (vscode.onHostMessage) vscode.onHostMessage(onHostMessage);
else window.addEventListener('message', (event: MessageEvent) => onHostMessage(event.data as HostMessage));
// Save pending state before the webview is hidden or unloaded.
window.addEventListener('pagehide', persistNow);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) scheduleRender();
});
// Only where a shell provides `onShown` (`webview/shell.ts`): catch up with what changed while
// another folder's chat was shown.
vscode.onShown?.(() => {
  if (!renderSkipped) return;
  renderSkipped = false;
  scheduleRender();
});
render();
growInput();
vscode.postMessage({ type: 'ready' });
