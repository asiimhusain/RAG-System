import ApiService from '../services/api.js';

/**
 * VoiceAssistant — Premium full-screen voice assistant with animated orb,
 * live transcript, Web Speech API STT, and Edge TTS playback.
 */
export default class VoiceAssistant {
    constructor({ onSessionCreated, currentSessionId, onStateChange, onMessageAdded }) {
        this.onSessionCreated = onSessionCreated || (() => {});
        this.getCurrentSessionId = currentSessionId || (() => null);
        this.onStateChange = onStateChange || (() => {});
        this.onMessageAdded = onMessageAdded || (() => {});

        // State machine: idle | listening | processing | speaking
        this.state = 'idle';
        this.active = false;

        // Audio / Speech
        this.recognition = null;
        this.audioContext = null;
        this.analyser = null;
        this.micStream = null;
        this.audioPlayer = null;

        // Transcript
        this.conversationLog = [];

        // Audio smoothing state
        this.smoothedLevel = 0;

        // DOM refs
        this.container = document.getElementById('voice-mode-container');
        this.canvas = document.getElementById('va-canvas');
        this.ctx = this.canvas ? this.canvas.getContext('2d') : null;
        this.statusText = document.getElementById('va-status-text');
        this.subtextEl = document.getElementById('va-subtext');
        this.transcriptArea = document.getElementById('va-transcript');
        this.exitBtn = document.getElementById('va-exit-btn');
        this.orbAnimId = null;

        this._bindEvents();
    }

    /* ───────────────────────── Event Binding ───────────────────────── */

