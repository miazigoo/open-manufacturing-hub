import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const allowedHosts = (process.env.VITE_ALLOWED_HOSTS ?? '')
  .split(',')
  .map((host) => host.trim())
  .filter(Boolean);

export default defineConfig({
  plugins: [react()],
  base: process.env.VITE_PUBLIC_BASE_PATH || '/',
  server: {
    port: 5173,
    allowedHosts,
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('react') || id.includes('@tanstack')) return 'vendor-react';
            return 'vendor';
          }
          if (id.includes('/features/docs/onecAcademyContent')) return 'docs-onec-academy';
          if (id.includes('/features/docs/onecContent')) return 'docs-onec';
          if (id.includes('/features/docs/content')) return 'docs-core';
          if (id.includes('/i18n/dictionary')) return 'i18n-dictionary';
          return undefined;
        },
      },
    },
  },
});
