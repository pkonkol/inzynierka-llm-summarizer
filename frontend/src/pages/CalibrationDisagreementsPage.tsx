import { useState } from "react";
import {
  getCalibrationLabels,
  getDisagreements,
  saveDisagreementVerdict,
} from "../api/calibration";
import { errorText } from "../api/client";
import { LabelChoice } from "../components/calibration/LabelChoice";
import { LabelingBlock } from "../components/calibration/LabelingBlock";
import { SourceText } from "../components/calibration/SourceText";
import { SummaryText } from "../components/calibration/SummaryText";
import { useFlash } from "../components/FlashProvider";
import { Alert } from "../components/ui/Alert";
import { Button } from "../components/ui/Button";
import { PageShell } from "../components/ui/PageShell";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useReloadableResource } from "../hooks/useReloadableResource";
import type { BlindDisagreement, CalibrationLabels } from "../types/api.generated";

function firstUnlabelled(items: BlindDisagreement[], labels: CalibrationLabels): number {
  const index = items.findIndex((item) => !(item.item_id in labels.disagreements));
  return index === -1 ? 0 : index;
}

function question(item: BlindDisagreement): string {
  return item.metric === "faithfulness"
    ? `Czy zdanie [${item.index}] jest wierne źródłu?`
    : "Czy ten keyfact jest w streszczeniu?";
}

function DisagreementWorkspace({
  items,
  initialLabels,
}: {
  items: BlindDisagreement[];
  initialLabels: CalibrationLabels;
}) {
  const showFlash = useFlash();
  const [labels, setLabels] = useState(initialLabels);
  const [position, setPosition] = useState(() => firstUnlabelled(items, initialLabels));
  const item = items[position];
  const labelledCount = items.filter(
    (candidate) => candidate.item_id in labels.disagreements,
  ).length;

  const save = async (verdict: boolean | null) => {
    try {
      const saved = await saveDisagreementVerdict(item.item_id, { verdict });
      setLabels(saved);
      setPosition(Math.min(position + 1, items.length - 1));
    } catch (error) {
      showFlash(`Nie udało się zapisać: ${errorText(error)}`, "danger");
    }
  };

  return (
    <div className="grid gap-6">
      <div className="flex flex-wrap items-center gap-3 text-caption text-mute">
        <span>
          pozycja {position + 1} / {items.length} · ocenionych {labelledCount}
        </span>
        <Button
          variant="secondary"
          disabled={position === 0}
          onClick={() => setPosition(position - 1)}
        >
          poprzednia
        </Button>
        <Button
          variant="secondary"
          disabled={position === items.length - 1}
          onClick={() => setPosition(position + 1)}
        >
          następna
        </Button>
      </div>
      <LabelingBlock
        title={question(item)}
        reference={
          <div className="grid gap-2">
            <p className="text-caption text-mute">
              {item.set_name} · {item.entry_id}
            </p>
            <SourceText text={item.source_text} />
          </div>
        }
      >
        <div className="grid gap-6">
          {item.keyfact ? (
            <p className="leading-relaxed">
              <span className="text-mute">Keyfact:</span> {item.keyfact}
            </p>
          ) : null}
          <SummaryText
            sentences={item.sentences}
            highlightedIndex={item.metric === "faithfulness" ? item.index : undefined}
          />
          <LabelChoice
            key={item.item_id}
            name={`verdict-${item.item_id}`}
            legend={question(item)}
            value={labels.disagreements[item.item_id]}
            allowUnclear={true}
            onChange={save}
          />
        </div>
      </LabelingBlock>
    </div>
  );
}

/** Developer-only tab: the author decides the sentences and key facts two judges disagree on, without seeing either verdict. */
export function CalibrationDisagreementsPage() {
  useDocumentTitle("Niezgodności sędziów (dev)");
  const disagreements = useReloadableResource(
    getDisagreements,
    "disagreements",
    "Nie udało się pobrać niezgodności",
  );
  const labels = useReloadableResource(
    getCalibrationLabels,
    "labels",
    "Nie udało się pobrać etykiet",
  );
  const errorMessage = disagreements.errorMessage ?? labels.errorMessage;

  return (
    <PageShell>
      {errorMessage ? <Alert tone="danger">{errorMessage}</Alert> : null}
      {disagreements.data && labels.data ? (
        disagreements.data.items.length === 0 ? (
          <p className="text-caption text-mute">Brak niezgodności do oceny.</p>
        ) : (
          <DisagreementWorkspace items={disagreements.data.items} initialLabels={labels.data} />
        )
      ) : (
        <p className="text-caption text-mute">Ładowanie…</p>
      )}
    </PageShell>
  );
}
