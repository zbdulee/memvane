/**
 * One Overview GET at a time in a tab, and only while the tab is visible. A refresh asked while
 * one runs becomes a single follow-up; a refresh that would start while the tab is hidden (asked
 * then, or a follow-up whose turn comes then) waits as one pending refresh until `visible()`.
 * Each tab has its own gate: two visible windows still load once each.
 */
export class RefreshGate {
  private readonly load: () => Promise<void>;
  private readonly isVisible: () => boolean;
  private running = false;
  private queued = false;
  private deferred = false;

  constructor(load: () => Promise<void>, isVisible: () => boolean) {
    this.load = load;
    this.isVisible = isVisible;
  }

  /** Ask for a refresh. */
  request(): void {
    if (this.running) {
      this.queued = true;
      return;
    }
    void this.drive();
  }

  /** The tab is visible again (visibilitychange or focus): run the one refresh it put off, if any. */
  visible(): void {
    if (!this.deferred) return;
    this.deferred = false;
    this.request();
  }

  get busy(): boolean {
    return this.running;
  }

  private async drive(): Promise<void> {
    this.running = true;
    try {
      do {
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
      } while (this.queued);
    } finally {
      this.running = false;
    }
  }
}
