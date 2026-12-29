import {
  CheckCircleOutlined,
  FormOutlined,
  SafetyCertificateOutlined,
} from '@ant-design/icons'
import { Alert, Button, Input, Select, Tag, Typography, theme as antTheme } from 'antd'
import {
  useEffect,
  useMemo,
  useState,
  type ChangeEvent,
  type CSSProperties,
  type FormEvent,
} from 'react'

import {
  submitGuideForm,
  type BrowserGuideForm,
  type BrowserGuideFormField,
} from '@/api/browser'
import { getErrorMessage } from '@/utils/http'

import './GuideFormCard.css'

const { Text, Title } = Typography
const GUIDE_FORM_RETRY_AFTER_MS = 8000

interface GuideFormCardProps {
  profileId: number
  form: BrowserGuideForm
  onSubmitted?: () => void
  disabled?: boolean
}

type FieldValues = Record<string, string>
type FieldErrors = Record<string, string>
type BrowserInputMode =
  | 'search'
  | 'none'
  | 'text'
  | 'url'
  | 'tel'
  | 'email'
  | 'numeric'
  | 'decimal'

const INPUT_MODES = new Set<BrowserInputMode>([
  'search',
  'none',
  'text',
  'url',
  'tel',
  'email',
  'numeric',
  'decimal',
])

function semanticType(field: BrowserGuideFormField): string {
  return (field.type || 'text').trim().toLowerCase()
}

function rawInputType(field: BrowserGuideFormField): string {
  return (field.input_type || '').trim().toLowerCase()
}

function isPasswordField(field: BrowserGuideFormField): boolean {
  return rawInputType(field) === 'password' || semanticType(field) === 'password'
}

function isProtectedField(field: BrowserGuideFormField): boolean {
  return isPasswordField(field) || field.sensitive === true
}

function isOtpField(field: BrowserGuideFormField): boolean {
  return semanticType(field) === 'otp'
}

function htmlInputType(field: BrowserGuideFormField): 'email' | 'tel' | 'text' {
  const inputType = rawInputType(field)
  const meaning = semanticType(field)
  if (inputType === 'email' || meaning === 'email' || meaning === 'recovery_email') {
    return 'email'
  }
  if (inputType === 'tel' || meaning === 'phone') return 'tel'
  return 'text'
}

function browserInputMode(field: BrowserGuideFormField): BrowserInputMode | undefined {
  const requested = (field.inputmode || '').trim().toLowerCase()
  if (INPUT_MODES.has(requested as BrowserInputMode)) {
    return requested as BrowserInputMode
  }
  const meaning = semanticType(field)
  return isOtpField(field) || meaning === 'birthday' || meaning === 'number'
    ? 'numeric'
    : undefined
}

function normalizedMaxLength(field: BrowserGuideFormField): number | undefined {
  const value = field.max_length
  if (!Number.isInteger(value) || !value || value < 1 || value > 4096) {
    return undefined
  }
  return value
}

function autocompleteFor(field: BrowserGuideFormField): string {
  const type = semanticType(field)
  if (field.autocomplete?.trim()) return field.autocomplete.trim()
  if (isOtpField(field)) return 'one-time-code'
  if (isProtectedField(field)) return 'off'
  if (type === 'email' || type === 'recovery_email') return 'email'
  if (type === 'phone') return 'tel'
  return 'off'
}

function isEmptyValue(field: BrowserGuideFormField, value: string): boolean {
  return isProtectedField(field)
    ? value.length === 0
    : value.trim().length === 0
}

function valueForSubmit(field: BrowserGuideFormField, value: string): string {
  if (isOtpField(field)) {
    return value.replace(/[\s-]+/g, '')
  }
  if (!isProtectedField(field)) {
    return value.trim()
  }
  return value
}

export function GuideFormCardContent({
  form,
}: {
  form: BrowserGuideForm
}) {
  const { token } = antTheme.useToken()
  return (
    <div
      className="guide-form-heading"
      style={{
        background: token.colorPrimaryBg,
        border: `1px solid ${token.colorPrimaryBorder}`,
      }}
    >
      <span
        className="guide-form-icon"
        style={{ color: token.colorPrimary }}
        aria-hidden="true"
      >
        <FormOutlined />
      </span>
      <div>
        <Title level={5} style={{ margin: 0 }}>
          {form.title || '补充当前步骤信息'}
        </Title>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {form.description || `自动流程在「${form.step_label || form.step_key}」等待填写后继续。`}
        </Text>
      </div>
    </div>
  )
}

