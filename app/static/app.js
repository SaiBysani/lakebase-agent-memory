// Fresh session on every page load: no chat history is stored or sent to the server.
const chat = document.getElementById("chat");
const form = document.getElementById("composer");
const input = document.getElementById("input");
const send = document.getElementById("send");
const statusEl = document.getElementById("status");
const statusText = document.getElementById("status-text");

function add(role, text, extraClass) {
  document.getElementById("empty")?.remove();
  const wrap = document.createElement("div");
  wrap.className = `msg ${role} ${extraClass || ""}`;
  const b = document.createElement("div");
  b.className = "bubble";
  b.textContent = text;
  wrap.appendChild(b);
  chat.appendChild(wrap);
  chat.scrollTop = chat.scrollHeight;
  return wrap;
}

function tag(wrap, text, cls) {
  const t = document.createElement("div");
  t.className = `tag ${cls || ""}`;
  t.textContent = text;
  wrap.appendChild(t);
}

async function health() {
  try {
    const r = await fetch("/api/health");
    const h = await r.json();
    document.getElementById("model").textContent = h.model;
    document.getElementById("table").textContent = h.table;
    document.getElementById("started").textContent = new Date(h.process_started).toLocaleTimeString();
    if (h.lakebase === "connected") {
      statusEl.className = "pill ok"; statusText.textContent = "Connected to Lakebase";
    } else {
      statusEl.className = "pill err"; statusText.textContent = "Lakebase unavailable";
    }
  } catch {
    statusEl.className = "pill err"; statusText.textContent = "App unreachable";
  }
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const message = input.value.trim();
  if (!message) return;
  input.value = "";
  send.disabled = true;
  add("user", message);
  const typing = add("bot", "Thinking...", "typing");
  try {
    const r = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message }),
    });
    const data = await r.json();
    typing.remove();
    if (!r.ok) throw new Error(data.detail || "Something went wrong");
    const w = add("bot", data.reply);
    if (data.saved) tag(w, "\u2713 Saved to Lakebase", "saved");
    else if (data.memories_read > 0)
      tag(w, `\u2197 Read ${data.memories_read} memor${data.memories_read === 1 ? "y" : "ies"} from Lakebase`);
  } catch (err) {
    typing.remove();
    add("bot", err.message, "error");
  } finally {
    send.disabled = false;
    input.focus();
  }
});

health();
input.focus();
