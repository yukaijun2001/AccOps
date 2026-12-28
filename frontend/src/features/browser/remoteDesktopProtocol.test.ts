import { describe, expect, it } from 'vitest'

import {
  buildDesktopCdpSubprotocols,
  parseDesktopCdpFrame,
  parseDesktopCdpServerControl,
} from './remoteDesktopProtocol'

function makeFrame(
  headerValue: Record<string, unknown>,
  jpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xd9]),
): ArrayBuffer {
  const header = new TextEncoder().encode(JSON.stringify(headerValue))
  const bytes = new Uint8Array(4 + header.byteLength + jpeg.byteLength)
  new DataView(bytes.buffer).setUint32(0, header.byteLength, false)
  bytes.set(header, 4)
  bytes.set(jpeg, 4 + header.byteLength)
  return bytes.buffer
}

describe('desktop CDP protocol', () => {
  it('builds protocol and private authentication subprotocols', () => {
    expect(buildDesktopCdpSubprotocols(' token-1 ')).toEqual([
      'accops.cdp.v1',
      'accops.auth.token-1',
    ])
    expect(buildDesktopCdpSubprotocols('  ')).toEqual([])
  })

  it('parses a valid prefixed JPEG frame', () => {
    const packet = makeFrame({
      v: 1,
      type: 'frame',
      seq: 7,
      target_id: 'target-1',
      input_width: 1280,
      input_height: 800,
      metadata: { deviceWidth: 1280 },
    })

    const frame = parseDesktopCdpFrame(packet)

    expect(frame?.header.seq).toBe(7)
    expect(frame?.header.target_id).toBe('target-1')
    expect(frame?.header.input_width).toBe(1280)
    expect(Array.from(frame?.jpeg ?? [])).toEqual([0xff, 0xd8, 0xff, 0xd9])
  })

  it.each([
    ['wrong protocol version', { v: 2, type: 'frame', seq: 1, target_id: 'a', input_width: 1, input_height: 1 }],
    ['invalid dimensions', { v: 1, type: 'frame', seq: 1, target_id: 'a', input_width: 0, input_height: 1 }],
    ['negative sequence', { v: 1, type: 'frame', seq: -1, target_id: 'a', input_width: 1, input_height: 1 }],
  ])('rejects a frame with %s', (_name, header) => {
    expect(parseDesktopCdpFrame(makeFrame(header))).toBeNull()
  })

  it('rejects non-JPEG payloads and truncated packets', () => {
    const notJpeg = new Uint8Array([0x89, 0x50, 0x4e, 0x47])
    expect(
      parseDesktopCdpFrame(
        makeFrame(
          {
            v: 1,
            type: 'frame',
            seq: 1,
            target_id: 'a',
            input_width: 10,
            input_height: 10,
          },
          notJpeg,
        ),
      ),
    ).toBeNull()
    expect(parseDesktopCdpFrame(new ArrayBuffer(3))).toBeNull()
  })

  it('parses server controls without accepting arbitrary JSON', () => {
    expect(
      parseDesktopCdpServerControl(
        '{"type":"target_changed","clear":true,"target_id":"tab-2","title":"Verify"}',
      ),
    ).toEqual({
      type: 'target_changed',
      clear: true,
      session_id: undefined,
      target_id: 'tab-2',
      url: undefined,
      title: 'Verify',
      input_width: undefined,
      input_height: undefined,
    })
    expect(parseDesktopCdpServerControl('{"type":"released"}')).toEqual({
      type: 'released',
    })
    expect(parseDesktopCdpServerControl('{"type":"unknown"}')).toBeNull()
    expect(parseDesktopCdpServerControl('not json')).toBeNull()
  })
})
