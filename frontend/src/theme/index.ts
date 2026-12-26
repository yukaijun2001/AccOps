import { theme as antTheme, type ThemeConfig } from 'antd';

export function getThemeConfig(isDark: boolean): ThemeConfig {
  const surface = isDark ? '#151b26' : '#ffffff';
  const page = isDark ? '#0e131c' : '#f6f8fb';
  const well = isDark ? '#1d2635' : '#f3f6fa';
  const primary = isDark ? '#426fce' : '#285ed8';
  const success = isDark ? '#73ddac' : '#157448';
  const warning = isDark ? '#ffd07c' : '#905300';
  const error = isDark ? '#ff999c' : '#b42739';
  return {
    algorithm: isDark ? antTheme.darkAlgorithm : antTheme.defaultAlgorithm,
    token: {
      colorPrimary: primary,
      colorInfo: primary,
      colorSuccessText: success,
      colorWarningText: warning,
      colorErrorText: error,
      colorInfoText: isDark ? '#9abaff' : primary,
      colorLink: isDark ? '#9abaff' : primary,
      colorBgLayout: page,
      colorBgContainer: surface,
      colorBgElevated: isDark ? '#1b2331' : surface,
      colorBorderSecondary: isDark ? '#2b3546' : '#e3e8ef',
      colorBorder: isDark ? '#404d63' : '#d0d8e4',
      colorText: isDark ? '#e8edf6' : '#17243b',
      colorTextHeading: isDark ? '#f4f7ff' : '#101c32',
      colorTextSecondary: isDark ? '#abb8cd' : '#55647b',
      colorTextTertiary: isDark ? '#91a1ba' : '#617087',
      colorTextPlaceholder: isDark ? '#91a1ba' : '#68768c',
      fontFamily: 'var(--ui-font)',
      borderRadius: 8,
      borderRadiusLG: 14,
      motionDurationFast: '0.08s',
      motionDurationMid: '0.16s',
      motionDurationSlow: '0.24s',
      boxShadow: isDark ? '0 6px 24px #0004' : '0 4px 16px #10244b12',
      boxShadowSecondary: isDark ? '0 14px 48px #0006' : '0 14px 48px #10244b1a, 0 2px 6px #10244b0a',
    },
    components: {
      Layout: { headerBg: surface, siderBg: surface, bodyBg: page },
      Button: { controlHeight: 36, primaryShadow: 'none', defaultShadow: 'none', textHoverBg: well },
      Card: { headerFontSize: 15, headerHeight: 52, headerPadding: 18 },
      Tag: {
        colorSuccess: success, colorWarning: warning, colorError: error,
        colorInfo: isDark ? '#9abaff' : primary,
      },
      Table: { headerBg: well, rowHoverBg: isDark ? '#1c293f' : '#f4f7fe' },
      Segmented: { trackBg: well, itemSelectedBg: surface },
      Modal: { borderRadiusLG: 16 },
    },
  };
}
