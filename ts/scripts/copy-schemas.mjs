// Copies spec/schemas into the package so `@viewportai/core/schemas/trajectory/v1.json` resolves.
import { cpSync, rmSync } from "node:fs";
import { fileURLToPath } from "node:url";

const from = fileURLToPath(new URL("../../spec/schemas", import.meta.url));
const to = fileURLToPath(new URL("../schemas", import.meta.url));
rmSync(to, { recursive: true, force: true });
cpSync(from, to, { recursive: true });
