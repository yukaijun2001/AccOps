import React, { useCallback, useEffect, useMemo, useRef, useState, type SyntheticEvent } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  Alert,
  Button,
  Drawer,
  Dropdown,
  Input,
  Select,
  Modal,
  Segmented,
  Table,
  Pagination,
  Tooltip,
  Flex,
  App,
  Typography,
  Radio,
  Tag as AntTag,
} from 'antd';
import type { TablePaginationConfig } from 'antd';
import type { FilterValue, SorterResult } from 'antd/es/table/interface';
import type { ResizeCallbackData } from 'react-resizable';
import {
  ApartmentOutlined,
  CompassOutlined,
  CreditCardOutlined,
  PlusOutlined,
  SearchOutlined,
  EnvironmentOutlined,
  EyeOutlined,
  EyeInvisibleOutlined,
  GlobalOutlined,
  ImportOutlined,
  DownloadOutlined,
  DeleteOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  SafetyOutlined,
  TagsOutlined,
  TagOutlined,
  UnorderedListOutlined,
} from '@ant-design/icons';
import {
  getAccounts,
  getGroupList,
  deleteAccount,
  batchDeleteAccounts,
  getTags,
  importAccounts,
  exportAccounts,
  getBrowserProfiles,
  createBrowserProfile,
  launchBrowser,
  stopBrowser,
  setAccountStatus,
  batchUpdateTags,
  batchUpdateRegion,
  batchCheckRegions,
  checkAccountRegion,
  batchCheckRecharges,
  checkAccountRecharge,
  cancelPasswordBatch,
  cancelDeviceSignoutBatch,
  getDeviceSignoutBatch,
  getPasswordBatch,
  listDeviceSignoutBatches,
  listPasswordBatches,
  retryDeviceSignoutBatch,
  retryPasswordBatch,
  startDeviceSignoutBatch,
  startPasswordBatch,
  type DeviceSignoutBatchItem,
  type DeviceSignoutBatchSnapshot,
  type ImportResult,
  type PasswordBatchItem,
  type PasswordBatchSnapshot,
} from '@/api';
import {
  ACCOUNT_STATUS_SUCCESS_TEXT,
  type AccountStatus,
} from '@/constants/accountStatus';
import { createAccountTableColumns, SELECTION_COLUMN_WIDTH } from '@/features/accountsTableColumns';
import {
  type AccountTableRow,
  type AccountsViewMode,
  buildFamilyFilterOptions,
  buildFlatAccountRows,
  buildGroupedAccountRows,
  collectExpandableRowKeys,
  flattenRealAccounts,
  formatGroupFilterValue,
  getFamilyGroupAccent,
  parseFamilyFilterValue,
} from '@/features/family/familyUtils';
import { REGION_FILTER_OPTIONS, VALID_REGION_FILTERS } from '@/features/region/regionUtils';
import { createDefaultBrowserProfile } from '@/features/browser/browserProfileDefaults';
import {
  RemoteDesktopModal,
  type RemoteDesktopTarget,
} from '@/features/browser/components/RemoteDesktopModal';
import {
  buildDeviceSignoutBatchRemoteDesktopTarget,
  buildPasswordBatchRemoteDesktopTarget,
  mapOpKeyToResumeAction,
} from '@/features/browser/remoteDesktop';
import {
  areNumberRecordsEqual,
  areNumberSetsEqual,
  buildBrowserRuntimeState,
  updateLoadingAccountSet,
  updateRunningAccountSet,
} from '@/features/browser/runtime';
import { useBrowserStatusSync } from '@/features/browser/useBrowserStatusSync';
import type { Account, Group, Tag } from '@/types';
import { shouldClearOpStateOnBrowserStop } from '@/types/automation';
import { getErrorMessage, getHttpStatus, isBrowserPoolBusyError } from '@/utils/http';
import { formatImportTruncationHint } from '@/utils/importResult';
import AccountModal from '@/components/AccountModal';
import TagManageModal from '@/components/TagManageModal';
import ResizableTitle from '@/components/ResizableTitle';
import { generateTOTP } from '@/utils/totp';
import { downloadAccountsTxt } from '@/utils/exportAccount';
import { maskEmail } from '@/utils/mask';
import { useAutomation, useAutomationEvents, useAutomationOpStates } from '@/contexts/automationContext';
import {
  useManualResumeReadiness,
  type ManualResumeCandidate,
} from '@/features/automation/useManualResumeReadiness';
import { pickActiveBatchSnapshot } from '@/features/automation/batchSnapshots';
import { useOnboarding } from '@/features/onboarding/onboardingContext';
import { IMPORT_FORMAT_SAMPLE } from '@/features/onboarding/onboardingUtils';
import { ChangePasswordModal } from '@/features/password/ChangePasswordModal';
import { PasswordBatchProgressDrawer } from '@/features/password/PasswordBatchProgressDrawer';
import { DeviceSignoutBatchProgressDrawer } from '@/features/device-signout/DeviceSignoutBatchProgressDrawer';
import { GroupOperationLogPanel } from '@/features/group-detail/components/GroupOperationLogPanel';
import { BatchStatusIsland } from '@/features/automation/BatchStatusIsland';

const { Text } = Typography;

// v8: 新增「新2fa」列展示换绑成功后的新 2FA 密钥，重置历史缓存列宽避免布局错位
const COLUMN_WIDTHS_STORAGE_KEY = 'accops:accounts-column-widths-v8';
const LEGACY_COLUMN_WIDTHS_KEYS = [
  'accops:accounts-column-widths',
  'accops:accounts-column-widths-v2',
  'accops:accounts-column-widths-v3',
  'accops:accounts-column-widths-v4',
  'accops:accounts-column-widths-v5',
  'accops:accounts-column-widths-v6',
  'accops:accounts-column-widths-v7',
];
const VIEW_MODE_STORAGE_KEY = 'accops:accounts-view-mode';
// localStorage 中保存的列宽超过默认值此倍数视为误拖, 回落默认值, 防止视觉异常
const MAX_COLUMN_WIDTH_FACTOR = 3;

function getInitialFamilyFilter(params: URLSearchParams): string {
  const groupParam = params.get('family_group');
  if (groupParam) {
    const id = Number(groupParam);
    if (Number.isInteger(id) && id > 0) return formatGroupFilterValue(id);
  }
  const roleParam = (params.get('family_role') || '').trim().toLowerCase();
  if (roleParam === 'owner' || roleParam === 'member' || roleParam === 'pending' || roleParam === 'ungrouped') {
    return `role:${roleParam}`;
  }
  if (params.get('owner_only') === 'true') {
    return 'role:owner';
  }
  return '';
}

