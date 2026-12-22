import React, { useState, useEffect, useRef, useCallback } from 'react';
import {
  App,
  Card,
  Button,
  Modal,
  Form,
  Input,
  Select,
  Tag,
  Typography,
  Flex,
  Dropdown,
  Empty,
  Spin,
  Row,
  Col,
  Tooltip,
} from 'antd';
import { theme as antTheme } from 'antd';
import {
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  MoreOutlined,
  TeamOutlined,
  UserOutlined,
  EyeOutlined,
  EyeInvisibleOutlined,
  SearchOutlined,
  ClockCircleOutlined,
  CompassOutlined,
  ImportOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import {
  getGroupList,
  createGroup,
  updateGroup,
  deleteGroup,
  addAccountToGroup,
  setMainAccount,
  getAccounts,
} from '@/api';
import type { Group, Account } from '@/types';
import { getErrorMessage } from '@/utils/http';
import { maskEmail } from '@/utils/mask';
import { useOnboarding } from '@/features/onboarding/onboardingContext';

const { TextArea } = Input;
const { Text } = Typography;

const GroupManagePage: React.FC = () => {
  const { message } = App.useApp();
  const { token } = antTheme.useToken();
  const navigate = useNavigate();
  const { refresh: refreshOnboarding, openDrawer: openOnboardingDrawer } = useOnboarding();
  const [groups, setGroups] = useState<Group[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [loading, setLoading] = useState(false);
  const [searchText, setSearchText] = useState('');
  const [modalVisible, setModalVisible] = useState(false);
  const [editingGroup, setEditingGroup] = useState<Group | null>(null);
  const [masked, setMasked] = useState(false);
  const [form] = Form.useForm();
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const loadIdRef = useRef(0);

  const loadGroups = useCallback(async (search?: string) => {
    const id = ++loadIdRef.current;
    setLoading(true);
    try {
      const { data } = await getGroupList(search || undefined);
      if (loadIdRef.current === id) setGroups(data.groups);
    } catch {
      if (loadIdRef.current === id) message.error('加载分组失败');
    } finally {
      if (loadIdRef.current === id) setLoading(false);
    }
  }, [message]);

  const loadAccounts = useCallback(async () => {
    try {
      const { data } = await getAccounts({ page: 1, pageSize: 999 });
      setAccounts(data.accounts);
    } catch {
      message.error('加载账号失败');
    }
  }, [message]);

  useEffect(() => {
    void loadGroups();
    void loadAccounts();
  }, [loadGroups, loadAccounts]);

  // 卸载时清掉防抖 timer, 避免组件 unmount 后回调仍触发 setGroups
  useEffect(() => {
    return () => {
      if (timerRef.current) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  const handleSearchChange = (value: string) => {
    setSearchText(value);
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => {
      void loadGroups(value);
    }, 300);
  };

  const handleAdd = () => {
    setEditingGroup(null);
    form.resetFields();
    setModalVisible(true);
  };

  const handleEdit = (group: Group) => {
    setEditingGroup(group);
    form.setFieldsValue(group);
    setModalVisible(true);
  };

  const handleDelete = (id: number) => {
    Modal.confirm({
      title: '确认删除',
      content: '确定要删除这个分组吗？组内账号不会被删除。',
      okText: '删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteGroup(id);
          message.success('分组已删除');
          void loadGroups();
          void refreshOnboarding({ silent: true });
        } catch {
          message.error('删除失败');
        }
      },
    });
  };

  const handleSubmit = async () => {
    try {
      const values = await form.validateFields();
      if (editingGroup) {
        await updateGroup(editingGroup.id, values);
        message.success('分组更新成功');
      } else {
        if (!values.main_account_id) {
          message.error('请选择主号');
          return;
        }

        const mainAccount = accounts.find((acc) => acc.id === values.main_account_id);
        if (!mainAccount) {
          message.error('主号不存在');
          return;
        }

        const { data } = await createGroup({
          name: mainAccount.email,
          notes: values.notes || '',
        });
        const groupId = data.id;

        await addAccountToGroup(groupId, values.main_account_id);
        await setMainAccount(groupId, values.main_account_id);

        message.success('分组创建成功');
      }
      setModalVisible(false);
      void loadGroups();
      void refreshOnboarding({ silent: true });
    } catch (error: unknown) {
      message.error(getErrorMessage(error, '保存失败'));
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      {/* 工具栏 */}
      <Flex justify="space-between" align="center" style={{ marginBottom: 20, flexShrink: 0 }} wrap gap={12}>
        <Flex gap={8} wrap>
          <Input
            placeholder="搜索邮箱（支持搜子号）"
            prefix={<SearchOutlined style={{ color: '#bfbfbf' }} />}
            style={{ width: 260 }}
            value={searchText}
            onChange={(e) => handleSearchChange(e.target.value)}
            allowClear
          />
        </Flex>
        <Flex gap={8} align="center">
          <Button type="primary" icon={<PlusOutlined />} onClick={handleAdd}>
            创建分组
          </Button>
          <Tooltip title={masked ? '显示邮箱' : '隐藏邮箱'}>
            <Button
              type="text"
              icon={masked ? <EyeInvisibleOutlined /> : <EyeOutlined />}
              onClick={() => setMasked((v) => !v)}
            />
          </Tooltip>
        </Flex>
      </Flex>

      {/* 分组卡片列表 */}
      <div style={{ flex: 1, overflowY: 'auto', overflowX: 'hidden', minHeight: 0 }}>
        <Spin spinning={loading}>
          {groups.length === 0 && !loading ? (
            searchText.trim() ? (
              <Empty description="未找到匹配的分组" style={{ marginTop: 60 }} />
            ) : (
              <div className="onboarding-empty-card">
                <Flex align="center" gap={8} style={{ marginBottom: 8 }}>
                  <TeamOutlined style={{ fontSize: 18, color: '#722ed1' }} />
                  <Text strong style={{ fontSize: 15 }}>
                    还没有家庭组，先选一个美区主号建组吧
                  </Text>
                </Flex>
                <Text type="secondary" style={{ display: 'block', fontSize: 12.5, marginBottom: 8 }}>
                  Google 家庭组规则：每个家庭组最多包含 <Text strong>1 个管理员 + 5 个成员</Text>，且主号与成员需处于同一国家/地区（推荐统一美区 US）。
                </Text>
                <Text type="secondary" style={{ display: 'block', fontSize: 12, marginBottom: 12 }}>
                  建组后点击卡片进入详情页，即可一键帮非美区账号改美区、批量邀请成员、自动接受邀请与统一换号。
                </Text>
                <Flex gap={8} wrap>
                  <Button type="primary" icon={<PlusOutlined />} onClick={handleAdd}>
                    创建第一个分组
                  </Button>
                  <Button
                    icon={<ImportOutlined />}
                    onClick={() => navigate('/accounts?action=import')}
                  >
                    去导入账号
                  </Button>
                  <Button
                    icon={<CompassOutlined />}
                    onClick={() => openOnboardingDrawer('checklist')}
                  >
                    查看新手引导
                  </Button>
                </Flex>
              </div>
            )
          ) : (
            <Row gutter={[16, 16]}>
              {groups.map((group) => {
                const subAccounts = (group.accounts || []).filter(
                  (acc) => acc.id !== group.main_account_id
                );

                return (
                  <Col key={group.id} xs={24} sm={12} lg={8} xl={6}>
                    <Card
                      size="small"
                      className="hover-card"
                      hoverable
                      onClick={() => navigate(`/groups/${group.id}`)}
                      style={{
                        borderRadius: 12,
                        border: `1px solid ${token.colorBorderSecondary}`,
                        transition: 'all 0.2s',
                        height: '100%',
                        cursor: 'pointer',
                      }}
                      styles={{
                        body: { padding: '16px 16px 12px' },
                      }}
                    >
                      {/* 顶部: 分组名 + 操作 */}
                      <Flex justify="space-between" align="flex-start" style={{ marginBottom: 10 }}>
                        <Flex align="center" gap={8} style={{ flex: 1, minWidth: 0 }}>
                          <TeamOutlined style={{ color: '#722ed1', fontSize: 18, flexShrink: 0 }} />
                          <Tooltip title={group.name}>
                            <Text strong ellipsis style={{ fontSize: 13, maxWidth: '100%' }}>
                              {masked && group.name.includes('@') ? maskEmail(group.name) : group.name}
                            </Text>
                          </Tooltip>
                        </Flex>
                        <Dropdown
                          menu={{
                            items: [
                              {
                                key: 'edit',
                                icon: <EditOutlined />,
                                label: '编辑',
                                onClick: (e) => { e.domEvent.stopPropagation(); handleEdit(group); },
                              },
                              { type: 'divider' },
                              {
                                key: 'delete',
                                icon: <DeleteOutlined />,
                                label: '删除',
                                danger: true,
                                onClick: (e) => { e.domEvent.stopPropagation(); handleDelete(group.id); },
                              },
                            ],
                          }}
                          trigger={['click']}
                        >
                          <Button
                            type="text"
                            size="small"
                            icon={<MoreOutlined style={{ color: '#8c8c8c' }} />}
                            style={{ flexShrink: 0, marginLeft: 4 }}
                            onClick={(e) => e.stopPropagation()}
                          />
                        </Dropdown>
                      </Flex>

                      {/* 中部: 订阅状态 + 成员数 */}
                      <Flex gap={6} align="center" wrap style={{ marginBottom: 8 }}>
                        {(() => {
                          const mainAcc = (group.accounts || []).find(a => a.id === group.main_account_id);
                          return (
                            <>
                              {mainAcc?.subscription_status === 'ultra' && (
                                <Tag color="purple" style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px' }}>
                                  Ultra
                                </Tag>
                              )}
                              {mainAcc?.subscription_status === 'ultra' && mainAcc?.subscription_expiry && (
                                <Tag color="default" style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px' }}>
                                  重置于 {mainAcc.subscription_expiry}
                                </Tag>
                              )}
                            </>
                          );
                        })()}
                        {subAccounts.length > 0 && (
                          <Tag
                            color="default"
                            style={{ margin: 0, fontSize: 11, lineHeight: '18px', padding: '0 6px' }}
                          >
                            <UserOutlined style={{ marginRight: 3 }} />
                            {subAccounts.length} 个子号
                          </Tag>
                        )}
                      </Flex>

                      {/* 子号列表 (全部显示，含待接受) */}
                      {subAccounts.length > 0 && (
                        <Flex vertical gap={3} style={{ marginBottom: group.notes ? 8 : 4 }}>
                          {subAccounts.map((acc) => (
                            <Text
                              key={acc.id}
                              type="secondary"
                              ellipsis
                              style={{ fontSize: 11, paddingLeft: 4 }}
                            >
                              {acc.is_family_pending
                                ? <ClockCircleOutlined style={{ marginRight: 4, fontSize: 10, color: '#fa8c16' }} />
                                : <UserOutlined style={{ marginRight: 4, fontSize: 10 }} />}
                              {masked ? maskEmail(acc.email) : acc.email}
                              {acc.is_family_pending && (
                                <span style={{ color: '#fa8c16', marginLeft: 4, fontSize: 10 }}>待接受</span>
                              )}
                            </Text>
                          ))}
                        </Flex>
                      )}

                      {/* 底部: 备注 */}
                      {group.notes && (
                        <Text
                          type="secondary"
                          ellipsis
                          style={{ fontSize: 11, display: 'block', color: '#bfbfbf' }}
                        >
                          {group.notes}
                        </Text>
                      )}
                    </Card>
                  </Col>
                );
              })}
            </Row>
          )}
        </Spin>

        {/* 底部统计 */}
        {groups.length > 0 && (
          <Flex justify="flex-end" style={{ marginTop: 16 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              共 {groups.length} 个分组
            </Text>
          </Flex>
        )}
      </div>

      {/* 创建/编辑分组弹窗 */}
      <Modal
        title={editingGroup ? '编辑分组' : '创建分组'}
        open={modalVisible}
        onCancel={() => setModalVisible(false)}
        onOk={handleSubmit}
        okText="保存"
        cancelText="取消"
      >
        <Form form={form} layout="vertical" style={{ marginTop: 16 }}>
          {editingGroup && (
            <Form.Item
              name="name"
              label="分组名称"
              rules={[{ required: true, message: '请输入分组名称' }]}
            >
              <Input placeholder="如: 工作账号组" />
            </Form.Item>
          )}
          {!editingGroup && (
            <Form.Item
              name="main_account_id"
              label="选择主号"
              rules={[{ required: true, message: '请选择主号' }]}
            >
              <Select
                placeholder="选择一个账号作为主号"
                showSearch
                optionFilterProp="label"
                options={accounts
                  .filter((acc) => !acc.family_group_id)
                  .map((acc) => ({ label: acc.email, value: acc.id }))}
              />
            </Form.Item>
          )}
          <Form.Item name="notes" label="备注">
            <TextArea rows={3} placeholder="其他信息..." />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
};

export default GroupManagePage;
