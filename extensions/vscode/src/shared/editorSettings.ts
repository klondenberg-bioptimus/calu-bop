/**
 * The settings of this editor that the dialog "calu Settings" shows next to calu's own: the
 * spectator mode's `calu.spectator.*`. They are VSCode settings, not calu's: the host reads
 * them with `vscode.workspace.getConfiguration` and stores a change in the user settings.
 *
 *     data {editor}  ─► the card "Spectator mode (this editor)"  ─► editorSet {key, value}
 *     host: editorValue checks it ─► configuration.update(…, Global) ─► editor {editor}
 *
 * No `vscode` import: the host and the webview both use it.
 */

import { SPECTATOR_DEFAULTS } from './spectator';

/** One editor setting the dialog shows. */
export interface EditorSettingSpec {
  /** The full key, e.g. "calu.spectator.minSeconds". */
  readonly key: string;
  /** A toggle for a boolean, a number field for a number. */
  readonly kind: 'toggle' | 'number';
  /** The row's label. */
  readonly label: string;
  /** One sentence under the label. */
  readonly description: string;
  /** The value VSCode has without a stored one, as in package.json. */
  readonly fallback: boolean | number;
  /** For a number: the smallest value accepted. */
  readonly min?: number;
  /** For a number: whether only whole numbers are accepted. */
  readonly integer?: boolean;
}

/** The editor settings the dialog shows, in their order. */
export const EDITOR_SETTINGS: readonly EditorSettingSpec[] = [
  {
    key: 'calu.spectator.minSeconds',
    kind: 'number',
    label: 'Seconds per diff',
    description: 'How long each diff (a write) is shown at least before the next one opens.',
    fallback: SPECTATOR_DEFAULTS.minSeconds,
    min: 1,
  },
  {
    key: 'calu.spectator.showReads',
    kind: 'toggle',
    label: 'Show reads',
    description: 'Also show the files the agents read, with the lines they read selected.',
    fallback: SPECTATOR_DEFAULTS.showReads,
  },
  {
    key: 'calu.spectator.readMinSeconds',
    kind: 'number',
    label: 'Seconds per read',
    description: 'How long each read is shown at least before the next diff or read opens.',
    fallback: SPECTATOR_DEFAULTS.readMinSeconds,
    min: 1,
  },
  {
    key: 'calu.spectator.maxQueue',
    kind: 'number',
    label: 'Diffs before the agents wait',
    description: 'When this many diffs wait, the next approved steps wait until all were shown. Reads do not count; 0 never holds.',
    fallback: SPECTATOR_DEFAULTS.maxQueue,
    min: 0,
    integer: true,
  },
];

/** The value of one editor setting, as the dialog shows it. */
export interface EditorSettingValue {
  readonly key: string;
  readonly value: boolean | number;
}

/**
 * Check a value for an editor setting.
 *
 * @param key The setting's full key.
 * @param value Any value, from the webview or from VSCode's settings.
 * @returns The value if the key is one of `EDITOR_SETTINGS` and the value fits its kind and
 *   bounds; `undefined` otherwise.
 */
export function editorValue(key: unknown, value: unknown): boolean | number | undefined {
  const spec = EDITOR_SETTINGS.find((setting) => setting.key === key);
  if (!spec) return undefined;
  if (spec.kind === 'toggle') return typeof value === 'boolean' ? value : undefined;
  if (typeof value !== 'number' || !Number.isFinite(value)) return undefined;
  if (spec.integer && !Number.isInteger(value)) return undefined;
  if (spec.min !== undefined && value < spec.min) return undefined;
  return value;
}

/**
 * Give the values the dialog shows.
 *
 * @param read Returns the value VSCode has for a full key (`undefined` for none).
 * @returns One value per setting of `EDITOR_SETTINGS`, in its order; the fallback where the
 *   stored value is missing or does not fit (`editorValue`).
 */
export function editorValues(read: (key: string) => unknown): EditorSettingValue[] {
  return EDITOR_SETTINGS.map((spec) => ({ key: spec.key, value: editorValue(spec.key, read(spec.key)) ?? spec.fallback }));
}
