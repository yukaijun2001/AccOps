import { useState } from 'react'
import {
  Alert, App, Button, Card, Checkbox, Col, Flex, Form, Input, InputNumber,
  Result, Row, Space, Spin, Typography,
} from 'antd'
import { ApiOutlined, CloudServerOutlined, DatabaseOutlined, SaveOutlined } from '@ant-design/icons'
import { getEnvironment, updateEnvironment, type Environment } from '@/api/environment'
import { environmentChanges, environmentFields, type EnvironmentFields } from '@/features/settings/environmentForm'
import { useEnvironment } from '@/features/settings/useEnvironment'
import { getErrorMessage } from '@/utils/http'

const { Text } = Typography
const portRule = { required: true, type: 'integer' as const, min: 1, max: 65535, message: '请输入 1 至 65535 的端口号' }

export default function EnvironmentPage() {
  const { data, setData, error, retry } = useEnvironment(getEnvironment)
  if (error) return <Result status="error" title="无法加载环境配置" subTitle={error}
    extra={<Button onClick={retry}>重试</Button>} />
  if (!data) return <Spin size="large" style={{ marginTop: 100 }} />
  return <EnvironmentForm data={data} onSaved={setData} />
}

function EnvironmentForm({ data, onSaved }: { data: Environment; onSaved: (next: Environment) => void }) {
  const { message } = App.useApp()
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [form] = Form.useForm<EnvironmentFields>()
  const host = Form.useWatch('host', form) ?? data.host
  const port = Form.useWatch('port', form) ?? data.port
  const frontendPort = Form.useWatch('frontend_port', form) ?? data.frontend_port
  const clearSecret = Form.useWatch('clear_oauth_secret', form)
  const proxyHost = host === '0.0.0.0' || host === 'localhost' ? '127.0.0.1' : host

  const save = async (values: EnvironmentFields) => {
    // 桌面模式隐藏了托管字段；用已加载值补齐，避免 Form 只提交可见字段时缺项。
    const completeValues = { ...environmentFields(data), ...values }
    const changes = environmentChanges(data, completeValues)
    if (!Object.keys(changes).length) {
      message.info('没有需要保存的修改')
      return
    }
    setSaving(true)
    setSaveError('')
    try {
      const { data: saved } = await updateEnvironment(changes)
      onSaved(saved)
      form.setFieldsValue(environmentFields(saved))
      message.success(saved.restart_required ? '配置已保存，重启服务后生效' : '配置已保存')
    } catch (err) {
      setSaveError(getErrorMessage(err, '保存失败，请检查输入后重试'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Form<EnvironmentFields>
      form={form} initialValues={environmentFields(data)} onFinish={save} scrollToFirstError
      layout="vertical" autoComplete="off" disabled={saving} onValuesChange={() => setSaveError('')}
      style={{ display: 'flex', flexDirection: 'column', gap: 16, minHeight: 0 }}
    >
      {data.restart_required ? (
        <Alert type="warning" showIcon title="有已保存的配置等待重启"
          description={data.desktop
            ? <Text>退出并重新启动 AccOps 应用后生效，无需执行终端命令或手动管理数据库。</Text>
            : <Flex gap={12} wrap="wrap">
                <Text code copyable>./start.sh</Text>
                <Text>直接重新运行即可无损重启并生效，重启后访问 <Text code>http://127.0.0.1:{data.frontend_port}</Text>（注意：./stop.sh 会清空所有容器、镜像与数据库数据）</Text>
              </Flex>} />
      ) : (
        <Text type="secondary">
          {data.desktop
            ? '数据库、本机监听端口与签名密钥由 AccOps 应用自动托管；登录有效期与 Google OAuth 可直接在此修改。'
            : '登录有效期用于新签发的令牌，其余修改在下次启动服务时生效。'}
        </Text>
      )}
      {data.desktop ? (
        <Alert
          type="info"
          showIcon
          title="本机运行配置由 AccOps 自动托管"
          description="应用启动时会自动初始化本机 PostgreSQL、分配回环端口并生成签名密钥，退出时有序停止本机服务。"
        />
      ) : null}

      <div style={{ overflowY: 'auto' }}>
        <Flex vertical gap={16}>
          {!data.desktop ? (
            <Card title={<Space><CloudServerOutlined />服务与网络</Space>}>
              <Row gutter={16}>
                <Col xs={24} md={10}>
                  <Form.Item name="host" label={data.docker ? '后端容器监听地址' : '后端监听地址'} rules={[{ required: true, whitespace: true, message: '请输入 IPv4 地址或 localhost' }]}>
                    <Input placeholder="127.0.0.1" readOnly={data.docker} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={7}>
                  <Form.Item name="port" label={data.docker ? '后端内网端口' : '后端端口'} rules={[portRule]}>
                    <InputNumber readOnly={data.docker} controls={!data.docker} style={{ width: '100%' }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={7}>
                  <Form.Item name="frontend_port" label={data.docker ? '前端宿主机端口' : '前端端口'} dependencies={['port']}
                    rules={[portRule, ({ getFieldValue }) => ({
                      validator: (_, value) => value && value === getFieldValue('port')
                        ? Promise.reject(new Error('前后端端口不能相同')) : Promise.resolve(),
                    })]}>
                    <InputNumber style={{ width: '100%' }} />
                  </Form.Item>
                </Col>
              </Row>
              <Form.Item label="允许的跨域来源（CORS）" name="cors_origins"
                extra="每行一个 HTTP(S) 来源，也可用逗号分隔。清空后恢复本机默认来源，随前端端口更新。">
                <Input.TextArea autoSize={{ minRows: 2, maxRows: 5 }} />
              </Form.Item>
              <Flex gap={12} wrap="wrap">
                <Text type="secondary">页面与 API <Text code>http://127.0.0.1:{frontendPort}</Text></Text>
                <Text type="secondary">WebSocket <Text code>ws://127.0.0.1:{frontendPort}</Text></Text>
                <Text type="secondary">{data.docker ? 'Nginx 代理' : 'Vite 代理'} <Text code>http://{data.docker ? 'backend' : proxyHost}:{port}</Text></Text>
              </Flex>
            </Card>
          ) : null}

          <Card title={<Space><DatabaseOutlined />数据库与登录</Space>}>
            {data.desktop ? (
              <Alert
                type="info"
                showIcon
                style={{ marginBottom: 16 }}
                title="本机 PostgreSQL 自动托管"
                description="数据库会在首次启动时自动初始化，并保存在当前用户的应用数据目录中；升级或重启应用不会要求手动填写连接地址。"
              />
            ) : (
              <Form.Item name="database_url" label={data.docker ? 'PostgreSQL 容器' : 'PostgreSQL 连接地址'}
                extra={data.docker ? '由 Docker Compose 自动连接。数据库与后端仅在容器内网通信；无损重启请直接运行 ./start.sh，执行 ./stop.sh 会彻底清除本机容器、镜像与数据库所有数据。' : '更换数据库不会迁移原数据。切换后将更新签名密钥，需要重新登录。'}>
                {data.docker ? <Input readOnly /> :
                  <Input.Password autoComplete="new-password" placeholder={data.database_configured ? '已配置，留空保持不变' : 'postgresql://…'} />}
              </Form.Item>
            )}
            <Row gutter={16}>
              {!data.desktop ? (
                <Col xs={24} md={16}>
                  <Form.Item name="secret_key" label="JWT 签名密钥" style={{ marginBottom: 8 }}
                    extra="默认自动生成。手动更改至少 32 个字符，重启后需要重新登录。"
                    rules={[{ min: 32, message: '签名密钥至少 32 个字符' }]}>
                    <Input.Password autoComplete="new-password" placeholder={data.secret_key_configured ? '已配置，留空保持不变' : '留空自动生成'} />
                  </Form.Item>
                </Col>
              ) : null}
              <Col xs={24} md={data.desktop ? 12 : 8}>
                <Form.Item name="token_expire_minutes" label="登录有效期（分钟）" style={{ marginBottom: 8 }}
                  rules={[{ required: true, type: 'integer', min: 1, max: 525600, message: '请输入 1 至 525600 的整数' }]}>
                  <InputNumber style={{ width: '100%' }} />
                </Form.Item>
              </Col>
            </Row>
          </Card>

          <Card title={<Space><ApiOutlined />Google OAuth</Space>}>
            <Row gutter={16}>
              <Col xs={24} md={12}>
                <Form.Item name="oauth_client_id" label="Client ID" style={{ marginBottom: 8 }}>
                  <Input autoComplete="off" />
                </Form.Item>
              </Col>
              <Col xs={24} md={12}>
                <Form.Item name="oauth_client_secret" label="Client Secret" style={{ marginBottom: 8 }}>
                  <Input.Password autoComplete="new-password" disabled={saving || clearSecret}
                    placeholder={data.oauth_client_secret_configured ? '已配置，留空保持不变' : '尚未配置'} />
                </Form.Item>
                {data.oauth_client_secret_configured && (
                  <Form.Item name="clear_oauth_secret" valuePropName="checked" noStyle>
                    <Checkbox>清除已保存的 Client Secret</Checkbox>
                  </Form.Item>
                )}
              </Col>
            </Row>
          </Card>
        </Flex>
      </div>
      {saveError && <Alert showIcon type="error" title={saveError} />}
      <Flex justify="flex-end" gap={10}>
        <Button onClick={() => { form.setFieldsValue(environmentFields(data)); setSaveError('') }}>撤销修改</Button>
        <Button type="primary" htmlType="submit" loading={saving} icon={<SaveOutlined />}>保存配置</Button>
      </Flex>
    </Form>
  )
}
