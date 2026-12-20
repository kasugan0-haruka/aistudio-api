import { fileURLToPath, URL } from 'node:url'
import fs from 'node:fs'
import path from 'node:path'
import { defineConfig, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

const staticOutDir = path.resolve(__dirname, '../src/aistudio_api/static')

function cleanOutDirPreservePortal(): Plugin {
  return {
    name: 'clean-outdir-preserve-portal',
    apply: 'build',
    buildStart() {
      if (!fs.existsSync(staticOutDir)) return
      for (const entry of fs.readdirSync(staticOutDir)) {
        if (entry === 'portal') continue
        fs.rmSync(path.join(staticOutDir, entry), { recursive: true, force: true })
      }
    },
  }
}

export default defineConfig({
  plugins: [vue(), tailwindcss(), cleanOutDirPreservePortal()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 3000,
    proxy: {
      '/api': 'http://localhost:8080',
      '/claim': 'http://localhost:8080',
      '/pool': 'http://localhost:8080',
      '/auth': 'http://localhost:8080',
      '/stats': 'http://localhost:8080',
      '/rotation': 'http://localhost:8080',
      '/config': 'http://localhost:8080',
      '/api-keys': 'http://localhost:8080',
      '/health': 'http://localhost:8080',
    },
  },
  build: {
    outDir: staticOutDir,
    emptyOutDir: false,
    rollupOptions: {
      output: {
        entryFileNames: 'assets/[name]-[hash].js',
        chunkFileNames: 'assets/[name]-[hash].js',
        assetFileNames: 'assets/[name]-[hash].[ext]',
        manualChunks: {
          'vendor-vue': ['vue', 'vue-router', 'pinia'],
          'vendor-icons': ['lucide-vue-next'],
          'vendor-yaml': ['yaml'],
        },
      },
    },
  },
})
