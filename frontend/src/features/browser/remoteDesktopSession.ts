export function resolveNativeFocusProfile(
  responseProfileId: number | null | undefined,
  targetProfileId: number | null | undefined,
): number | null {
  if (typeof responseProfileId === 'number' && Number.isInteger(responseProfileId) && responseProfileId > 0) {
    return responseProfileId
  }
  if (typeof targetProfileId === 'number' && Number.isInteger(targetProfileId) && targetProfileId > 0) {
    return targetProfileId
  }
  return null
}

export function canFocusNativeProfile(profileId: number | null): profileId is number {
  return profileId !== null && Number.isInteger(profileId) && profileId > 0
}
