import { PlusIcon, TrashIcon } from "./Icons.jsx";

export default function Sidebar({ busy, onClose, sessions, activeId, onSelect, onDelete, onNew, user, onLogout, onDisconnectFivetran }) {
  return (
    <aside className="sidebar">
      <div className="brand">
        <img src="/logo.jpg" alt="Zero-to-Synced" className="brand-logo" />
        <div className="brand-name">
          Zero-to-Synced
          <small>pipeline agent</small>
        </div>
        <button className="mobile-nav" onClick={onClose}>Back</button>
      </div>

      <button disabled={busy} className="new-chat" onClick={onNew}>
        <PlusIcon /> New chat
      </button>

      <div className="rail-label">Chats</div>
      <div className="session-list">
        {sessions.length === 0 ? (
          <div className="sidebar-empty">No chats yet.</div>
        ) : (
          sessions.map((s) => (
            <div
              key={s.session_id}
              className={"session-row" + (s.session_id === activeId ? " active" : "")}
            >
              <button
                disabled={busy}
                aria-current={s.session_id === activeId ? "page" : undefined}
                className={"session-item" + (s.session_id === activeId ? " active" : "")}
                onClick={() => onSelect(s.session_id)}
                title={s.title}
              >
                <span className="session-title">{s.title || "New chat"}</span>
                <span className="ago">{timeAgo(s.last_active)}</span>
              </button>
              {onDelete && (
                <button
                  disabled={busy}
                  className="session-del"
                  onClick={() => onDelete(s.session_id)}
                  title="Delete chat"
                  aria-label={`Delete ${s.title || "New chat"}`}
                >
                  <TrashIcon />
                </button>
              )}
            </div>
          ))
        )}
      </div>

      {onDisconnectFivetran && (
        <div className="ft-status">
          <span className="ft-dot" />
          <span className="ft-label">Fivetran connected</span>
          <button disabled={busy} className="ft-disconnect" onClick={onDisconnectFivetran}>
            Disconnect
          </button>
        </div>
      )}

      {user && (
        <div className="account">
          <div className="account-id">
            <span className="avatar">{user.email[0].toUpperCase()}</span>
            <span className="account-email" title={user.email}>
              {user.email}
            </span>
          </div>
          <button className="logout" onClick={onLogout} title="Sign out">
            Sign out
          </button>
        </div>
      )}
    </aside>
  );
}

function timeAgo(iso) {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const s = Math.max(0, (Date.now() - then) / 1000);
  if (s < 60) return "Now";
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}
