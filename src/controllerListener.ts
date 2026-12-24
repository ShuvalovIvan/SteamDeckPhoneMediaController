import { BACK_BUTTONS, BackButton, GestureEngine } from "./gestureEngine";

export type { BackButton };

interface SteamButtonStateMessage {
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

interface UnregisterHandle {
  unregister(): void;
}

interface SteamInputManagerModule {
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

const STEAM_DECK_CONTROLLER_TYPE = 4;
const FALLBACK_CONTROLLER_INDEX = 15;

export class BackButtonListener {
  private sim: SteamInputManagerModule | null = null;
  private reg: UnregisterHandle | null = null;
  private activeIndices: number[] = [];
  private engine: GestureEngine;
  private running = false;
  private starting = false;
  private desiredRunning = false;

  constructor(
    onTrigger: TriggerCallback,
    private onLog: ListenerLogCallback
  ) {
    this.engine = new GestureEngine(onTrigger);
  }

  setBoundTriggers(triggers: Iterable<string>): void {
    this.engine.setBoundTriggers(triggers);
  }

  private async findSteamInputManager(): Promise<SteamInputManagerModule | null> {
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

  private getControllerIndices(): number[] {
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

  async start(): Promise<void> {
    this.desiredRunning = true;
    if (this.running || this.starting) {
      return;
    }
    this.starting = true;
    try {
      const sim = await this.findSteamInputManager();
      if (!this.desiredRunning) {
        return;
      }
      if (!sim) {
        this.onLog("error", "Could not find SteamInputManager controller event module");
        return;
      }

      this.engine.reset();
      this.reg = sim.RegisterForNotifyButtonStateChanged((msg) => {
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

      const indices = this.getControllerIndices();
      const started: number[] = [];
      for (const idx of indices) {
        try {
          await sim.StartControllerStateFlow({ controller_index: idx, flow_mode: 0 });
          started.push(idx);
        } catch (err) {
          this.onLog("error", `StartControllerStateFlow(${idx}) failed: ${String(err)}`);
        }
      }

      if (!this.desiredRunning || started.length === 0) {
        this.reg?.unregister();
        this.reg = null;
        for (const idx of started) {
          try {
            await sim.EndControllerStateFlow({ controller_index: idx, flow_mode: 0 });
          } catch {
            // Ignore teardown errors.
          }
        }
        return;
      }

      this.activeIndices = started;
      this.running = true;
      this.onLog("info", `Listening for back buttons on controller ${started.join(", ")}`);
    } finally {
      this.starting = false;
    }
  }

  async stop(): Promise<void> {
    this.desiredRunning = false;
    const sim = this.sim;
    const indices = [...this.activeIndices];
    this.activeIndices = [];
    this.running = false;
    this.engine.reset();

    if (this.reg) {
      try {
        this.reg.unregister();
      } catch {
        // Ignore teardown errors.
      }
      this.reg = null;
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
}