export function GuideFormCard({
  profileId,
  form,
  onSubmitted,
  disabled = false,
}: GuideFormCardProps) {
  const { token } = antTheme.useToken()
  const [values, setValues] = useState<FieldValues>({})
  const [errors, setErrors] = useState<FieldErrors>({})
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const [submitted, setSubmitted] = useState(false)

  useEffect(() => {
    setValues({})
    setErrors({})
    setSubmitError('')
    setSubmitted(false)
  }, [form.step_key])

  useEffect(() => {
    if (!disabled) return
    setValues({})
    setErrors({})
    setSubmitError('')
    setSubmitted(false)
  }, [disabled])

  useEffect(() => {
    if (!submitted) return
    const timer = window.setTimeout(() => {
      setSubmitted(false)
      setSubmitError('页面仍未继续，请核对填写内容后重试。')
    }, GUIDE_FORM_RETRY_AFTER_MS)
    return () => window.clearTimeout(timer)
  }, [submitted])

  const missingCount = useMemo(() => {
    return form.fields.filter((field) => (
      field.required && isEmptyValue(field, values[field.key] ?? '')
    )).length
  }, [form.fields, values])

  const updateValue = (key: string, value: string) => {
    setValues((previous) => ({ ...previous, [key]: value }))
    setErrors((previous) => {
      if (!previous[key]) return previous
      const next = { ...previous }
      delete next[key]
      return next
    })
    setSubmitError('')
  }

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (submitting || disabled) return

    const nextErrors: FieldErrors = {}
    for (const field of form.fields) {
      const value = values[field.key] ?? ''
      if (field.required && isEmptyValue(field, value)) {
        nextErrors[field.key] = `请填写${field.label}`
      }
    }
    if (Object.keys(nextErrors).length > 0) {
      setErrors(nextErrors)
      setSubmitError('')
      return
    }

    setSubmitting(true)
    setSubmitError('')
    setSubmitted(false)
    try {
      const payloadValues = Object.fromEntries(
        form.fields.map((field) => [
          field.key,
          valueForSubmit(field, values[field.key] ?? ''),
        ]),
      )
      const { data } = await submitGuideForm(profileId, {
        step_key: form.step_key,
        values: payloadValues,
        submit: true,
      })
      // 密码、验证码等值只在提交请求期间留在组件内存中，成功即清除。
      setValues({})
      setErrors({})
      if (data?.ok === false || data?.submitted === false) {
        setSubmitError(data.message || '信息已发送，但页面尚未继续，请查看右侧画面后重试。')
        return
      }
      setSubmitted(true)
      onSubmitted?.()
    } catch (error: unknown) {
      setValues({})
      const status = (
        error as { response?: { status?: number } }
      ).response?.status
      setSubmitError(
        status === 409
          ? '页面步骤已经变化，旧表单值已清空。正在刷新当前页面，请按最新步骤重新填写。'
          : getErrorMessage(error, '填写内容未能提交到当前页面，请重试。'),
      )
      if (status === 409) onSubmitted?.()
    } finally {
      setSubmitting(false)
    }
  }

  const stepLabel = form.step_label || form.step_key
  const themeVariables = {
    '--guide-form-bg': token.colorBgContainer,
    '--guide-form-text': token.colorText,
    '--guide-form-border': token.colorBorderSecondary,
    '--guide-form-icon-bg': token.colorBgContainer,
    '--guide-form-error': token.colorError,
  } as CSSProperties

  return (
    <section
      className="guide-form-card"
      aria-label={`补充信息：${stepLabel}`}
      style={themeVariables}
    >
      <div className="guide-form-card__body">
        <GuideFormCardContent form={form} />
        <div className="guide-form-meta">
          <Tag color="blue" icon={<SafetyCertificateOutlined />} style={{ margin: 0 }}>
            {stepLabel}
          </Tag>
          {missingCount > 0 ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              还有 {missingCount} 项必填
            </Text>
          ) : null}
        </div>

        {submitted ? (
          <Alert
            type="success"
            showIcon
            icon={<CheckCircleOutlined />}
            title="信息已提交"
            description="正在等待当前页面继续。步骤变化后本卡片会自动更新。"
          />
        ) : null}
        {submitError ? (
          <Alert
            type="error"
            showIcon
            title="未能继续"
            description={submitError}
          />
        ) : null}

        <form
          className="guide-form"
          aria-label={`${stepLabel}补充表单`}
          noValidate
          onSubmit={(event) => {
            void handleSubmit(event)
          }}
        >
          {form.fields.map((field) => {
            const protectedField = isProtectedField(field)
            const selectField = rawInputType(field) === 'select'
            const textareaField = rawInputType(field) === 'textarea'
            const value = values[field.key] ?? ''
            const error = errors[field.key]
            const maxLength = normalizedMaxLength(field)
            const inputMode = browserInputMode(field)
            const labelId = `guide-field-${field.key}-label`
            const controlDisabled = disabled || submitting || submitted
            const commonProps = {
              id: `guide-field-${field.key}`,
              name: field.key,
              value,
              placeholder: field.placeholder || undefined,
              autoComplete: autocompleteFor(field),
              maxLength,
              inputMode,
              status: error ? ('error' as const) : undefined,
              disabled: controlDisabled,
              'aria-labelledby': labelId,
              'aria-describedby': error
                ? `guide-field-${field.key}-error`
                : undefined,
              onChange: (event: ChangeEvent<HTMLInputElement>) => {
                updateValue(field.key, event.target.value)
              },
            }
            return (
              <div className="guide-form-field" key={field.key}>
                <label
                  className="guide-form-field__label"
                  id={labelId}
                  htmlFor={selectField ? undefined : `guide-field-${field.key}`}
                >
                  <span>
                    {field.label || field.key}
                    {field.required ? <span aria-hidden="true"> *</span> : null}
                  </span>
                  {protectedField ? (
                    <Text type="secondary" style={{ fontSize: 11 }}>
                      仅用于本次提交，不保存
                    </Text>
                  ) : null}
                </label>
                {selectField ? (
                  <Select
                    id={`guide-field-${field.key}`}
                    value={value || undefined}
                    placeholder={field.placeholder || '请选择'}
                    options={(field.options || []).map((option) => ({
                      value: String(option.value),
                      label: String(option.label || option.value),
                    }))}
                    status={error ? 'error' : undefined}
                    disabled={controlDisabled}
                    allowClear={!field.required}
                    showSearch={(field.options?.length || 0) > 6}
                    optionFilterProp="label"
                    aria-labelledby={labelId}
                    aria-describedby={error
                      ? `guide-field-${field.key}-error`
                      : undefined}
                    style={{ width: '100%' }}
                    onChange={(nextValue) => {
                      updateValue(field.key, String(nextValue ?? ''))
                    }}
                  />
                ) : textareaField ? (
                  <Input.TextArea
                    {...commonProps}
                    rows={3}
                    showCount={Boolean(maxLength)}
                    onChange={(event) => {
                      updateValue(field.key, event.target.value)
                    }}
                  />
                ) : protectedField ? (
                  <Input.Password
                    {...commonProps}
                    visibilityToggle
                  />
                ) : (
                  <Input
                    {...commonProps}
                    type={htmlInputType(field)}
                  />
                )}
                {error ? (
                  <span
                    className="guide-form-field__error"
                    id={`guide-field-${field.key}-error`}
                    role="alert"
                  >
                    {error}
                  </span>
                ) : null}
              </div>
            )
          })}
          <Button
            type="primary"
            htmlType="submit"
            block
            loading={submitting}
            disabled={disabled || submitted}
          >
            {submitted ? '等待页面继续…' : (form.submit_label || '填写并继续')}
          </Button>
          <Text type="secondary" style={{ fontSize: 11 }}>
            若页面没变化，请核对字段后再试；密码与验证码不会保存。
          </Text>
        </form>
      </div>
    </section>
  )
}
