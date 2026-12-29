import type { FormEvent } from "react";
import { useEffect, useState } from "react";

import { getSummaryPresets, getSupportedLanguages } from "../api/client";
import { Composer } from "../components/public/Composer";
import { PresetTabs } from "../components/public/PresetTabs";
import { PublicSummaryResult } from "../components/public/PublicSummaryResult";
import { buildSourcePayload, SourceField } from "../components/SourceField";
import { Alert } from "../components/ui/Alert";
import { Button } from "../components/ui/Button";
import { RangeInput } from "../components/ui/Field";
import { LinkButton } from "../components/ui/LinkButton";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useFetchOnMount } from "../hooks/useFetchOnMount";
import { useHandoffJob } from "../hooks/useHandoffJob";
import { useIsLoggedIn } from "../hooks/useIsLoggedIn";
import { usePublicSummary } from "../hooks/usePublicSummary";
import type { SummarySpec } from "../types/api.generated";
import { MAX_PUBLIC_PASTED_CHARS } from "../utils/jobs";
import { LOGIN_FROM_PUBLIC_PATH, SUMMARIES_NEW_PATH } from "../utils/routing";

const DEFAULT_LANGUAGE = "auto";
const DEFAULT_DENSITY = 0.5;
const CHECK_FACTS_ACTION = "check_facts";

function densityLabel(density: number): string {
  if (density < 1 / 3) return "krótko";
  if (density < 2 / 3) return "średnio";
  return "długo";
}

