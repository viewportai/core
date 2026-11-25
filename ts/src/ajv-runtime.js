// Local stand-ins for the runtime helpers that ajv's standalone output `require`s, so the generated validators
// have no dependency on ajv and no CommonJS. Semantics follow core: code point lengths and deepEqual.
import { codePointLength, deepEqual } from "./json.js";

export const ucs2length = codePointLength;
export const equal = deepEqual;
