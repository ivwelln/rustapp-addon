import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: '/dashboard-assets/',
  build: {
    outDir: '../app/static/dashboard/dist',
    emptyOutDir: true,
    rollupOptions: {
      input: 'src/main.tsx',
      output: {
        entryFileNames: 'dashboard.js',
        assetFileNames: 'glass.[ext]',
        chunkFileNames: 'chunk-[name].js',
        manualChunks: { react: ['react', 'react-dom/client'] },
      },
    },
  },
})
