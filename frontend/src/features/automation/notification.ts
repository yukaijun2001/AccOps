export function formatAutomationToastMessage(message: string, accountEmail?: string | null): string {
  const normalizedEmail = (accountEmail ?? '').trim()
  if (!normalizedEmail) return message
  return `[${normalizedEmail}] ${message}`
}
