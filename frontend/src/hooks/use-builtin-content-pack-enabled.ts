/**
 * Whether built-in content and Getting started are available.
 */
export function useBuiltinContentPackStatus(): {
  enabled: boolean
  isLoading: boolean
} {
  return { enabled: true, isLoading: false }
}

/**
 * Whether built-in content and Getting started are available.
 */
export function useBuiltinContentPackEnabled(): boolean {
  return true
}
