let sessionId = null;
let lastMessageCount = 0;
// Minimum server-side message count required before the input is safe to
// re-enable. Raised by sendMessage() and checked in pollState() so a poll
// catching stale state (processing=false before the workflow picks up the
// signal) cannot unlock the input before the assistant reply has arrived.
let expectedMessageCount = 0;
// Set once the session was closed before its story was finished (e.g. by
// its server-side execution timeout). It can never be resumed, so polling
// stops and the input stays disabled for good.
let expired = false;

const chatMessages = document.getElementById("chat-messages");
const chatInput = document.getElementById("chat-input");
const sendBtn = document.getElementById("send-btn");

async function initSession() {
    // Check if URL matches /stories/<id>
    const match = window.location.pathname.match(/^\/stories\/(.+)/);
    if (match) {
        sessionId = `story-${match[1]}`;
        // Only an unknown session starts over. Any other failure (backend
        // briefly down) resumes the story: polling retries until it is back.
        const res = await fetch(`/api/sessions/${sessionId}/state`).catch(() => null);
        if (res?.status !== 404) {
            pollState();
            return;
        }
    }

    // Create a new session and redirect
    const res = await fetch("/api/sessions", { method: "POST" });
    const data = await res.json();
    sessionId = data.session_id;
    const shortId = sessionId.replace(/^story-/, "");
    window.history.replaceState(null, "", `/stories/${shortId}`);
    pollState();
}

// Polls once per second, scheduling the next poll only after the previous
// one settled, so a slow or unavailable backend never piles up requests.
async function pollState() {
    let done = false;
    try {
        const res = await fetch(`/api/sessions/${sessionId}/state`);
        if (!res.ok) return; // transient outage — retry on the next tick
        const state = await res.json();
        renderChat(state.messages);
        renderStory(state.story);
        updateTypingIndicator(state.processing);

        if (state.expired && !state.finished) {
            showExpired();
        } else if (state.finished) {
            document.getElementById("chat-panel").classList.add("finished");
            document.getElementById("story-panel").classList.remove("story-pending");

            // Keep polling until the illustration is ready, then stop.
            done = !state.story.illustration_loading;
        } else if (!expired && !state.processing && state.messages.length >= expectedMessageCount) {
            setInputEnabled(true);
        }
    } catch (e) {
        console.error("Polling error:", e);
    } finally {
        if (!done && !expired) setTimeout(pollState, 1000);
    }
}

// Freezes the chat on a session that can no longer receive messages and
// offers to start a new story instead.
function showExpired() {
    expired = true;
    setInputEnabled(false);
    chatInput.placeholder = "This session has expired";
    updateTypingIndicator(false);
    document.getElementById("chat-panel").classList.add("expired");
}

function renderChat(messages) {
    // The server count only grows; a lower count means a just-sent message
    // not yet recorded by the workflow, already rendered optimistically.
    if (messages.length <= lastMessageCount) return;
    lastMessageCount = messages.length;

    chatMessages.innerHTML = "";
    for (const msg of messages) {
        const div = document.createElement("div");
        div.className = `chat-msg ${msg.role}`;
        if (msg.role === "assistant") {
            div.innerHTML = DOMPurify.sanitize(marked.parse(msg.content));
        } else {
            div.textContent = msg.content;
        }
        chatMessages.appendChild(div);
    }
    chatMessages.scrollTop = chatMessages.scrollHeight;
}

