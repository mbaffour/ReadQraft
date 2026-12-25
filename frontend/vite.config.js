import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  // The packaged app loads index.html from file://, where an absolute /assets/
  // URL points at the root of the disk and the window stays blank (REA-R1-01).
  base: "./",
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: false
  },
  build: {
    outDir: "dist"
  }
});
