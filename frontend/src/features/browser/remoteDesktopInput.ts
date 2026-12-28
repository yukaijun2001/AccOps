export type CdpInputMessage =
  | {
      type: 'pointer'
      action: 'move' | 'down' | 'up'
      x: number
      y: number
      button: 'none' | 'left' | 'middle' | 'right'
      buttons: number
      click_count: number
      modifiers: number
    }
  | {
      type: 'wheel'
      x: number
      y: number
      delta_x: number
      delta_y: number
      modifiers: number
    }
  | {
      type: 'key'
      action: 'down' | 'up'
      key: string
      code: string
      text: string
      virtual_key: number
      modifiers: number
      repeat: boolean
    }
  | { type: 'text'; text: string }
  | {
      type: 'ime'
      action: 'set' | 'commit' | 'cancel'
      text: string
      selection_start: number
      selection_end: number
    }
  | { type: 'release_all' }

export interface DisplayRect {
  left: number
  top: number
  width: number
  height: number
}

export interface ContentRect {
  x: number
  y: number
  width: number
  height: number
}

export interface ModifierEventLike {
  altKey: boolean
  ctrlKey: boolean
  metaKey: boolean
  shiftKey: boolean
}

export interface PointerEventLike extends ModifierEventLike {
  clientX: number
  clientY: number
  button: number
  buttons: number
}

export interface WheelEventLike extends PointerEventLike {
  deltaX: number
  deltaY: number
  deltaMode: number
}

export interface KeyboardEventLike extends ModifierEventLike {
  key: string
  code: string
  keyCode?: number
  repeat?: boolean
  isComposing?: boolean
}

const MODIFIER_BITS = {
  alt: 1,
  ctrl: 2,
  meta: 4,
  shift: 8,
} as const

const VIRTUAL_KEYS: Record<string, number> = {
  Backspace: 8,
  Tab: 9,
  Enter: 13,
  Shift: 16,
  Control: 17,
  Alt: 18,
  Escape: 27,
  ' ': 32,
  PageUp: 33,
  PageDown: 34,
  End: 35,
  Home: 36,
  ArrowLeft: 37,
  ArrowUp: 38,
  ArrowRight: 39,
  ArrowDown: 40,
  Delete: 46,
  Meta: 91,
}

const PREVENT_DEFAULT_KEYS = new Set([
  'Tab',
  'Enter',
  'Escape',
  'Backspace',
  'Delete',
  'ArrowLeft',
  'ArrowUp',
  'ArrowRight',
  'ArrowDown',
  'PageUp',
  'PageDown',
  'Home',
  'End',
  ' ',
])

export function computeContainRect(
  displayWidth: number,
  displayHeight: number,
  imageWidth: number,
  imageHeight: number,
): ContentRect | null {
  if (
    displayWidth <= 0
    || displayHeight <= 0
    || imageWidth <= 0
    || imageHeight <= 0
  ) {
    return null
  }
  const scale = Math.min(displayWidth / imageWidth, displayHeight / imageHeight)
  const width = imageWidth * scale
  const height = imageHeight * scale
  return {
    x: (displayWidth - width) / 2,
    y: (displayHeight - height) / 2,
    width,
    height,
  }
}

export function normalizePointerPoint(
  clientX: number,
  clientY: number,
  displayRect: DisplayRect,
  imageWidth: number,
  imageHeight: number,
): { x: number; y: number } | null {
  const content = computeContainRect(
    displayRect.width,
    displayRect.height,
    imageWidth,
    imageHeight,
  )
  if (!content) {
    return null
  }
  const localX = clientX - displayRect.left - content.x
  const localY = clientY - displayRect.top - content.y
  if (
    localX < 0
    || localY < 0
    || localX > content.width
    || localY > content.height
  ) {
    return null
  }
  return {
    x: Math.max(0, Math.min(1, localX / content.width)),
    y: Math.max(0, Math.min(1, localY / content.height)),
  }
}

export function modifiersFromEvent(event: ModifierEventLike): number {
  return (
    (event.altKey ? MODIFIER_BITS.alt : 0)
    | (event.ctrlKey ? MODIFIER_BITS.ctrl : 0)
    | (event.metaKey ? MODIFIER_BITS.meta : 0)
    | (event.shiftKey ? MODIFIER_BITS.shift : 0)
  )
}

function pointerButton(button: number): 'none' | 'left' | 'middle' | 'right' {
  switch (button) {
    case 0:
      return 'left'
    case 1:
      return 'middle'
    case 2:
      return 'right'
    default:
      return 'none'
  }
}

