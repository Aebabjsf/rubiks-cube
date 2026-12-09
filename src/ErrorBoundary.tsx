import React from 'react';
import type { ReactNode } from 'react';
import { Html } from '@react-three/drei';

interface Props {
  children: ReactNode;
}

interface State {
  hasError: boolean;
  error: Error | null;
}

export class ErrorBoundary extends React.Component<Props, State> {
  constructor(props: Props) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error };
  }

  componentDidCatch(error: Error, errorInfo: React.ErrorInfo) {
    console.error("ErrorBoundary caught an error", error, errorInfo);
  }

  render() {
    if (this.state.hasError) {
      return (
        <Html center>
          <div style={{ padding: 20, color: 'white', backgroundColor: 'rgba(127, 29, 29, 0.92)', maxWidth: 420, borderRadius: 12, textAlign: 'center' }}>
            <h2 style={{ fontWeight: 700, marginBottom: 8 }}>Ошибка 3D-рендеринга</h2>
            <p style={{ fontSize: 13, opacity: 0.85 }}>Не удалось отобразить головоломку. Попробуйте перезагрузить страницу.</p>
            {import.meta.env.DEV && (
              <pre style={{ whiteSpace: 'pre-wrap', fontSize: 11, marginTop: 12, textAlign: 'left' }}>{this.state.error?.toString()}</pre>
            )}
          </div>
        </Html>
      );
    }
    return this.props.children; 
  }
}
