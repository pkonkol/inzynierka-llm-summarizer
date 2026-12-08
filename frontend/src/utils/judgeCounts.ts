import type { EvaluationRunEntryResponse, SummaryJudgement } from "../types/api.generated";

/** k of n checks answered yes, e.g. 3 of 5 summary sentences judged faithful. */
export type Count = { passed: number; total: number };

export type JudgementCounts = {
  faithfulSentences: Count;
  presentKeyfacts: Count;
  sentencesWithNewKeyfact: Count;
  coherent: Count;
};

export type CountKey = keyof JudgementCounts;

const EMPTY_COUNTS: JudgementCounts = {
  faithfulSentences: { passed: 0, total: 0 },
  presentKeyfacts: { passed: 0, total: 0 },
  sentencesWithNewKeyfact: { passed: 0, total: 0 },
  coherent: { passed: 0, total: 0 },
};

export function formatCount({ passed, total }: Count): string {
  if (total === 0) return "—";
  return `${passed}/${total} = ${Math.round((passed / total) * 100)} %`;
}

/** The same yes/no verdicts the backend averages into fact_level.scores, counted instead of averaged. */
export function judgementCounts(judgement: SummaryJudgement): JudgementCounts | null {
  if (judgement.error !== null || judgement.fact_level === null) return null;

  const { faithfulness, alignment } = judgement.fact_level;
  const sentenceCount = judgement.sentences.length;
  const presentKeyfacts = alignment.keyfacts.filter((match) => match.present);
  const sentencesWithNewKeyfact = new Set(
    presentKeyfacts.map((match) => Math.min(...match.sentence_indices)),
  );

  return {
    faithfulSentences: {
      passed: faithfulness.sentences.filter((verdict) => verdict.faithful).length,
      total: sentenceCount,
    },
    presentKeyfacts: { passed: presentKeyfacts.length, total: alignment.keyfacts.length },
    sentencesWithNewKeyfact: { passed: sentencesWithNewKeyfact.size, total: sentenceCount },
    coherent: judgement.coherence
      ? { passed: Number(judgement.coherence.judgement.coherent), total: 1 }
      : { passed: 0, total: 0 },
  };
}

function addCounts(first: JudgementCounts, second: JudgementCounts): JudgementCounts {
  const sum = (key: CountKey): Count => ({
    passed: first[key].passed + second[key].passed,
    total: first[key].total + second[key].total,
  });
  return {
    faithfulSentences: sum("faithfulSentences"),
    presentKeyfacts: sum("presentKeyfacts"),
    sentencesWithNewKeyfact: sum("sentencesWithNewKeyfact"),
    coherent: sum("coherent"),
  };
}

export function judgementOf(
  judgements: SummaryJudgement[] | undefined,
  judgeModel: string,
): SummaryJudgement | undefined {
  return judgements?.find((judgement) => judgement.judge_model === judgeModel);
}

export type EntrySides = { golden: JudgementCounts | null; ai: JudgementCounts | null };

export function entryCounts(entry: EvaluationRunEntryResponse, judgeModel: string): EntrySides {
  const golden = judgementOf(entry.golden_judges, judgeModel);
  const ai = judgementOf(entry.ai_metrics?.judges, judgeModel);
  return {
    golden: golden ? judgementCounts(golden) : null,
    ai: ai ? judgementCounts(ai) : null,
  };
}

/**
 * Sums over the entries the run aggregate compares: a usable AI judgement and, when the entry
 * has a golden summary, a usable golden one (aggregate_run_judgements in the backend).
 */
export function runCounts(
  entries: EvaluationRunEntryResponse[],
  judgeModel: string,
): { golden: JudgementCounts; ai: JudgementCounts } {
  let golden = EMPTY_COUNTS;
  let ai = EMPTY_COUNTS;

  for (const entry of entries) {
    const sides = entryCounts(entry, judgeModel);
    const isGoldenMissing = entry.golden_summary !== null && sides.golden === null;
    if (sides.ai === null || isGoldenMissing) continue;

    ai = addCounts(ai, sides.ai);
    if (sides.golden) golden = addCounts(golden, sides.golden);
  }
  return { golden, ai };
}
