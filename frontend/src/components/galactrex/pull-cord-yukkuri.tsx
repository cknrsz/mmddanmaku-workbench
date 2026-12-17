"use client";
/*
 * Galactrex UI Components: Pull Cord (free component)
 * Free to use in your own and client projects.
 * Do not resell or republish it as part of a component library or kit.
 * https://galactrex.com/ui/license/
 *
 * Yukkuri skin: copy your two original PNG folders into:
 *   frontend/public/yukkuri/ゆっくりチルノ/...
 *   frontend/public/yukkuri/ゆっくり大妖精/...
 * Preserve the original numbered folders and PNG filenames.
 *
 * onPull retains its original meaning: only a click / qualifying pull
 * invokes it. Every completed drag (including short ones) and click
 * generates a new random portrait. A theme change chooses the other character.
 */
import { useId, useState, type ReactNode } from "react";
import { motion } from "motion/react";
import { cx } from "./motion/cx";
import { PULL_CORD_TOP_CLIP, usePullCord } from "./motion/use-pull-cord";
import { useUiScale } from "../../uiScale";

type ThemeMode = "light" | "dark";
type AssetGroup = "back" | "body" | "brows" | "eyes" | "mouths" | "tints" | "hair" | "extras";
const REQUIRED_GROUPS = ["body", "brows", "eyes", "mouths", "hair"] as const;
type AssetLists = Record<AssetGroup, readonly string[]>;
type PortraitAssets = AssetLists & Record<(typeof REQUIRED_GROUPS)[number], readonly [string, ...string[]]>;
export type YukkuriAssets = Record<ThemeMode, PortraitAssets | null>;

export type PullCordProps = {
  /** As before: called once per successful pull / click. */
  onPull: () => void;
  label: string;
  /** Resting distance from the mount to the center of the portrait. */
  length?: number;
  threshold?: number;
  /** Keep optional custom-handle support. When omitted, show the Yukkuri face. */
  handle?: ReactNode;
  className?: string;
  theme: ThemeMode;
  assets: PortraitAssets;
  /** Yukkuri image width (default 58.8px, 30% below the previous 84px). */
  avatarWidth?: number;
};

