import { BACK_BUTTONS, BackButton, GestureEngine, TimerAdapter } from "./gestureEngine";

export type { BackButton };
export type ListenerStatus = "idle" | "listening" | "unavailable";

export interface SteamButtonStateMessage {
  Body(): {
    toObject(): {
      controller_index?: number;
      l4?: boolean;
      l5?: boolean;
      r4?: boolean;
      r5?: boolean;
    };
  };
}

export interface UnregisterHandle {
  unregister(): void;
}

export interface SteamInputManagerModule {
  StartControllerStateFlow(req: { controller_index: number; flow_mode: number }): Promise<unknown>;
  EndControllerStateFlow(req: { controller_index: number; flow_mode: number }): Promise<unknown>;
  RegisterForNotifyButtonStateChanged(
    cb: (msg: SteamButtonStateMessage) => number
  ): UnregisterHandle | null;
}

interface ControllerListEntry {
  nControllerIndex?: number;
  eControllerType?: number;
}

interface ControllerStoreLike {
  m_controllerList?: ControllerListEntry[];
}

declare global {
  interface Window {
    ControllerStore?: ControllerStoreLike;
  }
}

export type TriggerCallback = (trigger: string) => void;
export type ListenerLogCallback = (level: "info" | "warn" | "error", msg: string) => void;
export type ListenerStatusCallback = (status: ListenerStatus) => void;

export interface BackButtonListenerOptions {
  timers?: TimerAdapter;
  retryDelaysMs?: readonly number[];
  findModule?: () => Promise<SteamInputManagerModule | null>;
  getIndices?: () => number[];
  onStatusChange?: ListenerStatusCallback;
}

const DEFAULT_TIMERS: TimerAdapter = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (handle) => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>),
};

const DEFAULT_RETRY_DELAYS_MS: readonly number[] = [1000, 3000, 10000];
const STEAM_DECK_CONTROLLER_TYPE = 4;
const FALLBACK_CONTROLLER_INDEX = 15;

export class BackButtonListener {
  private sim: SteamInputManagerModule | null = null;
  private reg: UnregisterHandle | null = null;
  private activeIndices: number[] = [];
  private engine: GestureEngine;
  private running = false;
  private desiredRunning = false;
  private generation = 0;
  private transitionChain: Promise<void> = Promise.resolve();

  private timers: TimerAdapter;
  private retryDelaysMs: readonly number[];
  private findModuleFn: () => Promise<SteamInputManagerModule | null>;
  private getIndicesFn: () => number[];
  private onStatusChange?: ListenerStatusCallback;

  private retryCount = 0;
  private retryTimer: unknown = null;
  private unavailable = false;
  private status: ListenerStatus = "idle";

  constructor(
    onTrigger: TriggerCallback,
    private onLog: ListenerLogCallback,
    options: BackButtonListenerOptions = {}
  ) {
    this.timers = options.timers ?? DEFAULT_TIMERS;
    this.retryDelaysMs = options.retryDelaysMs ?? DEFAULT_RETRY_DELAYS_MS;
    this.findModuleFn = options.findModule ?? (() => this.defaultFindSteamInputManager());
    this.getIndicesFn = options.getIndices ?? (() => this.defaultGetControllerIndices());
    this.onStatusChange = options.onStatusChange;
    this.engine = new GestureEngine(onTrigger, this.timers);
  }

  getStatus(): ListenerStatus {
    return this.status;
  }

  private setStatus(next: ListenerStatus): void {
    if (this.status === next) {
      return;
    }
    this.status = next;
    this.onStatusChange?.(next);
  }

  setBoundTriggers(triggers: Iterable<string>): void {
    this.engine.setBoundTriggers(triggers);
  }

