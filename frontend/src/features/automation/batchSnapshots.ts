export interface BatchSnapshotLike {
  status: string
}

/**
 * 选择页面当前应展示的批次：优先运行中的任务，否则展示最新一条；
 * 为空时返回 null，调用方据此彻底清除旧批次入口。
 */
export function pickActiveBatchSnapshot<T extends BatchSnapshotLike>(
  batches: readonly T[] | null | undefined,
): T | null {
  const list = Array.isArray(batches) ? batches : []
  return list.find((batch) => batch.status === 'running') ?? list[0] ?? null
}
