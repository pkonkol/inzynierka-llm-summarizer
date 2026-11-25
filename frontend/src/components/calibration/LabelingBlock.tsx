import { cn } from "../ui/cn";
import { PageSection, SPLIT_COLUMNS, STICKY_COLUMN } from "../ui/PageShell";
import { Panel } from "../ui/Panel";

// Reference text on the left stays in view while the choices on the right scroll past it.
export function LabelingBlock({
  title,
  reference,
  children,
}: {
  title: string;
  reference: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <PageSection title={title}>
      <div className={cn("grid gap-6", SPLIT_COLUMNS)}>
        <Panel className={cn("bg-surface-soft", STICKY_COLUMN)}>{reference}</Panel>
        <div className="min-w-0">{children}</div>
      </div>
    </PageSection>
  );
}
