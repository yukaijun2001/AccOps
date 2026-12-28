import { LoadingOutlined, ReloadOutlined, WarningOutlined } from '@ant-design/icons'
import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type ClipboardEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react'

import {
  buildDesktopCdpSubprotocols,
  desktopCdpJpegBlob,
  parseDesktopCdpFrame,
  parseDesktopCdpServerControl,
} from '../remoteDesktopProtocol'
import {
  computeContainRect,
  createImeMessage,
  createKeyboardMessage,
  createPointerMessage,
  createTextMessage,
  createWheelMessage,
  keyboardKeyId,
  RELEASE_ALL_MESSAGE,
  shouldPreventDefaultForRemoteKey,
  type CdpInputMessage,
} from '../remoteDesktopInput'

export type CdpViewerConnectionState =
  | 'connecting'
  | 'streaming'
  | 'disconnected'
  | 'error'

export interface CdpBrowserViewerHandle {
  disconnect: () => Promise<void>
}

interface CdpBrowserViewerProps {
  streamUrl: string
  streamToken: string
  sessionId: string
  active: boolean
  onStateChange: (state: CdpViewerConnectionState) => void
  onRetry: () => void
}

interface ImageSize {
  width: number
  height: number
}

interface ViewerRuntime {
  disconnect: () => Promise<void>
}

const RELEASE_ACK_TIMEOUT_MS = 350
const DOUBLE_CLICK_INTERVAL_MS = 500
const DOUBLE_CLICK_DISTANCE_PX = 9

function closeMessage(code: number): string {
  switch (code) {
    case 4001:
      return '画面会话已经失效，请重新签发会话。'
    case 4003:
      return '当前连接来源不被允许。'
    case 4004:
      return '验证浏览器已经停止，或当前任务已结束。'
    case 4009:
      return '画面已在另一个窗口打开，本窗口已停止接收输入。'
    default:
      return '与验证浏览器的连接已断开。'
  }
}

function isLocalControlTarget(target: EventTarget | null): boolean {
  return target instanceof HTMLElement && Boolean(target.closest('[data-cdp-local-control]'))
}

