// One view that can't be drawn must not take the whole budget with it. Without a boundary React removes everything on
// the first error, and the person looks at an empty page.
import { Component } from "react";
import type { ReactNode } from "react";
import { t } from "../i18n";

interface ViewBoundaryProps {
  /** Another value tries again: the person opened another view or month, or reloaded the budget. */
  attempt: string;
  children: ReactNode;
}

interface ViewBoundaryState { failed: boolean }

export class ViewBoundary extends Component<ViewBoundaryProps, ViewBoundaryState> {
  override state: ViewBoundaryState = { failed: false };

  static getDerivedStateFromError(): ViewBoundaryState {
    return { failed: true };
  }

  override componentDidUpdate(previous: ViewBoundaryProps): void {
    if (this.state.failed && previous.attempt !== this.props.attempt) this.setState({ failed: false });
  }

  override render(): ReactNode {
    return this.state.failed ? <p className="budget-notice" role="alert">{t("budget.main.error")}</p> : this.props.children;
  }
}