// Exact filenames from the uploaded 191-PNG metadata inventory.
// All source PNGs are 1500x1300 transparent canvases, so overlay them
// at identical coordinates. Do NOT crop each PNG separately.
const YUKKURI_FILES: Record<ThemeMode, AssetLists> = {
  light: {
    back: ["001_後ろ姿.png", "002_リボン.png"],
    body: ["001_00.png"],
    brows: ["001_06.png", "002_05.png", "003_04.png", "004_03.png", "005_02.png", "006_01.png", "007_00.png"],
    eyes: [
      "001_うるるん.png", "002_I I.png", "003_きゅるん.png", "004_うへえ.png", "005_びっくり.png", "006_猫目.png",
      "007_びっくり.png", "008_ふえ(怒).png", "009_ふえ.png", "010_。。.png", "011_・・.png", "012_ぬーん.png",
      "013_／　＼.png", "014_＼　／.png", "015_点(縦).png", "016_点(横).png", "017___2.png", "018_〉　〈.png",
      "019_ーー.png", "020_すやあ.png", "021_(^^).png", "022_ギクリ.png", "023_ウインク(闇).png", "024_ウインク.png",
      "025_白目.png", "026_え？.png", "027_うるうる.png", "028_わお(闇).png", "029_わお.png", "030_ぐるぐる.png",
      "031_♡.png", "032_キラキラ.png", "033_下目(闇).png", "034_下目.png", "035_右向き(闇).png", "036_右向き.png",
      "037_キリッ2(闇).png", "038_キリッ2.png", "039_キリッ(闇).png", "040_キリッ.png", "041_01.png", "042_01.1.png",
      "043_01.0.png", "044_00.png", "045_00.1.png", "046_00.0.png",
    ],
    mouths: [
      "001_19.png", "002_18.png", "003_17.png", "004_16.png", "005_15.png", "006_14.png",
      "007_13.png", "008_12.png", "009_11.png", "010_10.png", "011_09.png", "012_08.png",
      "013_07.png", "014_06.png", "015_06.0.png", "016_05.png", "017_05.0.png", "018_04.png",
      "019_04.0.png", "020_03.png", "021_03.0.png", "022_02.png", "023_02.0.png", "024_01.png",
      "025_01.0.png", "026_00.png", "027_00.0.png",
    ],
    tints: ["001_悪意.png", "002_赤らめ2.png", "003_赤らめ.png", "004_黒影.png", "005_青ざめ.png"],
    hair: ["001_00.png"],
    extras: [
      "001_たんこぶ.png", "002_( _｀ω´).png", "003_(^_^;).png", "004_涙.png", "005_猫耳.png", "006_サングラス.png",
      "007_眼鏡.png",
    ],
  },
  dark: {
    back: ["001_後ろ姿.png"],
    body: ["001_00.png"],
    brows: ["001_06.png", "002_05.png", "003_04.png", "004_03.png", "005_02.png", "006_01.png", "007_00.png"],
    eyes: [
      "001_うるるん.png", "002_I I.png", "003_きゅるん.png", "004_うへえ.png", "005_びっくり.png", "006_猫目.png",
      "007_びっくり.png", "008_ふえ(怒).png", "009_ふえ.png", "010_。。.png", "011_・・.png", "012_ぬーん.png",
      "013_／　＼.png", "014_＼　／.png", "015_点(縦).png", "016_点(横).png", "017___2.png", "018_〉　〈.png",
      "019_ーー.png", "020_すやあ.png", "021_(^^).png", "022_ギクリ.png", "023_ウインク(闇).png", "024_ウインク.png",
      "025_白目.png", "026_え？.png", "027_うるうる.png", "028_わお(闇).png", "029_わお.png", "030_ぐるぐる.png",
      "031_♡.png", "032_キラキラ.png", "033_下目（闇）.png", "034_下目.png", "035_右向き(闇).png", "036_右向き.png",
      "037_キリッ2（闇）.png", "038_キリッ2.png", "039_キリッ(闇).png", "040_キリッ.png", "041_01.png", "042_01.1.png",
      "043_01.0.png", "044_00.png", "045_00.1.png", "046_00.0.png",
    ],
    mouths: [
      "001_19.png", "002_18.png", "003_17.png", "004_16.png", "005_15.png", "006_14.png",
      "007_13.png", "008_12.png", "009_11.png", "010_10.png", "011_09.png", "012_08.png",
      "013_07.png", "014_06.png", "015_06.0.png", "016_05.png", "017_05.0.png", "018_04.png",
      "019_04.0.png", "020_03.png", "021_03.0.png", "022_02.png", "023_02.0.png", "024_01.png",
      "025_01.0.png", "026_00.png", "027_00.0.png",
    ],
    tints: ["001_悪意.png", "002_赤らめ2.png", "003_赤らめ.png", "004_黒影.png", "005_青ざめ.png"],
    hair: ["001_00.png"],
    extras: [
      "001_たんこぶ.png", "002_( _｀ω´).png", "003_(^_^;).png", "004_涙.png", "005_猫耳.png", "006_サングラス.png",
      "007_眼鏡.png",
    ],
  },
};

const CHARACTER_FOLDER: Record<ThemeMode, string> = {
  light: "ゆっくりチルノ",
  dark: "ゆっくり大妖精",
};

const GROUP_FOLDER: Record<AssetGroup, string> = {
  back: "001_後",
  body: "002_体",
  brows: "003_眉",
  eyes: "004_目",
  mouths: "005_口",
  tints: "006_顔色",
  hair: "007_髪",
  extras: "008_他",
};

