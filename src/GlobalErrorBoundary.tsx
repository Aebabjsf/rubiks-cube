import React, { Component } from "react";
import type { ErrorInfo, ReactNode } from "react";

interface Props {
  children?: ReactNode;
}

interface State {
  hasError: boolean;
  error: Error | null;
  errorInfo: ErrorInfo | null;
}

export class GlobalErrorBoundary extends Component<Props, State> {
  public state: State = {
    hasError: false,
    error: null,
    errorInfo: null
  };

  public static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error, errorInfo: null };
  }

  public componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    console.error("Uncaught error:", error, errorInfo);
    this.setState({ errorInfo });
  }

  public render() {
    if (this.state.hasError) {
      const isDev = import.meta.env.DEV;
      return (
        <div className="min-h-screen flex flex-col items-center justify-center p-6 bg-slate-950 text-white text-center">
          <h1 className="text-2xl font-bold text-red-400 mb-2">Произошла непредвиденная ошибка</h1>
          <p className="text-sm text-white/70 mb-6">Попробуйте обновить страницу или вернуться на главную.</p>
          <button
            onClick={() => window.location.reload()}
            className="px-5 py-2.5 rounded-xl bg-brand-500 hover:bg-brand-600 text-white font-semibold text-sm cursor-pointer"
          >
            Обновить страницу
          </button>
          {isDev && (
            <div className="mt-6 max-w-2xl w-full text-left overflow-auto bg-black/60 p-4 rounded-xl border border-white/10">
              <pre className="text-xs text-red-300 whitespace-pre-wrap">{this.state.error?.toString()}</pre>
              <pre className="text-[11px] text-white/50 whitespace-pre-wrap mt-2">{this.state.error?.stack}</pre>
            </div>
          )}
        </div>
      );
    }

    return this.props.children;
  }
}
