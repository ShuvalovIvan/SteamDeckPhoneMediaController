import {
  ButtonItem,
  DialogButton,
  DropdownItem,
  Field,
  PanelSection,
  PanelSectionRow,
  SliderField,
  ToggleField,
} from "@decky/ui";
import {
  addEventListener,
  callable,
  definePlugin,
  removeEventListener,
} from "@decky/api";
import { useEffect, useRef, useState } from "react";
import {
  FaBackward,
  FaForward,
  FaMobileAlt,
  FaPause,
  FaPlay,
  FaStepBackward,
  FaStepForward,
  FaVolumeDown,
  FaVolumeMute,
  FaVolumeUp,
} from "react-icons/fa";

import { BackButtonListener, ListenerStatus } from "./controllerListener";

let currentListenerStatus: ListenerStatus = "idle";
const listenerStatusSubscribers = new Set<(status: ListenerStatus) => void>();

function publishListenerStatus(status: ListenerStatus): void {
  currentListenerStatus = status;
  for (const cb of listenerStatusSubscribers) {
    cb(status);
  }
}

type ActionKey =
  | "back"
  | "forward"
  | "playPause"
  | "volumeUp"
  | "volumeDown"
  | "mute"
  | "nextTrack"
  | "prevTrack";

type Bindings = Record<ActionKey, string>;

interface LogEntry {
  ts: string;
  level: "info" | "warn" | "error";
  msg: string;
}

interface PluginState {
  enabled: boolean;
  skipSeconds: number;
  volumeStep: number;
  bindings: Bindings;
  phoneStatus: string;
  phoneName: string | null;
  playerName: string | null;
  volumePercent: number | null;
  title: string | null;
  artist: string | null;
  playbackStatus: string;
  positionSeconds: number;
  durationSeconds: number;
  canSeek: boolean;
  kdeconnectRunning: boolean;
  adbAvailable: boolean;
  adbDevice: string | null;
  logs: LogEntry[];
}

const SKIP_OPTIONS = [5, 10, 15, 20, 30, 60].map((sec) => ({
  data: sec,
  label: `${sec}s`,
}));

const VOLUME_STEP_OPTIONS = [4, 8, 12, 20].map((pct) => ({
  data: pct,
  label: `${pct}%`,
}));

const TRIGGER_OPTIONS: { data: string; label: string }[] = [
  { data: "None", label: "Unbound" },
  // Single taps
  { data: "L4", label: "L4" },
  { data: "L5", label: "L5" },
  { data: "R4", label: "R4" },
  { data: "R5", label: "R5" },
  // Chords (Hold modifier + tap button)
  { data: "L4+R4", label: "L4 + R4" },
  { data: "L4+R5", label: "L4 + R5" },
  { data: "L4+L5", label: "L4 + L5" },
  { data: "R4+L4", label: "R4 + L4" },
  { data: "R4+L5", label: "R4 + L5" },
  { data: "R4+R5", label: "R4 + R5" },
  // Long presses
  { data: "Hold L4", label: "Hold L4" },
  { data: "Hold L5", label: "Hold L5" },
  { data: "Hold R4", label: "Hold R4" },
  { data: "Hold R5", label: "Hold R5" },
  // Double taps
  { data: "2x L4", label: "2x L4" },
  { data: "2x L5", label: "2x L5" },
  { data: "2x R4", label: "2x R4" },
  { data: "2x R5", label: "2x R5" },
];

const ACTION_ROWS: { key: ActionKey; label: string }[] = [
  { key: "back", label: "Seek back" },
  { key: "forward", label: "Seek forward" },
  { key: "playPause", label: "Play / Pause" },
  { key: "volumeUp", label: "Volume up" },
  { key: "volumeDown", label: "Volume down" },
  { key: "mute", label: "Mute / Unmute" },
  { key: "nextTrack", label: "Next track" },
  { key: "prevTrack", label: "Previous track" },
];

const getState = callable<[], PluginState>("get_state");
const setEnabled = callable<[enabled: boolean], PluginState>("set_enabled");
const setSkipSeconds = callable<[seconds: number], PluginState>("set_skip_seconds");
const setVolumeStep = callable<[step: number], PluginState>("set_volume_step");
const setBinding = callable<[action: ActionKey, trigger: string], PluginState>("set_binding");
const resetBindings = callable<[], PluginState>("reset_bindings");
const adjustVolume = callable<[direction: number], PluginState>("adjust_volume");
const toggleMute = callable<[], PluginState>("toggle_mute");
const seekToPosition = callable<[seconds: number], PluginState>("seek_to_position");
const mediaAction = callable<[action: string], PluginState>("media_action");
const clearLogs = callable<[], PluginState>("clear_logs");
const handleTrigger = callable<[trigger: string], void>("handle_trigger");
const logFrontendEvent = callable<[level: string, msg: string], void>("log_frontend_event");