function pngUrl(mode: ThemeMode, group: AssetGroup, filename: string): string {
  return ["", "yukkuri", CHARACTER_FOLDER[mode], GROUP_FOLDER[group], filename]
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

function hasRequiredLayers(assets: AssetLists): assets is PortraitAssets {
  return REQUIRED_GROUPS.every((group) => assets[group].length > 0);
}

export async function loadYukkuriAssets(signal?: AbortSignal): Promise<YukkuriAssets | null> {
  async function scan(mode: ThemeMode): Promise<PortraitAssets | null> {
    const files = YUKKURI_FILES[mode];
    const available: Record<AssetGroup, string[]> = {
      back: [], body: [], brows: [], eyes: [], mouths: [], tints: [], hair: [], extras: [],
    };
    await Promise.all((Object.keys(files) as AssetGroup[]).map(async (group) => {
      const results = await Promise.all(files[group].map(async (file) => {
        try {
          const response = await fetch(pngUrl(mode, group, file), { method: "HEAD", cache: "no-store", signal });
          return response.ok && response.headers.get("content-type")?.split(";")[0]?.trim().toLowerCase() === "image/png";
        } catch { return false; }
      }));
      available[group] = files[group].filter((_, index) => results[index]);
    }));
    return hasRequiredLayers(available) ? available : null;
  }

  const [light, dark] = await Promise.all([scan("light"), scan("dark")]);
  return light || dark ? { light, dark } : null;
}

type Portrait = {
  brow: string;
  eye: string;
  mouth: string;
  tint: string | null;
  extra: string | null;
};

function oneOf(items: readonly string[]): string | null {
  return items[Math.floor(Math.random() * items.length)] ?? null;
}

function requiredChoice(items: readonly [string, ...string[]]): string {
  return oneOf(items) ?? items[0];
}

export function nextPortrait(list: PortraitAssets, previous?: Portrait): Portrait {
  const generate = (): Portrait => ({
    brow: requiredChoice(list.brows),
    eye: requiredChoice(list.eyes),
    mouth: requiredChoice(list.mouths),
    // Effects/props are optional; other facial features are always randomized.
    tint: Math.random() < 0.30 ? oneOf(list.tints) : null,
    extra: Math.random() < 0.22 ? oneOf(list.extras) : null,
  });
  let result = generate();
  if (!previous) return result;

  // A click must actually change something, even on a rare identical draw.
  for (let attempt = 0; attempt < 10 && isSamePortrait(result, previous); attempt++) {
    result = generate();
  }
  if (!isSamePortrait(result, previous)) return result;

  for (const [layer, choices] of [
    ["eye", list.eyes], ["brow", list.brows], ["mouth", list.mouths],
    ["tint", [null, ...list.tints]], ["extra", [null, ...list.extras]],
  ] as const) {
    const alternative = choices.find((choice) => choice !== previous[layer]);
    if (alternative !== undefined) return { ...previous, [layer]: alternative };
  }
  return previous;
}

function isSamePortrait(a: Portrait, b: Portrait): boolean {
  return a.brow === b.brow && a.eye === b.eye && a.mouth === b.mouth &&
    a.tint === b.tint && a.extra === b.extra;
}

function PortraitLayer({
  mode, group, filename,
}: { mode: ThemeMode; group: AssetGroup; filename: string }) {
  return (
    <img
      aria-hidden="true"
      alt=""
      draggable={false}
      loading="eager"
      decoding="async"
      width={1500}
      height={1300}
      src={pngUrl(mode, group, filename)}
      className="pointer-events-none absolute inset-0 block h-full w-full select-none"
      style={{ objectFit: "fill" }}
    />
  );
}

function YukkuriPortrait({ mode, assets, portrait }: { mode: ThemeMode; assets: PortraitAssets; portrait: Portrait }) {
  const bow = "002_リボン.png";
  return (
    <span aria-hidden="true" className="pointer-events-none absolute inset-0 block">
      {/* Never combine PNGs from different characters. */}
      {/* Cirno's bow sits behind the front face; the rear-facing head
          is deliberately not combined with front-facing expressions. */}
      {mode === "light" && assets.back.includes(bow) && (
        <PortraitLayer mode={mode} group="back" filename={bow} />
      )}
      <PortraitLayer mode={mode} group="body" filename={assets.body[0]} />
      {portrait.tint && <PortraitLayer mode={mode} group="tints" filename={portrait.tint} />}
      <PortraitLayer mode={mode} group="brows" filename={portrait.brow} />
      <PortraitLayer mode={mode} group="eyes" filename={portrait.eye} />
      <PortraitLayer mode={mode} group="mouths" filename={portrait.mouth} />
      <PortraitLayer mode={mode} group="hair" filename={assets.hair[0]} />
      {portrait.extra && <PortraitLayer mode={mode} group="extras" filename={portrait.extra} />}
    </span>
  );
}

/**
 * Original physics are unchanged: same x/y MotionValues, drag limits,
 * threshold check, click tug, and spring parameters. Only the visible
 * rope stroke, its contact point with the larger portrait, and the handle
 * artwork differ.
 */
export function PullCord({
  onPull,
  label,
  length = 200,
  threshold = 44,
  handle,
  className,
  theme,
  assets,
  avatarWidth = 58.8,
}: PullCordProps) {
  const patternId = useId().replace(/:/g, "");
  const scale = useUiScale();
  const [selection, setSelection] = useState(() => ({ assets, portrait: nextPortrait(assets) }));
  if (selection.assets !== assets) {
    setSelection({ assets, portrait: nextPortrait(assets) });
  }

  const shufflePortrait = () => {
    setSelection((previous) => ({
      assets,
      portrait: nextPortrait(assets, previous.assets === assets ? previous.portrait : undefined),
    }));
  };

  const faceHeight = avatarWidth * 1300 / 1500;
  // Shift the visible rope endpoint up to meet the portrait's hair.
  const attachOffset = faceHeight / 2 - faceHeight * 0.09;
  const { path, x, y, handleInteraction } = usePullCord({
    onPull, length, threshold, attachOffset, onGesture: shufflePortrait, scale,
  });
  const cordHeight = (length + 64) * scale;
  const patternSize = 9.1 * scale;

  return (
    <div
      className={cx("relative inline-block w-12 select-none", className)}
      style={{ height: cordHeight, clipPath: PULL_CORD_TOP_CLIP }}
    >
      <svg
        aria-hidden="true"
        className="pointer-events-none absolute left-0 top-0 overflow-visible"
        width={48 * scale}
        height={cordHeight}
      >
        <defs>
          <pattern
            id={`${patternId}-hemp`}
            width={patternSize}
            height={patternSize}
            patternUnits="userSpaceOnUse"
            patternTransform="rotate(40)"
          >
            <rect width={patternSize} height={patternSize} fill="#d0a373" />
            <path d={`M 0 0 V ${patternSize}`} stroke="#795337" strokeWidth={1.82 * scale} opacity="0.72" />
            <path d={`M ${2.8 * scale} 0 V ${patternSize}`} stroke="#f0c99a" strokeWidth={1.26 * scale} opacity="0.92" />
            <path d={`M ${6.3 * scale} 0 V ${patternSize}`} stroke="#ac7c52" strokeWidth={0.77 * scale} opacity="0.65" />
          </pattern>
        </defs>
        {/* Thick outlined, diagonally wound hemp rope (not a flat line). */}
        <motion.path d={path} fill="none" stroke="#32251d" strokeWidth={7.35 * scale} strokeLinecap="round" />
        <motion.path d={path} fill="none" stroke="#bc8959" strokeWidth={5.81 * scale} strokeLinecap="round" />
        <motion.path d={path} fill="none" stroke={`url(#${patternId}-hemp)`} strokeWidth={5.18 * scale} strokeLinecap="round" />
        <motion.path d={path} fill="none" stroke="#f5cda0" strokeWidth={0.7 * scale} strokeLinecap="round" opacity={0.22} />
      </svg>
      <motion.button
        type="button"
        aria-label={label}
        {...handleInteraction}
        style={{ x, y, top: (length - 10) * scale, left: 14 * scale }}
        className="pointer-events-auto absolute grid size-5 cursor-grab touch-none place-items-center rounded-full outline-none focus-visible:ring-2 focus-visible:ring-accent-focus focus-visible:ring-offset-2 focus-visible:ring-offset-canvas active:cursor-grabbing"
      >
        {handle ?? (
          <span
            className="pointer-events-auto absolute left-1/2 top-1/2 block cursor-grab active:cursor-grabbing"
            style={{
              width: avatarWidth * scale,
              height: faceHeight * scale,
              transform: "translate(-50%, -50%)",
              touchAction: "none",
            }}
          >
            <YukkuriPortrait mode={theme} assets={assets} portrait={selection.portrait} />
          </span>
        )}
      </motion.button>
    </div>
  );
}
