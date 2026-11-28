import { Button } from '@/components/ui/button'
import { useServerReachable } from '@/lib/poll'
import { applyUpdate, usePwa } from '@/lib/pwa'

/** Thin bars above the page content for stale code and a lost connection to the server. */
export function StatusBanners() {
  const { updateAvailable } = usePwa()
  const reachable = useServerReachable()

  return (
    <>
      {updateAvailable ? (
        <div className="flex shrink-0 items-center justify-between gap-2 bg-primary px-3 py-1.5 text-[12px] text-primary-foreground">
          <span>A new version is ready.</span>
          <Button size="sm" variant="outline" className="border-primary-foreground/60 text-primary-foreground hover:bg-primary-foreground/10" onClick={applyUpdate}>
            Reload
          </Button>
        </div>
      ) : null}
      {!reachable ? (
        <div className="shrink-0 bg-warn/20 px-3 py-1 text-center text-[11px] font-medium text-warn">Server unreachable — showing last known data, retrying…</div>
      ) : null}
    </>
  )
}
