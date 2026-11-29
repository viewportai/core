/** Injectable time and ids (deterministic by default). */

/**
 * A source of time. `now()` is epoch milliseconds, monotonic within a process, with sub-millisecond precision.
 * Every wait in Viewport goes through `sleep`, so a fake clock can run timeouts and expiries without real waiting.
 */
export interface Clock {
  now(): number;
  /**
   * Resolve after `ms` milliseconds of this clock's time. Rejects with `signal.reason` when the signal aborts (at
   * once if it already has). `ms` must be a non-negative number; `Infinity` waits until aborted.
   */
  sleep(ms: number, signal?: AbortSignal): Promise<void>;
}

/** setTimeout's ceiling; longer waits are chained so they never fire early. */
const MAX_TIMEOUT = 2 ** 31 - 1;

/** @internal Throws the RangeError both clocks use for a bad `ms`. */
export function checkSleepMs(ms: number): void {
  if (!(ms >= 0)) throw new RangeError(`sleep: ms must be non-negative, got ${String(ms)}`);
}

function realSleep(ms: number, signal?: AbortSignal): Promise<void> {
  checkSleepMs(ms);
  return new Promise<void>((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    const due = performance.now() + ms;
    const arm = () => {
      const left = due - performance.now();
      if (left <= 0) {
        signal?.removeEventListener("abort", onAbort);
        return resolve();
      }
      timer = setTimeout(arm, Math.min(left, MAX_TIMEOUT));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    if (ms === Number.POSITIVE_INFINITY) return; // only an abort ends it
    arm();
  });
}

/**
 * A clock reading wall time that never goes backwards. A reading is `wall()`, refined by the `monotonic()` time
 * elapsed since the last reading but never more than 1 ms ahead of the wall clock (the resolution of `Date.now`).
 * If the wall clock stepped back, readings advance by monotonic time alone until it catches up. A monotonic counter
 * alone drifts behind wall time across system sleep, so it only measures the time between readings, and waits.
 * Sources are injectable for tests; the twin of Python's system clock.
 */
export function wallClock(wall: () => number = Date.now, monotonic: () => number = () => performance.now()): Clock {
  let last: [number, number] | undefined;
  return Object.freeze({
    now: () => {
      const w = wall();
      const m = monotonic();
      let out = w;
      if (last !== undefined) {
        const ahead = last[0] + Math.max(0, m - last[1]);
        out = w >= last[0] ? Math.min(Math.max(w, ahead), w + 1) : ahead;
      }
      last = [out, m];
      return out;
    },
    sleep: realSleep,
  });
}

/** The real clock: wall time (`Date.now()`) that never goes backwards, and real timers on the monotonic clock. */
export const systemClock: Clock = wallClock();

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
  /** Only `now()` is used. */
  clock?: Pick<Clock, "now">;
  /** Fills a buffer with random bytes. Default: `crypto.getRandomValues`. */
  random?: (bytes: Uint8Array) => void;
}

/**
 * `<prefix>_<ULID>` ids: 48-bit millisecond time plus 80 random bits, Crockford base32. Monotonic: ids made in the
 * same millisecond increment the random part, so they sort in creation order.
 */
export class UlidIds implements IdGenerator {
  private readonly clock: Pick<Clock, "now">;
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
