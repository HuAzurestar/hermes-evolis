import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

export default defineConfig(({ command }) => ({
  base: command === "build" ? "./" : "/",
  plugins: [react(), tailwindcss()],
  build: {
    outDir: fileURLToPath(
      new URL(
        "../src/evolis/surfaces/dashboard/static/react/",
        import.meta.url,
      ),
    ),
    emptyOutDir: true,
  },
  server: {
    host: "127.0.0.1",
    proxy: process.env.EVOLIS_DASHBOARD_DEV_ORIGIN
      ? {
          "/api/v1/": process.env.EVOLIS_DASHBOARD_DEV_ORIGIN,
          "^/p/[^/]+/(?!next(?:/|$))": process.env.EVOLIS_DASHBOARD_DEV_ORIGIN,
        }
      : undefined,
  },
}));
