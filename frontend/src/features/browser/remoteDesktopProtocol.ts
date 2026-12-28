export const DESKTOP_CDP_PROTOCOL = 'accops.cdp.v1'
export const DESKTOP_CDP_AUTH_PREFIX = 'accops.auth.'

const MAX_HEADER_BYTES = 64 * 1024
const MAX_DIMENSION = 8192

export interface DesktopCdpFrameHeader {
  v: 1
  type: 'frame'
  seq: number
  target_id: string
  input_width: number
  input_height: number
  metadata: Record<string, unknown>
}

export interface DesktopCdpFrame {
  header: DesktopCdpFrameHeader
  jpeg: Uint8Array
}

export type DesktopCdpServerControl =
  | {
      type: 'ready' | 'target_changed'
      clear: boolean
      session_id?: string
      target_id: string
      url?: string
      title?: string
      input_width?: number
      input_height?: number
    }
  | { type: 'released' }
  | { type: 'error'; message: string }

export function buildDesktopCdpSubprotocols(token: string): string[] {
  const normalizedToken = token.trim()
  if (!normalizedToken) {
    return []
  }
  return [DESKTOP_CDP_PROTOCOL, `${DESKTOP_CDP_AUTH_PREFIX}${normalizedToken}`]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isPositiveDimension(value: unknown): value is number {
  return (
    typeof value === 'number'
    && Number.isInteger(value)
    && value > 0
    && value <= MAX_DIMENSION
  )
}

export function parseDesktopCdpServerControl(
  raw: string,
): DesktopCdpServerControl | null {
  if (!raw || new TextEncoder().encode(raw).byteLength > MAX_HEADER_BYTES) {
    return null
  }
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return null
  }
  if (!isRecord(parsed)) {
    return null
  }
  if (parsed.type === 'released') {
    return { type: 'released' }
  }
  if (parsed.type === 'error') {
    return {
      type: 'error',
      message: typeof parsed.message === 'string' ? parsed.message : '输入未被接受',
    }
  }
  if (
    (parsed.type === 'ready' || parsed.type === 'target_changed')
    && typeof parsed.target_id === 'string'
  ) {
    return {
      type: parsed.type,
      clear: Boolean(parsed.clear),
      session_id: typeof parsed.session_id === 'string' ? parsed.session_id : undefined,
      target_id: parsed.target_id,
      url: typeof parsed.url === 'string' ? parsed.url : undefined,
      title: typeof parsed.title === 'string' ? parsed.title : undefined,
      input_width: isPositiveDimension(parsed.input_width)
        ? parsed.input_width
        : undefined,
      input_height: isPositiveDimension(parsed.input_height)
        ? parsed.input_height
        : undefined,
    }
  }
  return null
}

export function parseDesktopCdpFrame(packet: ArrayBuffer): DesktopCdpFrame | null {
  if (packet.byteLength < 6) {
    return null
  }
  const bytes = new Uint8Array(packet)
  const view = new DataView(packet, 0, 4)
  const headerLength = view.getUint32(0, false)
  if (headerLength < 2 || headerLength > MAX_HEADER_BYTES) {
    return null
  }
  const jpegOffset = 4 + headerLength
  if (jpegOffset >= bytes.byteLength) {
    return null
  }

  let parsed: unknown
  try {
    const decoder = new TextDecoder('utf-8', { fatal: true })
    parsed = JSON.parse(decoder.decode(bytes.subarray(4, jpegOffset)))
  } catch {
    return null
  }
  if (
    !isRecord(parsed)
    || parsed.v !== 1
    || parsed.type !== 'frame'
    || typeof parsed.seq !== 'number'
    || !Number.isInteger(parsed.seq)
    || parsed.seq < 0
    || typeof parsed.target_id !== 'string'
    || !isPositiveDimension(parsed.input_width)
    || !isPositiveDimension(parsed.input_height)
  ) {
    return null
  }
  const jpeg = bytes.subarray(jpegOffset)
  if (jpeg.byteLength < 2 || jpeg[0] !== 0xff || jpeg[1] !== 0xd8) {
    return null
  }
  return {
    header: {
      v: 1,
      type: 'frame',
      seq: parsed.seq,
      target_id: parsed.target_id,
      input_width: parsed.input_width,
      input_height: parsed.input_height,
      metadata: isRecord(parsed.metadata) ? parsed.metadata : {},
    },
    jpeg,
  }
}

export function desktopCdpJpegBlob(frame: DesktopCdpFrame): Blob {
  const copy = new Uint8Array(frame.jpeg.byteLength)
  copy.set(frame.jpeg)
  return new Blob([copy.buffer], { type: 'image/jpeg' })
}
