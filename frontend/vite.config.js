import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  base: '/static/',
  plugins: [react()],
  build: {
    outDir:      '../backend/static',
    emptyOutDir: false,
    rollupOptions: {
      output: {
        entryFileNames: 'app.js',
        chunkFileNames: 'app-[name].js',
        assetFileNames: 'app[extname]',
      },
    },
  },
  server: {
    proxy: {
      '/api':    'http://localhost:8000',
      '/ws':     { target: 'ws://localhost:8000', ws: true },
      '/auth':   'http://localhost:8000',
      '/static': 'http://localhost:8000',
    },
  },
});
