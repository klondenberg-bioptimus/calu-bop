// package.json contributions and the command registrations in src/extension.ts (both read, not run),
// and the validation of chat webview messages (no VSCode needed).
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  MAX_IMAGE_BASE64,
  MAX_PANE_KEY,
  MAX_RECHECK_IDS,
  MAX_TEXT,
  MAX_UNIT_TEXT,
  parseShellMessage,
  parseWebviewMessage,
} from '../../src/shared/messages';

const manifest = JSON.parse(readFileSync(join(__dirname, '..', '..', 'package.json'), 'utf8'));
const extensionSource = readFileSync(join(__dirname, '..', '..', 'src', 'extension.ts'), 'utf8');

describe('package.json', () => {
  it('is a workspace extension named calu under the GPL', () => {
    expect(manifest.extensionKind).toEqual(['workspace']);
    expect(manifest).toMatchObject({ name: 'calu', displayName: 'calu', publisher: 'kadeng', license: 'GPL-2.0-only' });
    // The second event opens a checker's editor that VSCode restores before the start-up ended.
    expect(manifest.activationEvents).toEqual(['onStartupFinished', 'onFileSystem:calu-checker']);
    expect(manifest.dependencies).toBeUndefined();
  });

  it('puts the chat into the secondary side bar, which needs VSCode 1.106', () => {
    expect(manifest.contributes.viewsContainers.secondarySidebar).toEqual([{ id: 'calu', title: 'calu', icon: 'media/icon.svg' }]);
    expect(manifest.contributes.views.calu).toEqual([{ type: 'webview', id: 'calu.chat', name: 'Chat' }]);
    expect(manifest.engines.vscode).toBe('^1.106.0');
  });

  it('declares the ARC view in a panel container of its own, apart from the chat', () => {
    expect(manifest.contributes.viewsContainers.panel).toEqual([{ id: 'calu-arc', title: 'Calu-ARC', icon: 'media/icon.svg' }]);
    expect(manifest.contributes.views['calu-arc']).toEqual([{ type: 'webview', id: 'calu.arc', name: 'Channels' }]);
    expect(Object.keys(manifest.contributes.viewsContainers).sort()).toEqual(['panel', 'secondarySidebar']);
  });

  it('binds the comment command to ctrl+alt+k / cmd+alt+k in text editors', () => {
    const binding = manifest.contributes.keybindings.find((k: { command: string }) => k.command === 'calu.addComment');
    expect(binding).toEqual({ command: 'calu.addComment', key: 'ctrl+alt+k', mac: 'cmd+alt+k', when: 'editorTextFocus' });
  });

  it('offers "Ask Claude About This" on ctrl+alt+a and in the editor menu for files, with opus as default model', () => {
    const when = 'editorTextFocus && resourceScheme == file';
    const binding = manifest.contributes.keybindings.find((k: { command: string }) => k.command === 'calu.askAboutCode');
    expect(binding).toEqual({ command: 'calu.askAboutCode', key: 'ctrl+alt+a', mac: 'cmd+alt+a', when });
    const menu = manifest.contributes.menus['editor/context'] as { command: string; when: string }[];
    expect(menu.find((m) => m.command === 'calu.askAboutCode')?.when).toBe(when);
    expect(manifest.contributes.configuration.properties['calu.codeQuestion.model'].default).toBe('opus');
  });

  it('shows the thread commands only in question threads and hides them from the palette', () => {
    const menus = manifest.contributes.menus as Record<string, { command: string; when: string }[]>;
    const thread = ['calu.question.reply', 'calu.question.stop', 'calu.question.close'];
    // The spectator button's three commands are hidden too; `calu.spectatorMode` is the palette's.
    const spectator = ['calu.spectatorOff', 'calu.spectatorEdits', 'calu.spectatorGit'];
    expect(menus.commandPalette.filter((m) => m.when === 'false').map((m) => m.command)).toEqual([...thread, ...spectator]);
    const shown = [...menus['comments/commentThread/context'], ...menus['comments/commentThread/title']];
    expect(shown.map((m) => m.command)).toEqual(thread);
    for (const entry of shown) expect(entry.when, entry.command).toContain('commentController == calu.question');
    expect(shown[1].when).toContain('commentThread == running');
  });

  it('declares the calu command as machine-scoped and restricted', () => {
    // Machine scope: a repository's .vscode/settings.json (which Claude can write) must not be
    // able to change which program the extension runs or what the server terminal runs.
    const properties = manifest.contributes.configuration.properties;
    expect(properties['calu.command']).toMatchObject({ scope: 'machine', restricted: true });
    for (const name of ['calu.install.source', 'calu.server.sudo', 'calu.server.insecure', 'calu.server.extraArgs']) {
      expect(properties[name].scope, name).toBe('machine');
    }
    expect(Object.keys(properties).sort()).toEqual([
      'calu.chat.escalationSound',
      'calu.chat.showThinking',
      'calu.codeQuestion.effort',
      'calu.codeQuestion.lookups',
      'calu.codeQuestion.model',
      'calu.command',
      'calu.install.source',
      'calu.notifications',
      'calu.server.extraArgs',
      'calu.server.insecure',
      'calu.server.sudo',
      'calu.spectator.maxQueue',
      'calu.spectator.minSeconds',
      'calu.spectator.readMinSeconds',
      'calu.spectator.showReads',
    ]);
  });

  it('contributes every command it binds or shows in menus, and registers every contributed one', () => {
    const commands: string[] = manifest.contributes.commands.map((c: { command: string }) => c.command);
    const used = [
      ...manifest.contributes.keybindings.map((k: { command: string }) => k.command),
      ...Object.values(manifest.contributes.menus).flat().map((m) => (m as { command: string }).command),
    ];
    for (const c of used) expect(commands, c).toContain(c);
    for (const c of commands) expect(extensionSource, c).toContain(`command('${c}'`);
    for (const c of manifest.contributes.commands) {
      expect(c.category, c.command).toBe('calu');
      expect(c.icon, c.command).toMatch(/^\$\([a-z-]+\)$/);
    }
  });

  it('shows the six view title buttons and the overflow entries', () => {
    const title = manifest.contributes.menus['view/title'] as { command: string; group: string; when: string }[];
    const navigation = title.filter((m) => m.group.startsWith('navigation')).map((m) => m.command);
    // The spectator button is one of three commands, one per mode (requirement 110).
    expect(navigation).toEqual([
      'calu.newSession',
      'calu.spectatorOff',
      'calu.spectatorEdits',
      'calu.spectatorGit',
      'calu.attach',
      'calu.editCheckerInstructions',
      'calu.showCheckerContext',
      'calu.openSettings',
    ]);
    const modes = title.filter((m) => m.command.startsWith('calu.spectator')).map((m) => m.when);
    expect(modes).toEqual([
      'view == calu.chat && calu.spectatorMode != edits && calu.spectatorMode != git',
      'view == calu.chat && calu.spectatorMode == edits',
      'view == calu.chat && calu.spectatorMode == git',
    ]);
    const overflow = title.filter((m) => m.group.startsWith('overflow')).map((m) => m.command);
    expect(overflow).toEqual(['calu.startServer', 'calu.restartBridge', 'calu.showLog', 'calu.update']);
  });
});