const DEFAULT_BINDINGS: Bindings = {
  back: "L5",
  forward: "R5",
  playPause: "R4",
  volumeUp: "L4+R4",
  volumeDown: "L4+R5",
  mute: "L4",
  nextTrack: "None",
  prevTrack: "None",
};

const DEFAULT_STATE: PluginState = {
  enabled: false,
  skipSeconds: 10,
  volumeStep: 4,
  bindings: DEFAULT_BINDINGS,
  phoneStatus: "Off",
  phoneName: null,
  playerName: null,
  volumePercent: null,
  title: null,
  artist: null,
  playbackStatus: "Unknown",
  positionSeconds: 0,
  durationSeconds: 0,
  canSeek: false,
  kdeconnectRunning: false,
  adbAvailable: false,
  adbDevice: null,
  logs: [],
};

function triggersFromBindings(bindings: Bindings): string[] {
  return Object.values(bindings).filter((v) => v && v !== "None");
}

function hasSeekLatencyConflict(bindings: Bindings): string | null {
  const all = Object.values(bindings).filter((v) => v && v !== "None");
  for (const key of ["back", "forward"] as const) {
    const t = bindings[key];
    if (t === "L4" || t === "L5" || t === "R4" || t === "R5") {
      const delayed = all.some(
        (other) =>
          other === `Hold ${t}` || other === `2x ${t}` || other.startsWith(`${t}+`)
      );
      if (delayed) {
        return `${t} also has a Hold/2x/Chord binding, which delays rapid repeat seeks.`;
      }
    }
  }
  return null;
}

function bindingSummary(bindings: Bindings): string {
  const parts: string[] = [];
  if (bindings.back !== "None") parts.push(`${bindings.back} back`);
  if (bindings.forward !== "None") parts.push(`${bindings.forward} fwd`);
  if (bindings.playPause !== "None") parts.push(`${bindings.playPause} play`);
  if (bindings.volumeUp !== "None" && bindings.volumeDown !== "None") {
    parts.push(`${bindings.volumeUp}/${bindings.volumeDown} vol`);
  }
  return parts.length > 0 ? parts.join(" · ") : "No buttons bound";
}

