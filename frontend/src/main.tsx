import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { registerSW } from 'virtual:pwa-register';
import './index.css';
import App from './App.tsx';
import { ErrorBoundary } from './components/ErrorBoundary.tsx';

// Recover automatically if a stale chunk preload fails after a new deploy
window.addEventListener('vite:preloadError', () => {
  window.location.reload();
});

// Auto-register PWA service worker with NetworkFirst live cache strategy
const updateSW = registerSW({
  immediate: true,
  onNeedRefresh() {
    console.log('[ClimaRC PWA] Nueva versión disponible');
    void updateSW(true);
  },
  onOfflineReady() {
    console.log('[ClimaRC PWA] Lista para funcionar sin conexión');
  },
});

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
