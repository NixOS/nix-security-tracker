import { CheckIcon } from "lucide-preact";
import { useEffect, useRef, useState } from "preact/hooks";
import { Spinner } from "@/components/ui/Spinner";
import { cx } from "@/utils/className";
import styles from "./FloatingSyncIndicator.module.css";

// How long the check mark stays before fading out
const DONE_DURATION_MS = 1_500;

type State = "idle" | "pending" | "done";

type FloatingSyncIndicatorProps = {
  pending: boolean;
};

/**
 * Small corner indicator: a spinner while `pending`, then a check mark that fades out.
 */
export function FloatingSyncIndicator({ pending }: FloatingSyncIndicatorProps) {
  const [state, setState] = useState<State>("idle");
  const wasPending = useRef(false);

  useEffect(() => {
    if (pending) {
      wasPending.current = true;
      setState("pending");
      return;
    }
    if (!wasPending.current) return;
    wasPending.current = false;
    setState("done");
    const timeout = setTimeout(() => setState("idle"), DONE_DURATION_MS);
    return () => clearTimeout(timeout);
  }, [pending]);

  return (
    <div
      role="status"
      aria-label={state === "pending" ? "Syncing" : "Up to date"}
      data-testid="sync-indicator"
      data-state={state}
      className={cx("row centered rounded-full bg shadow", styles.root)}
    >
      {state === "pending" && <Spinner />}
      {state !== "pending" && <CheckIcon />}
    </div>
  );
}
