/// <reference types="vitest/config" />
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// The dashboard talks to the backend on the same origin: in development Vite proxies the API
// paths, in the container nginx does. No CORS, and the refresh cookie stays first-party.
const API = process.env.MODELMESH_API_URL ?? 'http://localhost:8000'
const proxied = ['/admin', '/v1', '/health', '/ready']

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: Object.fromEntries(proxied.map((p) => [p, { target: API, changeOrigin: false }])),
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    css: false,
    restoreMocks: true,
  },
})
