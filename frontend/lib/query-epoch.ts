export interface CapturedQueryScope {
  epoch: number;
  key: string;
}

export function shouldApplyQueryRefresh(
  current: CapturedQueryScope,
  captured: CapturedQueryScope,
): boolean {
  return current.epoch === captured.epoch && current.key === captured.key;
}
