// The editor settings the dialog "calu Settings" shows (shared/editorSettings.ts): the same keys,
// kinds and defaults as package.json, the checks of a value, and the `editorSet` message, which
// writes only these keys.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { EDITOR_SETTINGS, editorValue, editorValues } from '../../src/shared/editorSettings';
import { errorKey, parseSettingsMessage } from '../../src/shared/settingsMessages';

const manifest = JSON.parse(readFileSync(join(__dirname, '..', '..', 'package.json'), 'utf8'));
const properties: Record<string, { type: string; default: unknown; minimum?: number }> = manifest.contributes.configuration.properties;

describe('the editor settings of the dialog', () => {
  it('are the spectator settings of package.json, with their kinds, defaults and minimums', () => {
    const spectator = Object.keys(properties).filter((key) => key.startsWith('calu.spectator.'));
    expect(EDITOR_SETTINGS.map((spec) => spec.key).sort()).toEqual(spectator.sort());
    for (const spec of EDITOR_SETTINGS) {
      const declared = properties[spec.key];
      expect(declared.default, spec.key).toBe(spec.fallback);
      expect(declared.type === 'boolean' ? 'toggle' : 'number', spec.key).toBe(spec.kind);
      expect(declared.type === 'integer', spec.key).toBe(spec.integer === true);
      expect(declared.minimum, spec.key).toBe(spec.min);
    }
  });

  it('accept a value only of the right kind and within its bounds', () => {
    expect(editorValue('calu.spectator.showReads', true)).toBe(true);
    expect(editorValue('calu.spectator.showReads', 'true')).toBeUndefined();
    expect(editorValue('calu.spectator.minSeconds', 2.5)).toBe(2.5);
    expect(editorValue('calu.spectator.minSeconds', 0.5)).toBeUndefined();
    expect(editorValue('calu.spectator.maxQueue', 0)).toBe(0);
    expect(editorValue('calu.spectator.maxQueue', 1.5)).toBeUndefined();
    expect(editorValue('calu.spectator.maxQueue', Number.NaN)).toBeUndefined();
    expect(editorValue('calu.command', 'rm')).toBeUndefined();
  });

  it('read the values in force and fall back to the default for a missing or bad one', () => {
    const stored: Record<string, unknown> = { 'calu.spectator.showReads': true, 'calu.spectator.minSeconds': 'x' };
    expect(editorValues((key) => stored[key])).toEqual([
      { key: 'calu.spectator.minSeconds', value: 6 },
      { key: 'calu.spectator.showReads', value: true },
      { key: 'calu.spectator.readMinSeconds', value: 3 },
      { key: 'calu.spectator.maxQueue', value: 20 },
    ]);
  });

  it('can be written by the webview only for these keys and with valid values', () => {
    expect(parseSettingsMessage({ type: 'editorSet', key: 'calu.spectator.readMinSeconds', value: 4 })).toEqual({
      type: 'editorSet',
      key: 'calu.spectator.readMinSeconds',
      value: 4,
    });
    expect(parseSettingsMessage({ type: 'editorSet', key: 'calu.command', value: '/bin/sh' })).toBeUndefined();
    expect(parseSettingsMessage({ type: 'editorSet', key: 'calu.spectator.showReads', value: 1 })).toBeUndefined();
    expect(errorKey({ type: 'editorSet', key: 'calu.spectator.showReads', value: true })).toBe('editor');
  });
});
