// Lets `node --experimental-transform-types` run test fixtures against src/: `./x.js` imports resolve to `./x.ts`.
import { register } from "node:module";

const hook = `export async function resolve(specifier, context, next) {
  try { return await next(specifier, context); }
  catch (err) { if (specifier.startsWith(".") && specifier.endsWith(".js")) return next(specifier.slice(0, -3) + ".ts", context); throw err; }
}`;
register(`data:text/javascript,${encodeURIComponent(hook)}`);
