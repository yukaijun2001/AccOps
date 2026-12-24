import type { CSSProperties } from 'react'

interface TotpQrIconProps {
  className?: string
  style?: CSSProperties
  size?: number | string
}

/**
 * 2FA / Authenticator 图标（自绘 SVG）。
 *
 * 依据二维码扫描样式原创绘制：四角扫描边框 + 三个定位方块 + 右下角数据点阵。
 * 使用 currentColor 以便通过 style.color 继承主题色。
 */
export function TotpQrIcon({ className, style, size }: TotpQrIconProps) {
  return (
    <svg
      className={className}
      style={{ verticalAlign: 'middle', ...style }}
      width={size ?? '1em'}
      height={size ?? '1em'}
      viewBox="0 0 32 32"
      fill="currentColor"
      aria-hidden="true"
      focusable="false"
    >
      {/* 四角扫描边框 */}
      <path d="M2 2H8.3V4.8H4.8V8.3H2Z" />
      <path d="M30 2V8.3H27.2V4.8H23.7V2Z" />
      <path d="M2 30V23.7H4.8V27.2H8.3V30Z" />
      <path d="M30 30H23.7V27.2H27.2V23.7H30Z" />

      {/* 三个空心定位方块 */}
      <path
        fillRule="evenodd"
        d="M6.2 6.2H14.6V14.6H6.2ZM8.3 8.3V12.5H12.5V8.3Z"
      />
      <path
        fillRule="evenodd"
        d="M17.4 6.2H25.8V14.6H17.4ZM19.5 8.3V12.5H23.7V8.3Z"
      />
      <path
        fillRule="evenodd"
        d="M6.2 17.4H14.6V25.8H6.2ZM8.3 19.5V23.7H12.5V19.5Z"
      />

      {/* 右下角数据点阵 */}
      <rect x="18.15" y="18.15" width="1.45" height="1.45" />
      <rect x="21.79" y="18.15" width="1.45" height="1.45" />
      <rect x="19.97" y="19.97" width="1.45" height="1.45" />
      <rect x="23.61" y="19.97" width="1.45" height="1.45" />
      <rect x="18.15" y="21.79" width="1.45" height="1.45" />
      <rect x="21.79" y="21.79" width="1.45" height="1.45" />
      <rect x="19.97" y="23.61" width="1.45" height="1.45" />
      <rect x="23.61" y="23.61" width="1.45" height="1.45" />
    </svg>
  )
}

export default TotpQrIcon
