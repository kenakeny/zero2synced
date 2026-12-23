import { memo, useState } from "react";
import { renderMarkdown } from "../lib/markdown.js";
import FlowRail from "./FlowRail.jsx";

function Message({ msg }) {
  const isUser = msg.role === "user";
  const [copied, setCopied] = useState(false);

  async function copyText() {
    try {
      await navigator.clipboard.writeText(msg.text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      /* ignore clipboard denial */
    }
  }

  return (
    <div className={"msg " + (isUser ? "user" : "agent")}>
      <div className="msg-role">
        {!isUser && <img src="/logo.jpg" alt="" width="24" height="24" />}
        {isUser ? "You" : "Zero-to-Synced"}
        {msg.timestamp && <time title={new Date(msg.timestamp * 1000).toLocaleString()}>
          {new Date(msg.timestamp * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}
        </time>}
        {!isUser && !msg.streaming && !msg.error && msg.text && (
          <button className="copy-btn" onClick={copyText} aria-label="Copy reply">
            {copied ? "Copied" : "Copy"}
          </button>
        )}
      </div>

      {/* live tool activity shows above the text while the turn is streaming */}
      {!isUser && msg.streaming && msg.tool && <FlowRail tool={msg.tool} />}

      {msg.text ? (
        <div className={"bubble" + (msg.error ? " error" : "")}>
          {isUser ? (
            <span style={{ whiteSpace: "pre-wrap" }}>{msg.text}</span>
          ) : (
            <div
              className="md"
              dangerouslySetInnerHTML={{ __html: renderMarkdown(msg.text) }}
            />
          )}
        </div>
      ) : (
        !isUser &&
        msg.streaming &&
        !msg.tool && (
          <div className="bubble">
            <span className="typing" role="status" aria-label="Waiting for reply">
              <i /><i /><i />
            </span>
          </div>
        )
      )}
    </div>
  );
}

export default memo(Message);
