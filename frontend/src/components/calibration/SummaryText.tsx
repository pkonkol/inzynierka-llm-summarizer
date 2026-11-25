/** Summary sentences with the indices the labels and the judges address them by. */
export function SummaryText({
  sentences,
  highlightedIndex,
}: {
  sentences: string[];
  highlightedIndex?: number;
}) {
  return (
    <p className="max-w-prose leading-relaxed">
      {sentences.map((sentence, index) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: sentences of a summary never reorder, and the labels address them by this index.
        <span key={index}>
          <span className="text-mute">[{index}]</span>{" "}
          {index === highlightedIndex ? (
            <mark className="bg-canvas font-medium text-ink underline decoration-accent">
              {sentence}
            </mark>
          ) : (
            sentence
          )}{" "}
        </span>
      ))}
    </p>
  );
}
