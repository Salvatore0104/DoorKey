const HR6107_TEXT = {
  title: "门禁来电",
  subtitle: "501 门口机",
  idle: "等待来电",
  ringing: "门口机正在呼叫",
  active: "通话中",
  backendOnline: "后端在线",
  backendOffline: "后端离线",
  answer: "接听",
  unlock: "开门",
  hangup: "挂断",
  media: "画面",
  talk: "对讲",
  talking: "对讲中",
  mute: "静音",
  unmute: "取消静音",
  connecting: "正在连接实时画面与声音…",
  mediaIdle: "画面未连接",
  mediaReady: "实时画面已连接",
  answered: "已接听，正在打开画面与声音",
  opened: "已开门",
  ended: "已挂断",
  micHttpBlocked: "当前为 HTTP 连接，浏览器限制麦克风（仍可正常查看画面与听清门口声音）",
};

class HaierHR6107Card extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.state = null;
    this.prevCallState = null;
    this.timer = null;
    this.toastTimer = null;
    this.audioCtx = null;
    this.gainNode = null;
    this.audioWs = null;
    this.nextPlayTime = 0;
    this.muted = false;
    this.mediaActive = false;
    this.micStream = null;
    this.micSource = null;
    this.micProcessor = null;
    this.micMuteGain = null;
    this.talking = false;
    this.ringTimer = null;
  }

  setConfig(config) {
    this.config = config || {};
    this.render();
  }

  set hass(hass) {
    this._hass = hass;
    if (!this.timer) {
      this.refresh();
      this.timer = window.setInterval(() => this.refresh(), 1000);
    }
  }

  disconnectedCallback() {
    if (this.timer) window.clearInterval(this.timer);
    if (this.toastTimer) window.clearTimeout(this.toastTimer);
    this.stopRingtone();
    this.stopMedia();
    this.timer = null;
  }

  getCardSize() {
    return 6;
  }

  async api(method, path, body) {
    return this._hass.callApi(method, path, body);
  }

  // Must be called synchronously inside a user gesture handler on iOS Safari / WKWebView.
  unlockAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;
    if (!this.audioCtx) {
      this.audioCtx = new AudioCtx();
      this.gainNode = this.audioCtx.createGain();
      this.gainNode.gain.value = this.muted ? 0 : 1;
      this.gainNode.connect(this.audioCtx.destination);
    }
    if (this.audioCtx.state === "suspended") {
      this.audioCtx.resume().catch(() => {});
    }
    return this.audioCtx;
  }

  playDoorbellChime() {
    const ctx = this.audioCtx;
    if (!ctx || ctx.state !== "running" || this.muted) return;
    const now = ctx.currentTime;
    const notes = [
      { freq: 880, start: 0, dur: 0.28 },
      { freq: 659.25, start: 0.28, dur: 0.45 },
    ];
    for (const n of notes) {
      const osc = ctx.createOscillator();
      const env = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(n.freq, now + n.start);
      env.gain.setValueAtTime(0.0001, now + n.start);
      env.gain.exponentialRampToValueAtTime(0.28, now + n.start + 0.02);
      env.gain.exponentialRampToValueAtTime(0.0001, now + n.start + n.dur);
      osc.connect(env);
      env.connect(this.gainNode || ctx.destination);
      osc.start(now + n.start);
      osc.stop(now + n.start + n.dur + 0.02);
    }
  }

  startRingtone() {
    if (this.ringTimer) return;
    this.playDoorbellChime();
    this.ringTimer = window.setInterval(() => this.playDoorbellChime(), 3000);
  }

  stopRingtone() {
    if (this.ringTimer) {
      window.clearInterval(this.ringTimer);
      this.ringTimer = null;
    }
  }

  async refresh() {
    if (!this._hass) return;
    try {
      this.state = await this.api("GET", "haier_hr6107/state");
      this.updateState();
    } catch (err) {
      this.toast(`状态读取失败：${this.errorText(err)}`, true);
    }
  }

  async answer() {
    // Unlock audio synchronously BEFORE any await (iOS requirement)
    this.unlockAudioContext();
    this.stopRingtone();
    await this.safeAction(async () => {
      this.toast("正在接听…");
      await this.api("POST", "haier_hr6107/call/answer", {});
      this.toast(HR6107_TEXT.answered);
      await this.connectMedia();
      await this.refresh();
    }, "接听失败");
  }

  async hangup() {
    this.stopRingtone();
    await this.safeAction(async () => {
      await this.api("POST", "haier_hr6107/call/hangup", {});
      this.stopMedia();
      await this.refresh();
      this.toast(HR6107_TEXT.ended);
    }, "挂断失败");
  }

  async unlock() {
    await this.safeAction(async () => {
      await this.api("POST", "haier_hr6107/unlock", {});
      await this.refresh();
      this.toast(HR6107_TEXT.opened);
    }, "开门失败");
  }

  async connectMedia() {
    this.unlockAudioContext();
    this.stopMedia();
    this.setMediaStatus(HR6107_TEXT.connecting);

    const urls = await this.api("GET", "haier_hr6107/media_urls");
    const img = this.shadowRoot.querySelector("#streamImg");
    const mediaBox = this.shadowRoot.querySelector(".media");
    const sep = urls.mjpeg_url.includes("?") ? "&" : "?";
    img.onload = () => {
      mediaBox?.classList.add("has-stream");
      this.setMediaStatus(HR6107_TEXT.mediaReady);
    };
    img.onerror = () => {
      if (this.mediaActive) {
        this.setMediaStatus("画面流断开，请点击「画面」重连");
      }
    };
    img.src = `${urls.mjpeg_url}${sep}_t=${Date.now()}`;
    this.mediaActive = true;

    const wsProto = location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${wsProto}//${location.host}${urls.audio_ws_url}`;
    const ws = new WebSocket(wsUrl);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => {
      if (this.audioWs === ws) {
        this.setMediaStatus("画面与声音已连接");
      }
    };
    ws.onmessage = (event) => {
      if (!(event.data instanceof ArrayBuffer)) return;
      this.playPcmChunk(event.data);
    };
    ws.onclose = () => {
      if (this.audioWs === ws && this.mediaActive) {
        this.setMediaStatus("音频通道已断开（画面仍在线）");
      }
    };
    ws.onerror = () => {
      if (this.audioWs === ws) {
        this.setMediaStatus("音频通道连接失败");
      }
    };
    this.audioWs = ws;
    this.nextPlayTime = 0;
    this.updateTalkButton();
  }

  playPcmChunk(buffer) {
    const ctx = this.audioCtx;
    if (!ctx || ctx.state !== "running" || this.muted) return;
    if (!buffer || buffer.byteLength < 2) return;
    const sampleCount = Math.floor(buffer.byteLength / 2);
    const view = new DataView(buffer);
    const audioBuffer = ctx.createBuffer(1, sampleCount, 8000);
    const channel = audioBuffer.getChannelData(0);
    for (let i = 0; i < sampleCount; i++) {
      channel[i] = view.getInt16(i * 2, true) / 32768;
    }
    const src = ctx.createBufferSource();
    src.buffer = audioBuffer;
    src.connect(this.gainNode || ctx.destination);
    const now = ctx.currentTime;
    if (this.nextPlayTime < now || this.nextPlayTime > now + 0.5) {
      this.nextPlayTime = now + 0.04;
    }
    src.start(this.nextPlayTime);
    this.nextPlayTime += audioBuffer.duration;
  }

  async toggleTalk() {
    this.unlockAudioContext();
    if (this.talking) {
      this.stopMic();
      this.toast("已关闭麦克风对讲");
      return;
    }
    if (!this.audioWs || this.audioWs.readyState !== WebSocket.OPEN) {
      await this.safeAction(() => this.connectMedia(), "连接媒体失败");
      if (!this.audioWs) return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      this.toast(HR6107_TEXT.micHttpBlocked, true);
      return;
    }
    try {
      const ctx = this.audioCtx;
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      const source = ctx.createMediaStreamSource(stream);
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      const silentGain = ctx.createGain();
      silentGain.gain.value = 0;
      const inRate = ctx.sampleRate;
      const targetRate = 8000;
      const ratio = inRate / targetRate;

      processor.onaudioprocess = (ev) => {
        if (!this.talking || !this.audioWs || this.audioWs.readyState !== WebSocket.OPEN) return;
        const input = ev.inputBuffer.getChannelData(0);
        const outLen = Math.floor(input.length / ratio);
        if (outLen <= 0) return;
        const out = new Int16Array(outLen);
        for (let i = 0; i < outLen; i++) {
          const start = Math.floor(i * ratio);
          const end = Math.min(input.length, Math.floor((i + 1) * ratio));
          let sum = 0;
          for (let j = start; j < end; j++) sum += input[j];
          const avg = end > start ? sum / (end - start) : 0;
          const clamped = Math.max(-1, Math.min(1, avg));
          out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
        }
        this.audioWs.send(out.buffer);
      };

      source.connect(processor);
      processor.connect(silentGain);
      silentGain.connect(ctx.destination);
      this.micStream = stream;
      this.micSource = source;
      this.micProcessor = processor;
      this.micMuteGain = silentGain;
      this.talking = true;
      this.updateTalkButton();
      this.toast("麦克风对讲已开启");
    } catch (err) {
      this.toast(`无法开启麦克风：${this.errorText(err)}`, true);
    }
  }

  stopMic() {
    this.talking = false;
    if (this.micProcessor) {
      try { this.micProcessor.disconnect(); } catch {}
      this.micProcessor = null;
    }
    if (this.micSource) {
      try { this.micSource.disconnect(); } catch {}
      this.micSource = null;
    }
    if (this.micMuteGain) {
      try { this.micMuteGain.disconnect(); } catch {}
      this.micMuteGain = null;
    }
    if (this.micStream) {
      for (const track of this.micStream.getTracks()) {
        try { track.stop(); } catch {}
      }
      this.micStream = null;
    }
    this.updateTalkButton();
  }

  stopMedia() {
    this.mediaActive = false;
    this.stopMic();
    if (this.audioWs) {
      const ws = this.audioWs;
      this.audioWs = null;
      try { ws.close(); } catch {}
    }
    const img = this.shadowRoot?.querySelector("#streamImg");
    if (img) {
      img.onload = null;
      img.onerror = null;
      img.removeAttribute("src");
    }
    this.shadowRoot?.querySelector(".media")?.classList.remove("has-stream");
    this.nextPlayTime = 0;
    this.setMediaStatus(HR6107_TEXT.mediaIdle);
  }

  toggleMute() {
    this.unlockAudioContext();
    this.muted = !this.muted;
    if (this.gainNode) {
      this.gainNode.gain.value = this.muted ? 0 : 1;
    }
    const label = this.shadowRoot?.querySelector("#muteLabel");
    if (label) label.textContent = this.muted ? HR6107_TEXT.unmute : HR6107_TEXT.mute;
  }

  updateTalkButton() {
    const btn = this.shadowRoot?.querySelector("#talkBtn");
    const label = this.shadowRoot?.querySelector("#talkLabel");
    if (btn) btn.classList.toggle("active", this.talking);
    if (label) label.textContent = this.talking ? HR6107_TEXT.talking : HR6107_TEXT.talk;
  }

  async safeAction(fn, label) {
    try {
      await fn();
    } catch (err) {
      this.toast(`${label}：${this.errorText(err)}`, true);
      await this.refresh();
    }
  }

  errorText(err) {
    if (!err) return "未知错误";
    if (typeof err === "string") return err;
    return err.message || err.error || err.detail || JSON.stringify(err);
  }

  callLabel(callState) {
    if (callState === "RINGING") return HR6107_TEXT.ringing;
    if (callState === "ACTIVE" || callState === "CONNECTING") return HR6107_TEXT.active;
    return HR6107_TEXT.idle;
  }

  updateState() {
    if (!this.shadowRoot || !this.state) return;
    const s = this.state;
    const callState = s.call_state || "UNKNOWN";
    const actions = s.actions || {};

    if (callState === "RINGING" && this.prevCallState !== "RINGING") {
      this.startRingtone();
    } else if (callState !== "RINGING") {
      this.stopRingtone();
    }
    this.prevCallState = callState;

    this.shadowRoot.querySelector("#statusText").textContent = this.callLabel(callState);
    this.shadowRoot.querySelector("#state").textContent = callState;
    this.shadowRoot.querySelector("#listener").textContent =
      s.listener === "online" ? HR6107_TEXT.backendOnline : HR6107_TEXT.backendOffline;
    this.shadowRoot.querySelector("#packets").textContent =
      `${s.video_packets || 0} / ${s.audio_packets || 0}`;
    this.shadowRoot.querySelector("#shell").classList.toggle("ringing", callState === "RINGING");
    this.shadowRoot.querySelector("#shell").classList.toggle(
      "active",
      ["CONNECTING", "ACTIVE"].includes(callState),
    );
    this.shadowRoot.querySelector("#answer").disabled = callState !== "RINGING";
    this.shadowRoot.querySelector("#hangup").disabled =
      !["RINGING", "CONNECTING", "ACTIVE"].includes(callState);
    this.shadowRoot.querySelector("#unlock").disabled =
      !(actions.unlock && (actions.unlock_idle_enabled || callState === "ACTIVE"));
  }

  setMediaStatus(message) {
    const el = this.shadowRoot?.querySelector("#mediaStatus");
    if (el) el.textContent = message;
  }

  toast(message, error = false) {
    const el = this.shadowRoot?.querySelector("#toast");
    if (!el) return;
    el.textContent = message;
    el.className = error ? "toast error show" : "toast show";
    window.clearTimeout(this.toastTimer);
    this.toastTimer = window.setTimeout(() => (el.className = "toast"), 4500);
  }

  render() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { --dk-green: #30d158; --dk-red: #ff453a; --dk-blue: #0a84ff; --dk-amber: #ff9f0a; }
        ha-card { overflow: hidden; border-radius: 28px; background: transparent; box-shadow: none; }
        .shell {
          position: relative;
          overflow: hidden;
          border-radius: 28px;
          color: white;
          background:
            radial-gradient(circle at 18% 10%, rgba(10,132,255,.45), transparent 32%),
            radial-gradient(circle at 82% 18%, rgba(48,209,88,.32), transparent 30%),
            linear-gradient(145deg, #10131c, #050608 68%);
          border: 1px solid rgba(255,255,255,.13);
          box-shadow: 0 24px 60px rgba(0,0,0,.35);
        }
        .shell.ringing { animation: pulse 1.45s ease-in-out infinite; }
        .island {
          position: relative;
          z-index: 1;
          width: min(88%, 440px);
          margin: 16px auto 12px;
          padding: 12px 16px;
          border-radius: 999px;
          display: grid;
          grid-template-columns: 44px 1fr auto;
          align-items: center;
          gap: 12px;
          background: rgba(0,0,0,.72);
          box-shadow: inset 0 0 0 1px rgba(255,255,255,.08), 0 18px 36px rgba(0,0,0,.35);
          backdrop-filter: blur(22px);
        }
        .avatar {
          width: 44px;
          height: 44px;
          border-radius: 50%;
          display: grid;
          place-items: center;
          background: linear-gradient(145deg, #ffd60a, #ff9f0a);
          color: #1a1200;
          font-size: 20px;
          font-weight: 800;
        }
        .title { font-weight: 750; font-size: 16px; line-height: 1.2; }
        .subtitle { color: rgba(255,255,255,.65); font-size: 12px; margin-top: 2px; }
        .signal { width: 10px; height: 10px; border-radius: 50%; background: var(--dk-green); box-shadow: 0 0 18px var(--dk-green); }
        .media {
          position: relative;
          z-index: 1;
          margin: 0 14px;
          min-height: 260px;
          border-radius: 22px;
          overflow: hidden;
          background: #020304;
          border: 1px solid rgba(255,255,255,.1);
          display: grid;
          place-items: center;
        }
        .media img { width: 100%; min-height: 260px; max-height: 55vh; object-fit: contain; background: #020304; display: block; }
        .empty {
          position: absolute;
          inset: 0;
          display: grid;
          place-items: center;
          pointer-events: none;
          color: rgba(255,255,255,.58);
          font-size: 14px;
          background: rgba(2,3,4,.65);
        }
        .media.has-stream .empty { display: none; }
        .body { position: relative; z-index: 1; padding: 14px; display: grid; gap: 12px; }
        .status-line { display: flex; justify-content: space-between; gap: 12px; color: rgba(255,255,255,.8); font-size: 13px; }
        .stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
        .stat {
          border-radius: 16px;
          padding: 10px 12px;
          background: rgba(255,255,255,.08);
          border: 1px solid rgba(255,255,255,.1);
        }
        .stat span { display: block; color: rgba(255,255,255,.55); font-size: 11px; margin-bottom: 4px; }
        .stat strong { font-size: 13px; font-weight: 700; }
        .actions { display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; padding: 2px 0 4px; }
        .sub-actions { display: flex; justify-content: center; gap: 10px; }
        .pill-btn {
          border: 1px solid rgba(255,255,255,.18);
          background: rgba(255,255,255,.08);
          color: white;
          border-radius: 999px;
          padding: 6px 14px;
          font-size: 12px;
          cursor: pointer;
        }
        button.circle-btn {
          border: 0;
          color: white;
          cursor: pointer;
          -webkit-tap-highlight-color: transparent;
          background: transparent;
          display: grid;
          justify-items: center;
          gap: 6px;
          font: inherit;
        }
        button:disabled { opacity: .34; cursor: not-allowed; }
        .bubble {
          width: 52px;
          height: 52px;
          border-radius: 50%;
          display: grid;
          place-items: center;
          font-size: 22px;
          box-shadow: 0 10px 22px rgba(0,0,0,.28), inset 0 1px 0 rgba(255,255,255,.22);
        }
        .label { color: rgba(255,255,255,.82); font-size: 11px; }
        .answer .bubble { background: var(--dk-green); }
        .unlock .bubble { background: linear-gradient(145deg, #64d2ff, var(--dk-blue)); }
        .hangup .bubble { background: var(--dk-red); transform: rotate(135deg); }
        .mediaBtn .bubble { background: rgba(255,255,255,.16); }
        .talkBtn .bubble { background: rgba(255,159,10,.35); border: 1px solid rgba(255,159,10,.55); }
        .talkBtn.active .bubble { background: var(--dk-amber); }
        .toast {
          display: none;
          position: relative;
          z-index: 2;
          margin: 0 14px 14px;
          padding: 11px 14px;
          border-radius: 16px;
          background: rgba(255,255,255,.14);
          border: 1px solid rgba(255,255,255,.14);
          color: white;
          font-size: 13px;
        }
        .toast.show { display: block; }
        .toast.error { color: #ffd6d3; }
        @keyframes pulse {
          0%, 100% { box-shadow: 0 24px 60px rgba(0,0,0,.35), 0 0 0 rgba(48,209,88,0); }
          50% { box-shadow: 0 24px 60px rgba(0,0,0,.35), 0 0 38px rgba(48,209,88,.35); }
        }
        @media (max-width: 520px) {
          .island { width: calc(100% - 24px); grid-template-columns: 40px 1fr auto; padding: 10px 12px; }
          .stats { grid-template-columns: 1fr 1fr 1fr; }
          .bubble { width: 46px; height: 46px; font-size: 20px; }
        }
      </style>
      <ha-card>
        <div id="shell" class="shell">
          <div class="island">
            <div class="avatar">门</div>
            <div>
              <div class="title">${this.config?.title || HR6107_TEXT.title}</div>
              <div class="subtitle">${HR6107_TEXT.subtitle} · <span id="statusText">${HR6107_TEXT.idle}</span></div>
            </div>
            <div class="signal"></div>
          </div>
          <div class="media">
            <img id="streamImg" alt="门口实时画面">
            <div class="empty">点击「接听」或「画面」查看门口实时视频与声音</div>
          </div>
          <div class="body">
            <div class="status-line">
              <span id="mediaStatus">${HR6107_TEXT.mediaIdle}</span>
              <span id="listener">${HR6107_TEXT.backendOffline}</span>
            </div>
            <div class="stats">
              <div class="stat"><span>通话状态</span><strong id="state">-</strong></div>
              <div class="stat"><span>视频 / 音频包</span><strong id="packets">0 / 0</strong></div>
              <div class="stat"><span>传输方式</span><strong>MJPEG + WS</strong></div>
            </div>
            <div class="actions">
              <button id="mediaBtn" class="circle-btn mediaBtn" type="button"><span class="bubble">📹</span><span class="label">${HR6107_TEXT.media}</span></button>
              <button id="answer" class="circle-btn answer" type="button" disabled><span class="bubble">📞</span><span class="label">${HR6107_TEXT.answer}</span></button>
              <button id="talkBtn" class="circle-btn talkBtn" type="button"><span class="bubble">🎙</span><span id="talkLabel" class="label">${HR6107_TEXT.talk}</span></button>
              <button id="unlock" class="circle-btn unlock" type="button" disabled><span class="bubble">🔓</span><span class="label">${HR6107_TEXT.unlock}</span></button>
              <button id="hangup" class="circle-btn hangup" type="button" disabled><span class="bubble">📞</span><span class="label">${HR6107_TEXT.hangup}</span></button>
            </div>
            <div class="sub-actions">
              <button id="muteBtn" class="pill-btn" type="button">🔊 <span id="muteLabel">${HR6107_TEXT.mute}</span></button>
            </div>
          </div>
          <div id="toast" class="toast"></div>
        </div>
      </ha-card>
    `;
    this.shadowRoot.querySelector("#mediaBtn").onclick = () => {
      this.unlockAudioContext();
      this.safeAction(() => this.connectMedia(), "画面连接失败");
    };
    this.shadowRoot.querySelector("#answer").onclick = () => this.answer();
    this.shadowRoot.querySelector("#talkBtn").onclick = () => this.toggleTalk();
    this.shadowRoot.querySelector("#unlock").onclick = () => this.unlock();
    this.shadowRoot.querySelector("#hangup").onclick = () => this.hangup();
    this.shadowRoot.querySelector("#muteBtn").onclick = () => this.toggleMute();
    this.updateState();
  }
}

customElements.define("haier-hr6107-card", HaierHR6107Card);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "haier-hr6107-card",
  name: "海尔 HR-6107 门禁",
  description: "在 Home Assistant 内实时看画面、听声音、对讲和开门。",
});
