import type { ImportResult } from '@/api/accounts';

/** 当批量导入明细被服务端截断时生成简洁提示（统计计数始终为全量精确值） */
export function formatImportTruncationHint(
  result: Pick<ImportResult, 'details_truncated' | 'total_lines' | 'total_details' | 'details' | 'success' | 'skipped' | 'failed'> | null | undefined,
): string | null {
  if (!result?.details_truncated) {
    return null;
  }
  const shown = result.details?.length ?? 0;
  const total =
    result.total_details ??
    result.total_lines ??
    (result.success + result.skipped + result.failed);
  if (total > 0 && shown > 0) {
    return `本次共处理 ${total} 条，明细列表仅展示前 ${shown} 条（优先展示失败与跳过项），上方成功/跳过/失败统计数为完整精确结果。`;
  }
  return `明细列表已截断，仅展示前 ${shown} 条，上方成功/跳过/失败统计数为完整精确结果。`;
}
