/// <reference types="vitest/config" />
import { cpSync, existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { defineConfig, Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { visualizer } from "rollup-plugin-visualizer";

// The two faces most of the page is set in. Their built names are hashed, so the preload links are added after bundling.
const PRELOAD = /geist-sans-latin-(400|500)-normal-[\w-]+\.woff2$/;
const BASE_PATH = process.env.VITE_BASE_PATH || "/";
const STATIC_DEMO = process.env.VITE_STATIC_DEMO === "1";

function preloadFonts(base: string): Plugin {
  const prefix = base.endsWith("/") ? base : `${base}/`;
  return {
    name: "preload-fonts",
    apply: "build",
    transformIndexHtml: {
      order: "post",
      handler(_html, ctx) {
        return Object.keys(ctx.bundle ?? {})
          .filter((file) => PRELOAD.test(file))
          .sort()
          .map((file) => ({ tag: "link", attrs: { rel: "preload", href: `${prefix}${file}`, as: "font", type: "font/woff2", crossorigin: "" }, injectTo: "head" as const }));
      },
    },
  };
}

/** Include pre-recorded demo JSON only when building or serving the static GitHub Pages demo. */
function staticDemoData(): Plugin {
  const demoRoot = path.resolve(__dirname, "demo-data");
  return {
    name: "static-demo-data",
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const rawUrl = (req.url || "").split("?")[0];
        const idx = rawUrl.indexOf("/demo-data/");
        if (idx === -1) {
          return next();
        }
        const rel = rawUrl.slice(idx + "/demo-data/".length);
        const full = path.resolve(demoRoot, rel);
        if (!full.startsWith(demoRoot + path.sep) || !existsSync(full)) {
          res.statusCode = 404;
          res.end("Not found");
          return;
        }
        res.setHeader("Content-Type", "application/json; charset=utf-8");
        res.end(readFileSync(full));
      });
    },
    closeBundle() {
      if (existsSync(demoRoot)) {
        cpSync(demoRoot, path.resolve(__dirname, "dist", "demo-data"), { recursive: true });
      }
    },
  };
}

export default defineConfig({
  base: BASE_PATH,
  plugins: [
    react(),
    preloadFonts(BASE_PATH),
    STATIC_DEMO && staticDemoData(),
    process.env.ANALYZE === "1" && visualizer({ filename: "dist/stats.html", gzipSize: true, template: "treemap" }),
  ].filter(Boolean) as Plugin[],
  server: {
    port: 5173,
    proxy: { "/api": { target: process.env.API_URL ?? "http://127.0.0.1:8000", changeOrigin: true } },
  },
  build: { chunkSizeWarningLimit: 1500 },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
