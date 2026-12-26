import {
  ButtonItem,
  DialogButton,
  DropdownItem,
  Field,
  PanelSection,
  PanelSectionRow,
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
  FaArrowLeft,
  FaBackward,
  FaFolder,
  FaForward,
  FaGamepad,
  FaLink,
  FaListAlt,
  FaMobileAlt,
  FaPaperPlane,
  FaPause,
  FaPlay,
  FaPhotoVideo,
  FaPlug,
  FaSlidersH,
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

type TransportName = "bluetooth" | "kdeconnect" | "adb";

type Bindings = Record<ActionKey, string>;

interface LogEntry {
  ts: string;
  level: "info" | "warn" | "error";
  msg: string;
}

interface ActionCapability {
  supported: boolean;
  owner: TransportName | null;
  reason: string;
}

interface TransportStatus {
  enabled: boolean;
  active?: boolean;
  connected: boolean;
  status: string;
  supportedActions: string[];
  deviceConnected?: boolean;
  audioConnected?: boolean;
  hasPairedPhone?: boolean;
  running?: boolean;
  sessionLabel?: string;
  available?: boolean;
  foregroundApp?: string | null;
  isFileManager?: boolean;
}

interface PluginState {
  enabled: boolean;
  masterEnabled: boolean;
  skipSeconds: number;
  volumeStep: number;
  bindings: Bindings;
  activeTransport: TransportName | null;
  activeTransportLabel: string | null;
  phoneStatus: string;
  phoneName: string | null;
  playerName: string | null;
  volumePercent: number | null;
  volumeOwner: TransportName | null;
  title: string | null;
  artist: string | null;
  playbackStatus: string;
  positionSeconds: number;
  durationSeconds: number;
  canSeek: boolean;
  seekBarMode: "draggable" | "approx" | "readonly" | "none";
  seekBarOwner: TransportName | null;
  btApproxStepSeconds: number | null;
  handlesSkipLength: boolean;
  skipUnsupportedMessage: string | null;
  actionCapabilities: Record<string, ActionCapability>;
  transports: {
    bluetooth: TransportStatus;
    kdeconnect: TransportStatus;
    adb: TransportStatus;
  };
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
  { data: "L4", label: "L4" },
  { data: "L5", label: "L5" },
  { data: "R4", label: "R4" },
  { data: "R5", label: "R5" },
  { data: "L4+R4", label: "L4 + R4" },
  { data: "L4+R5", label: "L4 + R5" },
  { data: "L4+L5", label: "L4 + L5" },
  { data: "R4+L4", label: "R4 + L4" },
  { data: "R4+L5", label: "R4 + L5" },
  { data: "R4+R5", label: "R4 + R5" },
  { data: "Hold L4", label: "Hold L4" },
  { data: "Hold L5", label: "Hold L5" },
  { data: "Hold R4", label: "Hold R4" },
  { data: "Hold R5", label: "Hold R5" },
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

interface PhoneVideo {
  id: number;
  name: string;
  durationSeconds: number | null;
}

interface PhoneFolder {
  path: string;
  name: string;
  videos: PhoneVideo[];
}

interface PhoneVideosResult {
  ok: boolean;
  message: string | null;
  folders: PhoneFolder[];
}

const getPhoneVideos = callable<[], PhoneVideosResult>("get_phone_videos");
const playPhoneVideo = callable<[id: number], { ok: boolean; message: string | null }>(
  "play_phone_video"
);

const getState = callable<[], PluginState>("get_state");
const setEnabled = callable<[enabled: boolean], PluginState>("set_enabled");
const setTransportEnabled = callable<[name: TransportName, enabled: boolean], PluginState>(
  "set_transport_enabled"
);
const setBluetoothAudioConnected = callable<[connected: boolean], PluginState>(
  "set_bluetooth_audio_connected"
);
const reconnectPhone = callable<[], PluginState>("reconnect_phone");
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

const DEFAULT_TRANSPORT: TransportStatus = {
  enabled: false,
  connected: false,
  status: "Off",
  supportedActions: [],
};

const DEFAULT_STATE: PluginState = {
  enabled: false,
  masterEnabled: false,
  skipSeconds: 10,
  volumeStep: 4,
  bindings: DEFAULT_BINDINGS,
  activeTransport: null,
  activeTransportLabel: null,
  phoneStatus: "Off",
  phoneName: null,
  playerName: null,
  volumePercent: null,
  volumeOwner: null,
  title: null,
  artist: null,
  playbackStatus: "Unknown",
  positionSeconds: 0,
  durationSeconds: 0,
  canSeek: false,
  seekBarMode: "none",
  seekBarOwner: null,
  btApproxStepSeconds: null,
  handlesSkipLength: false,
  skipUnsupportedMessage: null,
  actionCapabilities: {},
  transports: {
    bluetooth: { ...DEFAULT_TRANSPORT },
    kdeconnect: { ...DEFAULT_TRANSPORT, sessionLabel: "Off" },
    adb: { ...DEFAULT_TRANSPORT },
  },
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

type PanelView = "home" | "connections" | "keybinds" | "settings" | "send" | "library" | "log";

function CompactProgressBar({
  label,
  rightText,
  percent,
}: {
  label: string;
  rightText: string;
  percent: number;
}) {
  const clamped = Math.max(0, Math.min(100, percent));
  return (
    <div style={{ width: "100%", display: "flex", flexDirection: "column", gap: "4px" }}>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          fontSize: "11px",
          opacity: 0.85,
          gap: "8px",
        }}
      >
        <span
          style={{
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {label}
        </span>
        <span style={{ opacity: 0.72, flexShrink: 0 }}>{rightText}</span>
      </div>
      <div
        style={{
          width: "100%",
          height: "4px",
          borderRadius: "2px",
          background: "rgba(255, 255, 255, 0.18)",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            width: `${clamped}%`,
            height: "100%",
            borderRadius: "2px",
            background: "#1a9fff",
            transition: "width 0.3s linear",
          }}
        />
      </div>
    </div>
  );
}

function BackButtonRow({ onBack }: { onBack: () => void }) {
  return (
    <PanelSectionRow>
      <ButtonItem layout="below" onClick={onBack}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: "8px",
          }}
        >
          <FaArrowLeft />
          <span>Back</span>
        </div>
      </ButtonItem>
    </PanelSectionRow>
  );
}

function NavButtonRow({
  icon,
  title,
  subtitle,
  onClick,
}: {
  icon: React.ReactNode;
  title: string;
  subtitle: string;
  onClick: () => void;
}) {
  return (
    <PanelSectionRow>
      <ButtonItem layout="below" onClick={onClick}>
        <div
          style={{
            width: "100%",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: "8px",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: "8px", minWidth: 0 }}>
            <span style={{ display: "flex", opacity: 0.9, flexShrink: 0 }}>{icon}</span>
            <span style={{ fontSize: "13px", fontWeight: 500 }}>{title}</span>
          </div>
          <span
            style={{
              fontSize: "11px",
              opacity: 0.68,
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
              maxWidth: "125px",
            }}
          >
            {subtitle}
          </span>
        </div>
      </ButtonItem>
    </PanelSectionRow>
  );
}

function SendToPhoneWindow({
  kdeEnabled,
  adbEnabled,
  send,
  videos,
  folderInput,
  setFolderInput,
  onApplyFolder,
  onRefreshVideos,
  onTogglePlayAfter,
  onOpenLink,
  onSend,
  onCancel,
  onBack,
}: {
  kdeEnabled: boolean;
  adbEnabled: boolean;
  send: SendState;
  videos: VideoEntry[];
  folderInput: string;
  setFolderInput: (v: string) => void;
  onApplyFolder: () => void;
  onRefreshVideos: () => void;
  onTogglePlayAfter: (checked: boolean) => void;
  onOpenLink: () => void;
  onSend: (path: string) => void;
  onCancel: () => void;
  onBack: () => void;
}) {
  const canSend = kdeEnabled || adbEnabled;
  return (
    <PanelSection title="Send to phone">
      <BackButtonRow onBack={onBack} />

      {!canSend && (
        <PanelSectionRow>
          <div style={{ fontSize: "11px", opacity: 0.72 }}>
            Turn on Use KDE Connect or Use ADB in Connections to send files or open links.
          </div>
        </PanelSectionRow>
      )}

      <PanelSectionRow>
        <ButtonItem
          layout="below"
          disabled={!canSend}
          onClick={onOpenLink}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "center", gap: "8px" }}>
            <FaLink />
            <span>Open copied link on phone</span>
          </div>
        </ButtonItem>
      </PanelSectionRow>

      <PanelSectionRow>
        <ToggleField
          label="Play after sending"
          description={adbEnabled ? "Uses ADB VIEW intent" : "Requires ADB"}
          disabled={!adbEnabled}
          checked={send.playAfterSend}
          onChange={onTogglePlayAfter}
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
          <DialogButton style={{ flex: 1 }} onClick={onApplyFolder}>
            Save folder
          </DialogButton>
          <DialogButton
            style={{ minWidth: "44px", padding: "4px 8px" }}
            onClick={onRefreshVideos}
          >
            <FaSync />
          </DialogButton>
        </div>
      </PanelSectionRow>

      {send.busy && (
        <>
          <PanelSectionRow>
            <CompactProgressBar
              label={send.message ?? `Sending ${send.activeFile ?? "file"}...`}
              rightText={send.progressPercent !== null ? `${send.progressPercent}%` : "..."}
              percent={send.progressPercent ?? 0}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={onCancel}>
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
                disabled={!canSend || send.busy}
                onClick={() => onSend(v.path)}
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

function PhoneLibraryWindow({
  adbEnabled,
  onPlaying,
  onBack,
}: {
  adbEnabled: boolean;
  onPlaying: () => void;
  onBack: () => void;
}) {
  const [folders, setFolders] = useState<PhoneFolder[]>([]);
  const [openPath, setOpenPath] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [startingId, setStartingId] = useState<number | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [isError, setIsError] = useState(false);
  const mountedRef = useRef(true);

  const load = async () => {
    setLoading(true);
    setMessage(null);
    try {
      const res = await getPhoneVideos();
      if (!mountedRef.current) return;
      setFolders(res.folders);
      setMessage(res.message);
      setIsError(!res.ok);
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  };

  useEffect(() => {
    mountedRef.current = true;
    if (adbEnabled) void load();
    return () => {
      mountedRef.current = false;
    };
  }, [adbEnabled]);

  const play = async (id: number) => {
    setStartingId(id);
    setMessage(null);
    try {
      const res = await playPhoneVideo(id);
      if (!mountedRef.current) return;
      if (res.ok && !res.message) {
        onPlaying();
        return;
      }
      setMessage(res.message);
      setIsError(!res.ok);
    } finally {
      if (mountedRef.current) setStartingId(null);
    }
  };

  const folder = folders.find((f) => f.path === openPath);
  const note = !adbEnabled
    ? "Turn on Use ADB in Connections to see the videos on your phone."
    : loading
    ? "Loading videos..."
    : message ?? (folders.length === 0 ? "No videos found on the phone." : null);

  return (
    <PanelSection title={folder ? folder.name : "Play from phone"}>
      <BackButtonRow onBack={folder ? () => setOpenPath(null) : onBack} />

      {note && (
        <PanelSectionRow>
          <div
            style={{
              fontSize: "11px",
              lineHeight: 1.35,
              opacity: message ? 1 : 0.72,
              color: message ? (isError ? "#ff7a7a" : "#ffd166") : undefined,
              wordBreak: "break-word",
            }}
          >
            {note}
          </div>
        </PanelSectionRow>
      )}

      {!folder &&
        adbEnabled &&
        folders.map((f) => (
          <NavButtonRow
            key={f.path}
            icon={<FaFolder />}
            title={f.name}
            subtitle={`${f.videos.length} video${f.videos.length === 1 ? "" : "s"}`}
            onClick={() => setOpenPath(f.path)}
          />
        ))}

      {folder &&
        adbEnabled &&
        folder.videos.map((v) => (
          <PanelSectionRow key={v.id}>
            <ButtonItem
              layout="below"
              disabled={startingId !== null}
              onClick={() => void play(v.id)}
            >
              <div style={{ textAlign: "left", width: "100%" }}>
                <div
                  style={{
                    fontSize: "12px",
                    lineHeight: 1.3,
                    display: "-webkit-box",
                    WebkitLineClamp: 2,
                    WebkitBoxOrient: "vertical",
                    overflow: "hidden",
                    wordBreak: "break-word",
                  }}
                >
                  {v.name}
                </div>
                {(startingId === v.id || v.durationSeconds !== null) && (
                  <div style={{ fontSize: "11px", opacity: 0.68 }}>
                    {startingId === v.id ? "Opening..." : formatTime(v.durationSeconds ?? 0)}
                  </div>
                )}
              </div>
            </ButtonItem>
          </PanelSectionRow>
        ))}

      {!folder && adbEnabled && (
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={loading} onClick={() => void load()}>
            Refresh list
          </ButtonItem>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}

function capOf(state: PluginState, action: string): ActionCapability {
  return (
    state.actionCapabilities?.[action] ?? {
      supported: false,
      owner: null,
      reason: state.enabled ? "No connected method" : "All methods are off",
    }
  );
}

function Content() {
  const [view, setView] = useState<PanelView>("home");
  const [state, setState] = useState<PluginState>(DEFAULT_STATE);
  const [send, setSend] = useState<SendState>(DEFAULT_SEND_STATE);
  const [folderInput, setFolderInput] = useState("");
  const [videos, setVideos] = useState<VideoEntry[]>([]);
  const [buttonStatus, setButtonStatus] = useState<ListenerStatus>(currentListenerStatus);
  const [reconnecting, setReconnecting] = useState(false);
  const [connectingBt, setConnectingBt] = useState(false);
  const [displayPos, setDisplayPos] = useState(0);
  const [seekingApprox, setSeekingApprox] = useState(false);
  const seekTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const scrubbingUntilRef = useRef(0);
  const seekInFlightRef = useRef(false);
  const seekSeqRef = useRef(0);

  useEffect(() => {
    let active = true;
    const applySend = (snapshot: SendState) => {
      if (!active) return;
      setSend(snapshot);
      if (Array.isArray(snapshot.videos)) {
        setVideos(snapshot.videos);
      }
      setFolderInput((prev) => (prev === "" ? snapshot.videosFolder : prev));
    };

    void getSendState().then(applySend);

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
      if (!seekInFlightRef.current && Date.now() > scrubbingUntilRef.current) {
        setDisplayPos(snapshot.positionSeconds);
      }
    };

    void getState().then(apply);

    const onState = (snapshot: PluginState) => apply(snapshot);
    addEventListener<[snapshot: PluginState]>("pmc_state", onState);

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
      if (!seekInFlightRef.current && Date.now() > scrubbingUntilRef.current) {
        setDisplayPos((prev) => Math.min(state.durationSeconds, prev + 1));
      }
    }, 1000);
    return () => globalThis.clearInterval(tickId);
  }, [state.enabled, state.playbackStatus, state.durationSeconds]);

  const handleMasterToggle = async (checked: boolean) => {
    const next = await setEnabled(checked);
    setState(next);
    setDisplayPos(next.positionSeconds);
  };

  const handleToggleTransport = (name: TransportName) => async (checked: boolean) => {
    const next = await setTransportEnabled(name, checked);
    setState(next);
    setDisplayPos(next.positionSeconds);
  };

  const handleBtAudioToggle = async (checked: boolean) => {
    setConnectingBt(true);
    try {
      const next = await setBluetoothAudioConnected(checked);
      setState(next);
      setDisplayPos(next.positionSeconds);
    } finally {
      setConnectingBt(false);
    }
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
    const isApprox = state.seekBarMode === "approx";
    scrubbingUntilRef.current = Date.now() + (isApprox ? 3500 : 1200);
    if (seekTimerRef.current) {
      globalThis.clearTimeout(seekTimerRef.current);
    }
    const seq = ++seekSeqRef.current;
    if (isApprox) {
      setSeekingApprox(true);
    }
    seekTimerRef.current = globalThis.setTimeout(() => {
      seekTimerRef.current = null;
      seekInFlightRef.current = true;
      void seekToPosition(value)
        .then((next) => {
          if (seq !== seekSeqRef.current) return;
          setState(next);
          if (isApprox && !next.skipUnsupportedMessage) {
            // Keep the bar at the user's chosen position briefly instead of jumping back inaccurately.
            scrubbingUntilRef.current = Date.now() + 2000;
            setDisplayPos(value);
          } else {
            setDisplayPos(next.positionSeconds);
          }
        })
        .finally(() => {
          if (seq === seekSeqRef.current) {
            seekInFlightRef.current = false;
            setSeekingApprox(false);
          }
        });
    }, isApprox ? 350 : 180);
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
    setSend(await setPlayAfterSend(checked));
  };

  const handleOpenLink = async () => {
    let clip: string | null = null;
    try {
      if (navigator.clipboard && navigator.clipboard.readText) {
        clip = await navigator.clipboard.readText();
      }
    } catch {
      clip = null;
    }
    setSend(await openCopiedLink(clip));
  };

  const handleSendVideo = async (path: string) => {
    setSend(await sendVideo(path));
  };

  const handleCancelSend = async () => {
    setSend(await cancelSendVideo());
  };

  const bt = state.transports?.bluetooth ?? DEFAULT_TRANSPORT;
  const kc = state.transports?.kdeconnect ?? DEFAULT_TRANSPORT;
  const adb = state.transports?.adb ?? DEFAULT_TRANSPORT;

  const prevCap = capOf(state, "prevTrack");
  const backCap = capOf(state, "back");
  const playCap = capOf(state, "playPause");
  const fwdCap = capOf(state, "forward");
  const nextCap = capOf(state, "nextTrack");
  const volDownCap = capOf(state, "volumeDown");
  const muteCap = capOf(state, "mute");
  const volUpCap = capOf(state, "volumeUp");
  const volumeDisabledReason = !volUpCap.supported ? volUpCap.reason : "";

  const activeBadge = state.activeTransportLabel ?? "None";
  const latencyWarning = hasSeekLatencyConflict(state.bindings);
  const volumeLabel =
    state.volumePercent !== null ? `Phone volume (${state.volumePercent}%)` : "Phone volume";
  const isPlaying = state.playbackStatus === "Playing";
  const timeLabel =
    state.durationSeconds > 0
      ? `${formatTime(displayPos)} / ${formatTime(state.durationSeconds)}`
      : formatTime(displayPos);
  const readOnlyPct =
    state.durationSeconds > 0
      ? Math.max(0, Math.min(100, (displayPos / state.durationSeconds) * 100))
      : 0;

  const disabledNotes: string[] = [];
  if (state.enabled && !prevCap.supported && prevCap.reason) {
    disabledNotes.push(`Prev/Next: ${prevCap.reason}`);
  }
  if (state.enabled && state.seekBarMode === "none" && state.activeTransport !== null) {
    const seekCap = capOf(state, "seekTo");
    if (seekCap.reason) disabledNotes.push(`Seek bar: ${seekCap.reason}`);
  }

  const enabledMethodShort = [
    bt.enabled ? "BT" : null,
    kc.enabled ? "KDE" : null,
    adb.enabled ? "ADB" : null,
  ]
    .filter(Boolean)
    .join(" / ");
  const connectionsSubtitle = !state.masterEnabled
    ? "Off"
    : enabledMethodShort || "None on";
  const settingsSubtitle = state.handlesSkipLength
    ? `Skip ${state.skipSeconds}s · Vol ${state.volumeStep}%`
    : `Vol ${state.volumeStep}%`;
  const sendSubtitle = send.busy
    ? `Sending ${send.progressPercent ?? 0}%`
    : !(state.masterEnabled && (kc.active || adb.active))
    ? "Needs KDE/ADB"
    : `${videos.length} video${videos.length === 1 ? "" : "s"}`;
  const logSubtitle =
    state.logs.length === 0
      ? "Empty"
      : `${state.logs.length} event${state.logs.length === 1 ? "" : "s"}`;
  const goHome = () => setView("home");

  if (view === "connections") {
    return (
      <PanelSection title="Connections">
        <BackButtonRow onBack={goHome} />

        <PanelSectionRow>
          <Field
            label="In use"
            description={
              state.masterEnabled
                ? buttonStatus === "unavailable"
                  ? `${state.phoneStatus} · Back buttons unavailable`
                  : state.phoneStatus
                : "Controller is off"
            }
          >
            <span style={{ fontSize: "12px", fontWeight: 600 }}>{activeBadge}</span>
          </Field>
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Phone audio"
            description={
              !state.masterEnabled
                ? "Turn on Enabled to control phone audio"
                : connectingBt
                ? bt.deviceConnected
                  ? "Disconnecting..."
                  : "Connecting..."
                : !bt.hasPairedPhone
                ? "No paired phone found"
                : bt.deviceConnected
                ? "Connected · Audio plays through the Deck"
                : "Disconnected · Turn on to route audio to Deck"
            }
            disabled={!state.masterEnabled || connectingBt || !bt.hasPairedPhone}
            checked={Boolean(state.masterEnabled && bt.deviceConnected)}
            onChange={handleBtAudioToggle}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Use Bluetooth"
            description={
              bt.enabled
                ? state.masterEnabled
                  ? bt.status
                  : "Saved on · Controller is off (Deck pairing unchanged)"
                : "Off · Doesn't change Phone audio or pairing."
            }
            checked={bt.enabled}
            onChange={handleToggleTransport("bluetooth")}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Use KDE Connect"
            description={
              kc.enabled
                ? state.masterEnabled
                  ? `${kc.status}${kc.sessionLabel ? ` · ${kc.sessionLabel}` : ""}`
                  : "Saved on · Controller is off"
                : "Off"
            }
            checked={kc.enabled}
            onChange={handleToggleTransport("kdeconnect")}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Use ADB"
            description={
              adb.enabled
                ? state.masterEnabled
                  ? adb.isFileManager && adb.foregroundApp
                    ? `${adb.status} · File manager`
                    : adb.status
                  : "Saved on · Controller is off"
                : "Off"
            }
            checked={adb.enabled}
            onChange={handleToggleTransport("adb")}
          />
        </PanelSectionRow>

        {state.masterEnabled && (kc.active || adb.active) && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={reconnecting}
              onClick={() => void handleReconnect()}
            >
              {reconnecting
                ? "Reconnecting..."
                : `Reconnect (${[kc.enabled ? "KDE" : null, adb.enabled ? "ADB" : null]
                    .filter(Boolean)
                    .join(" / ")})`}
            </ButtonItem>
          </PanelSectionRow>
        )}
      </PanelSection>
    );
  }

  if (view === "keybinds") {
    return (
      <PanelSection title="Keybinds">
        <BackButtonRow onBack={goHome} />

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
      </PanelSection>
    );
  }

  if (view === "settings") {
    return (
      <PanelSection title="Settings">
        <BackButtonRow onBack={goHome} />

        {state.handlesSkipLength ? (
          <PanelSectionRow>
            <DropdownItem
              label="Skip length"
              rgOptions={SKIP_OPTIONS}
              selectedOption={state.skipSeconds}
              onChange={handleSkipChange}
            />
          </PanelSectionRow>
        ) : (
          <PanelSectionRow>
            <div style={{ fontSize: "11px", opacity: 0.72, lineHeight: 1.35 }}>
              Skip length applies when KDE Connect is handling skips. Bluetooth and ADB use the phone app's own step size.
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <DropdownItem
            label="Volume step"
            rgOptions={VOLUME_STEP_OPTIONS}
            selectedOption={state.volumeStep}
            onChange={handleVolumeStepChange}
          />
        </PanelSectionRow>
      </PanelSection>
    );
  }

  if (view === "send") {
    return (
      <SendToPhoneWindow
        kdeEnabled={Boolean(state.masterEnabled && kc.active)}
        adbEnabled={Boolean(state.masterEnabled && adb.active)}
        send={send}
        videos={videos}
        folderInput={folderInput}
        setFolderInput={setFolderInput}
        onApplyFolder={() => void applyFolder()}
        onRefreshVideos={() => void refreshVideos()}
        onTogglePlayAfter={(checked) => void handleTogglePlayAfter(checked)}
        onOpenLink={() => void handleOpenLink()}
        onSend={(path) => void handleSendVideo(path)}
        onCancel={() => void handleCancelSend()}
        onBack={goHome}
      />
    );
  }

  if (view === "library") {
    return (
      <PhoneLibraryWindow
        adbEnabled={Boolean(state.masterEnabled && adb.active)}
        onPlaying={goHome}
        onBack={goHome}
      />
    );
  }

  if (view === "log") {
    return (
      <PanelSection title="Event log">
        <BackButtonRow onBack={goHome} />

        <PanelSectionRow>
          <div
            style={{
              width: "100%",
              maxHeight: "340px",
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

  return (
    <>
      <PanelSection title="Phone Media Controller">
        <PanelSectionRow>
          <ToggleField
            label="Enabled"
            description={
              state.masterEnabled
                ? state.enabled
                  ? buttonStatus === "unavailable"
                    ? `${activeBadge} · Back buttons unavailable`
                    : state.phoneStatus
                  : "Turn on a method in Connections"
                : bindingSummary(state.bindings)
            }
            checked={state.masterEnabled}
            onChange={handleMasterToggle}
          />
        </PanelSectionRow>

        {state.enabled && (state.title || state.artist) && (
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

        {state.skipUnsupportedMessage && (
          <PanelSectionRow>
            <div style={{ fontSize: "11px", color: "#ffd166", lineHeight: 1.35 }}>
              {state.skipUnsupportedMessage}
            </div>
          </PanelSectionRow>
        )}

        {state.seekBarMode === "draggable" && state.durationSeconds > 0 && (
          <PanelSectionRow>
            <SliderField
              label={timeLabel}
              value={Math.min(state.durationSeconds, Math.max(0, displayPos))}
              min={0}
              max={state.durationSeconds}
              step={1}
              showValue={false}
              onChange={handleSeekSlider}
            />
          </PanelSectionRow>
        )}

        {state.seekBarMode === "approx" && state.durationSeconds > 0 && (
          <PanelSectionRow>
            <SliderField
              label={
                seekingApprox
                  ? state.btApproxStepSeconds !== null
                    ? `${timeLabel} (~${
                        Number.isInteger(state.btApproxStepSeconds)
                          ? state.btApproxStepSeconds
                          : state.btApproxStepSeconds.toFixed(1)
                      }s/step)`
                    : `${timeLabel} (approx)`
                  : timeLabel
              }
              value={Math.min(state.durationSeconds, Math.max(0, displayPos))}
              min={0}
              max={state.durationSeconds}
              step={5}
              showValue={false}
              onChange={handleSeekSlider}
            />
          </PanelSectionRow>
        )}

        {state.seekBarMode === "readonly" && state.durationSeconds > 0 && (
          <PanelSectionRow>
            <CompactProgressBar
              label={timeLabel}
              rightText={state.seekBarOwner === "bluetooth" ? "Read-only (BT)" : "Read-only"}
              percent={readOnlyPct}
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
              disabled={!prevCap.supported}
              onClick={() => void handleMediaAction("prevTrack")}
            >
              <FaStepBackward />
            </DialogButton>
            <DialogButton
              style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
              disabled={!backCap.supported}
              onClick={() => void handleMediaAction("back")}
            >
              <FaBackward />
            </DialogButton>
            <DialogButton
              style={{ flex: 1.2, minWidth: "40px", padding: "6px 0" }}
              disabled={!playCap.supported}
              onClick={() => void handleMediaAction("playPause")}
            >
              {isPlaying ? <FaPause /> : <FaPlay />}
            </DialogButton>
            <DialogButton
              style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
              disabled={!fwdCap.supported}
              onClick={() => void handleMediaAction("forward")}
            >
              <FaForward />
            </DialogButton>
            <DialogButton
              style={{ flex: 1, minWidth: "36px", padding: "6px 0" }}
              disabled={!nextCap.supported}
              onClick={() => void handleMediaAction("nextTrack")}
            >
              <FaStepForward />
            </DialogButton>
          </div>
        </PanelSectionRow>

        {disabledNotes.length > 0 && (
          <PanelSectionRow>
            <div style={{ fontSize: "11px", opacity: 0.72, lineHeight: 1.35 }}>
              {disabledNotes.join(" · ")}
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <Field label={volumeLabel} description={volumeDisabledReason || undefined}>
            <div style={{ display: "flex", gap: "6px" }}>
              <DialogButton
                style={{ minWidth: "40px", padding: "4px 8px" }}
                disabled={!volDownCap.supported}
                onClick={() => void adjustVolume(-1).then(setState)}
              >
                <FaVolumeDown />
              </DialogButton>
              <DialogButton
                style={{ minWidth: "40px", padding: "4px 8px" }}
                disabled={!muteCap.supported}
                onClick={() => void toggleMute().then(setState)}
              >
                <FaVolumeMute />
              </DialogButton>
              <DialogButton
                style={{ minWidth: "40px", padding: "4px 8px" }}
                disabled={!volUpCap.supported}
                onClick={() => void adjustVolume(1).then(setState)}
              >
                <FaVolumeUp />
              </DialogButton>
            </div>
          </Field>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Menu">
        <NavButtonRow
          icon={<FaPlug />}
          title="Connections"
          subtitle={connectionsSubtitle}
          onClick={() => setView("connections")}
        />
        <NavButtonRow
          icon={<FaPaperPlane />}
          title="Send to phone"
          subtitle={sendSubtitle}
          onClick={() => setView("send")}
        />
        <NavButtonRow
          icon={<FaPhotoVideo />}
          title="Play from phone"
          subtitle={state.masterEnabled && adb.active ? "Videos" : "Needs ADB"}
          onClick={() => setView("library")}
        />
        <NavButtonRow
          icon={<FaGamepad />}
          title="Keybinds"
          subtitle={bindingSummary(state.bindings)}
          onClick={() => setView("keybinds")}
        />
        <NavButtonRow
          icon={<FaSlidersH />}
          title="Settings"
          subtitle={settingsSubtitle}
          onClick={() => setView("settings")}
        />
        <NavButtonRow
          icon={<FaListAlt />}
          title="Log"
          subtitle={logSubtitle}
          onClick={() => setView("log")}
        />
      </PanelSection>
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
