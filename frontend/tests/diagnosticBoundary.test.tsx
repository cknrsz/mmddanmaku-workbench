import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { DiagnosticFallback } from "../src/components/DiagnosticBoundary";

it("centers the unexpected-error page and renders reload as a styled button", () => {
  const html = renderToStaticMarkup(<DiagnosticFallback />);
  const main = html.match(/^<main[^>]*>/)?.[0] ?? "";

  expect(main).toContain('role="alert"');
  expect(main).toContain("min-h-dvh");
  expect(main).toContain("flex-col");
  expect(main).toContain("items-center");
  expect(main).toContain("justify-center");
  expect(html).toContain('<button type="button" class="primary">重新加载</button>');
});
