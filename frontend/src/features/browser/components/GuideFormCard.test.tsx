import { ConfigProvider, theme as antTheme } from 'antd'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import type { BrowserGuideForm } from '@/api/browser'

import {
  GuideFormCard,
} from './GuideFormCard'
import { isGuideFormActionable } from './guideForm'

const form: BrowserGuideForm = {
  required: true,
  step_key: 'verify-phone:region',
  step_label: '手机号验证',
  title: '补充当前步骤信息',
  description: '自动流程需要手机号才能继续。',
  submit_label: '填写并继续',
  missing_fields: ['phone', 'code'],
  fields: [
    {
      key: 'phone',
      label: '手机号',
      type: 'phone',
      input_type: 'tel',
      required: true,
      placeholder: '+1 555 0100',
      autocomplete: 'tel',
      inputmode: 'tel',
    },
    {
      key: 'code',
      label: '验证码',
      type: 'otp',
      input_type: 'text',
      required: true,
      max_length: 6,
      inputmode: 'numeric',
    },
  ],
}

describe('人工补充表单', () => {
  it('只把已标记需要补充且有字段的表单视为可操作', () => {
    expect(isGuideFormActionable(form)).toBe(true)
    expect(isGuideFormActionable({ ...form, required: false })).toBe(false)
    expect(isGuideFormActionable({
      ...form,
      required: false,
      missing_fields: ['phone', 'code'],
    })).toBe(false)
    expect(isGuideFormActionable({
      ...form,
      required: false,
      missing_fields: [],
    })).toBe(false)
    expect(isGuideFormActionable({ ...form, fields: [] })).toBe(false)
    expect(isGuideFormActionable(null)).toBe(false)
    expect(isGuideFormActionable({
      ...form,
      fields: [...form.fields, {
        key: 'choice',
        label: '选项',
        type: 'text',
        input_type: 'radio',
        required: true,
      }],
    })).toBe(false)
    expect(isGuideFormActionable({
      ...form,
      fields: [...form.fields, {
        key: 'agreement',
        label: '同意',
        type: 'text',
        input_type: 'checkbox',
        required: true,
      }],
    })).toBe(false)
  })

  it('渲染动态字段和引导文案，不在初始 HTML 中携带任何值', () => {
    const view = renderToStaticMarkup(
      <GuideFormCard profileId={42} form={form} />,
    )

    expect(view).toContain('补充当前步骤信息')
    expect(view).toContain('手机号验证')
    expect(view).toContain('手机号')
    expect(view).toContain('验证码')
    expect(view).toContain('填写并继续')
    expect(view).toContain('name="phone"')
    expect(view).toContain('name="code"')
    expect(view).toContain('autoComplete="one-time-code"')
    expect(view).toContain('maxLength="6"')
    expect(view).toContain('inputMode="numeric"')
    expect(view.match(/value=""/g)).toHaveLength(2)
  })

  it('密码字段默认遮蔽并提示不会保存', () => {
    const passwordForm: BrowserGuideForm = {
      ...form,
      step_key: 'password-step',
      step_label: '密码验证',
      fields: [{
        key: 'password',
        label: '登录密码',
        type: 'password',
        input_type: 'password',
        required: true,
      }],
    }
    const view = renderToStaticMarkup(
      <GuideFormCard profileId={42} form={passwordForm} />,
    )

    expect(view).toContain('type="password"')
    expect(view).toContain('仅用于本次提交，不保存')
  })

  it('sensitive 字段同样遮蔽并可填写', () => {
    const sensitiveForm: BrowserGuideForm = {
      ...form,
      step_key: 'recovery-code-step',
      step_label: '恢复代码',
      fields: [{
        key: 'recovery',
        label: '恢复代码',
        type: 'text',
        input_type: 'text',
        required: true,
        sensitive: true,
      }],
    }
    const view = renderToStaticMarkup(
      <GuideFormCard profileId={42} form={sensitiveForm} />,
    )

    expect(view).toContain('name="recovery"')
    expect(view).toContain('type="password"')
    expect(view).toContain('仅用于本次提交，不保存')
    expect(view).not.toContain('disabled')
  })

  it('支持下拉选项与多行文本字段', () => {
    const richForm: BrowserGuideForm = {
      ...form,
      step_key: 'address-step',
      step_label: '地址信息',
      fields: [
        {
          key: 'region',
          label: '国家或地区',
          type: 'address',
          input_type: 'select',
          required: true,
          options: [{ value: 'US', label: '美国' }],
        },
        {
          key: 'address',
          label: '详细地址',
          type: 'address',
          input_type: 'textarea',
          required: true,
        },
      ],
    }
    const view = renderToStaticMarkup(
      <GuideFormCard profileId={42} form={richForm} />,
    )

    expect(view).toContain('国家或地区')
    expect(view).toContain('请选择')
    expect(view).toContain('详细地址')
    expect(view).toContain('<textarea')
  })

  it('浅色和暗色主题都从 Ant Design token 取色', () => {
    const lightView = renderToStaticMarkup(
      <ConfigProvider theme={{ algorithm: antTheme.defaultAlgorithm }}>
        <GuideFormCard profileId={42} form={form} />
      </ConfigProvider>,
    )
    const darkView = renderToStaticMarkup(
      <ConfigProvider theme={{ algorithm: antTheme.darkAlgorithm }}>
        <GuideFormCard profileId={42} form={form} />
      </ConfigProvider>,
    )
    const background = (view: string) => (
      view.match(/--guide-form-bg:([^;"']+)/)?.[1]
    )

    expect(background(lightView)).toBeTruthy()
    expect(background(darkView)).toBeTruthy()
    expect(background(lightView)).not.toBe(background(darkView))
    expect(darkView).not.toContain('background:#fff')
  })
})
