import { Component, type ReactNode } from "react";
import { flushDiagnostics, report } from "../api/diagnostics";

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
    if (this.state.failed) {
      return <main role="alert">
        <p>工作台遇到意外错误。</p>
        <button type="button" onClick={() => window.location.reload()}>重新加载</button>
      </main>;
    }
    return this.props.children;
  }
}
