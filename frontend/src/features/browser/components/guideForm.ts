import type { BrowserGuideForm } from '@/api/browser'

const UNSUPPORTED_CHOICE_INPUT_TYPES = new Set(['radio', 'checkbox'])

export function isGuideFormActionable(
  form: BrowserGuideForm | null | undefined,
): form is BrowserGuideForm {
  if (!form || !form.step_key?.trim() || !Array.isArray(form.fields)) {
    return false
  }
  // required 由后端在 waiting_manual 或 idle 稳定达到阈值后才置为 true。
  // missing_fields 仅用于字段摘要，不能让尚未确认停住的页面提前弹出表单。
  const hasOnlySupportedFields = form.fields.every((field) => (
    !UNSUPPORTED_CHOICE_INPUT_TYPES.has(
      (field.input_type || '').trim().toLowerCase(),
    )
  ))
  return form.required === true
    && form.fields.length > 0
    && hasOnlySupportedFields
}
