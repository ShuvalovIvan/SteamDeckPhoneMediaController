import {
  ButtonItem,
  DialogButton,
  DropdownItem,
  Field,
  PanelSection,
  PanelSectionRow,
  ProgressBarWithInfo,
  SliderField,
  TextField,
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
  FaLink,
  FaMobileAlt,
  FaPause,
  FaPlay,
  FaStepBackward,
  FaStepForward,
  FaSync,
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
  kdeconnectSession: string;
  adbAvailable: boolean;
  adbDevice: string | null;
  foregroundApp: string | null;
  isFileManager: boolean;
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

interface VideoEntry {
  name: string;
  relPath: string;
  path: string;
  sizeBytes: number;
  sizeLabel: string;
  mtime: number;
  mimeType: string;
}

interface SendState {
  videosFolder: string;
  playAfterSend: boolean;
  status: string;
  activeFile: string | null;
  progressPercent: number | null;
  transport: string | null;
  message: string | null;
  busy: boolean;
  videos?: VideoEntry[];
}

const DEFAULT_SEND_STATE: SendState = {
  videosFolder: "~/Videos",
  playAfterSend: false,
  status: "idle",
  activeFile: null,
  progressPercent: null,
  transport: null,
  message: null,
  busy: false,
  videos: [],
};

const getSendState = callable<[], SendState>("get_send_state");
const setVideosFolder = callable<[folder: string], SendState>("set_videos_folder");
const setPlayAfterSend = callable<[enabled: boolean], SendState>("set_play_after_send");
const sendVideo = callable<[path: string], SendState>("send_video");
const cancelSendVideo = callable<[], SendState>("cancel_send_video");
const openCopiedLink = callable<[url: string | null], SendState>("open_copied_link");

const getState = callable<[], PluginState>("get_state");
const reconnectPhone = callable<[], PluginState>("reconnect_phone");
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
  kdeconnectSession: "Off",
  adbAvailable: false,
  adbDevice: null,
  foregroundApp: null,
  isFileManager: false,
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

function SendToPhoneSection() {
  const [send, setSend] = useState<SendState>(DEFAULT_SEND_STATE);
  const [folderInput, setFolderInput] = useState("");
  const [videos, setVideos] = useState<VideoEntry[]>([]);

  useEffect(() => {
    let active = true;
    const apply = (snapshot: SendState) => {
      if (!active) return;
      setSend(snapshot);
      if (Array.isArray(snapshot.videos)) {
        setVideos(snapshot.videos);
      }
      setFolderInput((prev) => (prev === "" ? snapshot.videosFolder : prev));
    };

    void getSendState().then(apply);

    const onSendState = (snapshot: SendState) => {
      if (!active) return;
      setSend((prev) => ({
        ...prev,
        ...snapshot,
      }));
      if (Array.isArray(snapshot.videos)) {
        setVideos(snapshot.videos);
      }
    };
    addEventListener<[snapshot: SendState]>("pmc_send_state", onSendState);

    return () => {
      active = false;
      removeEventListener("pmc_send_state", onSendState);
    };
  }, []);

  const refreshVideos = async () => {
    const next = await getSendState();
    setSend(next);
    if (Array.isArray(next.videos)) {
      setVideos(next.videos);
    }
    setFolderInput(next.videosFolder);
  };

  const applyFolder = async () => {
    const next = await setVideosFolder(folderInput);
    setSend(next);
    if (Array.isArray(next.videos)) {
      setVideos(next.videos);
    }
    setFolderInput(next.videosFolder);
  };

  const handleTogglePlayAfter = async (checked: boolean) => {
    const next = await setPlayAfterSend(checked);
    setSend(next);
  };

  const handleOpenLink = async () => {
    let clip: string | null = null;
    try {
      if (navigator.clipboard && navigator.clipboard.readText) {
        clip = await navigator.clipboard.readText();
      }
    } catch {
      // Backend will fall back to X11 GTK clipboard if CEF focus blocks readText.
      clip = null;
    }
    const next = await openCopiedLink(clip);
    setSend(next);
  };

  const handleSend = async (path: string) => {
    const next = await sendVideo(path);
    setSend(next);
  };

  const handleCancel = async () => {
    const next = await cancelSendVideo();
    setSend(next);
  };

  return (
    <PanelSection title="Send to phone">
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={() => void handleOpenLink()}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "center", gap: "8px" }}>
            <FaLink />
            <span>Open copied link on phone</span>
          </div>
        </ButtonItem>
      </PanelSectionRow>

      <PanelSectionRow>
        <ToggleField
          label="Play after sending"
          checked={send.playAfterSend}
          onChange={handleTogglePlayAfter}
        />
      </PanelSectionRow>

      <PanelSectionRow>
        <TextField
          label="Videos folder"
          value={folderInput}
          onChange={(e) => setFolderInput(e.target.value)}
        />
      </PanelSectionRow>

      <PanelSectionRow>
        <div style={{ width: "100%", display: "flex", gap: "6px" }}>
          <DialogButton style={{ flex: 1 }} onClick={() => void applyFolder()}>
            Save folder
          </DialogButton>
          <DialogButton
            style={{ minWidth: "44px", padding: "4px 8px" }}
            onClick={() => void refreshVideos()}
          >
            <FaSync />
          </DialogButton>
        </div>
      </PanelSectionRow>

      {send.busy && (
        <>
          <PanelSectionRow>
            <ProgressBarWithInfo
              nProgress={send.progressPercent ?? 0}
              indeterminate={send.progressPercent === null}
              sOperationText={send.message ?? `Sending ${send.activeFile ?? "file"}...`}
              sTimeRemaining={
                send.progressPercent !== null ? `${send.progressPercent}%` : undefined
              }
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => void handleCancel()}>
              Cancel transfer
            </ButtonItem>
          </PanelSectionRow>
        </>
      )}

      {!send.busy && send.message && (
        <PanelSectionRow>
          <div
            style={{
              fontSize: "11px",
              lineHeight: 1.35,
              color:
                send.status === "error"
                  ? "#ff7a7a"
                  : send.status === "cancelled"
                  ? "#ffd166"
                  : "#9ae6b4",
              wordBreak: "break-word",
            }}
          >
            {send.message}
          </div>
        </PanelSectionRow>
      )}

      {videos.length === 0 ? (
        <PanelSectionRow>
          <div style={{ fontSize: "11px", opacity: 0.7 }}>
            No video files found in {send.videosFolder}.
          </div>
        </PanelSectionRow>
      ) : (
        videos.map((v) => (
          <PanelSectionRow key={v.path}>
            <Field
              label={
                <span
                  style={{
                    fontSize: "12px",
                    display: "inline-block",
                    maxWidth: "175px",
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                  }}
                >
                  {v.name}
                </span>
              }
              description={`${v.sizeLabel} · ${v.mimeType}`}
            >
              <DialogButton
                style={{ minWidth: "56px", padding: "4px 10px" }}
                disabled={send.busy}
                onClick={() => void handleSend(v.path)}
              >
                Send
              </DialogButton>
            </Field>
          </PanelSectionRow>
        ))
      )}
    </PanelSection>
  );
}

