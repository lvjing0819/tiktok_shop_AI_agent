import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const port = loadEnv(mode, "..", "API_PORT").API_PORT || "8000";
  return {
  build: {
    rollupOptions: {
      input: { main: "index.html", analytics: "analytics.html", shopAuthorization: "shop-authorization.html" },
    },
  },
  server: { proxy: { "/api": `http://127.0.0.1:${port}` } },
  };
});
