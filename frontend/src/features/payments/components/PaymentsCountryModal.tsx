import {
  Alert,
  App,
  Button,
  Col,
  Form,
  Input,
  Modal,
  Row,
  Space,
  Spin,
  Tag,
  Typography,
} from 'antd'
import {
  CreditCardOutlined,
  EnvironmentOutlined,
  GlobalOutlined,
  SaveOutlined,
} from '@ant-design/icons'
import axios from 'axios'
import { useEffect, useState } from 'react'

import {
  getPaymentProfile,
  updatePaymentProfile,
  type PaymentProfile,
} from '@/api/payments'
import type { Account } from '@/types'
import { getErrorMessage } from '@/utils/http'

import {
  buildPaymentProfileInput,
  DEFAULT_PAYMENT_PROFILE,
  emptyPaymentProfile,
  isValidCardNumber,
  parseExpiryMonth,
  parseExpiryYear,
  toPaymentsCountryForm,
  type PaymentsCountryFormValues,
} from '../paymentProfileForm'

const { Text } = Typography

interface PaymentsCountryModalProps {
  account: Account | null
  open: boolean
  onCancel: () => void
  onExecute: (accountId: number) => void
}

export function PaymentsCountryModal({
  account,
  open,
  onCancel,
  onExecute,
}: PaymentsCountryModalProps) {
  const { message, modal } = App.useApp()
  const [form] = Form.useForm<PaymentsCountryFormValues>()
  const [profile, setProfile] = useState<PaymentProfile | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [saveError, setSaveError] = useState('')
  const [savingAction, setSavingAction] = useState<'save' | 'execute' | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const accountId = account?.id
  const saving = savingAction !== null

  useEffect(() => {
    if (!open || accountId === undefined) {
      setProfile(null)
      setLoading(false)
      setLoadError('')
      form.resetFields()
      return
    }

    const controller = new AbortController()
    let active = true
    form.resetFields()
    setProfile(null)
    setLoading(true)
    setLoadError('')
    setSaveError('')

    getPaymentProfile(accountId, { signal: controller.signal })
      .then(({ data }) => {
        if (!active) return
        setProfile(data)
        form.setFieldsValue(toPaymentsCountryForm(data))
      })
      .catch((error: unknown) => {
        if (!active || controller.signal.aborted) return
        if (axios.isAxiosError(error) && error.response?.status === 404) {
          const emptyProfile = emptyPaymentProfile(accountId)
          setProfile(emptyProfile)
          form.setFieldsValue(toPaymentsCountryForm(emptyProfile))
          return
        }
        setLoadError(getErrorMessage(error, '加载 Payments 配置失败'))
      })
      .finally(() => {
        if (active) setLoading(false)
      })

    return () => {
      active = false
      controller.abort()
    }
  }, [accountId, form, open, reloadKey])

  const closeAfterExecution = () => {
    form.resetFields()
    onCancel()
  }

  const handleSave = async (execute: boolean) => {
    if (accountId === undefined || !profile || saving) return

    let values: PaymentsCountryFormValues
    try {
      values = await form.validateFields()
    } catch {
      return
    }

    const built = buildPaymentProfileInput(values, profile)
    if (!built.ok) {
      message.warning(built.message)
      return
    }

    setSaveError('')
    setSavingAction(execute ? 'execute' : 'save')
    try {
      const { data } = await updatePaymentProfile(accountId, built.data)
      setProfile(data)
      form.setFieldsValue(toPaymentsCountryForm(data))
      message.success('Payments 配置已保存')

      if (execute) {
        modal.confirm({
          title: '确认关闭旧 Payments profile 并重建美国 profile？',
          content: (
            <Space direction="vertical" size={8}>
              <Text>
                系统会先查询当前地区；如果已经是美国会直接成功，不会重复关闭。
              </Text>
              <Text type="secondary">
                绑卡请求即使被发卡行拒绝，只要 Settings 最终显示美国，仍会判定改区成功。
              </Text>
              <Text type="secondary">
                该操作会清除旧 profile 中的绑定信息，且无法撤销。
              </Text>
            </Space>
          ),
          okText: '确认改区',
          cancelText: '暂不改区',
          okButtonProps: { danger: true },
          onOk: () => {
            onExecute(accountId)
            closeAfterExecution()
          },
        })
      }
    } catch (error: unknown) {
      setSaveError(getErrorMessage(error, '保存 Payments 配置失败'))
    } finally {
      setSavingAction(null)
    }
  }

  const handleCancel = () => {
    if (saving) return
    closeAfterExecution()
  }

  return (
    <Modal
      open={open}
      title={account ? `切换美国地区 · ${account.email}` : '切换美国地区'}
      onCancel={handleCancel}
      closable={!saving}
      maskClosable={!saving}
      width={680}
      destroyOnHidden
      footer={[
        <Button key="cancel" onClick={handleCancel} disabled={saving}>
          取消
        </Button>,
        <Button
          key="save"
          icon={<SaveOutlined />}
          loading={savingAction === 'save'}
          disabled={loading || Boolean(loadError) || !profile || saving}
          onClick={() => void handleSave(false)}
        >
          仅保存配置
        </Button>,
        <Button
          key="execute"
          type="primary"
          danger
          loading={savingAction === 'execute'}
          disabled={loading || Boolean(loadError) || !profile || saving}
          onClick={() => void handleSave(true)}
        >
          保存并改区
        </Button>,
      ]}
    >
      <Alert
        type="warning"
        showIcon
        title="美国账单地址与银行卡配置"
        description="银行卡号、有效期、安全码（CVC）必填；持卡人姓名与账单地址留空时会自动使用项目默认美国资料。保存后只写入本地配置；点击“保存并改区”才会关闭当前 Payments profile 并重建美国 profile。"
        style={{ marginTop: 8 }}
      />

      {loadError ? (
        <Alert
          type="error"
          showIcon
          title={loadError}
          action={<Button size="small" onClick={() => setReloadKey((value) => value + 1)}>重试</Button>}
          style={{ marginTop: 12 }}
        />
      ) : null}

      {loading ? (
        <div style={{ textAlign: 'center', padding: '48px 0' }}>
          <Spin />
        </div>
      ) : null}

      <Form<PaymentsCountryFormValues>
        form={form}
        layout="vertical"
        requiredMark={false}
        autoComplete="off"
        disabled={loading || saving}
        onValuesChange={() => setSaveError('')}
        style={{
          display: loadError || loading ? 'none' : 'block',
          marginTop: 16,
        }}
      >
        <Form.Item label="目标国家/地区">
          <Space>
            <GlobalOutlined style={{ color: '#2f54eb' }} />
            <Tag color="blue" style={{ margin: 0 }}>United States (US)</Tag>
          </Space>
        </Form.Item>

        <Row gutter={16}>
          <Col xs={24} md={12}>
            <Form.Item
              name="cardholder_name"
              label="持卡人姓名"
            >
              <Input placeholder={`留空使用默认值：${DEFAULT_PAYMENT_PROFILE.cardholder_name}`} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item
              name="card_number"
              label="银行卡号"
              rules={[{
                validator: (_, value: string | undefined) => {
                  const digits = (value ?? '').replace(/\D/g, '')
                  if (!digits && profile?.configured) return Promise.resolve()
                  if (!digits) return Promise.reject(new Error('请输入银行卡号'))
                  return isValidCardNumber(digits)
                    ? Promise.resolve()
                    : Promise.reject(new Error('银行卡号格式不正确'))
                },
              }]}
            >
              <Input.Password
                inputMode="numeric"
                autoComplete="off"
                placeholder={
                  profile?.configured
                    ? `已保存 •••• ${profile.card_last4}，留空保持不变`
                    : '请输入银行卡号'
                }
              />
            </Form.Item>
          </Col>
        </Row>

        <Row gutter={16}>
          <Col xs={12} md={7}>
            <Form.Item
              name="expiry_month"
              label="有效期（月）"
              normalize={(value?: string) => (value ?? '').replace(/\D/g, '').slice(0, 2)}
              rules={[{
                validator: (_, value: string | undefined) => {
                  const raw = (value ?? '').trim()
                  if (!raw) return Promise.reject(new Error('请输入月份'))
                  return parseExpiryMonth(raw) !== null
                    ? Promise.resolve()
                    : Promise.reject(new Error('请输入 01-12'))
                },
              }]}
            >
              <Input
                inputMode="numeric"
                autoComplete="off"
                maxLength={2}
                placeholder="例如 11"
              />
            </Form.Item>
          </Col>
          <Col xs={12} md={7}>
            <Form.Item
              name="expiry_year"
              label="有效期（年）"
              normalize={(value?: string) => (value ?? '').replace(/\D/g, '').slice(0, 2)}
              rules={[{
                validator: (_, value: string | undefined) => {
                  const raw = (value ?? '').trim()
                  if (!raw) return Promise.reject(new Error('请输入两位年份'))
                  return parseExpiryYear(raw) !== null
                    ? Promise.resolve()
                    : Promise.reject(new Error('请输入两位年份，例如 29'))
                },
              }]}
            >
              <Input
                inputMode="numeric"
                autoComplete="off"
                maxLength={2}
                placeholder="例如 29"
              />
            </Form.Item>
          </Col>
          <Col xs={24} md={10}>
            <Form.Item
              name="card_cvc"
              label="安全码（CVC）"
              rules={[{
                validator: (_, value: string | undefined) => {
                  const cvc = (value ?? '').trim()
                  if (!cvc && profile?.configured) return Promise.resolve()
                  if (!cvc) return Promise.reject(new Error('请输入银行卡安全码'))
                  return /^\d{3,4}$/.test(cvc)
                    ? Promise.resolve()
                    : Promise.reject(new Error('安全码应为 3 或 4 位数字'))
                },
              }]}
            >
              <Input.Password
                inputMode="numeric"
                autoComplete="off"
                maxLength={4}
                placeholder={profile?.configured ? '已保存，留空保持不变' : '卡背面末三位'}
              />
            </Form.Item>
          </Col>
        </Row>

        <Form.Item
          name="address_line1"
          label={<Space size={6}><EnvironmentOutlined />美国账单地址</Space>}
        >
          <Input placeholder={`留空使用默认值：${DEFAULT_PAYMENT_PROFILE.address_line1}`} />
        </Form.Item>

        <Form.Item
          name="address_line2"
          label="地址补充（可选）"
        >
          <Input placeholder="公寓、套房或楼层，留空默认不填写" />
        </Form.Item>

        <Row gutter={16}>
          <Col xs={24} md={10}>
            <Form.Item
              name="city"
              label="城市"
            >
              <Input placeholder={`留空使用默认值：${DEFAULT_PAYMENT_PROFILE.city}`} />
            </Form.Item>
          </Col>
          <Col xs={10} md={6}>
            <Form.Item
              name="state"
              label="州代码"
              normalize={(value?: string) => value?.trim().toUpperCase()}
              rules={[
                { pattern: /^[A-Za-z]{2}$/, message: '请输入两位州代码，例如 NJ' },
              ]}
            >
              <Input maxLength={2} placeholder={`留空默认 ${DEFAULT_PAYMENT_PROFILE.state}`} />
            </Form.Item>
          </Col>
          <Col xs={14} md={8}>
            <Form.Item
              name="postal_code"
              label="邮编"
              rules={[
                { pattern: /^\d{5}(?:-\d{4})?$/, message: '请输入有效的美国邮编' },
              ]}
            >
              <Input
                inputMode="numeric"
                maxLength={10}
                placeholder={`留空默认 ${DEFAULT_PAYMENT_PROFILE.postal_code}`}
              />
            </Form.Item>
          </Col>
        </Row>
      </Form>

      {saveError ? (
        <Alert
          type="error"
          showIcon
          title={saveError}
          style={{ marginTop: 12 }}
        />
      ) : null}

      {profile ? (
        <Space size={8} wrap style={{ marginTop: 12 }}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            <CreditCardOutlined style={{ marginRight: 4 }} />
            {profile.configured
              ? `已配置银行卡 •••• ${profile.card_last4}`
              : '尚未完成银行卡配置'}
          </Text>
          {profile.payments_profile_id ? (
            <Tag style={{ margin: 0 }}>Profile {profile.payments_profile_id}</Tag>
          ) : null}
          {profile.payment_method_rejected ? (
            <Tag color="orange" style={{ margin: 0 }}>
              绑卡被拒{profile.provider_error_code ? ` · ${profile.provider_error_code}` : ''}
            </Tag>
          ) : null}
          {profile.verified_at ? (
            <Tag color="green" style={{ margin: 0 }}>最近验证 {profile.country}</Tag>
          ) : null}
        </Space>
      ) : null}
    </Modal>
  )
}
