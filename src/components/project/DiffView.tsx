import { structuredPatch } from "diff";

import { cn } from "@/lib/utils";

const CONTEXT_LINES = 3;

// 末尾の改行の有無だけで最終行が「削除して追加」と表示されないようにそろえる。
function withTrailingNewline(content: string): string {
  return content && !content.endsWith("\n") ? `${content}\n` : content;
}

type DiffViewProps = {
  after: string;
  before: string;
};

export function DiffView({ after, before }: DiffViewProps) {
  const { hunks } = structuredPatch(
    "before",
    "after",
    withTrailingNewline(before),
    withTrailingNewline(after),
    undefined,
    undefined,
    { context: CONTEXT_LINES, stripTrailingCr: true },
  );
  const lines = hunks.flatMap((hunk) => hunk.lines);
  const addedCount = lines.filter((line) => line.startsWith("+")).length;
  const removedCount = lines.filter((line) => line.startsWith("-")).length;

  if (hunks.length === 0) {
    return (
      <p className="mt-4 rounded-md bg-muted p-4 text-sm">変更はありません。</p>
    );
  }

  return (
    <div className="mt-4">
      <p className="mb-1 text-sm text-muted-foreground">
        追加 {addedCount}行 / 削除 {removedCount}行
      </p>
      <div className="max-h-[50vh] overflow-auto rounded-md bg-muted py-2 text-left font-mono text-sm">
        {hunks.map((hunk) => (
          <div
            className="border-t border-dashed border-foreground/20 py-1 first:border-t-0"
            key={`${hunk.oldStart}-${hunk.newStart}`}
          >
            <p className="px-4 text-xs text-muted-foreground">
              {hunk.newStart}行目付近
            </p>
            <DiffLines lines={hunk.lines} />
          </div>
        ))}
      </div>
    </div>
  );
}

function DiffLines({ lines }: { lines: string[] }) {
  return lines.map((line, index) => (
    <div
      className={cn(
        "px-4 whitespace-pre-wrap break-words",
        line.startsWith("+") && "bg-foreground/15 font-semibold",
        line.startsWith("-") && "text-muted-foreground line-through",
      )}
      key={index}
    >
      {line}
    </div>
  ));
}
