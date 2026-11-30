import { Component } from 'react';
import type { ErrorInfo, ReactNode } from 'react';
import { AlertTriangle, RefreshCw } from 'lucide-react';

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

/** Remove cached weather snapshots that may hold an incompatible schema. */
function clearCachedSnapshots(): void {
  try {
    const keysToRemove: string[] = [];
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i);
      if (key && key.startsWith('climarc_snap_')) {
        keysToRemove.push(key);
      }
    }
    keysToRemove.forEach((key) => localStorage.removeItem(key));
  } catch {
    // Ignore storage access errors in restricted environments
  }
}

/** Catches uncaught render errors and offers one-tap cache & SW reset recovery. */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = {
    hasError: false,
    errorMessage: '',
  };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      errorMessage: error.message || 'Error inesperado al renderizar la aplicación.',
    };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('[ClimaRC] Error de renderizado capturado:', error, info.componentStack);
    clearCachedSnapshots();
  }

  private handleResetAndReload = async (): Promise<void> => {
    clearCachedSnapshots();
    try {
      if ('serviceWorker' in navigator) {
        const registrations = await navigator.serviceWorker.getRegistrations();
        await Promise.all(registrations.map((reg) => reg.unregister()));
      }
      if ('caches' in window) {
        const cacheNames = await caches.keys();
        await Promise.all(cacheNames.map((name) => caches.delete(name)));
      }
    } catch (e) {
      console.warn('[ClimaRC] No se pudo limpiar caché/SW completamente:', e);
    }
    window.location.reload();
  };

  render(): ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }

    return (
      <div className="min-h-screen bg-[#0B1120] text-slate-100 flex items-center justify-center p-6 font-sans">
        <div className="max-w-sm w-full rounded-2xl bg-slate-900/90 border border-rose-500/40 p-5 space-y-4 shadow-xl">
          <div className="flex items-start gap-3">
            <AlertTriangle className="w-6 h-6 text-rose-400 shrink-0 mt-0.5" />
            <div className="space-y-1">
              <h2 className="text-base font-bold text-slate-100">
                No se pudo iniciar ClimaRC
              </h2>
              <p className="text-xs text-slate-300 leading-relaxed">
                Ocurrió un error al cargar la interfaz (generalmente por caché desactualizada tras una actualización).
              </p>
              {this.state.errorMessage && (
                <p className="text-[11px] text-rose-300/90 font-mono break-words pt-1">
                  {this.state.errorMessage}
                </p>
              )}
            </div>
          </div>

          <button
            type="button"
            onClick={this.handleResetAndReload}
            className="w-full py-2.5 px-4 rounded-xl bg-sky-500 hover:bg-sky-400 active:scale-[0.99] text-white font-semibold text-sm flex items-center justify-center gap-2 transition-all"
          >
            <RefreshCw className="w-4 h-4" />
            <span>Limpiar caché y recargar</span>
          </button>
        </div>
      </div>
    );
  }
}

export default ErrorBoundary;
