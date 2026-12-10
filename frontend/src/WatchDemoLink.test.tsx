import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";
import { WatchDemoLink } from "./WatchDemoLink";

test("the demo video opens the supplied Loom share in a new tab", () => {
  const link = renderToStaticMarkup(createElement(WatchDemoLink));

  expect(link).toContain('href="https://www.loom.com/share/b5917c80247043f99ecf17dea97f3488"');
  expect(link).toContain('target="_blank"');
  expect(link).toContain('rel="noopener noreferrer"');
  expect(link).toContain('aria-label="Watch demo (opens in a new tab)"');
});