describe('parseWebviewMessage', () => {
  it('accepts the messages without fields', () => {
    for (const type of [
      'ready', 'attach', 'newSession', 'refreshSessions', 'detach', 'startServer', 'retryServer', 'reattach', 'copyServerCommand', 'install',
      'restartBridge', 'openSettings', 'showContext', 'refreshUsage', 'interrupt', 'showLog', 'unlock',
      'forkConversation', 'honestyReview', 'honestyGraphGet',
    ]) {
      expect(parseWebviewMessage({ type, extra: 'dropped' })).toEqual({ type });
    }
  });

  it('accepts chat messages with and without images', () => {
    expect(parseWebviewMessage({ type: 'send', text: 'hi', delivery: 'inject', to: 'main' })).toEqual({
      type: 'send', text: 'hi', delivery: 'inject', to: 'main', images: [],
    });
    const image = { data: 'aGVsbG8=', mediaType: 'image/png', name: 'dropped.png' };
    expect(parseWebviewMessage({ type: 'send', text: '', delivery: 'queued', to: 'main', images: [image] })).toEqual({
      type: 'send', text: '', delivery: 'queued', to: 'main', images: [{ data: 'aGVsbG8=', mediaType: 'image/png' }],
    });
  });

  it('accepts decisions, answers and the other messages with fields', () => {
    expect(parseWebviewMessage({ type: 'decide', escalationId: 'e', decision: 'deny', note: ' why ' })).toEqual({
      type: 'decide', escalationId: 'e', decision: 'deny', note: 'why',
    });
    expect(parseWebviewMessage({ type: 'decide', escalationId: 'e', decision: 'allow', note: '', answer: ' SQLite ' })).toEqual({
      type: 'decide', escalationId: 'e', decision: 'allow', answer: 'SQLite',
    });
    // A temporary rule goes with a decision only if it is complete; else the decision goes alone.
    const rule = { text: ' Claude may run make. ', duration: '1d', scope: 'project' };
    expect(parseWebviewMessage({ type: 'decide', escalationId: 'e', decision: 'allow', rule })).toEqual({
      type: 'decide', escalationId: 'e', decision: 'allow', rule: { text: 'Claude may run make.', duration: '1d', scope: 'project' },
    });
    for (const bad of [{ ...rule, text: ' ' }, { ...rule, duration: 'soon' }, { ...rule, scope: 'team' }, 'text']) {
      expect(parseWebviewMessage({ type: 'decide', escalationId: 'e', decision: 'deny', rule: bad })).toEqual({
        type: 'decide', escalationId: 'e', decision: 'deny',
      });
    }
    expect(parseWebviewMessage({ type: 'why', escalationId: 'e' })).toEqual({ type: 'why', escalationId: 'e' });
    expect(parseWebviewMessage({ type: 'sendQueuedNow', id: 'q3', extra: 1 })).toEqual({ type: 'sendQueuedNow', id: 'q3' });
    expect(parseWebviewMessage({ type: 'retractQueued', id: 'q3' })).toEqual({ type: 'retractQueued', id: 'q3' });
    expect(parseWebviewMessage({ type: 'retractQueued', id: '' })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'sendQueuedNow' })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'sideAsk', question: ' what now? ' })).toEqual({ type: 'sideAsk', question: 'what now?' });
    expect(parseWebviewMessage({ type: 'switchSession', sessionId: 's1' })).toEqual({ type: 'switchSession', sessionId: 's1' });
    expect(parseWebviewMessage({ type: 'renameSession', sessionId: 's1', name: 'ignored' })).toEqual({ type: 'renameSession', sessionId: 's1' });
    expect(parseWebviewMessage({ type: 'editChecker' })).toEqual({ type: 'editChecker' });
    expect(parseWebviewMessage({ type: 'editChecker', name: 'command' })).toEqual({ type: 'editChecker', name: 'command' });
    expect(parseWebviewMessage({ type: 'editChecker', route: 'edit' })).toEqual({ type: 'editChecker', route: 'edit' });
    expect(parseWebviewMessage({ type: 'setModel', model: 'sonnet' })).toEqual({ type: 'setModel', model: 'sonnet' });
    expect(parseWebviewMessage({ type: 'setEffort', effort: 'xhigh' })).toEqual({ type: 'setEffort', effort: 'xhigh' });
    expect(parseWebviewMessage({ type: 'setReportVerbosity', level: 'detailed' })).toEqual({ type: 'setReportVerbosity', level: 'detailed' });
    expect(parseWebviewMessage({ type: 'setLevel', level: 'writes' })).toEqual({ type: 'setLevel', level: 'writes' });
    expect(parseWebviewMessage({ type: 'setPause', paused: true })).toEqual({ type: 'setPause', paused: true });
    expect(parseWebviewMessage({ type: 'setPause', paused: 'true' })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'openFile', path: '/w/a.py' })).toEqual({ type: 'openFile', path: '/w/a.py' });
    expect(parseWebviewMessage({ type: 'openFile', path: '/w/a.py', line: 12 })).toEqual({ type: 'openFile', path: '/w/a.py', line: 12 });
    expect(parseWebviewMessage({ type: 'openFile', path: '/w/a.py', line: 0 })).toEqual({ type: 'openFile', path: '/w/a.py' });
    expect(parseWebviewMessage({ type: 'openToolFile', toolUseId: 't', index: 1, line: 3 })).toEqual({ type: 'openToolFile', toolUseId: 't', index: 1, line: 3 });
    expect(parseWebviewMessage({ type: 'rewindBefore', turn: 3, uuid: 'u-1' })).toEqual({ type: 'rewindBefore', turn: 3, uuid: 'u-1' });
    expect(parseWebviewMessage({ type: 'forkBefore', turn: 2 })).toEqual({ type: 'forkBefore', turn: 2 });
    expect(parseWebviewMessage({ type: 'setHonestyMode', mode: 'enforce' })).toEqual({ type: 'setHonestyMode', mode: 'enforce' });
    expect(parseWebviewMessage({ type: 'setHonestyMode', mode: 'enforce-commit' })).toEqual({ type: 'setHonestyMode', mode: 'enforce-commit' });
    expect(parseWebviewMessage({ type: 'setCheckHumanEdits', value: true })).toEqual({ type: 'setCheckHumanEdits', value: true });
    expect(parseWebviewMessage({ type: 'setCheckHumanEdits', value: false })).toEqual({ type: 'setCheckHumanEdits', value: false });
    expect(parseWebviewMessage({ type: 'honestyClear', markId: 4 })).toEqual({ type: 'honestyClear', markId: 4 });
    expect(parseWebviewMessage({ type: 'openDiff', toolUseId: 't' })).toEqual({ type: 'openDiff', toolUseId: 't' });
    expect(parseWebviewMessage({ type: 'openToolFile', toolUseId: 't', index: 0 })).toEqual({ type: 'openToolFile', toolUseId: 't', index: 0 });
    expect(parseWebviewMessage({ type: 'openLink', href: 'https://example.org' })).toEqual({ type: 'openLink', href: 'https://example.org' });
    expect(parseWebviewMessage({ type: 'itemAction', toolUseId: 't', action: 'copyPath' })).toEqual({ type: 'itemAction', toolUseId: 't', action: 'copyPath' });
    expect(parseWebviewMessage({ type: 'stateReport', requestId: 1, state: { a: 1 } })).toEqual({ type: 'stateReport', requestId: 1, state: { a: 1 } });
  });

  it('drops invalid messages', () => {
    const image = { data: 'aGk=', mediaType: 'image/png' };
    for (const bad of [
      null,
      'ready',
      { type: 'eval', code: 'x' },
      { type: 'send', text: '  ', delivery: 'queued', to: 'main' },
      { type: 'send', text: 'x', delivery: 'now', to: 'main' },
      { type: 'send', text: 'x', delivery: 'queued', to: '' },
      { type: 'send', text: 'x'.repeat(MAX_TEXT + 1), delivery: 'queued', to: 'main' },
      { type: 'send', text: 'x', delivery: 'queued', to: 'main', images: 'png' },
      { type: 'send', text: 'x', delivery: 'queued', to: 'main', images: [image, image, image, image, image] },
      { type: 'send', text: 'x', delivery: 'queued', to: 'main', images: [{ data: 'aGk=', mediaType: 'image/svg+xml' }] },
      { type: 'send', text: 'x', delivery: 'queued', to: 'main', images: [{ data: 'not base64!', mediaType: 'image/png' }] },
      { type: 'send', text: 'x', delivery: 'queued', to: 'main', images: [{ data: 'A'.repeat(MAX_IMAGE_BASE64 + 4), mediaType: 'image/png' }] },
      { type: 'send', text: 'x', delivery: 'queued', to: 'A1', images: [image] },
      { type: 'decide', escalationId: 'e', decision: 'maybe' },
      { type: 'decide', escalationKey: 'e', decision: 'allow' },
      { type: 'why' },
      { type: 'sideAsk', question: '   ' },
      { type: 'switchSession', sessionId: 5 },
      { type: 'editChecker', name: 7 },
      { type: 'setModel', model: 'm'.repeat(101) },
      { type: 'setEffort', effort: 'extreme' },
      { type: 'setReportVerbosity', level: 'chatty' },
      { type: 'setLevel', level: 'custom' },
      { type: 'openFile', path: 3 },
      { type: 'openToolFile', toolUseId: 't', index: -1 },
      { type: 'openToolFile', toolUseId: 't', index: 1.5 },
      { type: 'itemAction', toolUseId: 't', action: 'deleteFile' },
      { type: 'stateReport', requestId: 'x' },
      { type: 'rewindBefore', turn: 0 },
      { type: 'forkBefore', turn: '2' },
      { type: 'setHonestyMode', mode: 'strict' },
      { type: 'setCheckHumanEdits', value: 'true' },
      { type: 'setCheckHumanEdits' },
      { type: 'honestyClear', markId: '4' },
    ]) {
      expect(parseWebviewMessage(bad), JSON.stringify(bad)?.slice(0, 80)).toBeUndefined();
    }
  });
});

