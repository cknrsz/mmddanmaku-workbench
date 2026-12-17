import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import type {
  BilibiliAccountRole, BilibiliLoginStatus, BilibiliProfile,
} from "../api/workbench";
import { PullCord as YukkuriCord, type YukkuriAssets } from "../components/galactrex/pull-cord-yukkuri";
import { PullCord as OldCord } from "../components/galactrex/pull-cord-old";
import { startDesktopDragGesture } from "../desktopWindow";
import { currentWindowControlLayer, subscribeDialogLayer } from "../dialogLayer";
import { BilibiliAccountMenu } from "./BilibiliLogin";

// Leaves about 3px between the visible portrait artwork and the workflow cards.
const CORD_LENGTH = 51;

export type WorkbenchTopBarProps = {
  session: boolean;
  interruptedSends: number;
  resumingSends: boolean;
  onResumeSends: () => void;
  onOpenPresets: () => void;
  onOpenSettings: () => void;
  onLogin: () => void;
  bilibiliLogin?: BilibiliLoginStatus;
  secondaryProfile?: BilibiliProfile | null;
  loggingOut?: BilibiliAccountRole;
  onLogout: (role: BilibiliAccountRole) => void;
  darkTheme: boolean;
  activeYukkuri: YukkuriAssets["light"];
  yukkuriAvatarWidth: number;
  onToggleTheme: () => void;
  windowMaximized: boolean;
  onMinimize: () => void;
  onToggleMaximize: () => void;
  onBeginDrag: () => void;
  onClose: () => void;
  sendStatus?: {
    network?: string;
    speed?: string;
  };
};

function WorkbenchIcon() {
  return <img src="/danmaku-workbench.svg" alt="" draggable={false} className="size-[18px] shrink-0" />;
}

function ControlIcon({ children }: { children: ReactNode }) {
  return <svg aria-hidden="true" viewBox="0 0 10 10" width="10" height="10" fill="none"
    stroke="currentColor" strokeWidth="1">{children}</svg>;
}

function useDesktopWindowDrag(onBeginDrag: () => void) {
  const cleanup = useRef<() => void>();
  useEffect(() => () => cleanup.current?.(), []);

  return (event: ReactMouseEvent<HTMLDivElement>) => {
    cleanup.current?.();
    cleanup.current = startDesktopDragGesture(event, onBeginDrag);
  };
}

type WindowControlsProps = {
  maximized: boolean;
  darkTheme: boolean;
  onMinimize: () => void;
  onToggleMaximize: () => void;
  onClose: () => void;
  detached?: boolean;
};

const useClientLayoutEffect = typeof window === "undefined" ? useEffect : useLayoutEffect;

function WindowControls({ maximized, darkTheme, onMinimize, onToggleMaximize, onClose, detached = false }: WindowControlsProps) {
  const base = "grid h-full w-[46px] place-items-center transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent-focus";
  const regular = `${base} text-ink-secondary ${darkTheme ? "hover:bg-white/10" : "hover:bg-black/5"} hover:text-ink`;
  const maximizeLabel = maximized ? "还原" : "最大化";

  return <div data-window-controls="true" data-window-controls-floating={detached ? "true" : undefined}
    role="group" aria-label="窗口控制"
    className={detached
      ? `fixed z-[100] flex h-[44px] shrink-0 select-none items-stretch border-b border-line/60 bg-canvas ${maximized ? "right-0 top-0" : "right-px top-px"}`
      : "flex h-full shrink-0 select-none items-stretch"}>
    <button type="button" aria-label="最小化" title="最小化" className={regular} onClick={onMinimize}>
      <ControlIcon><path d="M0.5 5.5h9" /></ControlIcon>
    </button>
    <button type="button" aria-label={maximizeLabel} title={maximizeLabel} className={regular} onClick={onToggleMaximize}>
      <ControlIcon>{maximized
        ? <><rect x="0.5" y="2.5" width="7" height="7" /><path d="M2.5 2.5V0.5h7v7h-2" /></>
        : <rect x="0.5" y="0.5" width="9" height="9" />}</ControlIcon>
    </button>
    <button type="button" aria-label="关闭" title="关闭"
      className={`${base} text-ink-secondary hover:bg-[#C42B1C] hover:text-white`} onClick={onClose}>
      <ControlIcon><path d="M0.5 0.5l9 9M9.5 0.5l-9 9" /></ControlIcon>
    </button>
  </div>;
}

function useWindowControlLayer() {
  const [layer, setLayer] = useState<HTMLElement | null>(null);
  useClientLayoutEffect(() => {
    let active = true;
    const sync = () => { if (active) setLayer(currentWindowControlLayer()); };
    sync();
    const unsubscribe = subscribeDialogLayer(sync);
    const observer = new MutationObserver(sync);
    observer.observe(document.body, {
      subtree: true, childList: true, attributes: true, attributeFilter: ["open", "data-window-control-layer"],
    });
    return () => {
      active = false;
      unsubscribe();
      observer.disconnect();
    };
  }, []);
  return layer;
}