function formatTime(totalSeconds: number): string {
  const sec = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${m}:${String(s).padStart(2, "0")}`;
}

function Content() {
  const [state, setState] = useState<PluginState>(DEFAULT_STATE);
  const [buttonStatus, setButtonStatus] = useState<ListenerStatus>(currentListenerStatus);
  const [showKeybinds, setShowKeybinds] = useState(false);
  const [displayPos, setDisplayPos] = useState(0);
  const seekTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const scrubbingUntilRef = useRef(0);

  useEffect(() => {
    const onBtnStatus = (status: ListenerStatus) => setButtonStatus(status);
    listenerStatusSubscribers.add(onBtnStatus);
    setButtonStatus(currentListenerStatus);
    return () => {
      listenerStatusSubscribers.delete(onBtnStatus);
    };
  }, []);

  useEffect(() => {
    let active = true;
    const apply = (snapshot: PluginState) => {
      if (!active) return;
      setState(snapshot);
      if (Date.now() > scrubbingUntilRef.current) {
        setDisplayPos(snapshot.positionSeconds);
      }
    };

    void getState().then(apply);

    const onState = (snapshot: PluginState) => apply(snapshot);
    addEventListener<[snapshot: PluginState]>("pmc_state", onState);

    // Panel-only lightweight sync every 3s while QAM is open (stopped on unmount).
    const syncId = globalThis.setInterval(() => {
      void getState().then(apply);
    }, 3000);

    return () => {
      active = false;
      removeEventListener("pmc_state", onState);
      globalThis.clearInterval(syncId);
      if (seekTimerRef.current) {
        globalThis.clearTimeout(seekTimerRef.current);
        seekTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!state.enabled || state.playbackStatus !== "Playing" || state.durationSeconds <= 0) {
      return;
    }
    const tickId = globalThis.setInterval(() => {
      if (Date.now() > scrubbingUntilRef.current) {
        setDisplayPos((prev) => Math.min(state.durationSeconds, prev + 1));
      }
    }, 1000);
    return () => globalThis.clearInterval(tickId);
  }, [state.enabled, state.playbackStatus, state.durationSeconds]);

  const handleToggle = async (checked: boolean) => {
    const next = await setEnabled(checked);
    setState(next);
    setDisplayPos(next.positionSeconds);
  };

  const handleSkipChange = async (option: { data: number }) => {
    setState(await setSkipSeconds(option.data));
  };

  const handleVolumeStepChange = async (option: { data: number }) => {
    setState(await setVolumeStep(option.data));
  };

  const handleBindChange = (action: ActionKey) => async (option: { data: string }) => {
    setState(await setBinding(action, option.data));
  };

  const handleMediaAction = async (action: string) => {
    const next = await mediaAction(action);
    setState(next);
    setDisplayPos(next.positionSeconds);
  };

  const handleSeekSlider = (value: number) => {
    setDisplayPos(value);
    scrubbingUntilRef.current = Date.now() + 1200;
    if (seekTimerRef.current) {
      globalThis.clearTimeout(seekTimerRef.current);
    }
    seekTimerRef.current = globalThis.setTimeout(() => {
      seekTimerRef.current = null;
      void seekToPosition(value).then((next) => {
        setState(next);
        setDisplayPos(next.positionSeconds);
      });
    }, 180);
  };

  const adbText = !state.adbAvailable
    ? "Not installed"
    : state.adbDevice
    ? `Ready (${state.adbDevice})`
    : "No device";

  const baseDetail = state.enabled
    ? `KDE Connect: ${state.kdeconnectRunning ? "On" : "Off"} · ADB: ${adbText}`
    : bindingSummary(state.bindings);
  const statusDetail =
    state.enabled && buttonStatus === "unavailable"
      ? `${baseDetail} · Back buttons unavailable`
      : baseDetail;

  const latencyWarning = hasSeekLatencyConflict(state.bindings);
  const volumeLabel =
    state.volumePercent !== null ? `Phone volume (${state.volumePercent}%)` : "Phone volume";
  const hasPlayer = state.enabled && state.playerName !== null;
  const isPlaying = state.playbackStatus === "Playing";
  const timeLabel =
    state.durationSeconds > 0
      ? `${formatTime(displayPos)} / ${formatTime(state.durationSeconds)}`
      : formatTime(displayPos);

  return (
    <PanelSection title="Phone Media Controller">
      <PanelSectionRow>
        <ToggleField
          label="Enabled"
          checked={state.enabled}
          onChange={handleToggle}
        />
      </PanelSectionRow>

      <PanelSectionRow>
        <Field label="Phone" description={statusDetail}>
          <span style={{ fontSize: "12px", textAlign: "right" }}>
            {state.phoneStatus}
          </span>
        </Field>
      </PanelSectionRow>

      {hasPlayer && (
        <>
          {(state.title || state.artist) && (
            <PanelSectionRow>
              <div style={{ width: "100%", overflow: "hidden" }}>
                {state.title && (
                  <div
                    style={{
                      fontSize: "13px",
                      fontWeight: 600,
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }}
                  >
                    {state.title}
                  </div>
                )}
                {state.artist && (
                  <div
                    style={{
                      fontSize: "11px",
                      opacity: 0.72,
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }}
                  >
                    {state.artist}
                  </div>
                )}
              </div>
            </PanelSectionRow>
          )}

          {state.durationSeconds > 0 && (
            <PanelSectionRow>
              <SliderField
                label={timeLabel}
                value={Math.min(state.durationSeconds, Math.max(0, displayPos))}
                min={0}
                max={state.durationSeconds}
                step={1}
                showValue={false}
                disabled={!state.canSeek}
                onChange={handleSeekSlider}
              />
            </PanelSectionRow>
          )}

          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                display: "flex",
                justifyContent: "space-between",
                gap: "6px",
              }}
            >
              <DialogButton
                style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
                onClick={() => void handleMediaAction("prevTrack")}
              >
                <FaStepBackward />
              </DialogButton>
              <DialogButton
                style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
                onClick={() => void handleMediaAction("back")}
              >
                <FaBackward />
              </DialogButton>
              <DialogButton
                style={{ flex: 1.2, minWidth: "40px", padding: "6px 0" }}
                onClick={() => void handleMediaAction("playPause")}
              >
                {isPlaying ? <FaPause /> : <FaPlay />}
              </DialogButton>
              <DialogButton
                style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
                onClick={() => void handleMediaAction("forward")}
              >
                <FaForward />
              </DialogButton>
              <DialogButton
                style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
                onClick={() => void handleMediaAction("nextTrack")}
              >
                <FaStepForward />
              </DialogButton>
            </div>
          </PanelSectionRow>
        </>
      )}

      <PanelSectionRow>
        <DropdownItem
          label="Skip length"
          rgOptions={SKIP_OPTIONS}
          selectedOption={state.skipSeconds}
          onChange={handleSkipChange}
        />
      </PanelSectionRow>

      <PanelSectionRow>
        <Field label={volumeLabel}>
          <div style={{ display: "flex", gap: "6px" }}>
            <DialogButton
              style={{ minWidth: "40px", padding: "4px 8px" }}
              onClick={() => void adjustVolume(-1).then(setState)}
            >
              <FaVolumeDown />
            </DialogButton>
            <DialogButton
              style={{ minWidth: "40px", padding: "4px 8px" }}
              onClick={() => void toggleMute().then(setState)}
            >
              <FaVolumeMute />
            </DialogButton>
            <DialogButton
              style={{ minWidth: "40px", padding: "4px 8px" }}
              onClick={() => void adjustVolume(1).then(setState)}
            >
              <FaVolumeUp />
            </DialogButton>
          </div>
        </Field>
      </PanelSectionRow>

      <PanelSectionRow>
        <DropdownItem
          label="Volume step"
          rgOptions={VOLUME_STEP_OPTIONS}
          selectedOption={state.volumeStep}
          onChange={handleVolumeStepChange}
        />
      </PanelSectionRow>

      <PanelSectionRow>
        <ButtonItem
          layout="below"
          onClick={() => setShowKeybinds((prev) => !prev)}
        >
          {showKeybinds ? "Hide keybinds" : "Customize keybinds"}
        </ButtonItem>
      </PanelSectionRow>

      {showKeybinds && (
        <>
          <PanelSectionRow>
            <div style={{ fontSize: "11px", opacity: 0.78, lineHeight: 1.35 }}>
              Tip: hold <b>L4</b> for cross-hand chords (<b>L4+R4</b> vol up,{" "}
              <b>L4+R5</b> vol down, tap <b>L4</b> mute) so <b>L5/R5/R4</b> stay instant.
            </div>
          </PanelSectionRow>

          {latencyWarning && (
            <PanelSectionRow>
              <div style={{ fontSize: "11px", color: "#ffd166", lineHeight: 1.35 }}>
                {latencyWarning}
              </div>
            </PanelSectionRow>
          )}

          {ACTION_ROWS.map((row) => (
            <PanelSectionRow key={row.key}>
              <DropdownItem
                label={row.label}
                rgOptions={TRIGGER_OPTIONS}
                selectedOption={state.bindings[row.key]}
                onChange={handleBindChange(row.key)}
              />
            </PanelSectionRow>
          ))}

          <PanelSectionRow>
            <ButtonItem
              layout="below"
              onClick={() => void resetBindings().then(setState)}
            >
              Reset defaults
            </ButtonItem>
          </PanelSectionRow>
        </>
      )}

      <PanelSectionRow>
        <div
          style={{
            width: "100%",
            display: "flex",
            flexDirection: "column",
            gap: "6px",
          }}
        >
          <div style={{ fontSize: "12px", opacity: 0.8 }}>Log</div>
          <div
            style={{
              maxHeight: "180px",
              overflowY: "auto",
              padding: "6px 8px",
              borderRadius: "4px",
              background: "rgba(0, 0, 0, 0.35)",
              fontFamily: "monospace",
              fontSize: "11px",
              lineHeight: 1.35,
            }}
          >
            {state.logs.length === 0 ? (
              <div style={{ opacity: 0.6 }}>No events yet.</div>
            ) : (
              state.logs
                .slice()
                .reverse()
                .map((entry, idx) => (
                  <div
                    key={`${entry.ts}-${idx}`}
                    style={{
                      color:
                        entry.level === "error"
                          ? "#ff7a7a"
                          : entry.level === "warn"
                          ? "#ffd166"
                          : "#dbe4ee",
                      wordBreak: "break-word",
                    }}
                  >
                    <span style={{ opacity: 0.6 }}>[{entry.ts}]</span> {entry.msg}
                  </div>
                ))
            )}
          </div>
        </div>
      </PanelSectionRow>

      {state.logs.length > 0 && (
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => void clearLogs().then(setState)}>
            Clear log
          </ButtonItem>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}

export default definePlugin(() => {
  const listener = new BackButtonListener(
    (trigger) => {
      void handleTrigger(trigger);
    },
    (level, msg) => {
      void logFrontendEvent(level, msg);
    },
    {
      onStatusChange: (status) => {
        publishListenerStatus(status);
      },
    }
  );

  let lastEnabled: boolean | null = null;
  const syncFromSnapshot = (snapshot: PluginState) => {
    listener.setBoundTriggers(triggersFromBindings(snapshot.bindings));
    if (snapshot.enabled === lastEnabled) {
      return;
    }
    lastEnabled = snapshot.enabled;
    if (snapshot.enabled) {
      void listener.start();
    } else {
      void listener.stop();
    }
  };

  const onState = (snapshot: PluginState) => {
    syncFromSnapshot(snapshot);
  };

  addEventListener<[snapshot: PluginState]>("pmc_state", onState);
  void getState().then(syncFromSnapshot);

  return {
    name: "Phone Media Controller",
    titleView: <div>Phone Media Controller</div>,
    content: <Content />,
    icon: <FaMobileAlt />,
    onDismount() {
      removeEventListener("pmc_state", onState);
      publishListenerStatus("idle");
      void listener.stop();
    },
  };
});