describe('the messages of the honesty graph', () => {
  it('takes a unit or a whole file to mark, and the entries to drop', () => {
    expect(parseWebviewMessage({ type: 'honestyMark', path: ' src/x.py ', symbol: 'Parser.parse', reason: 'dropped' })).toEqual({
      type: 'honestyMark',
      path: 'src/x.py',
      symbol: 'Parser.parse',
    });
    expect(parseWebviewMessage({ type: 'honestyMark', path: 'run.sh', symbol: '' })).toEqual({ type: 'honestyMark', path: 'run.sh', symbol: '' });
    expect(parseWebviewMessage({ type: 'honestyDismiss', recheckIds: [3, 7] })).toEqual({ type: 'honestyDismiss', recheckIds: [3, 7] });
  });

  it('refuses a mark without a file or a name, and a list that is empty, too long or not of integers', () => {
    for (const bad of [
      { type: 'honestyMark', symbol: 'f' },
      { type: 'honestyMark', path: '  ', symbol: 'f' },
      { type: 'honestyMark', path: 'x.py' },
      { type: 'honestyMark', path: 'x.py', symbol: 4 },
      { type: 'honestyMark', path: 'x'.repeat(MAX_UNIT_TEXT + 1), symbol: '' },
      { type: 'honestyMark', path: 'x.py', symbol: 's'.repeat(MAX_UNIT_TEXT + 1) },
      { type: 'honestyDismiss' },
      { type: 'honestyDismiss', recheckIds: [] },
      { type: 'honestyDismiss', recheckIds: 3 },
      { type: 'honestyDismiss', recheckIds: [1, '2'] },
      { type: 'honestyDismiss', recheckIds: [1.5] },
      { type: 'honestyDismiss', recheckIds: Array.from({ length: MAX_RECHECK_IDS + 1 }, (_, i) => i) },
    ]) {
      expect(parseWebviewMessage(bad), JSON.stringify(bad).slice(0, 80)).toBeUndefined();
    }
  });
});

