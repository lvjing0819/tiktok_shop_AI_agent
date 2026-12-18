import { defineConfig } from "vite";
export default defineConfig({
  build: {
    rollupOptions: {
      input: { creblock: "creblock.html", main: "index.html", analytics: "analytics.html", shopAuthorization: "shop-authorization.html" },
    },
  },
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
});
