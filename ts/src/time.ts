/** Injectable time and ids (FOUNDATIONS principle 6: deterministic by default). */

/** A source of time. `now()` is epoch milliseconds, monotonic within a process, with sub-millisecond precision. */
export interface Clock {
  now(): number;
}

/** The real clock: `performance.timeOrigin + performance.now()`, so durations never go backwards. */
export const systemClock: Clock = Object.freeze({ now: () => performance.timeOrigin + performance.now() });

/** RFC 3339 UTC with millisecond precision: `2026-11-25T10:37:00.123Z`. Sub-millisecond time is floored. */
export const isoTimestamp = (ms: number): string => new Date(Math.floor(ms)).toISOString();

/** Round a duration to microseconds, half up, identically in both languages. */
export const roundMs = (ms: number): number => Math.round(ms * 1000) / 1000;

/** Makes ids of the form `<prefix>_<suffix>`. */
export interface IdGenerator {
  next(prefix: string): string;
}

const CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

export interface UlidIdsOptions {
  clock?: Clock;
  /** Fills a buffer with random bytes. Default: `crypto.getRandomValues`. */
  random?: (bytes: Uint8Array) => void;
}

/**
 * `<prefix>_<ULID>` ids: 48-bit millisecond time plus 80 random bits, Crockford base32. Monotonic: ids made in the
 * same millisecond increment the random part, so they sort in creation order.
 */
export class UlidIds implements IdGenerator {
  private readonly clock: Clock;
  private readonly random: (bytes: Uint8Array) => void;
  private lastTime = -1;
  private readonly last = new Uint8Array(10);

  constructor(options: UlidIdsOptions = {}) {
    this.clock = options.clock ?? systemClock;
    this.random = options.random ?? ((b) => crypto.getRandomValues(b));
  }

  next(prefix: string): string {
    const time = Math.max(0, Math.floor(this.clock.now()));
    if (time <= this.lastTime) {
      // Same (or earlier) millisecond: increment the 80-bit random part.
      let i = 9;
      while (i >= 0 && this.last[i] === 0xff) this.last[i--] = 0;
      if (i < 0)
        this.random(this.last); // overflow after 2^80 ids in one millisecond: start a new random run
      else this.last[i] = (this.last[i] as number) + 1;
    } else {
      this.lastTime = time;
      this.random(this.last);
    }
    return `${prefix}_${encodeTime(Math.max(time, this.lastTime))}${encodeRandom(this.last)}`;
  }
}

function encodeTime(ms: number): string {
  let out = "";
  for (let i = 0; i < 10; i++) {
    out = CROCKFORD[ms % 32] + out;
    ms = Math.floor(ms / 32);
  }
  return out;
}

function encodeRandom(bytes: Uint8Array): string {
  let out = "";
  let acc = 0;
  let bits = 0;
  for (const b of bytes) {
    acc = (acc << 8) | b;
    bits += 8;
    while (bits >= 5) {
      out += CROCKFORD[(acc >>> (bits - 5)) & 31];
      bits -= 5;
    }
    acc &= (1 << bits) - 1;
  }
  return out;
}

const defaultIds = new UlidIds();

/** A new `<prefix>_<ulid>` id, e.g. `newId("trj")`. */
export const newId = (prefix: string): string => defaultIds.next(prefix);
