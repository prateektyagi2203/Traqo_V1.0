// Hex copies of the design tokens for charts (recharts SVG attributes don't resolve CSS oklch() variables reliably).
export const chartColors = {
  foreground: '#1F1C19',
  muted: '#E9E5DD',
  mutedForeground: '#6E675F',
  border: '#DEDAD2',
  primary: '#2C5EEA',
  profit: '#2E7D57',
  loss: '#C8382B',
  warn: '#B57F1E',
  ml: '#2A6A93',
} as const

export const axisTick = { fontSize: 10, fill: chartColors.mutedForeground }