function normalizedPointForEvent(
  event: PointerEventLike,
  displayRect: DisplayRect,
  imageWidth: number,
  imageHeight: number,
): { x: number; y: number } | null {
  return normalizePointerPoint(
    event.clientX,
    event.clientY,
    displayRect,
    imageWidth,
    imageHeight,
  )
}

export function createPointerMessage(
  action: 'move' | 'down' | 'up',
  event: PointerEventLike,
  displayRect: DisplayRect,
  imageWidth: number,
  imageHeight: number,
  clickCount = 1,
): CdpInputMessage | null {
  const point = normalizedPointForEvent(
    event,
    displayRect,
    imageWidth,
    imageHeight,
  )
  if (!point) {
    return null
  }
  const button = action === 'move' ? 'none' : pointerButton(event.button)
  if (action !== 'move' && button === 'none') {
    return null
  }
  return {
    type: 'pointer',
    action,
    x: point.x,
    y: point.y,
    button,
    buttons: Math.max(0, Math.min(31, event.buttons)),
    click_count: Math.max(1, Math.min(3, clickCount)),
    modifiers: modifiersFromEvent(event),
  }
}

function wheelDelta(delta: number, deltaMode: number, viewportHeight: number): number {
  if (deltaMode === 1) {
    return delta * 16
  }
  if (deltaMode === 2) {
    return delta * Math.max(1, viewportHeight)
  }
  return delta
}

export function createWheelMessage(
  event: WheelEventLike,
  displayRect: DisplayRect,
  imageWidth: number,
  imageHeight: number,
): CdpInputMessage | null {
  const point = normalizedPointForEvent(
    event,
    displayRect,
    imageWidth,
    imageHeight,
  )
  if (!point) {
    return null
  }
  const deltaX = Math.max(
    -10000,
    Math.min(10000, wheelDelta(event.deltaX, event.deltaMode, displayRect.height)),
  )
  const deltaY = Math.max(
    -10000,
    Math.min(10000, wheelDelta(event.deltaY, event.deltaMode, displayRect.height)),
  )
  return {
    type: 'wheel',
    x: point.x,
    y: point.y,
    delta_x: deltaX,
    delta_y: deltaY,
    modifiers: modifiersFromEvent(event),
  }
}

function virtualKeyCode(event: KeyboardEventLike): number {
  const native = event.keyCode ?? 0
  if (native > 0 && native <= 255) {
    return native
  }
  const known = VIRTUAL_KEYS[event.key]
  if (known) {
    return known
  }
  if (/^Key[A-Z]$/.test(event.code)) {
    return event.code.charCodeAt(3)
  }
  if (/^Digit[0-9]$/.test(event.code)) {
    return event.code.charCodeAt(5)
  }
  if (/^F([1-9]|1[0-2])$/.test(event.key)) {
    return 111 + Number(event.key.slice(1))
  }
  return 0
}

function textForKeyboardEvent(
  event: KeyboardEventLike,
  action: 'down' | 'up',
): string {
  if (action === 'up' || event.ctrlKey || event.metaKey || event.altKey) {
    return ''
  }
  if (event.key === 'Enter') {
    return '\r'
  }
  if (event.key.length === 1) {
    return event.key
  }
  return ''
}

export function createKeyboardMessage(
  event: KeyboardEventLike,
  action: 'down' | 'up',
): CdpInputMessage | null {
  if (event.isComposing || event.keyCode === 229) {
    return null
  }
  const key = event.key.slice(0, 64)
  const code = event.code.slice(0, 64)
  if (!key && !code) {
    return null
  }
  return {
    type: 'key',
    action,
    key,
    code,
    text: textForKeyboardEvent(event, action),
    virtual_key: virtualKeyCode(event),
    modifiers: modifiersFromEvent(event),
    repeat: action === 'down' && Boolean(event.repeat),
  }
}

export function keyboardKeyId(event: Pick<KeyboardEventLike, 'key' | 'code'>): string {
  return event.code || event.key
}

export function shouldPreventDefaultForRemoteKey(key: string): boolean {
  return key.length === 1 || PREVENT_DEFAULT_KEYS.has(key)
}

export function createTextMessage(text: string): CdpInputMessage | null {
  const clipped = text.slice(0, 4096)
  return clipped ? { type: 'text', text: clipped } : null
}

export function createImeMessage(
  action: 'set' | 'commit' | 'cancel',
  text: string,
  selectionStart = text.length,
  selectionEnd = text.length,
): CdpInputMessage {
  const clipped = text.slice(0, 4096)
  return {
    type: 'ime',
    action,
    text: clipped,
    selection_start: Math.max(0, Math.min(clipped.length, selectionStart)),
    selection_end: Math.max(0, Math.min(clipped.length, selectionEnd)),
  }
}

export const RELEASE_ALL_MESSAGE: CdpInputMessage = { type: 'release_all' }
