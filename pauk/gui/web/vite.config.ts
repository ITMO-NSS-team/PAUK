import { loadEnv } from "vite";
import { defineConfig } from "vitest/config";

export default defineConfig(({ mode }) => {
  const publicBuild = mode === "public";
  const dataRoot =
    loadEnv(mode, ".", "PAUK_GUI_DATA_DIR").PAUK_GUI_DATA_DIR?.trim() || "../../../data/gui";
  return {
    root: ".",
    base: publicBuild ? "./" : "/",
    publicDir: `${dataRoot}/${publicBuild ? "public" : "private"}`,
    build: {
      outDir: publicBuild ? "dist-public" : "dist",
      rolldownOptions: {
        input: publicBuild ? "index.html" : { map: "index.html", operations: "ops.html" },
      },
    },
    test: {
      environment: "jsdom",
      include: ["tests/**/*.test.ts"],
    },
  };
});