function Content() {
  const [state, setState] = useState<PluginState>(DEFAULT_STATE);
  const [buttonStatus, setButtonStatus] = useState<ListenerStatus>(currentListenerStatus);
  const [showKeybinds, setShowKeybinds] = useState(false);
  const [showLog, setShowLog] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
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

  const handleReconnect = async () => {
    setReconnecting(true);
    try {
      const next = await reconnectPhone();
      setState(next);
      setDisplayPos(next.positionSeconds);
    } finally {
      setReconnecting(false);
    }
  };

  const adbText = !state.adbAvailable
    ? "Not installed"
    : state.adbDevice
    ? "Ready"
    : "Not connected";

  const kdeText = state.kdeconnectSession || (state.kdeconnectRunning ? "On" : "Off");
  const baseDetail = state.enabled
    ? `KDE: ${kdeText} · ADB: ${adbText}`
    : bindingSummary(state.bindings);
  const statusDetail =
    state.enabled && buttonStatus === "unavailable"
      ? `${baseDetail} · Back buttons unavailable`
      : baseDetail;

  const latencyWarning = hasSeekLatencyConflict(state.bindings);
  const volumeLabel =
    state.volumePercent !== null ? `Phone volume (${state.volumePercent}%)` : "Phone volume";
  const hasPlayer = state.enabled && state.playerName !== null;
  const adbControlsOnly = state.enabled && !hasPlayer && Boolean(state.adbDevice);
  const showControls = hasPlayer || adbControlsOnly;
  const isPlaying = state.playbackStatus === "Playing";
  const timeLabel =
    state.durationSeconds > 0
      ? `${formatTime(displayPos)} / ${formatTime(state.durationSeconds)}`
      : formatTime(displayPos);

  return (
    <>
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

      {state.enabled && (
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={reconnecting}
            onClick={() => void handleReconnect()}
          >
            {reconnecting ? "Reconnecting..." : "Reconnect phone (KDE / ADB)"}
          </ButtonItem>
        </PanelSectionRow>
      )}

      {showControls && (
        <>
          {hasPlayer && (state.title || state.artist) && (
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

          {adbControlsOnly && (
            <PanelSectionRow>
              <div style={{ width: "100%", fontSize: "11px", opacity: 0.78, lineHeight: 1.35 }}>
                {state.foregroundApp ? (
                  <>
                    <b>{state.foregroundApp}</b>{" "}
                    {state.isFileManager
                      ? "(file manager · ADB fallback, no seek bar)"
                      : "(ADB fallback, no seek bar)"}
                  </>
                ) : (
                  <>ADB fallback (no MPRIS player / seek bar)</>
                )}
              </div>
            </PanelSectionRow>
          )}

          {hasPlayer && state.durationSeconds > 0 && (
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
                disabled={adbControlsOnly}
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
                disabled={adbControlsOnly}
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
        <ButtonItem
          layout="below"
          onClick={() => setShowLog((prev) => !prev)}
        >
          {showLog ? "Hide log" : "Show log"}
        </ButtonItem>
      </PanelSectionRow>

      {showLog && (
        <>
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                display: "flex",
                flexDirection: "column",
                gap: "6px",
              }}
            >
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
        </>
      )}
      </PanelSection>

      <SendToPhoneSection />
    </>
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
