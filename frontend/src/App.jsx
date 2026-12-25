import { useEffect, useRef, useState, useCallback } from "react";
import { api, auth, fivetran, token, setUnauthorizedHandler, sendMessage, uploadFile } from "./api.js";
import Sidebar from "./components/Sidebar.jsx";
import Message from "./components/Message.jsx";
import Composer from "./components/Composer.jsx";
import FileStrip from "./components/FileStrip.jsx";
import AuthScreen from "./components/AuthScreen.jsx";
import ConnectFivetran from "./components/ConnectFivetran.jsx";

const uid = () =>
  (crypto.randomUUID && crypto.randomUUID()) || Math.random().toString(36).slice(2);

const SUGGESTIONS = [
  "Sync my Shopify orders into BigQuery",
  "Combine Stripe revenue with my Postgres users table",
  "What connectors do I already have set up?",
];

export default function App() {
  const [user, setUser] = useState(null);
  const [authChecking, setAuthChecking] = useState(true);
  const [unreachable, setUnreachable] = useState(false);
  const [ftConnected, setFtConnected] = useState(null); // null=unknown
  const [sessions, setSessions] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [files, setFiles] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [banner, setBanner] = useState(null);

  const [loading, setLoading] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const view = useRef(0);
  const follow = useRef(true);
  const abortRef = useRef(null);
  const streamRef = useRef(null);

  const loadSessions = useCallback(async () => {
    try {
      const account = token.get();
      const list = await api.listSessions();
      if (account === token.get()) setSessions(list);
    } catch (e) {
      setBanner("Couldn't reach the backend. Is the API running on :8000?");
    }
  }, []);

  // Validate any stored token. Only a 401 means it's bad, and that logs out by
  // itself; on any other failure keep the token and offer a retry.
  async function checkLogin() {
    setUnreachable(false);
    setAuthChecking(true);
    try {
      if (token.get()) setUser(await auth.me());
    } catch (e) {
      if (e.status !== 401) setUnreachable(true);
    } finally {
      setAuthChecking(false);
    }
  }

  useEffect(() => {
    setUnauthorizedHandler(logout);
    checkLogin();
  }, []);

  // Once authenticated: check Fivetran connection and load sessions.
  useEffect(() => {
    if (!user) return;
    let stale = false;
    (async () => {
      try {
        const { connected } = await fivetran.status();
        if (!stale) setFtConnected(connected);
      } catch (e) {
        if (!stale && e.status !== 401) setUnreachable(true);
      }
    })();
    loadSessions();
    return () => { stale = true; };
  }, [user, loadSessions]);

  // On the window: opening the drawer hides the button that had focus, so key
  // presses no longer pass through the app's own elements.
  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e) => { if (e.key === "Escape") setMenuOpen(false); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [menuOpen]);

  function logout() {
    abortRef.current?.abort();
    abortRef.current = null;
    token.clear();
    newChat();
    setBusy(false);
    setUnreachable(false);
    setUser(null);
    setFtConnected(null);
    setSessions([]);
  }

  function stopTurn() {
    abortRef.current?.abort();
  }

  async function disconnectFivetran() {
    try {
      await fivetran.disconnect();
    } catch (e) {
      setBanner(`Couldn't disconnect Fivetran: ${e.message}`);
      return;
    }
    setFtConnected(false);
    newChat();
  }

  // auto-scroll to the newest message
  useEffect(() => {
    const el = streamRef.current;
    if (el && follow.current) el.scrollTop = el.scrollHeight;
  }, [messages]);

  async function selectSession(sid) {
    setMenuOpen(false);
    if (sid === activeId && !banner) return;
    newChat();
    const request = view.current;
    setActiveId(sid);
    setLoading(true);
    try {
      const [hist, fileList] = await Promise.all([
        api.history(sid),
        api.listFiles(sid),
      ]);
      if (request !== view.current) return;
      setMessages(hist.map((m) => ({ ...m, id: uid() })));
      setFiles(fileList);
      const firstUser = hist.find((m) => m.role === "user")?.text;
      if (firstUser) {
        const title = firstUser.replace(/\s+/g, " ").trim().slice(0, 48);
        if (title) {
          setSessions((list) =>
            list.map((s) =>
              s.session_id === sid && s.title === "New chat" ? { ...s, title } : s
            )
          );
        }
      }
    } catch (e) {
      if (request === view.current) {
        newChat();
        setBanner(`Couldn't load this session: ${e.message}`);
      }
    } finally {
      if (request === view.current) setLoading(false);
    }
  }

  function newChat() {
    view.current++;
    follow.current = true;
    setLoading(false);
    setMenuOpen(false);
    setActiveId(null);
    setMessages([]);
    setFiles([]);
    setInput("");
    setBanner(null);
  }

  async function deleteSession(sid) {
    if (busy) return;
    setBanner(null);
    try {
      await api.deleteSession(sid);
      setSessions((list) => list.filter((s) => s.session_id !== sid));
      if (sid === activeId) newChat();
    } catch (e) {
      setBanner(`Couldn't delete chat: ${e.message}`);
    }
  }

  async function ensureSession(firstMessage, request) {
    if (activeId) return activeId;
    const { session_id } = await api.createSession();
    if (request !== view.current) return;
    setActiveId(session_id);
    setSessions((s) => [
      {
        session_id,
        title: firstMessage?.replace(/\s+/g, " ").trim().slice(0, 48) || "New chat",
        created_at: new Date().toISOString(),
        last_active: new Date().toISOString(),
      },
      ...s,
    ]);
    return session_id;
  }

  function upsertFile(list, data) {
    const idx = list.findIndex((f) => f.file_id === data.file_id);
    const entry = {
      file_id: data.file_id,
      filename: data.filename,
      status: data.status,
      row_count: data.row_count,
      columns: data.columns,
    };
    if (idx === -1) return [entry, ...list];
    const copy = [...list];
    copy[idx] = entry;
    return copy;
  }

  // Shared streaming turn: creates an agent placeholder and applies SSE events.
  async function streamTurn(invoke, request) {
    const agentId = uid();
    setMessages((m) => [
      ...m,
      { id: agentId, role: "agent", timestamp: Date.now() / 1000, text: "", streaming: true, tool: null },
    ]);
    let finished = false;

    const patch = (fn) =>
      setMessages((m) => m.map((x) => (x.id === agentId ? fn(x) : x)));

    const onEvent = ({ event, data }) => {
      if (view.current !== request) return;
      if (event === "done" || event === "error") finished = true;
      if (event === "token") {
        patch((x) => ({ ...x, text: x.text + (data.text || "") }));
      } else if (event === "tool") {
        patch((x) => ({ ...x, tool: { name: data.name, status: data.status } }));
      } else if (event === "file") {
        setFiles((f) => upsertFile(f, data));
      } else if (event === "done") {
        patch((x) => ({
          ...x,
          text: data.text || x.text || "No reply received. Please try again.",
          error: !data.text && !x.text,
          streaming: false,
          tool: null,
        }));
      } else if (event === "error") {
        patch((x) => ({
          ...x,
          text: data.message || "Something went wrong.",
          error: true,
          streaming: false,
          tool: null,
        }));
      }
    };

    try {
      await invoke(onEvent);
      if (!finished) throw new Error("Reply interrupted. Please try again.");
    } catch (e) {
      if (view.current !== request) return;
      if (e?.name === "AbortError") {
        patch((x) => ({
          ...x,
          text: x.text || "Stopped.",
          streaming: false,
          tool: null,
        }));
        return;
      }
      patch((x) => ({
        ...x,
        text: [x.text, e.message].filter(Boolean).join("\n\n"),
        error: true,
        streaming: false,
        tool: null,
      }));
    }
  }

  async function sendTurn(text, file) {
    const trimmed = text.trim();
    if (!trimmed || busy || loading) return;
    const request = view.current;
    const controller = new AbortController();
    abortRef.current = controller;
    setBusy(true);
    setBanner(null);
    follow.current = true;
    try {
      const sid = await ensureSession(trimmed, request);
      if (request !== view.current) return;
      setMessages((m) => [...m, { id: uid(), role: "user", text: trimmed, timestamp: Date.now() / 1000 }]);
      if (!file) setInput("");
      await streamTurn((onEvent) => file
        ? uploadFile(sid, file, { onEvent, signal: controller.signal })
        : sendMessage(sid, trimmed, { onEvent, signal: controller.signal }), request);
      if (file && request === view.current) {
        const list = await api.listFiles(sid);
        if (request === view.current) setFiles(list);
      }
    } catch (e) {
      if (request === view.current && e?.name !== "AbortError") setBanner(e.message);
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (request === view.current) {
        setBusy(false);
        loadSessions();
      }
    }
  }

  const activeSession = sessions.find((s) => s.session_id === activeId);
  const firstUserMsg = messages.find((m) => m.role === "user")?.text;
  const headerTitle =
    (firstUserMsg && firstUserMsg.slice(0, 60)) ||
    activeSession?.title ||
    "New chat";
  const showEmpty = !loading && !busy && messages.length === 0;

  if (authChecking) {
    return (
      <div className="boot">
        <div className="brand-mark" />
      </div>
    );
  }

  if (unreachable) {
    return (
      <div className="auth">
        <div className="auth-card" role="alert">
          <h1 className="auth-title">Can't reach the server</h1>
          <p className="auth-sub">You're still signed in. Check your connection and try again.</p>
          <div className="auth-form">
            <button className="auth-submit" onClick={checkLogin}>Try again</button>
          </div>
          <div className="auth-switch">
            <button type="button" onClick={logout}>Sign out</button>
          </div>
        </div>
      </div>
    );
  }

  if (!user) {
    return <AuthScreen onAuthed={(u) => setUser(u)} />;
  }

  if (ftConnected === null) {
    return (
      <div className="boot">
        <div className="brand-mark" />
      </div>
    );
  }

  if (!ftConnected) {
    return (
      <ConnectFivetran
        userEmail={user.email}
        onConnected={() => setFtConnected(true)}
        onLogout={logout}
      />
    );
  }

  return (
    <div className={menuOpen ? "app menu-open" : "app"}>
      <Sidebar
        busy={busy}
        onClose={() => setMenuOpen(false)}
        sessions={sessions}
        activeId={activeId}
        onSelect={selectSession}
        onDelete={deleteSession}
        onNew={newChat}
        user={user}
        onLogout={logout}
        onDisconnectFivetran={disconnectFivetran}
      />

      <main className="workspace">
        <header className="ws-header">
          <button className="mobile-nav" onClick={() => setMenuOpen(true)}>Chats</button>
          <span className="ws-title">{headerTitle}</span>
          {busy && <span className="status-dot" role="status"><i /> Working</span>}
        </header>

        <FileStrip files={files} />

        {banner && <div className="banner">{banner}</div>}

        {showEmpty ? (
          <div className="empty">
            <h1>Turn plain English into a live data pipeline.</h1>
            <p>
              Tell me what data you want to bring together. I'll find the right
              Fivetran connectors, show you the plan, and only set things up once
              you say go.
            </p>
            <div className="suggest">
              {SUGGESTIONS.map((s) => (
                <button key={s} onClick={() => sendTurn(s)}>
                  {s}
                </button>
              ))}
            </div>
          </div>
        ) : (
          <div className="stream" ref={streamRef} onScroll={({ currentTarget: el }) => {
            follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
          }}>
            {loading && <p className="loading" role="status">Loading chat…</p>}
            <div className="stream-inner">
              {messages.map((m) => (
                <Message key={m.id} msg={m} />
              ))}
            </div>
          </div>
        )}

        <Composer
          value={input}
          onChange={setInput}
          onSend={() => sendTurn(input)}
          onStop={stopTurn}
          onUpload={(file) => sendTurn(`Uploaded ${file.name}`, file)}
          busy={busy || loading}
          streaming={busy}
        />
      </main>
    </div>
  );
}
