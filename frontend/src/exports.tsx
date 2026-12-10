type Cell = string | number | boolean | null | undefined;
export type ExportRow = Record<string, Cell>;

function csvCell(value: Cell) {
  let text = value == null ? "" : String(value);
  if (typeof value === "string" && (/^[\t\r\n]/u.test(text) || /^\s*[=+@-]/u.test(text)) &&
      !/^-?\d+(\.\d+)?$/u.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"', '""') + '"';
}

export function toCsv(rows: readonly ExportRow[]) {
  const columns = [...new Set(rows.flatMap((row) => Object.keys(row)))];
  return [columns.map(csvCell).join(","), ...rows.map((row) => columns.map((key) => csvCell(row[key])).join(","))]
    .join("\r\n") + "\r\n";
}

function save(name: string, type: string, contents: string) {
  const url = URL.createObjectURL(new Blob([contents], { type }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = name;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function ExportButtons({ name, rows, data }: { name: string; rows: readonly ExportRow[]; data?: unknown }) {
  return <div className="request-actions" aria-label="Export options">
    <button type="button" className="request-button secondary" disabled={!rows.length}
      onClick={() => save(`${name}.csv`, "text/csv;charset=utf-8", toCsv(rows))}>CSV</button>
    <button type="button" className="request-button secondary"
      onClick={() => save(`${name}.json`, "application/json", JSON.stringify(data ?? rows, null, 2) + "\n")}>JSON</button>
  </div>;
}
