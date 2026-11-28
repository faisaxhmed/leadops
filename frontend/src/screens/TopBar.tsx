import { Link } from "react-router-dom";

import type { SyncRun } from "../api/client";
import { lastCheckFailed, lastCheckedLabel } from "../overview/model";
import type { SyncState } from "../overview/useSync";

/** The slim ink bar of the working screens: brand, navigation and Sync now. */
export function TopBar({
  active,
  runs,
  sync,
  onSync,
  now,
}: {
  active: "overview" | "enquiries" | "activity" | "performance";
  runs: SyncRun[] | null;
  sync: SyncState;
  onSync: () => Promise<void>;
  now: Date;
}) {
  const checking = sync.kind === "checking";
  let detail: string;
  if (checking) detail = "Checking Gmail…";
  else if (sync.kind === "failed" && sync.reason === "not_configured") detail = "Gmail checking isn't set up yet";
  else if (sync.kind === "failed" || (runs && lastCheckFailed(runs))) detail = "Last check didn't finish";
  else detail = (runs && lastCheckedLabel(runs, now)) ?? (runs ? "Not checked yet" : "");
  return (
    <header className="topbar">
      <div className="topbar__left">
        <Link to="/" className="brand brand--link" aria-label="LeadOps overview">
          <span className="brand__mark" aria-hidden="true" />
          <span className="brand__name">LeadOps</span>
        </Link>
        <nav className="topbar__nav" aria-label="Main">
          <Link to="/" className="topbar__link" aria-current={active === "overview" ? "page" : undefined}>
            Overview
          </Link>
          <Link to="/enquiries" className="topbar__link" aria-current={active === "enquiries" ? "page" : undefined}>
            Enquiries
          </Link>
          <Link to="/activity" className="topbar__link" aria-current={active === "activity" ? "page" : undefined}>
            Activity
          </Link>
          <Link
            to="/performance"
            className="topbar__link"
            aria-current={active === "performance" ? "page" : undefined}
          >
            Performance
          </Link>
        </nav>
      </div>
      <div className="topbar__sync">
        <span id="topbar-sync-detail" className="topbar__detail" role="status">
          {detail}
        </span>
        <button
          type="button"
          className="topbar__sync-button"
          onClick={() => void onSync()}
          disabled={checking}
          aria-describedby="topbar-sync-detail"
          title="Check Gmail for new enquiries"
        >
          {checking ? "Checking…" : "Sync now"}
        </button>
      </div>
    </header>
  );
}