const AccountsPage: React.FC = () => {
  const { message: msg } = App.useApp();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { refresh: refreshOnboarding, openDrawer: openOnboardingDrawer } = useOnboarding();
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalVisible, setModalVisible] = useState(false);
  const [editingAccount, setEditingAccount] = useState<Account | null>(null);
  const [searchText, setSearchText] = useState(() => searchParams.get('search') || '');
  const [regionFilter, setRegionFilter] = useState<string>(() => {
    const initial = (searchParams.get('region') || '').trim().toLowerCase();
    return VALID_REGION_FILTERS.has(initial) ? initial : '';
  });
  const [familyFilter, setFamilyFilter] = useState<string>(() => getInitialFamilyFilter(searchParams));
  const [groups, setGroups] = useState<Group[]>([]);
  const [viewMode, setViewMode] = useState<AccountsViewMode>(() => {
    try {
      const saved = localStorage.getItem(VIEW_MODE_STORAGE_KEY);
      return saved === 'grouped' ? 'grouped' : 'flat';
    } catch {
      return 'flat';
    }
  });
  const [expandedRowKeys, setExpandedRowKeys] = useState<string[]>([]);
  const [hoveredGroupId, setHoveredGroupId] = useState<number | null>(null);
  const [tags, setTags] = useState<Tag[]>([]);
  const [tagFilter, setTagFilter] = useState<number[]>([]);
  const [tagModalVisible, setTagModalVisible] = useState(false);
  const [masked, setMasked] = useState(false);
  const [currentPage, setCurrentPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);
  const [total, setTotal] = useState(0);
  const [unitTotal, setUnitTotal] = useState(0);
  const [groupedCount, setGroupedCount] = useState(0);
  const [ungroupedCount, setUngroupedCount] = useState(0);
  const [sortField, setSortField] = useState('created_at');
  const [sortOrder, setSortOrder] = useState<'asc' | 'desc'>('desc');

  // 导入
  const [importVisible, setImportVisible] = useState(false);
  const [importText, setImportText] = useState('');
  const [importLoading, setImportLoading] = useState(false);
  const [importResult, setImportResult] = useState<ImportResult | null>(null);

  // 浏览器状态
  const [browserRunning, setBrowserRunning] = useState<Set<number>>(new Set());
  const [browserLoading, setBrowserLoading] = useState<Set<number>>(new Set());
  const [profileMap, setProfileMap] = useState<Record<number, number>>({});
  const [remoteDesktopTarget, setRemoteDesktopTarget] = useState<RemoteDesktopTarget | null>(null);
  const [loginFailHints, setLoginFailHints] = useState<Record<number, string>>({});
  const [operationLogAccountId, setOperationLogAccountId] = useState<number | null>(null);

  // 地区检测与手动标记状态
  const [regionLoading, setRegionLoading] = useState<Set<number>>(new Set());
  const [rechargeLoading, setRechargeLoading] = useState<Set<number>>(new Set());
  const [statusUpdating, setStatusUpdating] = useState<Set<number>>(new Set());
  const [batchRegionProbing, setBatchRegionProbing] = useState(false);
  const [batchRechargeProbing, setBatchRechargeProbing] = useState(false);
  const [batchRegionMarking, setBatchRegionMarking] = useState(false);

  // 批量导出
  const [selectedRowKeys, setSelectedRowKeys] = useState<React.Key[]>([]);
  // 跨页保留选中账号的完整信息（解决后端分页导致 accounts 只含当前页的问题）
  const [selectedAccountsMap, setSelectedAccountsMap] = useState<Map<number, Account>>(() => new Map());
  const [exportLoading, setExportLoading] = useState(false);
  const [batchDeleteLoading, setBatchDeleteLoading] = useState(false);

  // 批量标签
  const [batchTagVisible, setBatchTagVisible] = useState(false);
  const [batchTagIds, setBatchTagIds] = useState<number[]>([]);
  const [batchTagMode, setBatchTagMode] = useState<'add' | 'replace' | 'remove'>('add');
  const [batchTagFromId, setBatchTagFromId] = useState<number | undefined>(undefined);
  const [batchTagLoading, setBatchTagLoading] = useState(false);

  // 单次 / 批量修改 Google 密码
  const [passwordModalTargets, setPasswordModalTargets] = useState<Account[]>([]);
  const [passwordModalKey, setPasswordModalKey] = useState(0);
  const [activePasswordBatch, setActivePasswordBatch] = useState<PasswordBatchSnapshot | null>(null);
  const [passwordDrawerOpen, setPasswordDrawerOpen] = useState(false);
  const [passwordBatchCancelling, setPasswordBatchCancelling] = useState(false);
  const [passwordBatchRetrying, setPasswordBatchRetrying] = useState(false);
  const lastBatchProgressRef = useRef<{ batchId: string; completed: number; status: string } | null>(null);

  // 批量登出除本设备外的 Google 设备
  const [activeSignoutBatch, setActiveSignoutBatch] = useState<DeviceSignoutBatchSnapshot | null>(null);
  const [signoutDrawerOpen, setSignoutDrawerOpen] = useState(false);
  const [signoutBatchCancelling, setSignoutBatchCancelling] = useState(false);
  const [signoutBatchRetrying, setSignoutBatchRetrying] = useState(false);
  const lastSignoutBatchProgressRef = useRef<{
    batchId: string;
    completed: number;
    status: string;
  } | null>(null);

  const loadBatchSnapshots = useCallback(async () => {
    const [passwordResult, signoutResult] = await Promise.allSettled([
      listPasswordBatches(),
      listDeviceSignoutBatches(),
    ]);

    if (passwordResult.status === 'fulfilled') {
      const latest = pickActiveBatchSnapshot(passwordResult.value.data?.batches);
      if (latest) {
        lastBatchProgressRef.current = {
          batchId: latest.batch_id,
          completed: latest.completed_count,
          status: latest.status,
        };
        setActivePasswordBatch(latest);
      } else {
        lastBatchProgressRef.current = null;
        setActivePasswordBatch(null);
        setPasswordDrawerOpen(false);
      }
    }

    if (signoutResult.status === 'fulfilled') {
      const latest = pickActiveBatchSnapshot(signoutResult.value.data?.batches);
      if (latest) {
        lastSignoutBatchProgressRef.current = {
          batchId: latest.batch_id,
          completed: latest.completed_count,
          status: latest.status,
        };
        setActiveSignoutBatch(latest);
      } else {
        lastSignoutBatchProgressRef.current = null;
        setActiveSignoutBatch(null);
        setSignoutDrawerOpen(false);
      }
    }
  }, []);

  const { execute: executeAutomation, clearOpState, cancel: cancelAutomation } = useAutomation();
  const automationOpStates = useAutomationOpStates();
  const shareGoogleOneRunningSet = useMemo(() => {
    const ids = new Set<number>();
    for (const [accountIdKey, state] of Object.entries(automationOpStates)) {
      if (state?.runningOpKey === 'family-share-one') {
        ids.add(Number(accountIdKey));
      }
    }
    return ids;
  }, [automationOpStates]);

  const operationLogAccount = useMemo(() => {
    if (operationLogAccountId === null) return null;
    return (
      accounts.find((item) => item.id === operationLogAccountId)
      ?? selectedAccountsMap.get(operationLogAccountId)
      ?? null
    );
  }, [operationLogAccountId, accounts, selectedAccountsMap]);

  const openOperationLog = useCallback((account: Account) => {
    setOperationLogAccountId(account.id);
  }, []);

  const handleCancelOperation = useCallback((accountId: number) => {
    cancelAutomation(accountId);
    msg.info('已请求取消任务');
  }, [cancelAutomation, msg]);

  const parsedFamilyFilter = useMemo(
    () => parseFamilyFilterValue(familyFilter),
    [familyFilter],
  );

  const loadGroups = useCallback(async () => {
    try {
      const { data } = await getGroupList();
      setGroups(data.groups ?? []);
    } catch { /* silent */ }
  }, []);

  const loadAccounts = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await getAccounts({
        search: searchText,
        page: currentPage,
        pageSize,
        sortBy: sortField,
        sortOrder,
        tagIds: tagFilter,
        region: regionFilter || undefined,
        familyRole: parsedFamilyFilter.familyRole,
        familyGroupId: parsedFamilyFilter.familyGroupId,
        viewMode,
      });
      setAccounts(data.accounts);
      setTotal(data.total);
      setUnitTotal(data.unit_total ?? data.total);
      setGroupedCount(data.grouped_count ?? 0);
      setUngroupedCount(data.ungrouped_count ?? 0);
    } catch {
      msg.error('加载账号失败');
    } finally {
      setLoading(false);
    }
  }, [
    currentPage,
    msg,
    pageSize,
    parsedFamilyFilter.familyGroupId,
    parsedFamilyFilter.familyRole,
    regionFilter,
    searchText,
    sortField,
    sortOrder,
    tagFilter,
    viewMode,
  ]);

  const loadTags = useCallback(async () => {
    try {
      const { data } = await getTags();
      setTags(data.tags);
    } catch { /* silent */ }
  }, []);

  const loadBrowserStatus = useCallback(async () => {
    try {
      const { data } = await getBrowserProfiles();
      const runtimeState = buildBrowserRuntimeState(data.profiles);
      setProfileMap((prev) => (areNumberRecordsEqual(prev, runtimeState.profileMap) ? prev : runtimeState.profileMap));
      setBrowserRunning((prev) => (areNumberSetsEqual(prev, runtimeState.runningAccountIds) ? prev : runtimeState.runningAccountIds));
    } catch { /* silent */ }
  }, []);

  useAutomationEvents({
    onSuccess: (_opKey, _message, accountId) => {
      setLoginFailHints((prev) => {
        if (!(accountId in prev)) return prev;
        const next = { ...prev };
        delete next[accountId];
        return next;
      });
      void loadAccounts();
      void loadGroups();
      void loadBrowserStatus();
    },
    onFail: (opKey, message, accountId) => {
      if (opKey === 'login') {
        setLoginFailHints((prev) => ({ ...prev, [accountId]: message }));
      }
      void loadAccounts();
      void loadBrowserStatus();
    },
    onError: () => {
      void loadBrowserStatus();
    },
  });

  useEffect(() => {
    void loadAccounts();
  }, [loadAccounts]);

  useEffect(() => {
    void loadTags();
    void loadGroups();
  }, [loadTags, loadGroups]);

  useEffect(() => {
    const paramRegion = (searchParams.get('region') || '').trim().toLowerCase();
    if (VALID_REGION_FILTERS.has(paramRegion)) {
      setRegionFilter(paramRegion);
      setCurrentPage(1);
    }
    const nextFamily = getInitialFamilyFilter(searchParams);
    if (nextFamily) {
      setFamilyFilter(nextFamily);
      setCurrentPage(1);
    }
    if (searchParams.get('action') === 'import') {
      setImportVisible(true);
      const nextParams = new URLSearchParams(searchParams);
      nextParams.delete('action');
      setSearchParams(nextParams, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  useEffect(() => {
    void loadBrowserStatus();
  }, [loadBrowserStatus]);

  useBrowserStatusSync(loadBrowserStatus, browserRunning.size > 0);

  // 页面加载或账号删除后重新同步进行中/近期的批量任务；
  // 后端已失效或已无账号关联的旧批次不会重新污染工具栏。
  useEffect(() => {
    void loadBatchSnapshots();
  }, [loadBatchSnapshots]);

  // 运行中改密任务轮询同步进度与本地账号列表
  const activeBatchId = activePasswordBatch?.batch_id ?? null;
  const activeBatchRunning = activePasswordBatch?.status === 'running';

  useEffect(() => {
    if (!activeBatchId || !activeBatchRunning) return;
    let cancelled = false;
    const poll = async () => {
      try {
        const { data } = await getPasswordBatch(activeBatchId);
        if (cancelled) return;
        setActivePasswordBatch(data);

        const prev = lastBatchProgressRef.current;
        const progressed =
          !prev ||
          prev.batchId !== data.batch_id ||
          prev.completed !== data.completed_count ||
          prev.status !== data.status;
        if (progressed) {
          lastBatchProgressRef.current = {
            batchId: data.batch_id,
            completed: data.completed_count,
            status: data.status,
          };
          void loadAccounts();
          void loadBrowserStatus();
        }
        if (prev?.status === 'running' && data.status !== 'running') {
          if (data.status === 'completed') {
            msg.success(`改密完成：全部成功 (${data.success_count}/${data.total})`);
          } else if (data.status === 'partial') {
            msg.warning(`改密完成：成功 ${data.success_count} 个，失败 ${data.failed_count} 个`);
          } else if (data.status === 'cancelled') {
            msg.info('改密任务已取消');
          } else {
            msg.warning(`改密失败 (${data.failed_count}/${data.total})，请查看详情`);
          }
        }
      } catch (error: unknown) {
        if (!cancelled && getHttpStatus(error) === 404) {
          lastBatchProgressRef.current = null;
          setActivePasswordBatch(null);
          setPasswordDrawerOpen(false);
        }
        // 轮询瞬时错误不打断下一次拉取
      }
    };
    const timer = setInterval(() => {
      void poll();
    }, 1500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [activeBatchId, activeBatchRunning, loadAccounts, loadBrowserStatus, msg]);

  const activeSignoutBatchId = activeSignoutBatch?.batch_id ?? null;
  const activeSignoutBatchRunning = activeSignoutBatch?.status === 'running';

  useEffect(() => {
    if (!activeSignoutBatchId || !activeSignoutBatchRunning) return;
    let cancelled = false;
    const poll = async () => {
      try {
        const { data } = await getDeviceSignoutBatch(activeSignoutBatchId);
        if (cancelled) return;
        setActiveSignoutBatch(data);

        const prev = lastSignoutBatchProgressRef.current;
        const progressed =
          !prev ||
          prev.batchId !== data.batch_id ||
          prev.completed !== data.completed_count ||
          prev.status !== data.status;
        if (progressed) {
          lastSignoutBatchProgressRef.current = {
            batchId: data.batch_id,
            completed: data.completed_count,
            status: data.status,
          };
          void loadAccounts();
          void loadBrowserStatus();
        }
        if (prev?.status === 'running' && data.status !== 'running') {
          if (data.status === 'completed') {
            msg.success(`批量登出完成：全部成功 (${data.success_count}/${data.total})`);
          } else if (data.status === 'partial') {
            msg.warning(`批量登出完成：成功 ${data.success_count} 个，失败 ${data.failed_count} 个`);
          } else if (data.status === 'cancelled') {
            msg.info('批量登出任务已取消');
          } else {
            msg.warning(`批量登出失败 (${data.failed_count}/${data.total})，请查看详情`);
          }
        }
      } catch (error: unknown) {
        if (!cancelled && getHttpStatus(error) === 404) {
          lastSignoutBatchProgressRef.current = null;
          setActiveSignoutBatch(null);
          setSignoutDrawerOpen(false);
        }
        // 轮询瞬时错误不打断下一次拉取
      }
    };
    const timer = setInterval(() => {
      void poll();
    }, 1500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [activeSignoutBatchId, activeSignoutBatchRunning, loadAccounts, loadBrowserStatus, msg]);

  const passwordRunningSet = useMemo(() => {
    const set = new Set<number>();
    if (activePasswordBatch?.status === 'running') {
      for (const item of activePasswordBatch.items) {
        if (item.status === 'running') {
          set.add(item.account_id);
        }
      }
    }
    return set;
  }, [activePasswordBatch]);

  // 批量改密中触发人机验证、浏览器已保留等待人工处理的账号
  const passwordNeedsManualSet = useMemo(() => {
    const set = new Set<number>();
    for (const item of activePasswordBatch?.items ?? []) {
      if (item.status === 'failed' && item.needs_manual) {
        set.add(item.account_id);
      }
    }
    return set;
  }, [activePasswordBatch]);

  const signoutNeedsManualSet = useMemo(() => {
    const set = new Set<number>();
    for (const item of activeSignoutBatch?.items ?? []) {
      if (item.status === 'failed' && item.needs_manual) {
        set.add(item.account_id);
      }
    }
    return set;
  }, [activeSignoutBatch]);

  const passwordManualCandidates = useMemo<ManualResumeCandidate[]>(() => {
    const candidates: ManualResumeCandidate[] = [];
    for (const item of activePasswordBatch?.items ?? []) {
      if (item.status !== 'failed' || !item.needs_manual || !browserRunning.has(item.account_id)) {
        continue
      }
      const profileId = item.profile_id ?? profileMap[item.account_id]
      if (profileId) {
        candidates.push({
          accountId: item.account_id,
          profileId,
          action: 'password-change',
        })
      }
    }
    return candidates
  }, [activePasswordBatch, browserRunning, profileMap]);

  const signoutManualCandidates = useMemo<ManualResumeCandidate[]>(() => {
    const candidates: ManualResumeCandidate[] = [];
    for (const item of activeSignoutBatch?.items ?? []) {
      if (item.status !== 'failed' || !item.needs_manual || !browserRunning.has(item.account_id)) {
        continue
      }
      const profileId = item.profile_id ?? profileMap[item.account_id]
      if (profileId) {
        candidates.push({
          accountId: item.account_id,
          profileId,
          action: 'signout-others',
        })
      }
    }
    return candidates
  }, [activeSignoutBatch, browserRunning, profileMap]);

  const passwordReadyToResumeSet = useManualResumeReadiness(passwordManualCandidates)
  const signoutReadyToResumeSet = useManualResumeReadiness(signoutManualCandidates)

  const tableRows = useMemo<AccountTableRow[]>(
    () => (viewMode === 'grouped' ? buildGroupedAccountRows(accounts) : buildFlatAccountRows(accounts)),
    [accounts, viewMode],
  );

  const allExpandableKeys = useMemo(
    () => (viewMode === 'grouped' ? collectExpandableRowKeys(tableRows) : []),
    [tableRows, viewMode],
  );

  useEffect(() => {
    if (viewMode === 'grouped') {
      setExpandedRowKeys(allExpandableKeys);
    } else {
      setExpandedRowKeys([]);
    }
  }, [allExpandableKeys, viewMode]);

  // accounts 重新加载后，用最新版本覆盖 map 中命中的条目（保证导出的是最新密码/TOTP/标签）
  useEffect(() => {
    if (selectedRowKeys.length === 0) return;
    setSelectedAccountsMap((prev) => {
      if (prev.size === 0) return prev;
      const keysSet = new Set(selectedRowKeys.map(Number));
      let changed = false;
      const next = new Map(prev);
      for (const a of flattenRealAccounts(tableRows)) {
        if (keysSet.has(a.id) && next.get(a.id) !== a) {
          next.set(a.id, a);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [tableRows, selectedRowKeys]);

  const handleViewModeChange = (nextMode: AccountsViewMode) => {
    setViewMode(nextMode);
    setCurrentPage(1);
    setHoveredGroupId(null);
    try {
      localStorage.setItem(VIEW_MODE_STORAGE_KEY, nextMode);
    } catch { /* ignore */ }
  };

  const handleFilterFamilyGroup = useCallback((groupId: number | null) => {
    setFamilyFilter(groupId ? formatGroupFilterValue(groupId) : '');
    setCurrentPage(1);
  }, []);

  const handleNavigateFamilyGroup = useCallback((groupId: number) => {
    navigate(`/groups/${groupId}`);
  }, [navigate]);

  const allExpanded = allExpandableKeys.length > 0 && expandedRowKeys.length >= allExpandableKeys.length;

  const familyFilterOptions = useMemo(
    () => buildFamilyFilterOptions(groups, masked),
    [groups, masked],
  );

  const handleLaunchAndLogin = async (record: Account) => {
    const accountId = record.id;
    setBrowserLoading((prev) => updateLoadingAccountSet(prev, accountId, true));
    try {
      setLoginFailHints((prev) => {
        if (!(accountId in prev)) return prev;
        const next = { ...prev };
        delete next[accountId];
        return next;
      });
      let profileId = profileMap[accountId];
      if (!profileId) {
        const res = await createBrowserProfile(createDefaultBrowserProfile(accountId, record.email));
        profileId = res.data.id;
        setProfileMap((prev) => ({ ...prev, [accountId]: profileId }));
      }
      await launchBrowser(profileId);
      setBrowserRunning((prev) => updateRunningAccountSet(prev, accountId, true));
      void loadBrowserStatus();
      msg.success('浏览器已启动，开始自动登录...');

      // 通过 WebSocket 触发自动登录（不显示日志）
      executeAutomation(accountId, 'login');
      setOperationLogAccountId(accountId);
    } catch (error: unknown) {
      if (isBrowserPoolBusyError(error)) {
        msg.warning({
          content: getErrorMessage(error, '浏览器并发已满或内存不足，请稍候重试'),
          duration: 6,
        });
      } else {
        msg.error(getErrorMessage(error, '启动失败'));
      }
      void loadBrowserStatus();
    } finally {
      setBrowserLoading((prev) => updateLoadingAccountSet(prev, accountId, false));
    }
  };

  const handleStopBrowser = async (accountId: number) => {
    const profileId = profileMap[accountId];
    if (!profileId) return;
    setBrowserLoading((prev) => updateLoadingAccountSet(prev, accountId, true));
    try {
      await stopBrowser(profileId);
      setBrowserRunning((prev) => updateRunningAccountSet(prev, accountId, false));
      if (shouldClearOpStateOnBrowserStop(automationOpStates[accountId])) {
        clearOpState(accountId);
      }
      setLoginFailHints((prev) => {
        if (!(accountId in prev)) return prev;
        const next = { ...prev };
        delete next[accountId];
        return next;
      });
      msg.success('浏览器已停止');
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '停止失败'));
      void loadBrowserStatus();
    } finally {
      setBrowserLoading((prev) => updateLoadingAccountSet(prev, accountId, false));
    }
  };

  const handleOpenRemoteDesktopFromSignoutBatch = (item: DeviceSignoutBatchItem) => {
    setRemoteDesktopTarget(
      buildDeviceSignoutBatchRemoteDesktopTarget(
        item,
        activeSignoutBatch,
        profileMap[item.account_id] ?? null,
      ),
    );
  };

  const handleOpenRemoteDesktop = (record: Account, hint?: string) => {
    if (!hint && !loginFailHints[record.id] && activeSignoutBatch) {
      const pendingManualSignoutItem = activeSignoutBatch.items.find(
        (item) =>
          item.account_id === record.id
          && item.status === 'failed'
          && item.needs_manual,
      );
      if (pendingManualSignoutItem) {
        handleOpenRemoteDesktopFromSignoutBatch(pendingManualSignoutItem);
        return;
      }
    }
    if (!hint && !loginFailHints[record.id] && activePasswordBatch) {
      const pendingManualPasswordItem = activePasswordBatch.items.find(
        (item) =>
          item.account_id === record.id &&
          item.status === 'failed' &&
          item.needs_manual,
      );
      if (pendingManualPasswordItem) {
        handleOpenRemoteDesktopFromBatch(pendingManualPasswordItem);
        return;
      }
    }
    const opState = automationOpStates[record.id];
    const extraAction =
      typeof opState?.resultExtra?.resume_action === 'string'
        ? mapOpKeyToResumeAction(opState.resultExtra.resume_action)
        : undefined;
    const resumeAction = extraAction ?? mapOpKeyToResumeAction(opState?.lastOpKey) ?? 'login';
    setRemoteDesktopTarget({
      accountId: record.id,
      profileId: profileMap[record.id] ?? null,
      email: record.email,
      hint: hint ?? null,
      resumeAction,
    });
  };

  const resolveAccountForPasswordModal = useCallback(
    (accountId: number, email?: string | null): Account => {
      const found =
        accounts.find((a) => a.id === accountId) ?? selectedAccountsMap.get(accountId);
      if (found) return found;
      return {
        id: accountId,
        email: email || '',
        password: '',
        recovery_email: '',
        totp_secret: '',
        notes: '',
        created_at: '',
        updated_at: '',
      } as Account;
    },
    [accounts, selectedAccountsMap],
  );

  const handleSignoutBatchStarted = (batch: DeviceSignoutBatchSnapshot) => {
    lastSignoutBatchProgressRef.current = {
      batchId: batch.batch_id,
      completed: batch.completed_count,
      status: batch.status,
    };
    setActiveSignoutBatch(batch);
    setSignoutDrawerOpen(true);
  };

  const handleResumeLogin = async (accountId: number, target?: RemoteDesktopTarget) => {
    if (target?.resumeAction === 'password-change') {
      const batchId = target.passwordBatchId ?? activePasswordBatch?.batch_id ?? null;
      if (batchId) {
        setPasswordBatchRetrying(true);
        try {
          const { data } = await retryPasswordBatch(batchId, [accountId]);
          handlePasswordBatchStarted(data);
          msg.success('已继续执行修改密码，正在从当前页面续跑...');
          return;
        } catch (error: unknown) {
          if (getHttpStatus(error) === 404) {
            if (activePasswordBatch?.mode === 'random_each') {
              const { data } = await startPasswordBatch({
                account_ids: [accountId],
                mode: 'random_each',
                length: activePasswordBatch.password_length,
                auto_close_browser: activePasswordBatch.auto_close_browser,
              });
              handlePasswordBatchStarted(data);
              msg.success('已重新启动修改密码任务...');
              return;
            }
            msg.warning('原改密任务已过期，请重新确认新密码后继续');
            openChangePasswordFor([resolveAccountForPasswordModal(accountId, target.email)]);
            return;
          }
          msg.error(getErrorMessage(error, '继续改密失败'));
          throw error;
        } finally {
          setPasswordBatchRetrying(false);
        }
      }
    }

    if (target?.resumeAction === 'signout-others' && target.signoutBatchId) {
      setSignoutBatchRetrying(true);
      try {
        const { data } = await retryDeviceSignoutBatch(target.signoutBatchId, [accountId]);
        handleSignoutBatchStarted(data);
        msg.success('已继续批量登出任务，正在从当前页面续跑...');
        return;
      } catch (error: unknown) {
        if (getHttpStatus(error) === 404) {
          try {
            const { data } = await startDeviceSignoutBatch({
              account_ids: [accountId],
              auto_close_browser: activeSignoutBatch?.auto_close_browser ?? true,
            });
            handleSignoutBatchStarted(data);
            msg.success('原批量登出任务已过期，已重新启动该账号...');
            return;
          } catch (fallbackError: unknown) {
            msg.error(getErrorMessage(fallbackError, '继续批量登出失败'));
            throw fallbackError;
          }
        }
        msg.error(getErrorMessage(error, '继续批量登出失败'));
        throw error;
      } finally {
        setSignoutBatchRetrying(false);
      }
    }

    setLoginFailHints((prev) => {
      if (!(accountId in prev)) return prev;
      const next = { ...prev };
      delete next[accountId];
      return next;
    });
    if (target?.resumeAction === 'payments-country') {
      msg.info('正在继续改美区，请稍候...');
      executeAutomation(accountId, 'payments-country', {}, 'payments-country');
      return;
    }
    if (target?.resumeAction === 'payments-close-profile') {
      msg.info('正在继续关闭支付资料，请稍候...');
      executeAutomation(accountId, 'payments-close-profile', {}, 'payments-close-profile');
      return;
    }
    if (target?.resumeAction === 'oauth') {
      msg.info('正在继续 OAuth 授权，请稍候...');
      executeAutomation(accountId, 'oauth', {}, 'oauth');
      return;
    }
    if (target?.resumeAction === 'rebind-2fa') {
      msg.info('正在继续换绑 2FA，请稍候...');
      executeAutomation(accountId, 'rebind-2fa', {}, 'rebind-2fa');
      return;
    }
    if (target?.resumeAction === 'signout-others') {
      msg.info('正在继续登出其他设备，请稍候...');
      executeAutomation(accountId, 'signout-others', {}, 'signout-others');
      return;
    }
    msg.info('正在继续登录，请稍候...');
    executeAutomation(accountId, 'login', {}, 'login');
  };

  const handleAdd = () => { setEditingAccount(null); setModalVisible(true); };
  const handleEdit = (record: Account) => { setEditingAccount(record); setModalVisible(true); };

  const openChangePasswordFor = useCallback((targets: Account[]) => {
    if (targets.length === 0) {
      msg.warning('请先勾选要修改密码的账号');
      return;
    }
    setPasswordModalTargets(targets);
    setPasswordModalKey((k) => k + 1);
  }, [msg]);

  const handleOpenBatchChangePassword = () => {
    const selected: Account[] = [];
    const fallbackById = new Map(accounts.map((a) => [a.id, a]));
    for (const key of selectedRowKeys) {
      const id = Number(key);
      const acc = selectedAccountsMap.get(id) ?? fallbackById.get(id);
      if (acc) selected.push(acc);
    }
    openChangePasswordFor(selected);
  };

  const handlePasswordBatchStarted = (batch: PasswordBatchSnapshot) => {
    lastBatchProgressRef.current = {
      batchId: batch.batch_id,
      completed: batch.completed_count,
      status: batch.status,
    };
    setActivePasswordBatch(batch);
    setPasswordDrawerOpen(true);
  };

  const handleCancelPasswordBatch = async (batchId: string) => {
    setPasswordBatchCancelling(true);
    try {
      await cancelPasswordBatch(batchId);
      msg.info('已发送取消指令，正在停止改密任务...');
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '取消任务失败'));
    } finally {
      setPasswordBatchCancelling(false);
    }
  };

  const handleRetryFailedPasswordItems = async (items: PasswordBatchItem[]) => {
    if (items.length === 0) return;
    const accountIds = items.map((i) => i.account_id);
    if (activePasswordBatch) {
      setPasswordBatchRetrying(true);
      try {
        const { data } = await retryPasswordBatch(activePasswordBatch.batch_id, accountIds);
        handlePasswordBatchStarted(data);
        msg.success(`已重新启动 ${items.length} 个账号的改密任务`);
        return;
      } catch (error: unknown) {
        if (getHttpStatus(error) === 404) {
          if (activePasswordBatch.mode === 'random_each') {
            try {
              const { data } = await startPasswordBatch({
                account_ids: accountIds,
                mode: 'random_each',
                length: activePasswordBatch.password_length,
                auto_close_browser: activePasswordBatch.auto_close_browser,
              });
              handlePasswordBatchStarted(data);
              msg.success(`已重新启动 ${items.length} 个账号的改密任务`);
              return;
            } catch (fallbackError: unknown) {
              msg.error(getErrorMessage(fallbackError, '重试失败'));
              return;
            }
          }
          // 原批次已过期且为统一/手动密码模式：回退到弹窗让用户确认或生成新密码
        } else {
          msg.error(getErrorMessage(error, '重试失败'));
          return;
        }
      } finally {
        setPasswordBatchRetrying(false);
      }
    }
    const retryAccounts: Account[] = items.map(
      (item) => resolveAccountForPasswordModal(item.account_id, item.email),
    );
    openChangePasswordFor(retryAccounts);
  };

  const handleOpenBatchDeviceSignout = () => {
    const selected: Account[] = [];
    const fallbackById = new Map(accounts.map((account) => [account.id, account]));
    for (const key of selectedRowKeys) {
      const id = Number(key);
      const account = selectedAccountsMap.get(id) ?? fallbackById.get(id);
      if (account) selected.push(account);
    }
    if (selected.length === 0) {
      msg.warning('请先勾选要登出其他设备的账号');
      return;
    }
    Modal.confirm({
      title: `批量登出其他设备（${selected.length} 个账号）`,
      content: (
        <div style={{ lineHeight: 1.7, fontSize: 13 }}>
          <p style={{ marginBottom: 6 }}>
            将按浏览器并发设置并行执行（默认无上限），每个账号都只登出其他设备，并保留该账号当前浏览器里的登录会话。
          </p>
          <p style={{ marginBottom: 6 }}>
            每个账号独立记录进度与结果；触发人机验证时会保留对应浏览器和人工验证入口，其他账号继续执行。
          </p>
          <p style={{ marginBottom: 0 }}>
            关闭进度面板不会中断后台任务，刷新页面后仍可继续查看。
          </p>
        </div>
      ),
      okText: `开始批量登出（${selected.length}）`,
      cancelText: '取消',
      onOk: async () => {
        try {
          const { data } = await startDeviceSignoutBatch({
            account_ids: selected.map((account) => account.id),
            auto_close_browser: true,
          });
          handleSignoutBatchStarted(data);
          msg.success(`已启动 ${selected.length} 个账号的并行登出任务`);
        } catch (error: unknown) {
          msg.error(getErrorMessage(error, '启动批量登出失败'));
          throw error;
        }
      },
    });
  };

  const handleCancelSignoutBatch = async (batchId: string) => {
    setSignoutBatchCancelling(true);
    try {
      await cancelDeviceSignoutBatch(batchId);
      msg.info('已发送取消指令，正在停止批量登出任务...');
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '取消批量登出任务失败'));
    } finally {
      setSignoutBatchCancelling(false);
    }
  };

  const handleRetryFailedSignoutItems = async (items: DeviceSignoutBatchItem[]) => {
    if (items.length === 0 || !activeSignoutBatch) return;
    const accountIds = items.map((item) => item.account_id);
    setSignoutBatchRetrying(true);
    try {
      const { data } = await retryDeviceSignoutBatch(activeSignoutBatch.batch_id, accountIds);
      handleSignoutBatchStarted(data);
      msg.success(`已重新启动 ${items.length} 个账号的登出任务`);
    } catch (error: unknown) {
      if (getHttpStatus(error) === 404) {
        try {
          const { data } = await startDeviceSignoutBatch({
            account_ids: accountIds,
            auto_close_browser: activeSignoutBatch.auto_close_browser,
          });
          handleSignoutBatchStarted(data);
          msg.success(`已重新启动 ${items.length} 个账号的登出任务`);
        } catch (fallbackError: unknown) {
          msg.error(getErrorMessage(fallbackError, '重试批量登出失败'));
        }
      } else {
        msg.error(getErrorMessage(error, '重试批量登出失败'));
      }
    } finally {
      setSignoutBatchRetrying(false);
    }
  };

  const handleOpenSignoutManualVerify = (accountId: number) => {
    const manualItem = activeSignoutBatch?.items.find(
      (item) => item.account_id === accountId && item.status === 'failed' && item.needs_manual,
    );
    if (manualItem) {
      handleOpenRemoteDesktopFromSignoutBatch(manualItem);
    }
  };

  const handleOpenRemoteDesktopFromBatch = (item: PasswordBatchItem) => {
    setRemoteDesktopTarget(
      buildPasswordBatchRemoteDesktopTarget(
        item,
        activePasswordBatch,
        profileMap[item.account_id] ?? null,
      ),
    );
  };
  const handleOpenPasswordManualVerify = (accountId: number) => {
    const manualItem = activePasswordBatch?.items.find(
      (item) => item.account_id === accountId && item.status === 'failed' && item.needs_manual,
    );
    if (manualItem) {
      handleOpenRemoteDesktopFromBatch(manualItem);
      return;
    }
    const account = accounts.find((a) => a.id === accountId);
    if (account) handleOpenRemoteDesktop(account);
  };

  const startBrowserAutomation = async (
    account: Account,
    action: 'rebind-2fa' | 'signout-others',
    startMessage: string,
  ) => {
    const accountId = account.id;
    if (!browserRunning.has(accountId)) {
      setBrowserLoading((prev) => updateLoadingAccountSet(prev, accountId, true));
      try {
        let profileId = profileMap[accountId];
        if (!profileId) {
          const res = await createBrowserProfile(createDefaultBrowserProfile(accountId, account.email));
          profileId = res.data.id;
          setProfileMap((prev) => ({ ...prev, [accountId]: profileId }));
        }
        await launchBrowser(profileId);
        setBrowserRunning((prev) => updateRunningAccountSet(prev, accountId, true));
        void loadBrowserStatus();
      } catch (error: unknown) {
        if (isBrowserPoolBusyError(error)) {
          msg.warning({
            content: getErrorMessage(error, '浏览器并发已满或内存不足，请稍候重试'),
            duration: 6,
          });
        } else {
          msg.error(getErrorMessage(error, '启动浏览器失败'));
        }
        void loadBrowserStatus();
        return;
      } finally {
        setBrowserLoading((prev) => updateLoadingAccountSet(prev, accountId, false));
      }
    }
    setLoginFailHints((prev) => {
      if (!(accountId in prev)) return prev;
      const next = { ...prev };
      delete next[accountId];
      return next;
    });
    msg.info(startMessage);
    setOperationLogAccountId(accountId);
    executeAutomation(accountId, action, {}, action);
  };

  const startRebind2FA = async (account: Account) => {
    await startBrowserAutomation(
      account,
      'rebind-2fa',
      '开始换绑 2FA，可在操作进展中查看步骤...',
    );
  };

  const startSignoutOtherDevices = async (account: Account) => {
    await startBrowserAutomation(
      account,
      'signout-others',
      '开始登出其他设备，可在操作进展中查看步骤...',
    );
  };

  const handleRebind2FA = (account: Account) => {
    if (!account.totp_secret) {
      msg.warning('该账号未配置 2FA 密钥，无法换绑');
      return;
    }
    Modal.confirm({
      title: '换绑 Google Authenticator 2FA',
      content: (
        <div style={{ lineHeight: 1.7, fontSize: 13 }}>
          <p style={{ marginBottom: 6 }}>
            将自动进入 Google 安全设置 → Authenticator → Change authenticator app，读取新的 setup key 并完成验证。
          </p>
          <p style={{ marginBottom: 6 }}>
            仅当 Google 明确确认换绑成功后，才会用新密钥覆盖本地 2FA 密钥；失败、超时或人机验证都不会改动旧密钥。
          </p>
          <p style={{ marginBottom: 0 }}>
            若中途触发人机验证，请按提示打开远程桌面完成验证，再点击「继续换绑 2FA」。
          </p>
        </div>
      ),
      okText: '开始换绑 2FA',
      cancelText: '取消',
      onOk: async () => {
        await startRebind2FA(account);
      },
    });
  };

  const handleSignoutOtherDevices = (account: Account) => {
    Modal.confirm({
      title: '登出其他设备',
      content: (
        <div style={{ lineHeight: 1.7, fontSize: 13 }}>
          <p style={{ marginBottom: 6 }}>
            将自动进入 Google「您的设备」页面，逐个登出其他活跃设备，并保留当前浏览器里的登录会话。
          </p>
          <p style={{ marginBottom: 6 }}>
            当前会话会再次校验并跳过；若 Google 要求重新验证或人机验证，请打开远程桌面完成后再点击「继续登出其他设备」。
          </p>
          <p style={{ marginBottom: 0 }}>
            完成后会返回设备列表复核；若某台设备登出后仍显示活跃，会自动停止，不会反复点击。
          </p>
        </div>
      ),
      okText: '开始登出其他设备',
      cancelText: '取消',
      onOk: async () => {
        await startSignoutOtherDevices(account);
      },
    });
  };

  const handleDelete = (id: number) => {
    Modal.confirm({
      title: '确认删除', content: '确定要删除这个账号吗？',
      okText: '删除', okType: 'danger', cancelText: '取消',
      onOk: async () => {
        try {
          await deleteAccount(id);
          msg.success('已删除');
          setSelectedRowKeys((prev) => prev.filter((k) => Number(k) !== id));
          setSelectedAccountsMap((prev) => {
            if (!prev.has(id)) return prev;
            const next = new Map(prev);
            next.delete(id);
            return next;
          });
          void loadAccounts();
          void loadBatchSnapshots();
          void loadGroups();
          void refreshOnboarding({ silent: true });
        } catch { msg.error('删除失败'); }
      },
    });
  };

  const handleBatchDelete = () => {
    const ids = Array.from(
      new Set(
        selectedRowKeys
          .map(Number)
          .filter((id) => Number.isInteger(id) && id > 0),
      ),
    );
    if (ids.length === 0) {
      msg.warning('请先勾选要删除的账号');
      return;
    }

    const idSet = new Set(ids);
    const selectedAccounts = ids
      .map((id) => selectedAccountsMap.get(id) ?? accounts.find((account) => account.id === id))
      .filter((account): account is Account => Boolean(account));
    const previewEmails = selectedAccounts
      .slice(0, 5)
      .map((account) => (masked ? maskEmail(account.email) : account.email));
    const selectedOnCurrentPage = accounts.length > 0 && accounts.every((account) => idSet.has(account.id));

    Modal.confirm({
      title: `确认删除选中的 ${ids.length} 个账号？`,
      width: 520,
      content: (
        <div>
          <Text type="secondary">
            将永久删除这些账号，并移除其标签绑定、家庭组关联和浏览器 Profile 配置，此操作不可恢复。
          </Text>
          {previewEmails.length > 0 ? (
            <div
              style={{
                marginTop: 10,
                padding: '8px 10px',
                borderRadius: 6,
                background: 'rgba(0, 0, 0, 0.03)',
                wordBreak: 'break-all',
              }}
            >
              {previewEmails.join('、')}
              {ids.length > previewEmails.length ? ` 等 ${ids.length} 个账号` : ''}
            </div>
          ) : null}
        </div>
      ),
      okText: `删除 ${ids.length} 个账号`,
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        setBatchDeleteLoading(true);
        try {
          const { data } = await batchDeleteAccounts(ids);
          if (data.missing_count > 0 || data.deleted_count === 0) {
            msg.warning(data.message);
          } else {
            msg.success(data.message);
          }
          setSelectedRowKeys([]);
          setSelectedAccountsMap(new Map());
          if (selectedOnCurrentPage && currentPage > 1) {
            setCurrentPage(1);
          } else {
            void loadAccounts();
          }
          void loadBatchSnapshots();
          void loadGroups();
          void loadBrowserStatus();
          void refreshOnboarding({ silent: true });
        } catch (error: unknown) {
          msg.error(getErrorMessage(error, '批量删除失败'));
        } finally {
          setBatchDeleteLoading(false);
        }
      },
    });
  };

  const handleStatusChange = async (id: number, status: AccountStatus) => {
    setStatusUpdating((prev) => updateLoadingAccountSet(prev, id, true));
    try {
      await setAccountStatus(id, status);
      msg.success(ACCOUNT_STATUS_SUCCESS_TEXT[status]);
      void loadAccounts();
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '更新账号状态失败'));
    } finally {
      setStatusUpdating((prev) => updateLoadingAccountSet(prev, id, false));
    }
  };

  const handleCheckSingleRegion = async (record: Account) => {
    const id = record.id;
    setRegionLoading((prev) => updateLoadingAccountSet(prev, id, true));
    try {
      const { data } = await checkAccountRegion(id);
      if (data.status === 'detected' || data.status === 'no_profile') {
        msg.success(`${record.email}：${data.message}`);
        void loadAccounts();
        void refreshOnboarding({ silent: true });
      } else {
        msg.warning(`${record.email}：${data.message}`);
      }
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '检测地区失败'));
    } finally {
      setRegionLoading((prev) => updateLoadingAccountSet(prev, id, false));
    }
  };

  const handleShareGoogleOne = (record: Account) => {
    if (!record.has_cookies && !browserRunning.has(record.id)) {
      msg.warning('请先登录主号或启动浏览器后再开启 Google One 家庭共享');
      return;
    }
    executeAutomation(record.id, 'family-share-one', {}, 'family-share-one');
  };

  const handleBatchCheckRegion = async () => {
    if (batchRegionProbing) return;
    const ids = selectedRowKeys.map(Number);
    setBatchRegionProbing(true);
    try {
      const { data } = await batchCheckRegions(
        ids.length > 0
          ? { accountIds: ids, onlyUnknown: false }
          : { onlyUnknown: true },
      );
      if (data.total === 0) {
        msg.info(data.message);
      } else if (data.us_count + data.other_count + data.no_profile_count > 0) {
        msg.success(data.message);
        void loadAccounts();
        void refreshOnboarding({ silent: true });
      } else {
        msg.warning(data.message);
      }
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '批量检测地区失败'));
    } finally {
      setBatchRegionProbing(false);
    }
  };

  const handleCheckSingleRecharge = async (record: Account) => {
    const id = record.id;
    setRechargeLoading((prev) => updateLoadingAccountSet(prev, id, true));
    try {
      const { data } = await checkAccountRecharge(id);
      if (data.status === 'supported') {
        msg.success(`${record.email}：${data.message}`);
      } else if (data.status === 'unsupported') {
        msg.warning(`${record.email}：${data.message}`);
      } else if (data.status === 'no_login' || data.status === 'auth_expired') {
        msg.warning(`${record.email}：${data.message}`);
      } else {
        msg.error(`${record.email}：${data.message}`);
      }
      void loadAccounts();
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '检测充值支持失败'));
    } finally {
      setRechargeLoading((prev) => updateLoadingAccountSet(prev, id, false));
    }
  };

  const handleBatchCheckRecharge = async () => {
    if (batchRechargeProbing) return;
    const ids = selectedRowKeys
      .map(Number)
      .filter((id) => Number.isInteger(id) && id > 0);
    const selectedIds = ids.length > 0 ? ids : undefined;
    setBatchRechargeProbing(true);
    try {
      const { data } = await batchCheckRecharges(
        selectedIds
          ? { accountIds: selectedIds, onlyUnknown: false }
          : { onlyUnknown: true },
      );
      if (data.total === 0) {
        msg.info(data.message);
      } else if (data.supported_count + data.unsupported_count > 0) {
        msg.success(data.message);
        void loadAccounts();
      } else {
        msg.warning(data.message);
      }
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '批量检测充值支持失败'));
    } finally {
      setBatchRechargeProbing(false);
    }
  };

  const handleBatchSetRegion = async (regionCode: string) => {
    const ids = selectedRowKeys.map(Number);
    if (ids.length === 0) {
      msg.warning('请先勾选要标记地区的账号');
      return;
    }
    setBatchRegionMarking(true);
    try {
      const { data } = await batchUpdateRegion(ids, regionCode);
      msg.success(data.message);
      void loadAccounts();
      void refreshOnboarding({ silent: true });
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '更新地区标记失败'));
    } finally {
      setBatchRegionMarking(false);
    }
  };

  const writeClipboard = (text: string, successMsg: string) => {
    navigator.clipboard.writeText(text).then(
      () => msg.success(successMsg),
      () => msg.error('复制失败，请检查浏览器剪贴板权限'),
    );
  };

  const copyToClipboard = (text: string, label: string) => {
    writeClipboard(text, `${label}已复制`);
  };

  const copyFullAccount = (record: Account) => {
    const parts = [record.email, record.password, record.recovery_email || '', record.totp_secret || ''];
    writeClipboard(parts.join('----'), '账号信息已复制');
  };

  const copyTOTPCode = (secret: string) => {
    try {
      const { code } = generateTOTP(secret);
      writeClipboard(code, `2FA 验证码已复制: ${code}`);
    } catch {
      msg.error('生成验证码失败');
    }
  };

  const handleExportSingle = async (account: Account) => {
    try {
      const { data } = await exportAccounts({ accountIds: [account.id] });
      const latest = data.accounts[0] ?? account;
      downloadAccountsTxt([latest], { scope: 'single' });
      msg.success('已导出 1 个邮箱 (.txt)');
    } catch {
      downloadAccountsTxt([account], { scope: 'single' });
      msg.success('已导出 1 个邮箱 (.txt)');
    }
  };

  const handleExportAll = async () => {
    setExportLoading(true);
    try {
      const { data } = await exportAccounts({
        sortBy: sortField,
        sortOrder,
      });
      if (data.accounts.length === 0) {
        msg.warning('当前没有可导出的邮箱');
        return;
      }
      downloadAccountsTxt(data.accounts, { scope: 'all' });
      msg.success(`已导出全部 ${data.accounts.length} 个邮箱 (.txt)`);
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '导出所有邮箱失败'));
    } finally {
      setExportLoading(false);
    }
  };

  const handleExportFiltered = async () => {
    setExportLoading(true);
    try {
      const { data } = await exportAccounts({
        search: searchText,
        sortBy: sortField,
        sortOrder,
        tagIds: tagFilter,
        region: regionFilter || undefined,
        familyRole: parsedFamilyFilter.familyRole,
        familyGroupId: parsedFamilyFilter.familyGroupId,
      });
      if (data.accounts.length === 0) {
        msg.warning('当前筛选条件下没有可导出的邮箱');
        return;
      }
      downloadAccountsTxt(data.accounts, { scope: 'filtered' });
      msg.success(`已导出当前筛选结果 ${data.accounts.length} 个邮箱 (.txt)`);
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '导出筛选结果失败'));
    } finally {
      setExportLoading(false);
    }
  };

  const selectedAccountTags = useMemo(() => {
    const tagMap = new Map<number, Tag>();
    for (const key of selectedRowKeys) {
      const acc = selectedAccountsMap.get(Number(key));
      if (!acc) continue;
      for (const t of acc.tags ?? []) {
        tagMap.set(t.id, t);
      }
    }
    return Array.from(tagMap.values());
  }, [selectedAccountsMap, selectedRowKeys]);

  const handleExportSelected = async () => {
    const ids = selectedRowKeys.map(Number).filter((id) => Number.isFinite(id));
    if (ids.length === 0) {
      msg.warning('请先勾选要导出的账号');
      return;
    }
    setExportLoading(true);
    try {
      const { data } = await exportAccounts({ accountIds: ids });
      if (data.accounts.length === 0) {
        msg.warning('所选账号均已不存在，无法导出');
        return;
      }
      downloadAccountsTxt(data.accounts, { scope: 'selected' });
      const missing = ids.length - data.accounts.length;
      if (missing > 0) {
        msg.warning(`已导出 ${data.accounts.length} 个，另有 ${missing} 个无法定位（已被删除？）`);
      } else {
        msg.success(`已导出 ${data.accounts.length} 个邮箱 (.txt)`);
      }
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '导出已选账号失败'));
    } finally {
      setExportLoading(false);
    }
  };

  const handleBatchTagSubmit = async () => {
    if (batchTagIds.length === 0) {
      msg.warning('请选择标签');
      return;
    }
    if (batchTagMode === 'replace' && !batchTagFromId) {
      msg.warning('请选择要替换的原标签');
      return;
    }
    const ids = selectedRowKeys.map(Number);
    if (ids.length === 0) return;
    setBatchTagLoading(true);
    try {
      const { data } = await batchUpdateTags(ids, batchTagIds, batchTagMode, batchTagFromId);
      msg.success(data.message);
      setBatchTagVisible(false);
      setBatchTagIds([]);
      setBatchTagFromId(undefined);
      void loadAccounts();
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '操作失败'));
    } finally {
      setBatchTagLoading(false);
    }
  };

  const handleTableChange = (
    _pagination: TablePaginationConfig,
    _filters: Record<string, FilterValue | null>,
    sorter: SorterResult<AccountTableRow> | SorterResult<AccountTableRow>[],
  ) => {
    const s = Array.isArray(sorter) ? sorter[0] : sorter;
    if (s.field && s.order) {
      setSortField(s.field as string);
      setSortOrder(s.order === 'ascend' ? 'asc' : 'desc');
    } else {
      // 取消排序时恢复默认
      setSortField('created_at');
      setSortOrder('desc');
    }
    setCurrentPage(1);
  };

  const handleImport = async () => {
    if (!importText.trim()) { msg.warning('请输入要导入的账号信息'); return; }
    setImportLoading(true);
    try {
      const res = await importAccounts(importText);
      const data = res.data;
      if (data.success > 0) msg.success(data.message);
      else if (data.skipped > 0) msg.warning(data.message);
      else msg.error(data.message);
      if (data.success > 0) {
        void loadAccounts();
        void refreshOnboarding({ silent: true });
      }
      const hasIssuesOrTruncation =
        data.failed > 0 || data.skipped > 0 || Boolean(data.details_truncated);
      if (data.success > 0 && !hasIssuesOrTruncation) {
        setImportVisible(false);
        setImportText('');
        setImportResult(null);
      } else {
        setImportResult(data);
        if (data.success > 0) {
          setImportText('');
        }
      }
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '导入失败'));
    } finally { setImportLoading(false); }
  };

  const baseColumns = createAccountTableColumns({
    activeFamilyGroupId: parsedFamilyFilter.familyGroupId,
    browserLoading,
    browserRunning,
    passwordRunning: passwordRunningSet,
    passwordNeedsManual: passwordNeedsManualSet,
    passwordReadyToResume: passwordReadyToResumeSet,
    signoutNeedsManual: signoutNeedsManualSet,
    signoutReadyToResume: signoutReadyToResumeSet,
    regionLoading,
    rechargeLoading,
    shareGoogleOneRunning: shareGoogleOneRunningSet,
    statusUpdating,
    loginFailHints,
    opStates: automationOpStates,
    masked,
    onChangePassword: (account) => openChangePasswordFor([account]),
    onCheckRegion: handleCheckSingleRegion,
    onCheckRecharge: handleCheckSingleRecharge,
    onCopyFullAccount: copyFullAccount,
    onCopyText: copyToClipboard,
    onCopyTotpCode: copyTOTPCode,
    onDelete: handleDelete,
    onEdit: handleEdit,
    onExportAccount: handleExportSingle,
    onFilterFamilyGroup: handleFilterFamilyGroup,
    onLaunchAndLogin: handleLaunchAndLogin,
    onNavigateFamilyGroup: handleNavigateFamilyGroup,
    onOpenOperationLog: openOperationLog,
    onOpenRemoteDesktop: handleOpenRemoteDesktop,
    onOpenPasswordManualVerify: handleOpenPasswordManualVerify,
    onOpenSignoutManualVerify: handleOpenSignoutManualVerify,
    onRebind2FA: handleRebind2FA,
    onSignoutOtherDevices: handleSignoutOtherDevices,
    onShareGoogleOne: handleShareGoogleOne,
    onStopBrowser: handleStopBrowser,
    onStatusChange: handleStatusChange,
  });

  const [columnWidths, setColumnWidths] = useState<Record<string, number>>(() => {
    // v1 → v2 迁移: 顺手清掉旧 key, 放在 useState 初始化函数内避免模块顶层副作用
    try {
      for (const k of LEGACY_COLUMN_WIDTHS_KEYS) localStorage.removeItem(k);
    } catch { /* ignore */ }

    const defaults: Record<string, number> = {};
    for (const col of baseColumns) {
      const key = (col as { key?: string }).key;
      const width = (col as { width?: number }).width;
      if (key && width) defaults[key] = width;
    }
    try {
      const saved = localStorage.getItem(COLUMN_WIDTHS_STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        if (typeof parsed === 'object' && parsed !== null) {
          const merged: Record<string, number> = { ...defaults };
          for (const [k, v] of Object.entries(parsed)) {
            if (defaults[k] === undefined) continue; // 丢弃已删除列的旧 key
            if (typeof v !== 'number' || v <= 0) continue;
            if (v > defaults[k] * MAX_COLUMN_WIDTH_FACTOR) continue; // 防误拖: 异常宽度回落默认
            merged[k] = v;
          }
          return merged;
        }
      }
    } catch { /* ignore */ }
    return defaults;
  });

  const handleColumnResize = (key: string) =>
    (_e: SyntheticEvent, { size }: ResizeCallbackData) => {
      setColumnWidths((prev) => {
        const next = { ...prev, [key]: size.width };
        try { localStorage.setItem(COLUMN_WIDTHS_STORAGE_KEY, JSON.stringify(next)); } catch { /* ignore */ }
        return next;
      });
    };

  // baseColumns 每次 render 都重建, useMemo 形同虚设; 直接计算更直白, 开销可忽略
  const validColumnKeys = new Set(
    baseColumns.map((c) => (c as { key?: string }).key).filter(Boolean) as string[],
  );
  const tableScrollX = Object.entries(columnWidths)
    .filter(([k]) => validColumnKeys.has(k))
    .reduce((sum, [, w]) => sum + w, 0) + SELECTION_COLUMN_WIDTH;

  const columns = baseColumns.map((col) => {
    const key = (col as { key?: string }).key;
    const colWithSort = {
      ...col,
      ...(key === sortField ? { sortOrder: sortOrder === 'asc' ? 'ascend' as const : 'descend' as const } : { sortOrder: undefined }),
    };
    if (!key || !columnWidths[key]) return colWithSort;
    return {
      ...colWithSort,
      width: columnWidths[key],
      onHeaderCell: () => ({
        width: columnWidths[key],
        onResize: handleColumnResize(key),
      }),
    };
  });

  const tableComponents = {
    header: { cell: ResizableTitle },
  };

  const hasActiveFilters = Boolean(
    searchText.trim() || tagFilter.length > 0 || familyFilter || regionFilter,
  );
  const showEmptyOnboarding = !loading && total === 0 && !hasActiveFilters;
  const selectedCount = selectedRowKeys.length;
  const selectedOnCurrentPageCount = tableRows.filter(
    (row) => row._rowKind === 'account' && selectedRowKeys.some((key) => Number(key) === row.id),
  ).length;
  const selectedAcrossPages = selectedCount > selectedOnCurrentPageCount;
  const clearSelection = () => {
    setSelectedRowKeys([]);
    setSelectedAccountsMap(new Map());
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      {selectedCount > 0 ? (
        <div className="accounts-selection-bar" role="region" aria-label="批量操作">
          <Flex align="center" gap={10} wrap>
            <span className="accounts-selection-mark" aria-hidden="true" />
            <div className="accounts-selection-copy">
              <Text strong>已选择 {selectedCount} 个账号</Text>
              <Text type="secondary">
                {selectedAcrossPages
                  ? `当前页 ${selectedOnCurrentPageCount} 个 · 已保留跨页选择`
                  : '可直接执行批量操作'}
              </Text>
            </div>
            <Button type="link" size="small" onClick={clearSelection}>清空选择</Button>
          </Flex>
          <Text className="accounts-selection-hint" type="secondary">
            选中账号会在翻页后保留，操作完成后可在进度岛查看每个账号的结果。
          </Text>
        </div>
      ) : null}
      {/* 工具栏 */}
      <Flex justify="space-between" align="center" style={{ marginBottom: 16, flexShrink: 0 }} wrap gap={12}>
        <Flex gap={8} wrap>
          <Input
            placeholder="搜索邮箱或备注"
            prefix={<SearchOutlined style={{ color: '#bfbfbf' }} />}
            value={searchText}
            style={{ width: 196 }}
            onChange={(e) => { setSearchText(e.target.value); setCurrentPage(1); }}
            allowClear
          />
          <Select
            mode="multiple"
            placeholder="标签"
            style={{ minWidth: 130, maxWidth: 240 }}
            value={tagFilter}
            onChange={(v) => { setTagFilter(v); setCurrentPage(1); }}
            allowClear
            showSearch
            options={tags.map((t) => ({ label: t.name, value: t.id }))}
            maxTagCount="responsive"
          />
          <Select
            placeholder="家庭组 / 身份"
            style={{ width: 196 }}
            value={familyFilter || undefined}
            onChange={(v) => { setFamilyFilter(v || ''); setCurrentPage(1); }}
            allowClear
            showSearch
            optionFilterProp="searchText"
            options={familyFilterOptions}
            popupMatchSelectWidth={260}
          />
          <Select
            placeholder="地区筛选"
            style={{ width: 152 }}
            value={regionFilter || undefined}
            onChange={(v) => { setRegionFilter(v || ''); setCurrentPage(1); }}
            allowClear
            options={[...REGION_FILTER_OPTIONS]}
          />
        </Flex>
        <Flex gap={8} align="center" wrap>
          <Segmented
            size="small"
            aria-label="切换视图模式"
            value={viewMode}
            onChange={(val) => handleViewModeChange(val as AccountsViewMode)}
            options={[
              {
                label: (
                  <Tooltip title="平铺列表（按常规分页）">
                    <span><UnorderedListOutlined style={{ marginRight: 4 }} />平铺</span>
                  </Tooltip>
                ),
                value: 'flat',
              },
              {
                label: (
                  <Tooltip title="按家庭组树形展开（管理员作父行，成员缩进显示）">
                    <span><ApartmentOutlined style={{ marginRight: 4 }} />按组</span>
                  </Tooltip>
                ),
                value: 'grouped',
              },
            ]}
          />
          {viewMode === 'grouped' && allExpandableKeys.length > 0 ? (
            <Tooltip title={allExpanded ? '全部收起' : '全部展开'}>
              <Button
                type="text"
                size="small"
                aria-label={allExpanded ? '全部收起' : '全部展开'}
                icon={allExpanded ? <MenuFoldOutlined /> : <MenuUnfoldOutlined />}
                onClick={() => setExpandedRowKeys(allExpanded ? [] : allExpandableKeys)}
              />
            </Tooltip>
          ) : null}
          <Tooltip title="添加账号">
            <Button type="text" icon={<PlusOutlined />} onClick={handleAdd} />
          </Tooltip>
          <Tooltip title="批量导入">
            <Button type="text" icon={<ImportOutlined />} onClick={() => setImportVisible(true)} />
          </Tooltip>
          <Tooltip title="管理标签">
            <Button type="text" icon={<TagsOutlined />} onClick={() => setTagModalVisible(true)} />
          </Tooltip>
          <Tooltip
            title={
              selectedRowKeys.length > 0
                ? `纯 HTTP 检测已选 ${selectedRowKeys.length} 个账号的 Google 地区（无需浏览器）`
                : '纯 HTTP 一键检测所有有 Cookies 且地区未知的账号（无需浏览器）'
            }
          >
            <Button
              type={selectedRowKeys.length > 0 ? 'primary' : 'default'}
              ghost={selectedRowKeys.length > 0}
              icon={<GlobalOutlined />}
              loading={batchRegionProbing}
              onClick={handleBatchCheckRegion}
              aria-label="检测地区"
            >
              {selectedRowKeys.length > 0 ? `检测地区 ${selectedRowKeys.length}` : '检测地区'}
            </Button>
          </Tooltip>
          <Tooltip
            title={
              selectedRowKeys.length > 0
                ? `检测已选 ${selectedRowKeys.length} 个账号的 Ultra 20x 充值支持`
                : '一键检测所有已登录且尚未检测的账号（以能否弹出添加支付方式为准）'
            }
          >
            <Button
              type={selectedRowKeys.length > 0 ? 'primary' : 'default'}
              ghost={selectedRowKeys.length > 0}
              icon={<CreditCardOutlined />}
              loading={batchRechargeProbing}
              onClick={handleBatchCheckRecharge}
              aria-label="检测充值支持"
            >
              {selectedRowKeys.length > 0
                ? `检测充值 ${selectedRowKeys.length}`
                : '检测充值'}
            </Button>
          </Tooltip>
          <Dropdown
            disabled={selectedRowKeys.length === 0 || batchRegionMarking}
            menu={{
              items: [
                {
                  key: 'mark-us',
                  label: '手动标记为美区 (US)',
                  onClick: () => { void handleBatchSetRegion('US'); },
                },
                {
                  key: 'clear-region',
                  label: '清除地区标记',
                  onClick: () => { void handleBatchSetRegion(''); },
                },
              ],
            }}
            trigger={['click']}
          >
            <Tooltip title={selectedRowKeys.length === 0 ? '勾选账号后手动标记地区' : `批量标记已选 ${selectedRowKeys.length} 个账号地区`}>
              <Button
                type={selectedRowKeys.length > 0 ? 'primary' : 'text'}
                ghost={selectedRowKeys.length > 0}
                icon={<EnvironmentOutlined />}
                loading={batchRegionMarking}
                disabled={selectedRowKeys.length === 0}
                aria-label="批量标记地区"
              >
                {selectedRowKeys.length > 0 ? `标地区 ${selectedRowKeys.length}` : null}
              </Button>
            </Tooltip>
          </Dropdown>
          {selectedRowKeys.length === 0 && !hasActiveFilters ? (
            <Tooltip title="一键导出所有邮箱为 .txt（一行一个，自动包含最新修改后的密码）">
              <Button
                icon={<DownloadOutlined />}
                loading={exportLoading}
                onClick={() => { void handleExportAll(); }}
                aria-label="导出所有邮箱"
              >
                导出全部
              </Button>
            </Tooltip>
          ) : (
            <Dropdown
              disabled={exportLoading}
              menu={{
                items: [
                  ...(selectedRowKeys.length > 0
                    ? [{
                        key: 'export-selected',
                        label: `导出已选 ${selectedRowKeys.length} 个邮箱 (.txt)`,
                        onClick: () => { void handleExportSelected(); },
                      }]
                    : []),
                  ...(hasActiveFilters
                    ? [{
                        key: 'export-filtered',
                        label: `导出当前筛选结果 (${total} 个) (.txt)`,
                        onClick: () => { void handleExportFiltered(); },
                      }]
                    : []),
                  {
                    key: 'export-all',
                    label: '导出所有邮箱（全部）(.txt)',
                    onClick: () => { void handleExportAll(); },
                  },
                ],
              }}
              trigger={['click']}
            >
              <Tooltip title="选择导出范围（.txt 一行一个，自动包含最新修改后的密码）">
                <Button
                  type={selectedRowKeys.length > 0 ? 'primary' : 'default'}
                  icon={<DownloadOutlined />}
                  loading={exportLoading}
                  aria-label="导出邮箱"
                >
                  {selectedRowKeys.length > 0 ? `导出 ${selectedRowKeys.length}` : '导出全部'}
                </Button>
              </Tooltip>
            </Dropdown>
          )}
          <Tooltip title={selectedRowKeys.length === 0 ? '勾选账号后打标签' : `为已选 ${selectedRowKeys.length} 个账号打标签`}>
            <Button
              type={selectedRowKeys.length > 0 ? 'primary' : 'text'}
              ghost={selectedRowKeys.length > 0}
              icon={<TagOutlined />}
              disabled={selectedRowKeys.length === 0}
              onClick={() => { setBatchTagIds([]); setBatchTagFromId(undefined); setBatchTagMode('add'); setBatchTagVisible(true); }}
            >
              {selectedRowKeys.length > 0 ? `标签 ${selectedRowKeys.length}` : null}
            </Button>
          </Tooltip>
          <Tooltip
            title={
              selectedRowKeys.length === 0
                ? '勾选账号后批量修改 Google 密码'
                : `批量修改已选 ${selectedRowKeys.length} 个账号的 Google 密码`
            }
          >
            <Button
              type={selectedRowKeys.length > 0 ? 'primary' : 'text'}
              ghost={selectedRowKeys.length > 0}
              icon={<SafetyOutlined />}
              disabled={selectedRowKeys.length === 0}
              onClick={handleOpenBatchChangePassword}
              aria-label="批量修改密码"
            >
              {selectedRowKeys.length > 0 ? `改密 ${selectedRowKeys.length}` : null}
            </Button>
          </Tooltip>
          <Tooltip
            title={
              selectedRowKeys.length === 0
                ? '勾选账号后批量登出其他设备'
                : `并行登出已选 ${selectedRowKeys.length} 个账号的其他设备，保留各自当前会话`
            }
          >
            <Button
              type={selectedRowKeys.length > 0 ? 'primary' : 'text'}
              ghost={selectedRowKeys.length > 0}
              icon={<LogoutOutlined />}
              disabled={selectedRowKeys.length === 0}
              onClick={handleOpenBatchDeviceSignout}
              aria-label="批量登出其他设备"
            >
              {selectedRowKeys.length > 0 ? `批量登出 ${selectedRowKeys.length}` : null}
            </Button>
          </Tooltip>
          <Tooltip
            title={
              selectedRowKeys.length === 0
                ? '勾选账号后批量删除'
                : `永久删除已选 ${selectedRowKeys.length} 个账号`
            }
          >
            <Button
              danger
              type={selectedRowKeys.length > 0 ? 'primary' : 'text'}
              ghost={selectedRowKeys.length > 0}
              icon={<DeleteOutlined />}
              disabled={selectedRowKeys.length === 0}
              loading={batchDeleteLoading}
              onClick={handleBatchDelete}
              aria-label="批量删除账号"
            >
              {selectedRowKeys.length > 0 ? `删除 ${selectedRowKeys.length}` : null}
            </Button>
          </Tooltip>
          <Tooltip title={masked ? '显示邮箱与新密码' : '隐藏邮箱与新密码'}>
            <Button type="text" icon={masked ? <EyeInvisibleOutlined /> : <EyeOutlined />} onClick={() => setMasked((v) => !v)} />
          </Tooltip>
        </Flex>
      </Flex>
      {!showEmptyOnboarding && (activePasswordBatch || activeSignoutBatch) ? (
        <div className="accounts-batch-islands" aria-label="后台批量任务">
          {activePasswordBatch ? (
            <BatchStatusIsland
              kind="password"
              batch={activePasswordBatch}
              onOpen={() => setPasswordDrawerOpen(true)}
            />
          ) : null}
          {activeSignoutBatch ? (
            <BatchStatusIsland
              kind="signout"
              batch={activeSignoutBatch}
              onOpen={() => setSignoutDrawerOpen(true)}
            />
          ) : null}
        </div>
      ) : null}

      {/* 表格 */}
      <div style={{ flex: 1, minHeight: 0, overflow: 'auto' }}>
        {showEmptyOnboarding ? (
          <div className="onboarding-empty-card">
            <Flex align="center" gap={8} style={{ marginBottom: 8 }}>
              <ImportOutlined style={{ fontSize: 18, color: '#1677ff' }} />
              <Text strong style={{ fontSize: 15 }}>
                还没有账号，先导入第一批 Google 账号吧
              </Text>
            </Flex>
            <Text type="secondary" style={{ display: 'block', fontSize: 12.5, marginBottom: 8 }}>
              每行一个账号，用 <Text code>----</Text> 或 <Text code>|</Text> 隔开，最少只需「邮箱----密码」，辅助邮箱和 2FA 密钥系统会自动识别：
            </Text>
            <div className="onboarding-code-block">{IMPORT_FORMAT_SAMPLE}</div>
            <Flex gap={8} wrap style={{ marginTop: 12 }}>
              <Button
                type="primary"
                icon={<ImportOutlined />}
                onClick={() => setImportVisible(true)}
              >
                批量导入账号
              </Button>
              <Button icon={<PlusOutlined />} onClick={handleAdd}>
                手动添加单个
              </Button>
              <Button
                icon={<CompassOutlined />}
                onClick={() => openOnboardingDrawer('checklist')}
              >
                打开新手引导
              </Button>
            </Flex>
          </div>
        ) : (
          <Table<AccountTableRow>
          className="accounts-table-excel"
          components={tableComponents}
          columns={columns}
          dataSource={tableRows}
          rowKey="rowKey"
          loading={loading}
          size="small"
          scroll={{ x: tableScrollX }}
          pagination={false}
          onChange={handleTableChange}
          expandable={
            viewMode === 'grouped'
              ? {
                  expandedRowKeys,
                  onExpandedRowsChange: (keys) => setExpandedRowKeys(keys.map(String)),
                  indentSize: 14,
                }
              : undefined
          }
          rowClassName={(record) => {
            const classes: string[] = [];
            if (record._rowKind === 'group-placeholder') {
              classes.push('account-row-group-placeholder');
            } else if (record._isChildRow) {
              classes.push('account-row-child');
            }
            if (hoveredGroupId !== null && record.family_group_id === hoveredGroupId) {
              classes.push('account-row-group-highlight');
            }
            return classes.join(' ');
          }}
          onRow={(record) => {
            const accent = record.family_group_id ? getFamilyGroupAccent(record.family_group_id) : null;
            return {
              onMouseEnter: () => setHoveredGroupId(record.family_group_id ?? null),
              onMouseLeave: () => setHoveredGroupId(null),
              style: accent
                ? ({
                    '--family-accent-dot': accent.dot,
                    '--family-accent-tint-light': accent.tintLight,
                    '--family-accent-tint-dark': accent.tintDark,
                  } as React.CSSProperties)
                : undefined,
            };
          }}
          rowSelection={{
            selectedRowKeys,
            preserveSelectedRowKeys: true,
            checkStrictly: true,
            getCheckboxProps: (record) => ({
              disabled: record._rowKind === 'group-placeholder',
            }),
            onChange: (keys, rows) => {
              const realKeys = keys.filter((k) => !String(k).startsWith('group-placeholder-'));
              setSelectedRowKeys(realKeys);
              setSelectedAccountsMap((prev) => {
                const next = new Map(prev);
                const keysSet = new Set(realKeys.map(Number));
                for (const k of Array.from(next.keys())) {
                  if (!keysSet.has(k)) next.delete(k);
                }
                for (const r of rows) {
                  if (r._rowKind === 'account' && keysSet.has(r.id)) next.set(r.id, r);
                }
                return next;
              });
            },
          }}
          />
        )}
      </div>

      {/* 分页 - 固定底部居中 */}
      {!showEmptyOnboarding && (
        <Flex justify="center" align="center" style={{ padding: '12px 0', flexShrink: 0 }}>
          <Pagination
            current={currentPage}
            pageSize={pageSize}
            total={viewMode === 'grouped' ? unitTotal : total}
            showSizeChanger
            pageSizeOptions={['10', '20', '50', '100']}
            showTotal={() =>
              viewMode === 'grouped'
                ? `共 ${total} 个账号（${groupedCount} 个家庭组${ungroupedCount > 0 ? ` · ${ungroupedCount} 个未入组` : ''}）`
                : `共 ${total} 个账号`
            }
            onChange={(p, ps) => { setCurrentPage(p); setPageSize(ps); }}
            size="small"
          />
        </Flex>
      )}

      {/* 导入弹窗 */}
      <Modal
        title="批量导入账号"
        open={importVisible}
        onCancel={() => { setImportVisible(false); setImportText(''); setImportResult(null); }}
        onOk={handleImport}
        okText="导入"
        cancelText="取消"
        confirmLoading={importLoading}
        width={600}
      >
        <div style={{ marginBottom: 12 }}>
          <Text type="secondary">
            每行一个账号，字段用 <Text code>----</Text> 或 <Text code>|</Text> 分隔，智能识别字段类型：
          </Text>
          <br />
          <Text type="secondary" style={{ fontSize: 12 }}>
            含 @ → 辅助邮箱 | http(s)开头 → 链接(存备注) | 其他 → 2FA密钥
          </Text>
        </div>
        <Input.TextArea
          rows={8}
          placeholder={`支持多种格式，例如：\nemail----密码----辅助邮箱----2FA密钥----短信链接\nemail|密码|辅助邮箱|2FA密钥|国家\nemail----密码----辅助邮箱`}
          value={importText}
          onChange={(e) => {
            setImportText(e.target.value);
            if (importResult) setImportResult(null);
          }}
          style={{ fontFamily: 'monospace', fontSize: 12 }}
        />
        {importText.trim() && (
          <div style={{ marginTop: 8 }}>
            <Text type="secondary">
              共 {importText.trim().split('\n').filter((l) => l.trim()).length} 条记录
            </Text>
          </div>
        )}
        {importResult && (
          <div style={{ marginTop: 12 }}>
            <Flex align="center" gap={8} wrap style={{ marginBottom: 8 }}>
              <Text strong style={{ fontSize: 13 }}>导入结果：</Text>
              <AntTag color="success" style={{ margin: 0 }}>成功 {importResult.success}</AntTag>
              <AntTag color="warning" style={{ margin: 0 }}>跳过 {importResult.skipped}</AntTag>
              <AntTag color={importResult.failed > 0 ? 'error' : 'default'} style={{ margin: 0 }}>
                失败 {importResult.failed}
              </AntTag>
            </Flex>
            {formatImportTruncationHint(importResult) && (
              <Alert
                type="info"
                showIcon
                style={{ marginBottom: 8 }}
                title={formatImportTruncationHint(importResult)}
              />
            )}
            {importResult.details.length > 0 && (
              <div
                style={{
                  maxHeight: 180,
                  overflowY: 'auto',
                  border: '1px solid rgba(140, 140, 140, 0.25)',
                  borderRadius: 6,
                  padding: '6px 10px',
                  fontSize: 12,
                }}
              >
                {importResult.details.map((item, idx) => (
                  <Flex
                    key={`${item.email ?? item.line ?? 'row'}-${idx}`}
                    justify="space-between"
                    align="center"
                    gap={8}
                    style={{ padding: '3px 0' }}
                  >
                    <Flex align="center" gap={6} style={{ minWidth: 0, flex: 1 }}>
                      <AntTag
                        color={
                          item.status === 'success'
                            ? 'success'
                            : item.status === 'skipped'
                              ? 'warning'
                              : 'error'
                        }
                        style={{ margin: 0, fontSize: 11, flexShrink: 0 }}
                      >
                        {item.status === 'success' ? '成功' : item.status === 'skipped' ? '跳过' : '失败'}
                      </AntTag>
                      <Text ellipsis style={{ fontSize: 12 }}>
                        {item.email || item.line || '-'}
                      </Text>
                    </Flex>
                    {item.reason ? (
                      <Text type="secondary" style={{ fontSize: 11, flexShrink: 0 }}>
                        {item.reason}
                      </Text>
                    ) : null}
                  </Flex>
                ))}
              </div>
            )}
          </div>
        )}
      </Modal>

      <AccountModal
        visible={modalVisible}
        account={editingAccount}
        tags={tags}
        onClose={() => setModalVisible(false)}
        onSuccess={() => { void loadAccounts(); void loadGroups(); void refreshOnboarding({ silent: true }); }}
      />

      <TagManageModal
        visible={tagModalVisible}
        onClose={() => setTagModalVisible(false)}
        onChange={() => { void loadTags(); void loadAccounts(); }}
      />

      <Modal
        title={`批量标签 (${selectedRowKeys.length} 个账号)`}
        open={batchTagVisible}
        onCancel={() => setBatchTagVisible(false)}
        onOk={handleBatchTagSubmit}
        confirmLoading={batchTagLoading}
        okText="确认"
        destroyOnClose
      >
        <Flex vertical gap={16} style={{ marginTop: 16 }}>
          <div>
            <Text type="secondary" style={{ fontSize: 12, marginBottom: 4, display: 'block' }}>操作方式</Text>
            <Radio.Group value={batchTagMode} onChange={(e) => { setBatchTagMode(e.target.value); setBatchTagIds([]); setBatchTagFromId(undefined); }}>
              <Radio.Button value="add">追加</Radio.Button>
              <Radio.Button value="replace">替换</Radio.Button>
              <Radio.Button value="remove">移除</Radio.Button>
            </Radio.Group>
          </div>
          {batchTagMode === 'replace' ? (
            <>
              <div>
                <Text type="secondary" style={{ fontSize: 12, marginBottom: 4, display: 'block' }}>原标签（从哪个标签替换）</Text>
                <Select
                  placeholder="选择要替换掉的标签"
                  style={{ width: '100%' }}
                  value={batchTagFromId}
                  onChange={setBatchTagFromId}
                  options={selectedAccountTags.map((t) => ({ label: t.name, value: t.id }))}
                />
              </div>
              <div>
                <Text type="secondary" style={{ fontSize: 12, marginBottom: 4, display: 'block' }}>新标签（替换为）</Text>
                <Select
                  mode="multiple"
                  placeholder="选择新标签"
                  style={{ width: '100%' }}
                  value={batchTagIds}
                  onChange={setBatchTagIds}
                  options={tags.filter((t) => t.id !== batchTagFromId).map((t) => ({ label: t.name, value: t.id }))}
                />
              </div>
            </>
          ) : batchTagMode === 'remove' ? (
            <div>
              <Text type="secondary" style={{ fontSize: 12, marginBottom: 4, display: 'block' }}>选择要移除的标签</Text>
              <Select
                mode="multiple"
                placeholder="选择标签"
                style={{ width: '100%' }}
                value={batchTagIds}
                onChange={setBatchTagIds}
                options={selectedAccountTags.map((t) => ({ label: t.name, value: t.id }))}
              />
            </div>
          ) : (
            <div>
              <Text type="secondary" style={{ fontSize: 12, marginBottom: 4, display: 'block' }}>选择要添加的标签</Text>
              <Select
                mode="multiple"
                placeholder="选择标签"
                style={{ width: '100%' }}
                value={batchTagIds}
                onChange={setBatchTagIds}
                options={tags.map((t) => ({ label: t.name, value: t.id }))}
              />
            </div>
          )}
        </Flex>
      </Modal>
      <RemoteDesktopModal
        open={remoteDesktopTarget !== null}
        target={remoteDesktopTarget}
        onClose={() => setRemoteDesktopTarget(null)}
        onResumeLogin={handleResumeLogin}
        resumeDisabled={passwordBatchRetrying}
      />
      <ChangePasswordModal
        key={passwordModalKey}
        open={passwordModalTargets.length > 0}
        targets={passwordModalTargets}
        onClose={() => setPasswordModalTargets([])}
        onStarted={handlePasswordBatchStarted}
      />
      <PasswordBatchProgressDrawer
        open={passwordDrawerOpen && !showEmptyOnboarding}
        batch={activePasswordBatch}
        cancelling={passwordBatchCancelling}
        retrying={passwordBatchRetrying}
        readyToResume={passwordReadyToResumeSet}
        onClose={() => setPasswordDrawerOpen(false)}
        onCancelBatch={(batchId) => { void handleCancelPasswordBatch(batchId); }}
        onRetryFailed={(items) => { void handleRetryFailedPasswordItems(items); }}
        onOpenRemoteDesktop={handleOpenRemoteDesktopFromBatch}
      />
      <DeviceSignoutBatchProgressDrawer
        open={signoutDrawerOpen && !showEmptyOnboarding}
        batch={activeSignoutBatch}
        cancelling={signoutBatchCancelling}
        retrying={signoutBatchRetrying}
        readyToResume={signoutReadyToResumeSet}
        onClose={() => setSignoutDrawerOpen(false)}
        onCancelBatch={(batchId) => { void handleCancelSignoutBatch(batchId); }}
        onRetryFailed={(items) => { void handleRetryFailedSignoutItems(items); }}
        onOpenRemoteDesktop={handleOpenRemoteDesktopFromSignoutBatch}
      />
      <Drawer
        open={operationLogAccount !== null}
        onClose={() => setOperationLogAccountId(null)}
        title="操作进展"
        width={460}
        destroyOnClose
        styles={{ body: { padding: 10, display: 'flex', flexDirection: 'column', overflow: 'hidden' } }}
      >
        {operationLogAccount ? (
          <GroupOperationLogPanel
            account={operationLogAccount}
            opState={automationOpStates[operationLogAccount.id] ?? null}
            isBrowserRunning={browserRunning.has(operationLogAccount.id)}
            onOpenRemoteDesktop={handleOpenRemoteDesktop}
            onResumeLogin={handleResumeLogin}
            onCancelOperation={handleCancelOperation}
          />
        ) : null}
      </Drawer>
    </div>
  );
};

export default AccountsPage;