function WindowControlsHost(props: WindowControlsProps) {
  const layer = useWindowControlLayer();
  const controls = <WindowControls {...props} detached={layer !== null} />;
  return <div data-window-controls-slot="true" className="h-full w-[138px] shrink-0">
    {layer ? createPortal(controls, layer) : controls}
  </div>;
}

export function WorkbenchTopBar({
  session,
  interruptedSends,
  resumingSends,
  onResumeSends,
  onOpenPresets,
  onOpenSettings,
  onLogin,
  bilibiliLogin,
  secondaryProfile,
  loggingOut,
  onLogout,
  darkTheme,
  activeYukkuri,
  yukkuriAvatarWidth,
  onToggleTheme,
  windowMaximized,
  onMinimize,
  onToggleMaximize,
  onBeginDrag,
  onClose,
  sendStatus,
}: WorkbenchTopBarProps) {
  const onDragMouseDown = useDesktopWindowDrag(onBeginDrag);
  const cordTheme = darkTheme ? "dark" : "light";
  const cord = (className: string) => activeYukkuri
    ? <YukkuriCord className={className} length={CORD_LENGTH} threshold={50} avatarWidth={yukkuriAvatarWidth}
      label={darkTheme ? "开灯，切换到日间模式" : "关灯，切换到夜间模式"}
      theme={cordTheme} assets={activeYukkuri} onPull={onToggleTheme} />
    : <OldCord className={className} length={CORD_LENGTH} threshold={50}
      label={darkTheme ? "开灯，切换到日间模式" : "关灯，切换到夜间模式"} onPull={onToggleTheme} />;

  const compact = "px-2 py-1 text-xs";
  const actions = session && <>
    {interruptedSends > 1 && <button type="button"
      className="secondary whitespace-nowrap border-success-line bg-success-tint px-2 py-1 text-xs text-success"
      title="恢复因后台中断而暂停的弹幕发送任务" disabled={resumingSends} onClick={onResumeSends}>
      {resumingSends ? "正在恢复…" : "恢复所有任务"}
    </button>}
    <button type="button" className={`secondary inline-flex items-center gap-1.5 ${compact}`}
      aria-haspopup="dialog" onClick={onOpenPresets}>
      LLM分析预设
    </button>
    <button type="button" className={`secondary inline-flex items-center gap-1.5 ${compact}`}
      aria-haspopup="dialog" onClick={onOpenSettings}>
      <span aria-hidden="true" className="text-sm leading-none">⚙</span>
      设置
    </button>
    {!bilibiliLogin?.profile && <button type="button" className={`secondary ${compact}`}
      aria-haspopup="dialog" onClick={onLogin}>登录</button>}
    {(bilibiliLogin?.profile || secondaryProfile) && <BilibiliAccountMenu
      primary={bilibiliLogin?.profile} secondary={secondaryProfile} busy={loggingOut}
      onLogout={onLogout} />}
  </>;

  const sendStatusItems = sendStatus && (sendStatus.network || sendStatus.speed)
    ? <div data-window-send-status="true" role="status"
      className="flex shrink-0 select-none items-center gap-1.5 whitespace-nowrap font-mono text-xs leading-none font-semibold tabular-nums">
      {sendStatus.network && <span className="text-danger">{sendStatus.network}</span>}
      {sendStatus.speed && <span className="text-success">{sendStatus.speed}</span>}
    </div>
    : null;

  return <header className="relative z-40 flex h-[44px] shrink-0 select-none items-stretch border-b border-line/60 bg-canvas">
    <div className="flex shrink-0 items-center gap-2 pl-3 pr-2">
      <WorkbenchIcon />
      <h1 className="whitespace-nowrap text-sm font-semibold tracking-tight">弹幕迁移工作台</h1>
    </div>
    <div data-window-drag-region="true" aria-hidden="true"
      className="pywebview-drag-region h-full min-w-0 flex-1 select-none"
      onMouseDown={onDragMouseDown}
      onDoubleClick={(event) => { event.preventDefault(); onToggleMaximize(); }} />
    {sendStatusItems && <div className="flex shrink-0 select-none items-center px-2">
      {sendStatusItems}
    </div>}
    {session && <div data-window-actions="true"
      className="flex shrink-0 select-none items-center gap-1 pr-2">
      {actions}
    </div>}
    <span aria-hidden="true" className="mx-0.5 h-4 w-px shrink-0 self-center bg-line/70" />
    <WindowControlsHost maximized={windowMaximized} darkTheme={darkTheme}
      onMinimize={onMinimize} onToggleMaximize={onToggleMaximize} onClose={onClose} />
    {/* Start under the 1px bottom border so the clipped rope meets its lower edge without a gap. */}
    <div className="pointer-events-none absolute z-10 h-0 w-12 select-none overflow-visible"
      style={{ top: "calc(100% + 1px)", right: "calc(92px - 1.5rem)" }}>
      {cord("pointer-events-none top-0")}
    </div>
  </header>;
}