    _bindEvents() {
        if (this.exitBtn) {
            this.exitBtn.addEventListener('click', () => this.stop());
        }
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && this.active) this.stop();
        });
    }

    /* ───────────────────────── Public API ───────────────────────── */

    async start() {
        if (!('SpeechRecognition' in window || 'webkitSpeechRecognition' in window)) {
            alert('Speech recognition is not supported in this browser. Please use Chrome, Edge, or Safari.');
            return;
        }

        this.active = true;
        this.conversationLog = [];
        this.smoothedLevel = 0;
        this.lastActiveTime = Date.now();
        if (this.transcriptArea) this.transcriptArea.innerHTML = '';
        if (this.container) this.container.classList.remove('hidden');

        this.onStateChange(true);

        // Request microphone for audio visualizer
        try {
            this.micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
            this._initAudioAnalyser();
        } catch (e) {
            console.warn('Mic visualizer stream request warning:', e);
        }

        this._startOrbAnimation();
        this._startKeepAlive();
        this._listen();
    }

    stop() {
        this.active = false;
        this.state = 'idle';

        if (this.keepAliveInterval) {
            clearInterval(this.keepAliveInterval);
            this.keepAliveInterval = null;
        }

        // Stop recognition
        if (this.recognition) {
            try {
                this.recognition.onstart = null;
                this.recognition.onspeechstart = null;
                this.recognition.onresult = null;
                this.recognition.onend = null;
                this.recognition.onerror = null;
                this.recognition.abort();
            } catch (e) {}
            this.recognition = null;
        }

        // Stop audio playback
        if (this.audioPlayer) {
            try { this.audioPlayer.pause(); this.audioPlayer.src = ''; } catch (e) {}
            this.audioPlayer = null;
        }

        // Cancel browser speech synthesis
        if ('speechSynthesis' in window) {
            try { window.speechSynthesis.cancel(); } catch (e) {}
        }

        // Stop mic stream
        if (this.micStream) {
            this.micStream.getTracks().forEach(t => t.stop());
            this.micStream = null;
        }

        // Stop analyser
        if (this.audioContext) {
            try { this.audioContext.close(); } catch (e) {}
            this.audioContext = null;
            this.analyser = null;
        }

        // Stop animation
        if (this.orbAnimId) {
            cancelAnimationFrame(this.orbAnimId);
            this.orbAnimId = null;
        }

        if (this.container) this.container.classList.add('hidden');
        this.onStateChange(false);
    }

    _startKeepAlive() {
        if (this.keepAliveInterval) clearInterval(this.keepAliveInterval);
        this.keepAliveInterval = setInterval(() => {
            if (!this.active) return;
            const now = Date.now();
            if ((this.state === 'listening' || this.state === 'idle') && (!this.recognition || (now - (this.lastActiveTime || 0) > 6000))) {
                console.log('Keep-alive watchdog restarting listener...');
                this.lastActiveTime = now;
                this._listen();
            }
        }, 3000);
    }

    /* ───────────────────────── Audio Visualizer ───────────────────────── */

    _initAudioAnalyser() {
        try {
            this.audioContext = new (window.AudioContext || window.webkitAudioContext)();
            this.analyser = this.audioContext.createAnalyser();
            this.analyser.fftSize = 256;
            const source = this.audioContext.createMediaStreamSource(this.micStream);
            source.connect(this.analyser);
        } catch (e) {
            console.warn('AudioContext init failed:', e);
        }
    }

    _getAudioLevel() {
        if (!this.analyser) return 0;
        const data = new Uint8Array(this.analyser.frequencyBinCount);
        this.analyser.getByteFrequencyData(data);
        let sum = 0;
        for (let i = 0; i < data.length; i++) sum += data[i];
        return sum / data.length / 255; // 0..1
    }

    /* ───────────────────────── Orb Animation ───────────────────────── */

    _initPerplexityParticles() {
        const count = 700;
        this.sphereParticles = [];
        this.currentRadius = 135; // Enlarged base stationary circle radius

        for (let i = 0; i < count; i++) {
            const angle = Math.random() * Math.PI * 2;
            const rNorm = Math.pow(Math.random(), 0.35); // dense near perimeter, filled interior

            // Normalized coordinates [-1..1] inside unit circle
            const x = rNorm * Math.cos(angle);
            const y = rNorm * Math.sin(angle);

            // Random individual velocity vector for each particle
            const speed = Math.random() * 0.006 + 0.002;
            const dirAngle = Math.random() * Math.PI * 2;

            this.sphereParticles.push({
                x: x,
                y: y,
                vx: Math.cos(dirAngle) * speed,
                vy: Math.sin(dirAngle) * speed,
                size: Math.random() * 0.95 + 0.65, // fine micro-dots
                alpha: Math.random() * 0.5 + 0.35,
                phase: Math.random() * Math.PI * 2
            });
        }
    }

    _startOrbAnimation() {
        const canvas = this.canvas;
        if (!canvas) return;
        const ctx = this.ctx;
        const cx = canvas.width / 2;
        const cy = canvas.height / 2;
        const baseRadius = 135;
        let t = 0;

        const draw = () => {
            if (!this.active) return;
            t += 0.02;
            ctx.clearRect(0, 0, canvas.width, canvas.height);

            const targetLevel = this._getAudioLevel();
            this.smoothedLevel += (targetLevel - this.smoothedLevel) * 0.15;
            const level = this.smoothedLevel;

            // Render stationary particle circle with listening radius expansion
            this._drawPerplexityParticleSphere(ctx, cx, cy, baseRadius, level, t);

            this.orbAnimId = requestAnimationFrame(draw);
        };

        draw();
    }

    _drawPerplexityParticleSphere(ctx, cx, cy, baseRadius, level, t) {
        if (!this.sphereParticles || this.sphereParticles.length === 0) {
            this._initPerplexityParticles();
        }

        const state = this.state;
        const N = this.sphereParticles.length;

        // Calculate target circle radius (circle expands when listening as voice level increases!)
        let targetRadius = baseRadius;
        if (state === 'listening') {
            targetRadius = baseRadius + level * 50; // Expands size proportionally to mic volume
        } else if (state === 'speaking') {
            targetRadius = baseRadius + Math.sin(t * 3) * 6;
        } else if (state === 'processing') {
            targetRadius = baseRadius + Math.sin(t * 2) * 4;
        }

        // Smooth radius interpolation
        if (!this.currentRadius) this.currentRadius = baseRadius;
        this.currentRadius += (targetRadius - this.currentRadius) * 0.12;
        const R = this.currentRadius;

        const isDark = document.documentElement.classList.contains('dark');

        for (let i = 0; i < N; i++) {
            const p = this.sphereParticles[i];

            // 1. Move particle independently along its own velocity vector
            let speedFactor = 1.0;
            if (state === 'processing') speedFactor = 1.6;
            else if (state === 'speaking') speedFactor = 1.3;
            else if (state === 'listening') speedFactor = 1.0 + level * 1.5;

            p.x += p.vx * speedFactor;
            p.y += p.vy * speedFactor;

            // 2. Boundary bounce when reaching perimeter of unit circle
            const dist = Math.sqrt(p.x * p.x + p.y * p.y);
            if (dist > 1.0) {
                const nx = p.x / dist;
                const ny = p.y / dist;
                const dot = p.vx * nx + p.vy * ny;
                p.vx = (p.vx - 2 * dot * nx) * 0.9;
                p.vy = (p.vy - 2 * dot * ny) * 0.9;
                p.x = nx * 0.98;
                p.y = ny * 0.98;
            }

            // 3. Canvas coordinates relative to stationary circle center
            const px = cx + p.x * R;
            const py = cy + p.y * R;

            // Subtle pulsing alpha
            const pulseAlpha = p.alpha * (0.8 + 0.2 * Math.sin(t * 2.5 + p.phase));

            ctx.beginPath();
            ctx.arc(px, py, p.size, 0, Math.PI * 2);
            if (isDark) {
                ctx.fillStyle = `rgba(251, 146, 60, ${pulseAlpha * 0.95})`;
            } else {
                ctx.fillStyle = `rgba(234, 88, 12, ${pulseAlpha * 0.85})`;
            }
            ctx.fill();
        }
    }

    /* ───────────────────────── State Management ───────────────────────── */

    _setState(newState, status, subtext) {
        this.state = newState;
        if (this.statusText) this.statusText.textContent = status || '';
        if (this.subtextEl) this.subtextEl.textContent = subtext || '';

        const orb = document.getElementById('va-orb-inner');
        const iconMic = document.getElementById('va-icon-mic');
        const iconLoader = document.getElementById('va-icon-loader');
        const iconVolume = document.getElementById('va-icon-volume');

        if (orb) {
            orb.className = 'va-orb-inner';
            if (iconMic) iconMic.classList.add('va-hidden-icon');
            if (iconLoader) iconLoader.classList.add('va-hidden-icon');
            if (iconVolume) iconVolume.classList.add('va-hidden-icon');

            switch (newState) {
                case 'listening':
                    orb.classList.add('va-state-listening');
                    if (iconMic) iconMic.classList.remove('va-hidden-icon');
                    break;
                case 'processing':
                    orb.classList.add('va-state-processing');
                    if (iconLoader) iconLoader.classList.remove('va-hidden-icon');
                    break;
                case 'speaking':
                    orb.classList.add('va-state-speaking');
                    if (iconVolume) iconVolume.classList.remove('va-hidden-icon');
                    break;
            }
        }
    }

    /* ───────────────────────── Speech Recognition ───────────────────────── */

    _listen() {
        if (!this.active) return;
        this.lastActiveTime = Date.now();

        // Safely detach previous recognition instance
        if (this.recognition) {
            try {
                this.recognition.onstart = null;
                this.recognition.onspeechstart = null;
                this.recognition.onresult = null;
                this.recognition.onend = null;
                this.recognition.onerror = null;
                this.recognition.abort();
            } catch (e) {}
            this.recognition = null;
        }

        this._setState('listening', '', '');

        const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
        if (!SpeechRecognition) {
            this._setState('idle', 'Not Supported', 'Speech recognition is not supported in this browser.');
            return;
        }

        this.recognition = new SpeechRecognition();
        this.recognition.continuous = false;
        this.recognition.interimResults = true;
        this.recognition.lang = 'en-US';

        let finalTranscript = '';
        let interimTranscript = '';
        let hasProcessed = false;

        this.recognition.onstart = () => {
            if (!this.active) return;
            this.lastActiveTime = Date.now();
            this._setState('listening', '', '');
        };

        this.recognition.onspeechstart = () => {
            if (!this.active || hasProcessed) return;
            this.lastActiveTime = Date.now();
            this._setState('listening', '', '');
        };

        this.recognition.onresult = (event) => {
            if (hasProcessed || !this.active) return;
            this.lastActiveTime = Date.now();

            let currentInterim = '';
            let currentFinal = '';

            for (let i = event.resultIndex; i < event.results.length; i++) {
                const text = event.results[i][0].transcript;
                if (event.results[i].isFinal) {
                    currentFinal += text;
                } else {
                    currentInterim += text;
                }
            }

            if (currentFinal) {
                finalTranscript += (finalTranscript ? ' ' : '') + currentFinal;
            }
            interimTranscript = currentInterim;
        };

        this.recognition.onend = () => {
            if (hasProcessed || !this.active) return;

            const totalSpoken = (finalTranscript + ' ' + interimTranscript).trim();

            if (totalSpoken.length > 0) {
                hasProcessed = true;
                this._processQuery(totalSpoken);
            } else {
                if (this.active && (this.state === 'listening' || this.state === 'idle')) {
                    setTimeout(() => this._listen(), 250);
                }
            }
        };

        this.recognition.onerror = (e) => {
            console.warn('Speech recognition error:', e.error);

            if (e.error === 'not-allowed' || e.error === 'service-not-allowed') {
                this._setState('idle', 'Microphone Blocked', 'Please allow microphone access in browser settings');
                return;
            }

            if (this.active && !hasProcessed) {
                setTimeout(() => this._listen(), 350);
            }
        };

        try {
            this.recognition.start();
        } catch (e) {
            console.error('Failed to start recognition:', e);
            if (this.active) setTimeout(() => this._listen(), 500);
        }
    }

    /* ───────────────────────── Query Processing ───────────────────────── */

    async _processQuery(query) {
        if (!this.active) return;

        this._setState('processing', '', '');
        this.onMessageAdded('user', query);

        let sessionId = this.getCurrentSessionId();
        let fullAnswer = '';
        let textBuffer = '';
        const speechQueue = [];
        let isQueueProcessing = false;

        const processQueue = async () => {
            if (isQueueProcessing) return;
            isQueueProcessing = true;

            while (speechQueue.length > 0 && this.active) {
                const item = speechQueue.shift();
                if (item) {
                    await this._speakItem(item);
                }
            }

            isQueueProcessing = false;
        };

        const enqueueSentence = (sentence) => {
            const clean = sentence.replace(/[*#`_~\[\]]/g, '').trim();
            if (clean.length > 0) {
                // Immediately pre-fetch TTS audio in parallel while current audio plays!
                const audioPromise = ApiService.fetchTTS(clean.slice(0, 800)).catch(err => {
                    console.warn('TTS audio pre-fetch error:', err);
                    return null;
                });
                speechQueue.push({ text: clean, audioPromise });
                processQueue();
            }
        };

        try {
            await ApiService.queryStream(
                query,
                sessionId,
                4, 2, // Optimized top_k/top_n for fast response latency
                (meta) => {
                    if (meta.session_id) {
                        this.onSessionCreated(meta.session_id);
                    }
                },
                (token) => {
                    fullAnswer += token;
                    textBuffer += token;

                    // Extract completed sentences/phrases on delimiters
                    const regex = /([^.!?\n]+[.!?\n]+)/g;
                    let match;
                    let lastIdx = 0;
                    while ((match = regex.exec(textBuffer)) !== null) {
                        enqueueSentence(match[1]);
                        lastIdx = regex.lastIndex;
                    }
                    if (lastIdx > 0) {
                        textBuffer = textBuffer.substring(lastIdx);
                    }
                },
                async () => {
                    if (!this.active) return;

                    if (fullAnswer.trim()) {
                        this.onMessageAdded('assistant', fullAnswer);
                    }

                    // Flush remaining text
                    if (textBuffer.trim()) {
                        enqueueSentence(textBuffer);
                        textBuffer = '';
                    }

                    // Wait until all queued pre-fetched speech sentences finish playing seamlessly
                    while ((speechQueue.length > 0 || isQueueProcessing) && this.active) {
                        await new Promise(r => setTimeout(r, 100));
                    }

                    // Minimal latency loop back to listening
                    if (this.active) {
                        setTimeout(() => this._listen(), 200);
                    }
                },
                (err) => {
                    console.error('Voice query error:', err);
                    if (this.active) {
                        this._setState('listening', '', '');
                        setTimeout(() => this._listen(), 500);
                    }
                }
            );
        } catch (err) {
            console.error('Voice query exception:', err);
            if (this.active) {
                setTimeout(() => this._listen(), 500);
            }
        }
    }

    /* ───────────────────────── TTS Playback ───────────────────────── */

    async _speakItem(item) {
        if (!this.active) return;
        const { text, audioPromise } = item;

        this._setState('speaking', '', '');

        try {
            // Audio URL was already being pre-fetched in parallel while previous sentence played!
            const audioUrl = await audioPromise;

            if (audioUrl) {
                await new Promise((resolve) => {
                    if (!this.active) { resolve(); return; }

                    let isResolved = false;
                    const safeResolve = () => {
                        if (isResolved) return;
                        isResolved = true;
                        if (timeoutId) clearTimeout(timeoutId);
                        try { URL.revokeObjectURL(audioUrl); } catch (e) {}
                        this.audioPlayer = null;
                        resolve();
                    };

                    const timeoutId = setTimeout(() => {
                        console.warn('TTS playback safety timeout (12s) reached');
                        if (this.audioPlayer) {
                            try { this.audioPlayer.pause(); } catch(e) {}
                        }
                        safeResolve();
                    }, 12000);

                    this.audioPlayer = new Audio(audioUrl);
                    this.audioPlayer.onended = safeResolve;
                    this.audioPlayer.onerror = (e) => {
                        console.warn('TTS audio playback error:', e);
                        safeResolve();
                    };

                    this.audioPlayer.play().catch(safeResolve);
                });
                return; // Success
            }
        } catch (err) {
            console.warn('Edge TTS pre-fetch failed, trying browser fallback:', err);
        }

        // Fallback: Browser Web Speech API
        await this._speakBrowserFallback(text);
    }

    async _speak(text) {
        return this._speakItem({
            text,
            audioPromise: ApiService.fetchTTS(text.slice(0, 800)).catch(() => null)
        });
    }

    _speakBrowserFallback(text) {
        return new Promise((resolve) => {
            if (!('speechSynthesis' in window) || !this.active) {
                resolve();
                return;
            }

            try {
                window.speechSynthesis.cancel();
                const utterance = new SpeechSynthesisUtterance(text.slice(0, 500));
                utterance.rate = 1.0;
                utterance.pitch = 1.0;
                utterance.onend = () => resolve();
                utterance.onerror = () => resolve();
                window.speechSynthesis.speak(utterance);
            } catch (e) {
                console.error('Browser speech fallback error:', e);
                resolve();
            }
        });
    }
}