function renderStory(story) {
    const placeholder = document.getElementById("story-placeholder");
    const content = document.getElementById("story-content");
    const titleEl = document.getElementById("story-title");
    const illustrationEl = document.getElementById("story-illustration");
    const textEl = document.getElementById("story-text");

    if (!story.title && !story.text && !story.illustration_url && !story.illustration_loading && !story.illustration_failed) {
        placeholder.style.display = "flex";
        content.style.display = "none";
        return;
    }

    placeholder.style.display = "none";
    content.style.display = "block";

    if (story.title && titleEl.textContent !== story.title) {
        titleEl.textContent = story.title;
        titleEl.classList.remove("story-hidden");
        titleEl.classList.add("story-reveal");
        document.title = story.title + " - Bedtime Story Agent";
    }

    const loaderEl = document.getElementById("illust-loader");
    const errorEl = document.getElementById("illust-error");
    const placeholderEl = document.getElementById("illust-placeholder");
    const illustrationWrapper = illustrationEl.parentElement;
    const existingImg = illustrationEl.querySelector("img");

    function revealIllustration(showPlaceholder, showLoader, showError) {
        placeholderEl.style.display = showPlaceholder ? "" : "none";
        loaderEl.style.display = showLoader ? "" : "none";
        errorEl.style.display = showError ? "" : "none";
        illustrationWrapper.classList.remove("story-hidden");
        illustrationWrapper.classList.add("story-reveal");
    }

    if (story.illustration_loading) {
        if (existingImg) existingImg.remove();
        revealIllustration(false, true, false);
    } else if (story.illustration_failed) {
        if (existingImg) existingImg.remove();
        revealIllustration(false, false, true);
    } else if (!existingImg && story.illustration_url) {
        const img = document.createElement("img");
        img.src = story.illustration_url;
        img.alt = "Story illustration";
        img.className = "w-full rounded-xl";
        illustrationEl.appendChild(img);
        revealIllustration(false, false, false);
    } else if (!existingImg && story.title) {
        revealIllustration(true, false, false);
    }

    if (story.text) {
        const parsed = DOMPurify.sanitize(marked.parse(story.text));
        if (textEl.innerHTML !== parsed) {
            textEl.innerHTML = parsed;
            textEl.classList.remove("story-hidden");
            textEl.classList.add("story-reveal");
        }
    }
}

function updateTypingIndicator(processing) {
    const existing = document.querySelector(".chat-msg.typing");
    if (processing && !existing) {
        const div = document.createElement("div");
        div.className = "chat-msg typing";
        div.innerHTML = 'Thinking<span class="dots"><span></span><span></span><span></span></span>';
        chatMessages.appendChild(div);
        chatMessages.scrollTop = chatMessages.scrollHeight;
    } else if (!processing && existing) {
        existing.remove();
    }
}

function setInputEnabled(enabled) {
    chatInput.disabled = !enabled;
    sendBtn.disabled = !enabled;
    if (enabled) chatInput.focus();
}

async function sendMessage() {
    const message = chatInput.value.trim();
    if (!message || !sessionId) return;

    chatInput.value = "";
    // The send adds a user message and expects an assistant reply, so we
    // require the server to reach at least +2 messages before the input
    // is re-enabled.
    expectedMessageCount = lastMessageCount + 2;
    setInputEnabled(false);

    // Optimistically render the user message before the server round-trip.
    // Counting it in lastMessageCount keeps pollState() from re-rendering
    // until the server-side state moves past it.
    const div = document.createElement("div");
    div.className = "chat-msg user";
    div.textContent = message;
    chatMessages.appendChild(div);
    chatMessages.scrollTop = chatMessages.scrollHeight;
    lastMessageCount++;

    try {
        const res = await fetch(`/api/sessions/${sessionId}/messages`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ message }),
        });
        if (res.status === 410) {
            // The session expired since the last poll: the message was not
            // delivered and no retry can succeed.
            lastMessageCount--;
            div.remove();
            showExpired();
            return;
        }
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
    } catch (e) {
        console.error("Send failed:", e);
        // Roll back the optimistic state so the user can retry.
        lastMessageCount--;
        expectedMessageCount = lastMessageCount;
        div.remove();
        chatInput.value = message;
        // A poll may have found the session expired while this send was in
        // flight: the input must then stay disabled.
        if (!expired) setInputEnabled(true);
    }
}

chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !chatInput.disabled) {
        sendMessage();
    }
});

// Keep input bar visible above the virtual keyboard on mobile
chatInput.addEventListener("focus", () => {
    setTimeout(() => {
        document.getElementById("chat-input-bar").scrollIntoView({ block: "end", behavior: "smooth" });
    }, 300);
});

// Start or resume session on load
initSession();
