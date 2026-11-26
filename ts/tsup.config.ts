import { defineConfig } from "tsup";

export default defineConfig({
  entry: {
    index: "src/index.ts",
    "testing/index": "src/testing/index.ts",
    "yaml/index": "src/yaml/index.ts",
    "schema/index": "src/schema/index.ts",
    "vitest/index": "src/vitest/index.ts",
    "invariants/index": "src/invariants/index.ts",
    "store/index": "src/store/index.ts",
    "matcher/index": "src/matcher-entry/index.ts",
  },
  format: ["esm"],
  target: "es2022",
  platform: "neutral",
  dts: true,
  clean: true,
  splitting: true,
  treeshake: true,
  sourcemap: false,
  external: ["re2js", "yaml", "vitest"],
});
