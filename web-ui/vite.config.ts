import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath } from "node:url";

// Dev server on :5173 proxying gateway APIs; production build outputs straight
// into the FastAPI-served static folder (cadence_gateway/web/static).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": "http://127.0.0.1:4533",
      "/rest": "http://127.0.0.1:4533",
    },
  },
  build: {
    outDir: "../cadence_gateway/web/static",
    emptyOutDir: true,
  },
});