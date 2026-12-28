export function formatDesktopVersion(version: string | null | undefined): string {
  const normalized = version?.trim() ?? ''
  if (!normalized) {
    return '读取中'
  }
  return normalized.toLowerCase().startsWith('v') ? normalized : `v${normalized}`
}
