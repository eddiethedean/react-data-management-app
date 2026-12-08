import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { resolve } from 'node:path';

export default defineConfig({
  root: resolve(process.cwd(), 'frontend'),
  base: '',
  plugins: [react()],
  server: {
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: false },
    },
  },
  build: {
    outDir: resolve(process.cwd(), 'app/static/react'),
    emptyOutDir: true,
    manifest: 'react-assets.json',
    assetsDir: 'assets',
    sourcemap: false,
  },
});
