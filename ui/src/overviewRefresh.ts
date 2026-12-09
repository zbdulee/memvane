import type {SnapshotState} from './api/types';

/** Timers the gate's debounce uses (the browser's, or a test's). */
export interface Timers {
  set(run: () => void, ms: number): unknown;
  clear(handle: unknown): void;
}

const BROWSER_TIMERS: Timers = {
  set: (run, ms) => window.setTimeout(run, ms),
  clear: handle => window.clearTimeout(handle as number),
};

const RESCAN_RETRY_MS = 10 * 60 * 1000;

export type RescanMode = 'manual' | 'automatic';

/** One POST at a time per tab. Manual requests can still run during the automatic retry delay. */
export class OverviewRescan {
  private active = false;
  private retryAt = 0;
  private readonly now: () => number;

  constructor(now = () => performance.now()) {
    this.now = now;
  }

  get retryDelay(): number {
    return Math.max(0, this.retryAt - this.now());
  }

  tryStart(mode: RescanMode, {state, visible, writable}: {
    state: SnapshotState | undefined;
    visible: boolean;
    writable: boolean;
  }): boolean {
    if (this.active) return false;
    if (mode === 'automatic' && (state !== 'stale' || !visible || !writable || this.retryDelay > 0)) return false;
    this.active = true;
    return true;
  }

  finish(refreshed: boolean): void {
    this.retryAt = refreshed ? 0 : this.now() + RESCAN_RETRY_MS;
    this.active = false;
  }
}

/**
 * Every Overview GET of a tab goes through its gate. One GET runs at a time, and only while the tab
 * is visible. A refresh asked while one runs becomes a single follow-up; a refresh that would start
 * while the tab is hidden (asked then, or a follow-up whose turn comes then) waits as one pending
 * refresh until `visible()`. Stream events go through `schedule()`, a debounce in front of
 * `request()`.
 *
 * `rescan` runs the rescan POST with the gate held: refreshes asked meanwhile wait as one and start
 * after the POST's answer, or its failure, is handled. When the POST is refused because a read could
 * recover a hot journal, the gate drops everything asked before the refusal (the waiting refresh, the
 * one a hidden tab put off and the debounce timer); events after it refresh as usual. Each tab has
 * its own gate: two visible windows still load once each.
 */
export class RefreshGate {
  private readonly load: () => Promise<void>;
  private readonly isVisible: () => boolean;
  private readonly timers: Timers;
  private readonly debounceMs: number;
  private running = false;
  private held = false;
  private queued = false;
  private deferred = false;
  private timer: unknown = null;

  constructor(load: () => Promise<void>, isVisible: () => boolean, timers: Timers = BROWSER_TIMERS,
    debounceMs = 500) {
    this.load = load;
    this.isVisible = isVisible;
    this.timers = timers;
    this.debounceMs = debounceMs;
  }

  /** Ask for a refresh now. */
  request(): void {
    this.queued = true;
    if (!this.running) void this.drive();
  }

  /** Ask for a refresh after the debounce; another call within it restarts the wait. */
  schedule(): void {
    this.cancelScheduled();
    this.timer = this.timers.set(() => {
      this.timer = null;
      this.request();
    }, this.debounceMs);
  }

  /** Forget a scheduled refresh that has not fired. */
  cancelScheduled(): void {
    if (this.timer !== null) this.timers.clear(this.timer);
    this.timer = null;
  }

  /** The tab is visible again (visibilitychange or focus): run the one refresh it put off, if any. */
  visible(): void {
    if (!this.deferred) return;
    this.deferred = false;
    this.request();
  }

  /**
   * Run the rescan POST with the gate held. `apply` its answer, or `fail` with its error, before any
   * waiting refresh starts; `fail` returns whether everything asked before the failure is dropped.
   * Only the POST's own error reaches `fail`: an error thrown by `apply` propagates after the gate
   * is released.
   */
  async rescan<T>(post: () => Promise<T>, apply: (answer: T) => void,
    fail: (error: unknown) => boolean): Promise<void> {
    this.held = true;
    let drop = false;
    try {
      let answer: T;
      try {
        answer = await post();
      } catch (error) {
        drop = fail(error);
        return;
      }
      apply(answer);
    } finally {
      this.release(drop);
    }
  }

  get busy(): boolean {
    return this.running;
  }

  private release(drop: boolean): void {
    this.held = false;
    if (drop) {
      this.queued = false;
      this.deferred = false;
      this.cancelScheduled();
      return;
    }
    if (this.queued && !this.running) void this.drive();
  }

  private async drive(): Promise<void> {
    this.running = true;
    try {
      while (this.queued && !this.held) {
        this.queued = false;
        if (!this.isVisible()) {
          this.deferred = true;
          return;
        }
        this.deferred = false;
        try {
          await this.load();
        } catch {
          // The loader reports its own error; the gate only stays usable.
        }
      }
    } finally {
      this.running = false;
    }
  }
}

/** What the dashboard does with a rescan's outcome. */
export interface RescanHandlers<T> {
  /** The POST's answer. */
  apply(answer: T): void;
  /** A 409 refusal's notice. */
  refused(message: string): void;
  /** Any other failure. */
  failed(error: unknown): void;
}

/** A 409 refusal of the rescan (an `ApiError` from the client), else null. */
function rescanRefusal(error: unknown): {code: string; message: string} | null {
  if (!(error instanceof Error)) return null;
  const {status, code} = error as Error & {status?: unknown; code?: unknown};
  return status === 409 && typeof code === 'string' ? {code, message: error.message} : null;
}

/**
 * The dashboard's rescan through its gate. Every outcome is handled while the gate is held, so no
 * refresh starts before it: another rescan running (`check_running`) asks one refresh, which joins
 * a refresh already waiting; a hot journal or an unverified install directory drops every refresh
 * asked before it, since a GET would open the same databases; any other failure is shown.
 */
export function runRescan<T>(gate: RefreshGate, post: () => Promise<T>, handlers: RescanHandlers<T>): Promise<void> {
  return gate.rescan(post, handlers.apply, error => {
    const refusal = rescanRefusal(error);
    if (refusal === null) {
      handlers.failed(error);
      return false;
    }
    handlers.refused(refusal.message);
    if (refusal.code !== 'check_running') return true;
    gate.request();
    return false;
  });
}
