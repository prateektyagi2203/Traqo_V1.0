import * as React from 'react'
import { cva, type VariantProps } from 'class-variance-authority'

import { cn } from '@/lib/utils'

const tagVariants = cva(
  'inline-flex items-center whitespace-nowrap rounded-[2px] px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-wide',
  {
    variants: {
      tone: {
        muted: 'bg-muted text-muted-foreground',
        profit: 'bg-profit/15 text-profit',
        loss: 'bg-loss/15 text-loss',
        warn: 'bg-warn/15 text-warn',
        info: 'bg-ml/15 text-ml',
        primary: 'bg-primary text-primary-foreground',
      },
    },
    defaultVariants: { tone: 'muted' },
  },
)

export interface TagProps extends React.HTMLAttributes<HTMLSpanElement>, VariantProps<typeof tagVariants> {}

export function Tag({ className, tone, ...props }: TagProps) {
  return <span className={cn(tagVariants({ tone }), className)} {...props} />
}
