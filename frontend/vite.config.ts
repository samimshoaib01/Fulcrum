import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/health": "http://127.0.0.1:8000",
      "/billing": "http://127.0.0.1:8000",
      "/experiments": "http://127.0.0.1:8000",
      "/routing": "http://127.0.0.1:8000",
      "/overview": "http://127.0.0.1:8000",
      "/models": "http://127.0.0.1:8000",
      "/benchmarks": "http://127.0.0.1:8000",
    },
  },
});
