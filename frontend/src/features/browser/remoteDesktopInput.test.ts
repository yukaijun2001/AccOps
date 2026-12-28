import { describe, expect, it } from 'vitest'

import {
  computeContainRect,
  createImeMessage,
  createKeyboardMessage,
  createPointerMessage,
  createWheelMessage,
  keyboardKeyId,
  normalizePointerPoint,
  shouldPreventDefaultForRemoteKey,
  type KeyboardEventLike,
  type PointerEventLike,
  type WheelEventLike,
} from './remoteDesktopInput'

const display = { left: 100, top: 50, width: 1000, height: 500 }
const baseEvent: PointerEventLike = {
  clientX: 350,
  clientY: 300,
  button: 0,
  buttons: 1,
  altKey: false,
  ctrlKey: false,
  metaKey: false,
  shiftKey: false,
}

describe('remote desktop coordinate mapping', () => {
  it('computes aspect-preserving letterbox bounds', () => {
    expect(computeContainRect(1000, 500, 1000, 1000)).toEqual({
      x: 250,
      y: 0,
      width: 500,
      height: 500,
    })
  })

  it('maps only points inside the rendered content area', () => {
    expect(normalizePointerPoint(350, 300, display, 1000, 1000)).toEqual({
      x: 0,
      y: 0.5,
    })
    expect(normalizePointerPoint(600, 300, display, 1000, 1000)).toEqual({
      x: 0.5,
      y: 0.5,
    })
    expect(normalizePointerPoint(110, 60, display, 1000, 1000)).toBeNull()
  })

  it('maps modifier bits, mouse buttons and button masks', () => {
    expect(
      createPointerMessage(
        'down',
        { ...baseEvent, button: 2, buttons: 2, metaKey: true, shiftKey: true },
        display,
        1000,
        1000,
        2,
      ),
    ).toEqual({
      type: 'pointer',
      action: 'down',
      x: 0,
      y: 0.5,
      button: 'right',
      buttons: 2,
      click_count: 2,
      modifiers: 12,
    })
  })

  it('normalizes line and page wheel deltas', () => {
    const event: WheelEventLike = {
      ...baseEvent,
      button: -1,
      buttons: 0,
      deltaX: 1,
      deltaY: 2,
      deltaMode: 1,
    }
    expect(createWheelMessage(event, display, 1000, 1000)).toMatchObject({
      type: 'wheel',
      delta_x: 16,
      delta_y: 32,
    })
    expect(
      createWheelMessage(
        { ...event, deltaX: 0, deltaY: 1, deltaMode: 2 },
        display,
        1000,
        1000,
      ),
    ).toMatchObject({ delta_y: 500 })
  })
})

describe('remote desktop keyboard and text mapping', () => {
  const keyBase: KeyboardEventLike = {
    key: 'a',
    code: 'KeyA',
    keyCode: 65,
    altKey: false,
    ctrlKey: false,
    metaKey: false,
    shiftKey: false,
  }

  it('sends printable text and modifier state on key down only', () => {
    expect(createKeyboardMessage({ ...keyBase, shiftKey: true }, 'down')).toEqual({
      type: 'key',
      action: 'down',
      key: 'a',
      code: 'KeyA',
      text: 'a',
      virtual_key: 65,
      modifiers: 8,
      repeat: false,
    })
    expect(createKeyboardMessage(keyBase, 'up')).toMatchObject({
      text: '',
      action: 'up',
    })
  })

  it('handles control keys and suppresses modifiers around text insertion', () => {
    expect(
      createKeyboardMessage({ ...keyBase, key: 'Enter', code: 'Enter', keyCode: 13 }, 'down'),
    ).toMatchObject({ text: '\r', virtual_key: 13 })
    expect(createKeyboardMessage({ ...keyBase, ctrlKey: true }, 'down')).toMatchObject({
      text: '',
      modifiers: 2,
    })
    expect(createKeyboardMessage({ ...keyBase, keyCode: 229, isComposing: true }, 'down')).toBeNull()
  })

  it('prevents local browser shortcuts for input keys', () => {
    expect(shouldPreventDefaultForRemoteKey('Enter')).toBe(true)
    expect(shouldPreventDefaultForRemoteKey(' ')).toBe(true)
    expect(shouldPreventDefaultForRemoteKey('F5')).toBe(false)
    expect(keyboardKeyId({ key: 'a', code: 'KeyA' })).toBe('KeyA')
  })

  it('clamps IME selection and clipping is deterministic', () => {
    expect(createImeMessage('set', '拼音', 99, -3)).toEqual({
      type: 'ime',
      action: 'set',
      text: '拼音',
      selection_start: 2,
      selection_end: 0,
    })
  })
})
