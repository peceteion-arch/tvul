"""Fragmente JavaScript injectate în pagină de engine."""

JS_READ_CHANNELS = """
elements => elements.map(input => {
    const row = input.closest("tr");
    let name = "";

    if (row) {
        for (const cell of row.querySelectorAll("td, th")) {
            const text = (cell.innerText || "").trim();
            if (text && !text.toUpperCase().includes("EMBED")) {
                name = text;
                break;
            }
        }
    }

    return { name: name, url: (input.value || "").trim() };
})
"""

JS_OPEN_IFRAME = """
([id, url]) => {
    let frame = document.getElementById(id);

    if (!frame) {
        frame = document.createElement("iframe");
        frame.id = id;

        Object.assign(frame.style, {
            position: "fixed",
            inset: "0",
            width: "100%",
            height: "100%",
            border: "0",
            background: "#000",
            zIndex: "2147483647"
        });

        frame.allow =
            "autoplay; fullscreen; encrypted-media; picture-in-picture";
        frame.allowFullscreen = true;
        document.body.appendChild(frame);
    }

    // Fără sandbox și fără modificarea referrer-ului.
    frame.src = url;
}
"""

JS_RELOAD_IFRAME = """
id => {
    const frame = document.getElementById(id);
    if (!frame) return false;
    const src = frame.src;
    frame.src = "about:blank";
    setTimeout(() => { frame.src = src; }, 100);
    return true;
}
"""

JS_REMOVE_IFRAME = """
id => {
    const frame = document.getElementById(id);
    if (!frame) return false;
    frame.remove();
    return true;
}
"""

JS_VIDEO_STATE = """
() => {
    // Căutăm și în shadow DOM-uri deschise (unele playere își ascund <video>).
    const found = [];
    const visit = root => {
        root.querySelectorAll("video").forEach(v => found.push(v));
        root.querySelectorAll("*").forEach(el => {
            if (el.shadowRoot) visit(el.shadowRoot);
        });
    };
    visit(document);

    return found.map(video => ({
        paused: video.paused,
        ended: video.ended,
        readyState: video.readyState,
        networkState: video.networkState,
        width: video.videoWidth,
        height: video.videoHeight,
        currentTime: video.currentTime,
        errorCode: video.error ? video.error.code : null,
        src: video.currentSrc || video.src || ""
    }));
}
"""

JS_CENSUS = """
() => {
    const count = selector => document.querySelectorAll(selector).length;
    let shadowHosts = 0;
    document.querySelectorAll("*").forEach(el => { if (el.shadowRoot) shadowHosts++; });

    return {
        video: count("video"),
        audio: count("audio"),
        canvas: count("canvas"),
        iframe: count("iframe"),
        objectEmbed: count("object, embed"),
        shadowHosts: shadowHosts
    };
}
"""

JS_FORCE_PLAY = """
async () => {
    const video = document.querySelector("video");
    if (!video) return "no-video";

    try { await video.play(); return "playing"; } catch (e) {}

    // Politica de autoplay permite de obicei redarea fără sunet.
    video.muted = true;
    try { await video.play(); return "muted"; } catch (e) { return "blocked"; }
}
"""

JS_INSPECT_TVTUN = """
() => {
    const h1 = document.querySelector("h1.pagetitle, h1");
    const rawTitle = h1 ? h1.innerText.trim() : document.title.trim();
    const channelName = rawTitle.replace(/\\s*Online\\s+Live\\s*/i, "").trim() || rawTitle;

    let nowTitle = "";
    let nowTime = "";
    const onRow = document.querySelector(".epg-row.on");
    if (onRow) {
        const tEl = onRow.querySelector("time");
        const sEl = onRow.querySelector("span");
        nowTime = tEl ? tEl.innerText.trim() : "";
        nowTitle = sEl ? sEl.innerText.replace(/\\s+/g, " ").trim() : "";
    }
    if (!nowTitle) {
        const liveH3 = document.querySelector(".oncard.is-live h3");
        if (liveH3) nowTitle = liveH3.innerText.replace(/\\s+/g, " ").trim();
    }

    const restartBtns = Array.from(
        document.querySelectorAll(".restart-strip .rs-item[data-program-id], .epg-restart[data-program-id]")
    );
    const seenIds = new Set();
    const vod = [];

    for (const btn of restartBtns) {
        const id = (
            btn.getAttribute("data-program-id") ||
            btn.getAttribute("data-prog-id") ||
            ""
        ).trim();
        if (!id || seenIds.has(id)) continue;

        let timeStr = "";
        let title = "";

        if (btn.classList.contains("rs-item")) {
            const tEl = btn.querySelector("time");
            const sEl = btn.querySelector("span");
            timeStr = tEl ? tEl.innerText.trim() : "";
            title = sEl ? sEl.innerText.replace(/\\s+/g, " ").trim() : "";
        } else {
            const row = btn.closest(".epg-row");
            if (row) {
                const tEl = row.querySelector("time");
                const sEl = row.querySelector("span");
                timeStr = tEl ? tEl.innerText.trim() : "";
                title = sEl ? sEl.innerText.replace(/\\s+/g, " ").trim() : "";
            }
            if (!title) {
                const aria = btn.getAttribute("aria-label") || "";
                title = aria.replace(/^Pornește\\s+/i, "").replace(/\\s+de la început$/i, "").trim();
            }
        }

        if (title) {
            seenIds.add(id);
            vod.push({ id, timeStr, title });
        }
    }

    return { channelName, nowTitle, nowTime, vod };
}
"""

