/**
 * One Overview GET at a time in a tab. A refresh asked while one runs becomes a single follow-up
 * after it; a refresh asked while the tab is hidden waits until the tab is visible again, so
 * background tabs that receive the same stream events do not repeat the request.
 */
export class RefreshGate {
  private readonly load: () => Promise<void>;
  private running = false;
  private queued = false;
  private deferred = false;

  constructor(load: () => Promise<void>) {
    this.load = load;
  }

  /** Ask for a refresh; `visible` is false for a hidden tab. */
  request(visible: boolean): void {
    if (!visible) {
      this.deferred = true;
      return;
    }
    this.deferred = false;  // this refresh covers the one put off while hidden
    if (this.running) {
      this.queued = true;
      return;
    }
    void this.drive();
  }

  /** The tab became visible: run the refresh it put off while hidden. */
  visible(): void {
    if (!this.deferred) return;
    this.deferred = false;
    this.request(true);
  }

  get busy(): boolean {
    return this.running;
  }

  private async drive(): Promise<void> {
    this.running = true;
    try {
      do {
        this.queued = false;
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
