import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";
import { loadYukkuriAssets, nextPortrait, PullCord } from "../src/components/galactrex/pull-cord-yukkuri";
import { pullCordGeometry } from "../src/components/galactrex/motion/use-pull-cord";

const cirno = "ゆっくりチルノ";
const daiyousei = "ゆっくり大妖精";
const baseLayers = ["002_体/001_00.png", "003_眉/001_06.png", "004_目/006_猫目.png", "005_口/001_19.png", "007_髪/001_00.png"];
const surprised = "004_目/007_びっくり.png";
const png = () => new Response(null, { headers: { "Content-Type": "image/png" } });

function mockAssets(light: string[], dark: string[], overrides = new Map<string, () => Response>()) {
  const available = new Set([...light.map((file) => `${cirno}/${file}`), ...dark.map((file) => `${daiyousei}/${file}`)]);
  const fetchAsset = vi.fn(async (url: string, init: RequestInit) => {
    expect(init.method).toBe("HEAD");
    expect(init.cache).toBe("no-store");
    const path = decodeURIComponent(url).replace("/yukkuri/", "");
    return overrides.get(path)?.() ?? (available.has(path) ? png() : new Response(null, { status: 404 }));
  });
  vi.stubGlobal("fetch", fetchAsset);
  return fetchAsset;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("keeps an otherwise complete character with a missing eye, excludes individual errors and accepts an available transparent eye", async () => {
  const html = "004_目/005_びっくり.png";
  const rejected = "004_目/008_ふえ(怒).png";
  const fetchAsset = mockAssets([...baseLayers, surprised], [...baseLayers, "004_目/025_白目.png"], new Map([
    [`${daiyousei}/${html}`, () => new Response(null, { headers: { "Content-Type": "text/html" } })],
    [`${daiyousei}/${rejected}`, () => { throw new TypeError("Synthetic network error"); }],
  ]));
  const signal = new AbortController().signal;
  const assets = await loadYukkuriAssets(signal);
  expect(fetchAsset).toHaveBeenCalledWith(expect.any(String), { method: "HEAD", cache: "no-store", signal });
  expect(assets?.light?.eyes).toEqual(["006_猫目.png", "007_びっくり.png"]);
  expect(assets?.dark?.eyes).toEqual(["006_猫目.png", "025_白目.png"]);

  vi.spyOn(Math, "random").mockReturnValue(0);
  const first = nextPortrait(assets!.dark!);
  expect(first.eye).toBe("006_猫目.png");
  expect(nextPortrait(assets!.dark!, first).eye).toBe("025_白目.png");
});

it.each(["002_体", "003_眉", "004_目", "005_口", "007_髪"])("falls back only for the theme missing %s", async (group) => {
  mockAssets(baseLayers, baseLayers.filter((file) => !file.startsWith(group)));
  const assets = await loadYukkuriAssets();
  expect(assets?.light).toBeTruthy();
  expect(assets?.dark).toBeNull();
});

it("returns no enableable themes when both characters are incomplete", async () => {
  mockAssets(["008_他/007_眼鏡.png"], []);
  await expect(loadYukkuriAssets()).resolves.toBeNull();
});

it("omits missing optional layers and keeps the only possible portrait", async () => {
  mockAssets([...baseLayers, "001_後/001_後ろ姿.png"], []);
  const assets = (await loadYukkuriAssets())!.light!;
  vi.spyOn(Math, "random").mockReturnValue(0);
  const first = nextPortrait(assets);
  expect(first).toMatchObject({ eye: "006_猫目.png", tint: null, extra: null });
  expect(nextPortrait(assets, first)).toBe(first);

  const markup = renderToStaticMarkup(<PullCord assets={assets} theme="light" label="Synthetic" onPull={() => {}} />);
  expect(markup.match(/<img /g)).toHaveLength(5);
  expect(markup).toContain(encodeURIComponent("006_猫目.png"));
  expect(markup).not.toContain(encodeURIComponent("001_後ろ姿.png"));
});

it("scales the complete yukkuri pull cord with the workbench scale", async () => {
  mockAssets(baseLayers, []);
  const assets = (await loadYukkuriAssets())!.light!;
  vi.stubGlobal("document", { documentElement: {} });
  vi.stubGlobal("getComputedStyle", () => ({ fontSize: "24px" }));
  const markup = renderToStaticMarkup(<PullCord assets={assets} theme="light" label="Synthetic"
    length={100} threshold={40} avatarWidth={60} onPull={() => {}} />);

  expect(markup).toContain('width="72"');
  expect(markup).toContain('height="246"');
  expect(markup).toMatch(/width="13\.649/);
  expect(markup).toMatch(/stroke-width="11\.024/);
  expect(markup).toContain('d="M 36 0 Q 36 64.911 36 118.02"');
  expect(markup).toContain("top:135px;left:21px");
  expect(markup).toContain("width:90px;height:78px");
  expect(markup).toContain("clip-path:inset(0 -100vmax -100vmax -100vmax)");
  expect(pullCordGeometry({ length: 100, threshold: 40, attachOffset: 20, scale: 1.5 })).toEqual({
    center: 36, length: 150, threshold: 60, attachOffset: 30,
    dragLeft: -42, dragRight: 42, dragBottom: 120, tugDistance: 78,
  });
});

it("can change a mouth or toggle an available effect when the eyes have no alternative", async () => {
  mockAssets([...baseLayers, "005_口/002_18.png", "006_顔色/001_悪意.png"], []);
  const assets = (await loadYukkuriAssets())!.light!;
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  const first = nextPortrait(assets);
  expect(nextPortrait(assets, first).mouth).toBe("001_19.png");
  const onlyOneMouth = { ...assets, mouths: [first.mouth] as const };
  expect(nextPortrait(onlyOneMouth, first).tint).toBe("001_悪意.png");
});
