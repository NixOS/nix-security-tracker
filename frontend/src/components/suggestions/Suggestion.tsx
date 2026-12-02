import { ShieldIcon } from "lucide-preact";
import { useLayoutEffect, useState } from "preact/hooks";
import { Link } from "wouter-preact";
import type { Suggestion as SuggestionType } from "@/api/generated/models";
import { ExternalLink } from "@/components/ui/ExternalLink";
import { InlineIcon } from "@/components/ui/InlineIcon";
import { LegendCard } from "@/components/ui/LegendCard";
import { useAuth } from "@/hooks/useAuth";
import { useInheritedViewMode } from "@/hooks/useInheritedViewMode";
import {
  DEFAULT_SUGGESTION_VIEW_MODE,
  type SuggestionViewMode,
} from "@/hooks/useSuggestionViewMode";
import { suggestionPath } from "@/routes/paths";
import { ActivityLogPanel, ActivityLogToggle } from "./ActivityLog";
import { SeverityBadge } from "./SeverityBadge";
import { SuggestionCompactBody } from "./SuggestionCompactBody";
import { SuggestionDetailedBody } from "./SuggestionDetailedBody";
import { SuggestionStatus } from "./SuggestionStatus";
import { SuggestionViewToggle } from "./SuggestionViewToggle";
import { suggestionStatusIcon } from "./suggestionStatusIcon";

type Props = {
  suggestion: SuggestionType;
  /** When set, dims (dashed border and collapsed view) the suggestion and provide the reason to assistive tech (aria-description) and tests */
  dimmedReason?: string;
  inheritedViewMode?: SuggestionViewMode;
  allowViewModeClear?: boolean;
};

export function Suggestion({
  suggestion,
  dimmedReason,
  inheritedViewMode = DEFAULT_SUGGESTION_VIEW_MODE,
  allowViewModeClear = false,
}: Props) {
  const { id, cve_id, title, description, status, rejection_reason, issue_code, metrics } =
    suggestion;

  const { user } = useAuth();
  const userCanEdit = Boolean(user?.is_committer || user?.is_admin);

  const { viewMode, selectedViewMode, setOwnViewMode } = useInheritedViewMode(
    inheritedViewMode,
    allowViewModeClear,
  );
  const [activityLogOpen, setActivityLogOpen] = useState(false);
  const elementId = `suggestion-${id}`;
  const forcedCollapsed = Boolean(dimmedReason) && viewMode === "collapsed";

  // When an edit makes a long suggestion collapse while the user is scrolled into it, bring it back into view.
  // Otherwise the page shrinks under the user, who ends up in the middle of the next suggestion.
  useLayoutEffect(() => {
    if (!forcedCollapsed) return;
    const element = document.getElementById(elementId);
    if (element && element.getBoundingClientRect().top < 0) {
      element.scrollIntoView({ block: "start" });
    }
  }, [forcedCollapsed, elementId]);

  const nvdUrl = `https://nvd.nist.gov/vuln/detail/${encodeURIComponent(cve_id)}`;

  const cveLegend = (
    <>
      <span>
        <InlineIcon icon={ShieldIcon} />
        <Link href={suggestionPath(id)}>{cve_id}</Link>
      </span>
      <span>
        (<ExternalLink href={nvdUrl}>NVD</ExternalLink>)
      </span>
    </>
  );

  const viewToggleLegend = (
    <SuggestionViewToggle
      value={selectedViewMode}
      onChange={setOwnViewMode}
      iconOnly
      compact
      allowClear={allowViewModeClear}
      currentValue={inheritedViewMode}
      testId={`suggestion-${id}-view-toggle`}
    />
  );

  if (viewMode === "collapsed") {
    const displayedTitle = title || description;
    return (
      <LegendCard
        legend={cveLegend}
        viewToggle={viewToggleLegend}
        dashed={Boolean(dimmedReason)}
        id={elementId}
        description={dimmedReason}
        testId={`suggestion-${id}-collapsed`}
      >
        {/* NOTE(@florentc): This div row is not needed in theory. This is just to prevent long labels from wrapping under the icon because it turns out to render better in this specific case. */}
        <div className="row">
          <InlineIcon icon={suggestionStatusIcon(status)} data-testid={`suggestion-${id}-status`} />
          {displayedTitle && <>{displayedTitle}</>}
        </div>
      </LegendCard>
    );
  }

  return (
    <LegendCard
      legend={cveLegend}
      viewToggle={viewToggleLegend}
      dashed={Boolean(dimmedReason)}
      id={elementId}
      description={dimmedReason}
      testId={`suggestion-${id}`}
    >
      <div className="column gap-big">
        {/* Header */}
        <div className="column gap">
          <div className="column full-width">
            <div className="row gap spread align-start">
              <SuggestionStatus
                status={status}
                rejectionReason={rejection_reason}
                issueCode={issue_code}
              />
              <ActivityLogToggle
                suggestionId={id}
                open={activityLogOpen}
                onToggle={() => setActivityLogOpen((v) => !v)}
              />
            </div>
            <ActivityLogPanel suggestionId={id} open={activityLogOpen} />
          </div>

          <details>
            <summary>
              {metrics.length > 0 && <SeverityBadge metrics={metrics} />}
              <span className="bold text-l">
                {title || (description ? `${description.slice(0, 80)}…` : cve_id)}
              </span>
            </summary>
            {description && <p>{description}</p>}
          </details>
        </div>

        {viewMode === "compact" && (
          <SuggestionCompactBody suggestion={suggestion} userCanEdit={userCanEdit} />
        )}

        {viewMode === "detailed" && (
          <SuggestionDetailedBody suggestion={suggestion} userCanEdit={userCanEdit} />
        )}
      </div>
    </LegendCard>
  );
}
