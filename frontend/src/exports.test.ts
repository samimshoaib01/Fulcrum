import { expect, it } from "vitest";
import { toCsv } from "./exports";

it("quotes punctuation, includes columns across rows and neutralizes spreadsheet formulas", () => {
  expect(toCsv([
    { id: 'A, "B"', cost: "-0.0123", note: "=5+2" },
    { id: "row", note: "line\nbreak", count: 2 },
    { id: "another", note: "  @formula" },
  ])).toBe(
    '"id","cost","note","count"\r\n' +
    '"A, ""B""","-0.0123","\'=5+2",""\r\n' +
    '"row","","line\nbreak","2"\r\n' +
    '"another","","\'  @formula",""\r\n',
  );
});