export const CdpBrowserViewer = forwardRef<CdpBrowserViewerHandle, CdpBrowserViewerProps>(
  function CdpBrowserViewer(
    {
      streamUrl,
      streamToken,
      sessionId,
      active,
      onStateChange,
      onRetry,
    },
    ref,
  ) {
    const containerRef = useRef<HTMLDivElement>(null)
    const canvasRef = useRef<HTMLCanvasElement>(null)
    const imeInputRef = useRef<HTMLTextAreaElement>(null)
    const socketRef = useRef<WebSocket | null>(null)
    const latestBitmapRef = useRef<ImageBitmap | null>(null)
    const imageSizeRef = useRef<ImageSize | null>(null)
    const resizeFrameRef = useRef<number | null>(null)
    const runtimeRef = useRef<ViewerRuntime | null>(null)
    const onStateChangeRef = useRef(onStateChange)
    const pendingMoveFrameRef = useRef<number | null>(null)
    const pendingMoveMessageRef = useRef<CdpInputMessage | null>(null)
    const closingRef = useRef(false)
    const activePointerRef = useRef<number | null>(null)
    const sentKeysRef = useRef<Set<string>>(new Set())
    const clickStateRef = useRef({
      time: 0,
      button: -1,
      x: 0,
      y: 0,
      count: 0,
      downCount: 1,
    })
    const [connectionState, setConnectionState] =
      useState<CdpViewerConnectionState>('connecting')
    const [closeReason, setCloseReason] = useState('')
    const [inputNotice, setInputNotice] = useState('')

    useEffect(() => {
      onStateChangeRef.current = onStateChange
    }, [onStateChange])

    const reportState = useCallback((state: CdpViewerConnectionState) => {
      setConnectionState(state)
      onStateChangeRef.current(state)
    }, [])

    const clearViewerSurface = useCallback(() => {
      const previous = latestBitmapRef.current
      latestBitmapRef.current = null
      imageSizeRef.current = null
      previous?.close()
      const canvas = canvasRef.current
      if (canvas) {
        canvas.width = 0
        canvas.height = 0
      }
    }, [])

    const drawLatestFrame = useCallback(() => {
      const canvas = canvasRef.current
      const container = containerRef.current
      if (!canvas || !container) return
      const bitmap = latestBitmapRef.current
      if (!bitmap) {
        if (canvas.width !== 0) canvas.width = 0
        if (canvas.height !== 0) canvas.height = 0
        return
      }
      const rect = container.getBoundingClientRect()
      if (rect.width <= 0 || rect.height <= 0) return
      const dpr = Math.max(1, Math.min(3, window.devicePixelRatio || 1))
      const pixelWidth = Math.max(1, Math.round(rect.width * dpr))
      const pixelHeight = Math.max(1, Math.round(rect.height * dpr))
      if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
        canvas.width = pixelWidth
        canvas.height = pixelHeight
      }
      const context = canvas.getContext('2d')
      if (!context) return
      context.setTransform(dpr, 0, 0, dpr, 0, 0)
      context.clearRect(0, 0, rect.width, rect.height)
      context.imageSmoothingEnabled = true
      context.imageSmoothingQuality = 'high'
      const content = computeContainRect(
        rect.width,
        rect.height,
        bitmap.width,
        bitmap.height,
      )
      if (content) {
        context.drawImage(bitmap, content.x, content.y, content.width, content.height)
      }
    }, [])

    const scheduleRedraw = useCallback(() => {
      if (resizeFrameRef.current !== null) return
      resizeFrameRef.current = window.requestAnimationFrame(() => {
        resizeFrameRef.current = null
        drawLatestFrame()
      })
    }, [drawLatestFrame])

    useEffect(() => {
      const container = containerRef.current
      if (!container) return
      const observer = new ResizeObserver(scheduleRedraw)
      observer.observe(container)
      return () => observer.disconnect()
    }, [scheduleRedraw])

    useEffect(() => {
      return () => {
        if (resizeFrameRef.current !== null) {
          window.cancelAnimationFrame(resizeFrameRef.current)
        }
        if (pendingMoveFrameRef.current !== null) {
          window.cancelAnimationFrame(pendingMoveFrameRef.current)
        }
      }
    }, [])

    const sendInput = useCallback((message: CdpInputMessage): boolean => {
      const socket = socketRef.current
      if (closingRef.current || !socket || socket.readyState !== WebSocket.OPEN) {
        return false
      }
      try {
        socket.send(JSON.stringify(message))
        return true
      } catch {
        return false
      }
    }, [])

    const flushPendingPointerMove = useCallback(() => {
      if (pendingMoveFrameRef.current !== null) {
        window.cancelAnimationFrame(pendingMoveFrameRef.current)
        pendingMoveFrameRef.current = null
      }
      const pending = pendingMoveMessageRef.current
      pendingMoveMessageRef.current = null
      if (pending) {
        void sendInput(pending)
      }
    }, [sendInput])

    const currentImageSize = useCallback((): ImageSize | null => {
      const size = imageSizeRef.current
      return size && size.width > 0 && size.height > 0 ? size : null
    }, [])

    useLayoutEffect(() => {
      let disposed = false
      let acceptFrames = active
      let currentTargetId = ''
      let pendingPacket: ArrayBuffer | null = null
      let decoding = false
      let closePromise: Promise<void> | null = null
      let releaseAckResolve: (() => void) | null = null
      let releaseAckTimer: number | null = null

      const setDesktopCapture = (capture: boolean) => {
        const method = window.accopsDesktop?.desktopInput?.setRemoteInputCapture
        if (method) {
          void method(capture).catch(() => undefined)
        }
      }

      const finishReleaseWait = () => {
        if (releaseAckTimer !== null) {
          window.clearTimeout(releaseAckTimer)
          releaseAckTimer = null
        }
        releaseAckResolve?.()
        releaseAckResolve = null
      }

      const resetLocalInput = () => {
        sentKeysRef.current.clear()
        pendingMoveMessageRef.current = null
        if (pendingMoveFrameRef.current !== null) {
          window.cancelAnimationFrame(pendingMoveFrameRef.current)
          pendingMoveFrameRef.current = null
        }
        const canvas = canvasRef.current
        const pointerId = activePointerRef.current
        if (canvas && pointerId !== null) {
          try {
            if (canvas.hasPointerCapture(pointerId)) {
              canvas.releasePointerCapture(pointerId)
            }
          } catch {
            // pointer capture 可能已由浏览器释放
          }
        }
        activePointerRef.current = null
        const input = imeInputRef.current
        if (input) {
          input.value = ''
          input.blur()
        }
      }

      const requestClose = (waitForReleaseAck: boolean): Promise<void> => {
        if (closePromise) return closePromise
        closingRef.current = true
        acceptFrames = false
        const socket = socketRef.current
        closePromise = (async () => {
          if (socket && socket.readyState === WebSocket.OPEN) {
            try {
              socket.send(JSON.stringify(RELEASE_ALL_MESSAGE))
            } catch {
              // 关闭流程仍会由服务端 socket 断开兜底释放
            }
            if (waitForReleaseAck) {
              await new Promise<void>((resolve) => {
                releaseAckResolve = resolve
                releaseAckTimer = window.setTimeout(
                  finishReleaseWait,
                  RELEASE_ACK_TIMEOUT_MS,
                )
              })
            }
          }
          disposed = true
          finishReleaseWait()
          if (socket) {
            socket.onopen = null
            socket.onmessage = null
            socket.onerror = null
            socket.onclose = null
            if (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING) {
              socket.close(1000, 'Viewer closed')
            }
          }
          if (socketRef.current === socket) {
            socketRef.current = null
          }
          pendingPacket = null
          resetLocalInput()
          clearViewerSurface()
          setDesktopCapture(false)
          if (runtimeRef.current) {
            runtimeRef.current = null
          }
        })()
        return closePromise
      }

      clearViewerSurface()
      resetLocalInput()

      if (!active || !streamUrl || !streamToken || !sessionId) {
        if (runtimeRef.current) runtimeRef.current = null
        return () => {
          setDesktopCapture(false)
        }
      }

      const protocols = buildDesktopCdpSubprotocols(streamToken)
      if (protocols.length !== 2) {
        queueMicrotask(() => {
          if (!disposed) {
            setCloseReason('画面连接参数不完整，请重新连接。')
            reportState('error')
          }
        })
        return () => {
          clearViewerSurface()
          resetLocalInput()
          setDesktopCapture(false)
        }
      }

      setDesktopCapture(true)
      closingRef.current = false
      runtimeRef.current = {
        disconnect: () => requestClose(true),
      }

      const acceptFrame = async (
        frame: ReturnType<typeof parseDesktopCdpFrame>,
      ) => {
        if (!frame || !acceptFrames || disposed) return
        if (currentTargetId && frame.header.target_id !== currentTargetId) return
        let bitmap: ImageBitmap
        try {
          bitmap = await createImageBitmap(desktopCdpJpegBlob(frame))
        } catch {
          setInputNotice('收到了一帧无法解码的画面，正在等待下一帧。')
          return
        }
        if (!acceptFrames || disposed) {
          bitmap.close()
          return
        }
        const previous = latestBitmapRef.current
        latestBitmapRef.current = bitmap
        imageSizeRef.current = { width: bitmap.width, height: bitmap.height }
        previous?.close()
        drawLatestFrame()
        setConnectionState('streaming')
        onStateChangeRef.current('streaming')
      }

      const drainFrames = async () => {
        if (decoding) return
        decoding = true
        while (pendingPacket && acceptFrames && !disposed) {
          const packet = pendingPacket
          pendingPacket = null
          await acceptFrame(parseDesktopCdpFrame(packet))
        }
        decoding = false
      }

      const connectTimer = window.setTimeout(() => {
        if (disposed) return
        let socket: WebSocket
        try {
          socket = new WebSocket(streamUrl, protocols)
        } catch {
          setCloseReason('无法建立实时画面连接，请重新连接。')
          reportState('error')
          runtimeRef.current = null
          setDesktopCapture(false)
          return
        }
        socket.binaryType = 'arraybuffer'
        socketRef.current = socket
        reportState('connecting')

        socket.onopen = () => {
          if (disposed) return
          reportState('connecting')
        }

        socket.onmessage = (event) => {
          if (disposed) return
          if (typeof event.data === 'string') {
            const control = parseDesktopCdpServerControl(event.data)
            if (!control) return
            if (control.type === 'released') {
              finishReleaseWait()
              return
            }
            if (control.type === 'error') {
              setInputNotice(control.message || '输入未被接受')
              return
            }
            if (!acceptFrames) return
            currentTargetId = control.target_id
            pendingPacket = null
            clearViewerSurface()
            setInputNotice('')
            setCloseReason('')
            reportState('connecting')
            return
          }
          if (!(event.data instanceof ArrayBuffer) || !acceptFrames) return
          pendingPacket = event.data
          void drainFrames()
        }

        socket.onerror = () => {
          if (!disposed && acceptFrames) {
            setCloseReason('实时画面连接失败，请重新连接。')
          }
        }

        socket.onclose = (event) => {
          if (disposed) return
          acceptFrames = false
          disposed = true
          finishReleaseWait()
          pendingPacket = null
          resetLocalInput()
          clearViewerSurface()
          setDesktopCapture(false)
          runtimeRef.current = null
          if (socketRef.current === socket) {
            socketRef.current = null
          }
          setCloseReason(closeMessage(event.code))
          reportState(event.code === 1006 ? 'error' : 'disconnected')
        }
      }, 0)

      return () => {
        window.clearTimeout(connectTimer)
        void requestClose(false)
      }
    }, [
      active,
      clearViewerSurface,
      drawLatestFrame,
      reportState,
      sessionId,
      streamToken,
      streamUrl,
    ])

    useImperativeHandle(ref, () => ({
      disconnect: async () => {
        const runtime = runtimeRef.current
        if (!runtime) return
        await runtime.disconnect()
      },
    }), [])

    useLayoutEffect(() => {
      const canvas = canvasRef.current
      if (!canvas || !active) return

      const handleWheel = (event: WheelEvent) => {
        if (!active) return
        event.preventDefault()
        const size = currentImageSize()
        if (!size) return
        const message = createWheelMessage(
          event,
          canvas.getBoundingClientRect(),
          size.width,
          size.height,
        )
        if (message) void sendInput(message)
      }
      canvas.addEventListener('wheel', handleWheel, { passive: false })
      return () => canvas.removeEventListener('wheel', handleWheel)
    }, [active, currentImageSize, sendInput])

    useEffect(() => {
      if (!active) return
      const handleWindowBlur = () => {
        sentKeysRef.current.clear()
        void sendInput(RELEASE_ALL_MESSAGE)
      }
      window.addEventListener('blur', handleWindowBlur)
      return () => window.removeEventListener('blur', handleWindowBlur)
    }, [active, sendInput])

    const focusImeInput = () => {
      const input = imeInputRef.current
      if (input) {
        input.focus({ preventScroll: true })
      }
    }

    const pointerMessage = (
      action: 'move' | 'down' | 'up',
      event: ReactPointerEvent<HTMLCanvasElement>,
      clickCount = 1,
    ) => {
      const canvas = canvasRef.current
      const size = currentImageSize()
      if (!canvas || !size) return null
      return createPointerMessage(
        action,
        event.nativeEvent,
        canvas.getBoundingClientRect(),
        size.width,
        size.height,
        clickCount,
      )
    }

    const handlePointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
      if (!active) return
      event.preventDefault()
      focusImeInput()
      try {
        event.currentTarget.setPointerCapture(event.pointerId)
        activePointerRef.current = event.pointerId
      } catch {
        // 某些环境不支持 pointer capture；仍可继续单次输入。
      }
      const now = performance.now()
      const previous = clickStateRef.current
      const isRepeatClick =
        previous.button === event.button
        && now - previous.time <= DOUBLE_CLICK_INTERVAL_MS
        && Math.hypot(event.clientX - previous.x, event.clientY - previous.y)
          <= DOUBLE_CLICK_DISTANCE_PX
      const count = isRepeatClick ? Math.min(3, previous.count + 1) : 1
      clickStateRef.current = {
        time: now,
        button: event.button,
        x: event.clientX,
        y: event.clientY,
        count,
        downCount: count,
      }
      flushPendingPointerMove()
      const message = pointerMessage('down', event, count)
      if (message) void sendInput(message)
    }

    const handlePointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
      if (!active) return
      event.preventDefault()
      flushPendingPointerMove()
      const message = pointerMessage('move', event)
      if (!message) return
      pendingMoveMessageRef.current = message
      pendingMoveFrameRef.current = window.requestAnimationFrame(() => {
        pendingMoveFrameRef.current = null
        const pending = pendingMoveMessageRef.current
        pendingMoveMessageRef.current = null
        if (pending) void sendInput(pending)
      })
    }

    const releasePointer = (event: ReactPointerEvent<HTMLCanvasElement>) => {
      try {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) {
          event.currentTarget.releasePointerCapture(event.pointerId)
        }
      } catch {
        // 浏览器可能已经自动释放
      }
      if (activePointerRef.current === event.pointerId) {
        activePointerRef.current = null
      }
    }

    const handlePointerUp = (event: ReactPointerEvent<HTMLCanvasElement>) => {
      if (!active) return
      event.preventDefault()
      flushPendingPointerMove()
      const count = event.button === clickStateRef.current.button
        ? clickStateRef.current.downCount
        : 1
      const message = pointerMessage('up', event, count)
      if (message) void sendInput(message)
      releasePointer(event)
    }

    const handlePointerCancel = (event: ReactPointerEvent<HTMLCanvasElement>) => {
      flushPendingPointerMove()
      void sendInput(RELEASE_ALL_MESSAGE)
      sentKeysRef.current.clear()
      releasePointer(event)
    }

    const handleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (
        !active
        || isLocalControlTarget(event.target)
        || (
          event.target !== event.currentTarget
          && event.target !== imeInputRef.current
        )
      ) {
        return
      }
      const native = event.nativeEvent
      if (native.isComposing || native.keyCode === 229) return
      const message = createKeyboardMessage(native, 'down')
      if (!message) return
      if (shouldPreventDefaultForRemoteKey(native.key)) {
        event.preventDefault()
      }
      if (sendInput(message)) {
        sentKeysRef.current.add(keyboardKeyId(native))
      }
    }

    const handleKeyUp = (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (
        !active
        || isLocalControlTarget(event.target)
        || (
          event.target !== event.currentTarget
          && event.target !== imeInputRef.current
        )
      ) {
        return
      }
      const native = event.nativeEvent
      const keyId = keyboardKeyId(native)
      if (!sentKeysRef.current.delete(keyId)) return
      event.preventDefault()
      const message = createKeyboardMessage(native, 'up')
      if (message) void sendInput(message)
    }

    const handlePaste = (event: ClipboardEvent<HTMLDivElement>) => {
      if (
        !active
        || isLocalControlTarget(event.target)
        || (
          event.target !== event.currentTarget
          && event.target !== imeInputRef.current
        )
      ) {
        return
      }
      event.preventDefault()
      const text = event.clipboardData.getData('text/plain')
      const message = createTextMessage(text)
      if (message) void sendInput(message)
    }

    const handleCompositionUpdate = (
      event: React.CompositionEvent<HTMLTextAreaElement>,
    ) => {
      if (!active) return
      const input = event.currentTarget
      const message = createImeMessage(
        'set',
        input.value || event.data,
        input.selectionStart ?? input.value.length,
        input.selectionEnd ?? input.value.length,
      )
      void sendInput(message)
    }

    const handleCompositionEnd = (
      event: React.CompositionEvent<HTMLTextAreaElement>,
    ) => {
      if (!active) return
      const input = event.currentTarget
      const text = input.value || event.data
      const message = text
        ? createImeMessage('commit', text, text.length, text.length)
        : createImeMessage('cancel', '')
      void sendInput(message)
      input.value = ''
    }

    const handleCompositionStart = () => {
      setInputNotice('')
    }

    const handleCanvasContextMenu = (
      event: React.MouseEvent<HTMLCanvasElement>,
    ) => {
      event.preventDefault()
    }

    const invalidConfiguration = active && (
      !streamUrl
      || !streamToken
      || !sessionId
      || buildDesktopCdpSubprotocols(streamToken).length !== 2
    )
    const displayedState = invalidConfiguration
      ? 'error'
      : active
        ? connectionState
        : 'disconnected'
    const showOverlay = displayedState !== 'streaming'
    const overlayTitle = !active
      ? '正在暂停画面并释放输入…'
      : displayedState === 'connecting'
        ? '正在连接验证浏览器…'
        : displayedState === 'error'
          ? '实时画面连接异常'
          : '实时画面已断开'
    const overlayDescription = invalidConfiguration
      ? '画面连接参数不完整，请重新建立连接。'
      : !active
      ? '自动化恢复前会先释放人工键鼠输入。'
      : displayedState === 'connecting'
        ? '首帧画面到达后即可直接点击和输入。'
        : closeReason || '请重新建立一次性画面会话。'

    return (
      <div
        ref={containerRef}
        tabIndex={0}
        role="application"
        aria-label="人工验证浏览器实时画面"
        onKeyDown={handleKeyDown}
        onKeyUp={handleKeyUp}
        onPaste={handlePaste}
        onFocus={(event) => {
          if (event.target === event.currentTarget) {
            focusImeInput()
          }
        }}
        style={{
          position: 'relative',
          width: '100%',
          height: '100%',
          minHeight: 0,
          overflow: 'hidden',
          outline: 'none',
          background: '#090a0c',
          touchAction: 'none',
          userSelect: 'none',
        }}
      >
        <canvas
          ref={canvasRef}
          width={0}
          height={0}
          aria-label="浏览器实时画面，可直接点击、滚动和输入"
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerCancel}
          onContextMenu={handleCanvasContextMenu}
          style={{
            position: 'absolute',
            inset: 0,
            width: '100%',
            height: '100%',
            display: 'block',
            cursor: active && connectionState === 'streaming' ? 'default' : 'progress',
            touchAction: 'none',
          }}
        />
        <textarea
          ref={imeInputRef}
          aria-label="远程浏览器输入法文本缓冲"
          autoCapitalize="off"
          autoComplete="off"
          autoCorrect="off"
          spellCheck={false}
          tabIndex={-1}
          onCompositionStart={handleCompositionStart}
          onCompositionUpdate={handleCompositionUpdate}
          onCompositionEnd={handleCompositionEnd}
          style={{
            position: 'absolute',
            left: 0,
            top: 0,
            width: 1,
            height: 1,
            padding: 0,
            border: 0,
            opacity: 0,
            resize: 'none',
            pointerEvents: 'none',
          }}
        />
        {showOverlay ? (
          <div
            data-cdp-local-control
            style={{
              position: 'absolute',
              inset: 0,
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 12,
              padding: 28,
              color: '#f2f4f8',
              background: 'rgba(9, 10, 12, 0.9)',
              textAlign: 'center',
            }}
          >
            {displayedState === 'connecting' && active ? (
              <LoadingOutlined spin style={{ fontSize: 28, color: '#6b93ff' }} />
            ) : (
              <WarningOutlined style={{ fontSize: 28, color: '#ffb45b' }} />
            )}
            <strong style={{ fontSize: 16 }}>{overlayTitle}</strong>
            <span style={{ maxWidth: 480, fontSize: 13, color: '#b8c0cf', lineHeight: 1.6 }}>
              {overlayDescription}
            </span>
            {active && displayedState !== 'connecting' ? (
              <button
                type="button"
                data-cdp-local-control
                onClick={onRetry}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 8,
                  padding: '7px 14px',
                  border: '1px solid #5672b6',
                  borderRadius: 8,
                  color: '#fff',
                  background: '#3556a8',
                  cursor: 'pointer',
                }}
              >
                <ReloadOutlined />
                重新建立连接
              </button>
            ) : null}
          </div>
        ) : null}
        {inputNotice ? (
          <div
            data-cdp-local-control
            role="status"
            style={{
              position: 'absolute',
              top: 12,
              left: '50%',
              transform: 'translateX(-50%)',
              maxWidth: '80%',
              padding: '6px 12px',
              borderRadius: 8,
              background: 'rgba(24, 27, 34, 0.92)',
              border: '1px solid rgba(255,255,255,0.14)',
              color: '#f5f6f8',
              fontSize: 12,
              pointerEvents: 'none',
            }}
          >
            {inputNotice}
          </div>
        ) : null}
      </div>
    )
  },
)