export function PublicHomePage() {
  useDocumentTitle("Podsumuj artykuł");
  const presets = useFetchOnMount(getSummaryPresets, "presets", "Nie udało się pobrać rodzajów");
  const languages = useFetchOnMount(
    getSupportedLanguages,
    "languages",
    "Nie udało się pobrać języków",
  );
  const { state, submit, followJob, checkFacts } = usePublicSummary();
  const handoff = useHandoffJob();
  const isLoggedIn = useIsLoggedIn();

  const [content, setContent] = useState("");
  const [selectedPresetKey, setSelectedPresetKey] = useState<string | null>(null);
  const [density, setDensity] = useState(DEFAULT_DENSITY);
  const [language, setLanguage] = useState(DEFAULT_LANGUAGE);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [isHandoffErrorDismissed, setIsHandoffErrorDismissed] = useState(false);

  useEffect(() => {
    if (handoff.phase !== "ready") return;
    const handedOver = handoff.handoff;
    setContent(handedOver.content);
    setSelectedPresetKey(handedOver.presetKey);
    setDensity(handedOver.density);
    setLanguage(handedOver.language);
    followJob(handedOver.jobId);
  }, [handoff, followJob]);

  const isWorking = state.phase === "working";
  const presetEntries = Object.entries(presets.data ?? {});
  const presetKey = selectedPresetKey ?? presetEntries[0]?.[0] ?? null;
  // Only a key handed over by an outdated extension can be unknown; picking a tab replaces it.
  const isPresetUnknown =
    presetKey !== null && presets.data !== null && !Object.hasOwn(presets.data, presetKey);
  const handoffError = isPresetUnknown
    ? "Rozszerzenie wskazało rodzaj podsumowania, którego strona nie zna. Wybierz rodzaj albo zaktualizuj rozszerzenie."
    : handoff.phase === "error" && !isHandoffErrorDismissed
      ? handoff.message
      : null;
  const loadError = presets.errorMessage ?? languages.errorMessage ?? handoffError;
  const isReady =
    presetKey !== null &&
    languages.data !== null &&
    !isPresetUnknown &&
    handoff.phase !== "loading";

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    // Ctrl+Enter in the source field submits without a button, which means "summarize".
    const submitter = (event.nativeEvent as SubmitEvent).submitter;
    const checkFacts =
      submitter instanceof HTMLButtonElement && submitter.value === CHECK_FACTS_ACTION;
    if (presetKey === null || presets.data === null) return;
    setIsHandoffErrorDismissed(true);

    const { payload: source, error } = buildSourcePayload(content);
    setValidationError(error);
    if (source === null) return;

    // The preset supplies the character of the summary and whatever shape its length takes (a
    // sentence cap, a word scale); the slider only moves the position along that length.
    const presetSpec = presets.data[presetKey].spec;
    const presetLength = presetSpec.length;
    if (presetLength?.policy !== "scaled_to_input") {
      throw new Error(`summary kind "${presetKey}" does not scale with the slider`);
    }
    const summarySpec: SummarySpec = {
      ...presetSpec,
      length: { ...presetLength, slider: density },
    };
    void submit({
      ...source,
      language,
      summary_spec: summarySpec,
      check_facts: checkFacts,
    });
  };

  return (
    <div className="flex min-h-dvh flex-col lg:h-dvh lg:overflow-hidden">
      <header className="shrink-0 border-b border-hairline">
        <div className="mx-auto flex h-nav max-w-frame items-center justify-between gap-4 px-4 sm:px-6 lg:px-8">
          <h1 className="font-bold">Podsumowania</h1>
          {isLoggedIn ? (
            <div className="flex items-center gap-4">
              <span>Bez limitów</span>
              <LinkButton href={SUMMARIES_NEW_PATH}>Konsola</LinkButton>
            </div>
          ) : (
            <LinkButton href={LOGIN_FROM_PUBLIC_PATH}>Zaloguj</LinkButton>
          )}
        </div>
      </header>

      <main className="mx-auto flex min-h-0 w-full max-w-frame flex-1 flex-col gap-4 px-4 pt-4 pb-4 sm:gap-6 sm:px-6 sm:pt-6 sm:pb-6 lg:px-8">
        {/* Side by side the page is exactly one screen tall. Stacked (narrow or zoomed in) the page scrolls, so a short screen never hides the controls inside the composer. */}
        <form
          onSubmit={handleSubmit}
          className="grid flex-1 grid-rows-[auto_minmax(16rem,1fr)] gap-4 sm:gap-6 lg:min-h-0 lg:grid-cols-2 lg:grid-rows-[minmax(0,1fr)]"
        >
          <Composer
            source={
              <SourceField
                content={content}
                onContentChange={setContent}
                maxLength={MAX_PUBLIC_PASTED_CHARS}
                disabled={isWorking}
                inComposer
              />
            }
          >
            {presetKey === null ? (
              <p className="text-mute">Ładowanie...</p>
            ) : (
              <PresetTabs
                options={presetEntries.map(([key, preset]) => ({
                  key,
                  label: preset.label,
                  description: preset.description,
                }))}
                selectedKey={presetKey}
                onSelect={setSelectedPresetKey}
                disabled={isWorking}
              />
            )}

            <div className="sticky bottom-0 grid gap-3 border-t border-hairline bg-canvas pt-3 pb-4">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
                <label htmlFor="density" className="whitespace-nowrap">
                  Długość: <span className="font-medium">{densityLabel(density)}</span>
                </label>
                <RangeInput
                  id="density"
                  min={0}
                  max={1}
                  step={0.05}
                  value={density}
                  onChange={(event) => setDensity(Number(event.target.value))}
                  aria-valuetext={densityLabel(density)}
                  disabled={isWorking}
                  className="min-w-24 flex-1"
                />
                <label
                  htmlFor="language"
                  className="flex items-center gap-2 text-caption text-mute"
                >
                  Język
                  <select
                    id="language"
                    value={language}
                    onChange={(event) => setLanguage(event.target.value)}
                    disabled={isWorking || languages.data === null}
                    className="field-compact"
                  >
                    {(languages.data ?? [DEFAULT_LANGUAGE]).map((code) => (
                      <option key={code} value={code}>
                        {code === DEFAULT_LANGUAGE ? "auto" : code.toUpperCase()}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <div className="flex flex-wrap justify-end gap-3">
                <Button type="submit" disabled={isWorking || !isReady} value={CHECK_FACTS_ACTION}>
                  Sprawdź fakty
                </Button>
                <Button
                  type="submit"
                  variant="primary"
                  disabled={isWorking || !isReady}
                  className="min-w-36"
                >
                  {isWorking ? "Przetwarzanie..." : "Podsumuj"}
                </Button>
              </div>
            </div>
          </Composer>

          <PublicSummaryResult state={state} onCheckFacts={checkFacts} />
        </form>

        {validationError || loadError ? (
          <Alert tone="danger" className="shrink-0">
            {validationError ?? loadError}
          </Alert>
        ) : null}
      </main>
    </div>
  );
}
