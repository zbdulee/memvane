/** Timers the gate's debounce uses (the browser's, or a test's). */
export interface Timers {
  set(run: () => void, ms: number): unknown;
  clear(handle: unknown): void;
}

const BROWSER_TIMERS: Timers = {
  set: (run, ms) => window.setTimeout(run, ms),
  clear: handle => window.clearTimeout(handle as number),
};

/**
 * Every Overview GET of a tab goes through its gate. One GET runs at a time, and only while the tab
 * is visible. A refresh asked while one runs becomes a single follow-up; a refresh that would start
 * while the tab is hidden (asked then, or a follow-up whose turn comes then) waits as one pending
 * refresh until `visible()`. Stream events go through `schedule()`, a debounce in front of
 * `request()`.
 *
 * `rescan` runs the rescan POST with the gate held: refreshes asked meanwhile wait as one and start
 * after the POST's answer is applied. When the POST is refused because a read could recover a hot
 * journal, the gate drops everything asked before the refusal (the waiting refresh, the one a
 * hidden tab put off and the debounce timer); events after it refresh as usual. Each tab has its
 * own gate: two visible windows still load once each.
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
   * Run the rescan POST with the gate held and `apply` its answer before any waiting refresh starts.
   * A failure is rethrown after the gate is released; `dropsPending(error)` says whether everything
   * asked before it is dropped.
   */
  async rescan<T>(post: () => Promise<T>, apply: (answer: T) => void,
    dropsPending: (error: unknown) => boolean): Promise<void> {
    this.held = true;
    let drop = false;
    try {
      apply(await post());
    } catch (error) {
      drop = dropsPending(error);
      throw error;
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