  private clearRetryTimer(): void {
    if (this.retryTimer !== null) {
      this.timers.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }

  private async defaultFindSteamInputManager(): Promise<SteamInputManagerModule | null> {
    if (this.sim) {
      return this.sim;
    }

    const scripts = performance
      .getEntriesByType("resource")
      .map((entry) => entry.name)
      .filter((url) => url.includes("/chunk~") && url.includes(".js"));

    const seen = new Set<string>();
    for (const url of scripts) {
      if (seen.has(url)) continue;
      seen.add(url);
      try {
        const mod = (await import(/* @vite-ignore */ url)) as Record<string, unknown>;
        for (const value of Object.values(mod)) {
          if (
            value &&
            typeof value === "object" &&
            typeof (value as SteamInputManagerModule).StartControllerStateFlow === "function" &&
            typeof (value as SteamInputManagerModule).EndControllerStateFlow === "function" &&
            typeof (value as SteamInputManagerModule).RegisterForNotifyButtonStateChanged ===
              "function"
          ) {
            this.sim = value as SteamInputManagerModule;
            return this.sim;
          }
        }
      } catch {
        // Ignore unrelated chunks that fail dynamic import.
      }
    }
    return null;
  }

  private defaultGetControllerIndices(): number[] {
    const list = window.ControllerStore?.m_controllerList;
    if (Array.isArray(list) && list.length > 0) {
      const deckIndices = list
        .filter(
          (c) =>
            typeof c?.nControllerIndex === "number" &&
            c.eControllerType === STEAM_DECK_CONTROLLER_TYPE
        )
        .map((c) => c.nControllerIndex as number);
      if (deckIndices.length > 0) {
        return Array.from(new Set(deckIndices));
      }
    }
    return [FALLBACK_CONTROLLER_INDEX];
  }

  private async teardownHandles(
    sim: SteamInputManagerModule | null,
    reg: UnregisterHandle | null,
    indices: number[]
  ): Promise<void> {
    this.engine.reset();
    if (reg) {
      try {
        reg.unregister();
      } catch {
        // Ignore teardown errors.
      }
    }
    if (sim) {
      for (const idx of indices) {
        try {
          await sim.EndControllerStateFlow({ controller_index: idx, flow_mode: 0 });
        } catch {
          // Ignore teardown errors.
        }
      }
    }
  }

  private scheduleRetryOrFail(gen: number, reason: string): void {
    if (gen !== this.generation || !this.desiredRunning) {
      return;
    }
    if (this.retryCount < this.retryDelaysMs.length) {
      const delay = this.retryDelaysMs[this.retryCount];
      this.retryCount += 1;
      const attempt = this.retryCount;
      this.clearRetryTimer();
      this.retryTimer = this.timers.setTimeout(() => {
        this.retryTimer = null;
        if (this.desiredRunning && !this.unavailable && !this.running) {
          void this.start({ isRetry: true });
        }
      }, delay);
      this.onLog(
        "warn",
        `${reason}; retrying in ${Math.round(delay / 1000)}s (${attempt}/${this.retryDelaysMs.length})`
      );
      return;
    }

    this.unavailable = true;
    this.setStatus("unavailable");
    this.onLog("error", `Back buttons unavailable (${reason})`);
  }

  start(options: { isRetry?: boolean } = {}): Promise<void> {
    // Prevent pmc_state echoes (e.g. from log_frontend_event) from looping retries.
    if (!options.isRetry && (this.unavailable || this.retryTimer !== null)) {
      return this.transitionChain;
    }
    if (options.isRetry) {
      this.clearRetryTimer();
    }

    this.desiredRunning = true;
    const gen = ++this.generation;
    this.transitionChain = this.transitionChain
      .then(() => this.runStart(gen))
      .catch(() => {
        // Keep the transition chain healthy even if an unexpected error occurs.
      });
    return this.transitionChain;
  }

  private async runStart(gen: number): Promise<void> {
    if (gen !== this.generation || !this.desiredRunning || this.running || this.unavailable) {
      return;
    }

    const sim = this.sim ?? (await this.findModuleFn());
    if (gen !== this.generation || !this.desiredRunning) {
      return;
    }
    if (!sim) {
      this.scheduleRetryOrFail(gen, "Could not find SteamInputManager controller event module");
      return;
    }
    this.sim = sim;

    this.engine.reset();
    let localReg: UnregisterHandle | null = null;
    try {
      localReg = sim.RegisterForNotifyButtonStateChanged((msg) => {
        try {
          const body = msg.Body().toObject();
          const idx = body.controller_index ?? FALLBACK_CONTROLLER_INDEX;
          if (!this.activeIndices.includes(idx)) {
            return 2;
          }

          // Steam's protobuf fields are inverted vs physical Steam Deck grip labels:
          // l5 -> physical L4, l4 -> physical L5, r5 -> physical R4, r4 -> physical R5.
          const states: Record<BackButton, boolean> = {
            L4: Boolean(body.l5),
            L5: Boolean(body.l4),
            R4: Boolean(body.r5),
            R5: Boolean(body.r4),
          };
          for (const btn of BACK_BUTTONS) {
            this.engine.handleButtonState(btn, states[btn]);
          }
        } catch {
          // Never throw inside Steam's notification dispatcher.
        }
        return 1;
      });
    } catch (err) {
      this.scheduleRetryOrFail(gen, `RegisterForNotifyButtonStateChanged failed: ${String(err)}`);
      return;
    }

    const indices = this.getIndicesFn();
    const started: number[] = [];
    let lastError: string | null = null;
    for (const idx of indices) {
      if (gen !== this.generation || !this.desiredRunning) {
        await this.teardownHandles(sim, localReg, started);
        return;
      }
      try {
        await sim.StartControllerStateFlow({ controller_index: idx, flow_mode: 0 });
        started.push(idx);
      } catch (err) {
        lastError = `StartControllerStateFlow(${idx}) failed: ${String(err)}`;
      }
    }

    if (gen !== this.generation || !this.desiredRunning) {
      await this.teardownHandles(sim, localReg, started);
      return;
    }

    if (started.length === 0) {
      await this.teardownHandles(sim, localReg, []);
      this.scheduleRetryOrFail(gen, lastError ?? "No controller state flows started");
      return;
    }

    this.reg = localReg;
    this.activeIndices = started;
    this.running = true;
    this.retryCount = 0;
    this.unavailable = false;
    this.setStatus("listening");
    this.onLog("info", `Listening for back buttons on controller ${started.join(", ")}`);
  }

  stop(options: { resetRetries?: boolean } = {}): Promise<void> {
    this.desiredRunning = false;
    this.clearRetryTimer();
    if (options.resetRetries !== false) {
      this.retryCount = 0;
      this.unavailable = false;
      this.setStatus("idle");
    }
    const gen = ++this.generation;
    this.transitionChain = this.transitionChain
      .then(() => this.runStop(gen))
      .catch(() => {
        // Keep the transition chain healthy even if an unexpected error occurs.
      });
    return this.transitionChain;
  }

  private async runStop(_gen: number): Promise<void> {
    const sim = this.sim;
    const reg = this.reg;
    const indices = [...this.activeIndices];
    this.reg = null;
    this.activeIndices = [];
    this.running = false;
    await this.teardownHandles(sim, reg, indices);
  }
}
