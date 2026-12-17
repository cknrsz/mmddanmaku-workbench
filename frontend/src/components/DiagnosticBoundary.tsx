import { Component, type ReactNode } from "react";
import { flushDiagnostics, report } from "../api/diagnostics";

export function DiagnosticFallback() {
  return <main role="alert" className="flex min-h-dvh flex-col items-center justify-center gap-3 p-6 text-center">
    <p>工作台遇到意外错误。</p>
    <button type="button" className="primary" onClick={() => window.location.reload()}>重新加载</button>
  </main>;
}

export class DiagnosticBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: Error) {
    report("render", "workbench", error);
    void flushDiagnostics();
  }

  render() {
    if (this.state.failed) return <DiagnosticFallback />;
    return this.props.children;
  }
}
