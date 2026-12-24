export type BackButton = "L4" | "L5" | "R4" | "R5";

export const BACK_BUTTONS: readonly BackButton[] = ["L4", "L5", "R4", "R5"];

export const HOLD_THRESHOLD_MS = 450;
export const DOUBLE_TAP_WINDOW_MS = 280;

export interface TimerAdapter {
  setTimeout(fn: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

const DEFAULT_TIMERS: TimerAdapter = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (handle) => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>),
};

/**
 * Pure event-driven gesture engine for Steam Deck's 4 back buttons.
 *
 * Rules ensuring zero latency where possible and zero accidental triggers:
 * - Buttons with only a single-press binding (and not acting as a chord modifier)
 *   fire immediately on press (0 ms latency, rapid repeats preserved).
 * - When a modifier button is held and another button forms a bound chord
 *   (e.g. "L4+R4"), the chord fires immediately, the target press is consumed,
 *   and the modifier's own single/hold action is suppressed on release.
 * - Holding a modifier lets you tap the second button repeatedly for volume steps.
 * - Buttons with a "Hold <B>" binding defer single-press until release (< 450 ms).
 * - Buttons with a "2x <B>" binding wait up to 280 ms after release for a second tap.
 */
export class GestureEngine {
  private boundTriggers = new Set<string>();
  private held = new Set<BackButton>();
  private consumed = new Set<BackButton>();
  private chordUsed = new Set<BackButton>();
  private holdFired = new Set<BackButton>();
  private holdTimers = new Map<BackButton, unknown>();
  private tapTimers = new Map<BackButton, unknown>();

  constructor(
    private onTrigger: (trigger: string) => void,
    private timers: TimerAdapter = DEFAULT_TIMERS
  ) {}

  setBoundTriggers(triggers: Iterable<string>): void {
    const next = new Set(Array.from(triggers).filter((t) => t && t !== "None"));
    if (next.size === this.boundTriggers.size) {
      let identical = true;
      for (const t of next) {
        if (!this.boundTriggers.has(t)) {
          identical = false;
          break;
        }
      }
      if (identical) {
        return;
      }
    }
    this.boundTriggers = next;
    this.reset();
  }

  reset(): void {
    for (const h of this.holdTimers.values()) {
      this.timers.clearTimeout(h);
    }
    for (const h of this.tapTimers.values()) {
      this.timers.clearTimeout(h);
    }
    this.holdTimers.clear();
    this.tapTimers.clear();
    this.held.clear();
    this.consumed.clear();
    this.chordUsed.clear();
    this.holdFired.clear();
  }

  private hasSingle(btn: BackButton): boolean {
    return this.boundTriggers.has(btn);
  }

  private hasHold(btn: BackButton): boolean {
    return this.boundTriggers.has(`Hold ${btn}`);
  }

  private hasDouble(btn: BackButton): boolean {
    return this.boundTriggers.has(`2x ${btn}`);
  }

  private isModifier(btn: BackButton): boolean {
    const prefix = `${btn}+`;
    for (const t of this.boundTriggers) {
      if (t.startsWith(prefix)) return true;
    }
    return false;
  }

  private clearHoldTimer(btn: BackButton): void {
    const h = this.holdTimers.get(btn);
    if (h !== undefined) {
      this.timers.clearTimeout(h);
      this.holdTimers.delete(btn);
    }
  }

  private clearTapTimer(btn: BackButton): void {
    const h = this.tapTimers.get(btn);
    if (h !== undefined) {
      this.timers.clearTimeout(h);
      this.tapTimers.delete(btn);
    }
  }

  handleButtonState(btn: BackButton, isDown: boolean): void {
    const wasDown = this.held.has(btn);
    if (isDown === wasDown) {
      return;
    }
    if (isDown) {
      this.onPress(btn);
    } else {
      this.onRelease(btn);
    }
  }

  private onPress(btn: BackButton): void {
    // First check whether any currently held button forms a chord with this press.
    for (const mod of this.held) {
      const chord = `${mod}+${btn}`;
      if (this.boundTriggers.has(chord)) {
        this.chordUsed.add(mod);
        this.clearHoldTimer(mod);
        this.clearTapTimer(mod);
        this.held.add(btn);
        this.consumed.add(btn);
        this.onTrigger(chord);
        return;
      }
    }

    this.held.add(btn);
    this.consumed.delete(btn);
    this.chordUsed.delete(btn);
    this.holdFired.delete(btn);

    const hasSingle = this.hasSingle(btn);
    const hasHold = this.hasHold(btn);
    const hasDouble = this.hasDouble(btn);
    const isMod = this.isModifier(btn);

    // Second tap within the double-tap window fires immediately.
    if (hasDouble && this.tapTimers.has(btn)) {
      this.clearTapTimer(btn);
      this.clearHoldTimer(btn);
      this.consumed.add(btn);
      this.onTrigger(`2x ${btn}`);
      return;
    }

    if (hasHold) {
      const handle = this.timers.setTimeout(() => {
        this.holdTimers.delete(btn);
        if (this.held.has(btn) && !this.chordUsed.has(btn)) {
          this.holdFired.add(btn);
          this.clearTapTimer(btn);
          this.onTrigger(`Hold ${btn}`);
        }
      }, HOLD_THRESHOLD_MS);
      this.holdTimers.set(btn, handle);
    }

    // Fast path: 0 ms latency for plain single-press buttons.
    if (hasSingle && !hasHold && !hasDouble && !isMod) {
      this.onTrigger(btn);
    }
  }

  private onRelease(btn: BackButton): void {
    this.clearHoldTimer(btn);
    this.held.delete(btn);

    if (this.consumed.delete(btn)) {
      return;
    }
    if (this.holdFired.delete(btn)) {
      return;
    }
    if (this.chordUsed.delete(btn)) {
      return;
    }

    const hasSingle = this.hasSingle(btn);
    const hasHold = this.hasHold(btn);
    const hasDouble = this.hasDouble(btn);
    const isMod = this.isModifier(btn);

    // Fast path already fired on press.
    if (!hasHold && !hasDouble && !isMod) {
      return;
    }

    if (hasDouble) {
      if (hasSingle) {
        const handle = this.timers.setTimeout(() => {
          this.tapTimers.delete(btn);
          this.onTrigger(btn);
        }, DOUBLE_TAP_WINDOW_MS);
        this.tapTimers.set(btn, handle);
      } else {
        // Double-tap only: still open the window so the second press is detected.
        const handle = this.timers.setTimeout(() => {
          this.tapTimers.delete(btn);
        }, DOUBLE_TAP_WINDOW_MS);
        this.tapTimers.set(btn, handle);
      }
      return;
    }

    if (hasSingle) {
      this.onTrigger(btn);
    }
  }
}