describe('honestyTrust', () => {
  it('takes a commit, a commit in a worktree, a file, or a request to ask', () => {
    expect(parseWebviewMessage({ type: 'honestyTrust' })).toEqual({ type: 'honestyTrust' });
    expect(parseWebviewMessage({ type: 'honestyTrust', rev: ' main ', checkout: 'wt' })).toEqual({ type: 'honestyTrust', rev: 'main', checkout: 'wt' });
    expect(parseWebviewMessage({ type: 'honestyTrust', path: 'src/x.py' })).toEqual({ type: 'honestyTrust', path: 'src/x.py' });
    expect(parseWebviewMessage({ type: 'honestyTrust', ask: 'rev' })).toEqual({ type: 'honestyTrust', ask: 'rev' });
  });

  it('refuses a file together with a commit, blank or wrong fields, and other questions', () => {
    expect(parseWebviewMessage({ type: 'honestyTrust', path: 'x.py', rev: 'HEAD' })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'honestyTrust', rev: ' ' })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'honestyTrust', rev: 3 })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'honestyTrust', ask: 'all' })).toBeUndefined();
    expect(parseWebviewMessage({ type: 'honestyTrust', path: 'x'.repeat(1001) })).toBeUndefined();
  });
});

describe('parseShellMessage (the shell of the view calu.chat, requirement 85)', () => {
  it("takes the shell's start, a tab click and the pin", () => {
    expect(parseShellMessage({ type: 'shellReady', extra: 1 })).toEqual({ type: 'shellReady' });
    expect(parseShellMessage({ type: 'showPane', pane: 'file:///w/a' })).toEqual({ type: 'showPane', pane: 'file:///w/a' });
    expect(parseShellMessage({ type: 'setPin', pinned: true })).toEqual({ type: 'setPin', pinned: true });
  });

  it("takes a frame's chat message only when the chat message itself is valid", () => {
    expect(parseShellMessage({ type: 'pane', pane: '', message: { type: 'ready' } })).toEqual({ type: 'pane', pane: '', message: { type: 'ready' } });
    expect(parseShellMessage({ type: 'pane', pane: 'file:///w/a', message: { type: 'send', text: '', delivery: 'queued', to: 'main' } })).toBeUndefined();
    expect(parseShellMessage({ type: 'pane', pane: 'file:///w/a', message: { type: 'nope' } })).toBeUndefined();
  });

  it('refuses unknown types, keys that are not strings or too long, and a pin that is not a boolean', () => {
    expect(parseShellMessage(null)).toBeUndefined();
    expect(parseShellMessage({ type: 'reset' })).toBeUndefined();
    expect(parseShellMessage({ type: 'showPane', pane: 3 })).toBeUndefined();
    expect(parseShellMessage({ type: 'showPane', pane: 'x'.repeat(MAX_PANE_KEY + 1) })).toBeUndefined();
    expect(parseShellMessage({ type: 'setPin', pinned: 'yes' })).toBeUndefined();
  });
});
