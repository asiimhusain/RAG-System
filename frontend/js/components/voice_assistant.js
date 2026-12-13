import ApiService from '../services/api.js?v=response-duration-1';

/**
 * VoiceAssistant — Premium full-screen voice assistant with animated orb,
 * live transcript, Web Speech API STT, and Edge TTS playback.
 */
export default class VoiceAssistant {
    constructor({ onSessionCreated, currentSessionId, onStateChange, onMessageAdded, getFilters, getArchitecture, getMemoryMode, getExperience }) {
        this.onSessionCreated = onSessionCreated || (() => {});
        this.getCurrentSessionId = currentSessionId || (() => null);
        this.getFilters = getFilters || (() => null);
        this.getArchitecture = getArchitecture || (() => "auto");
        this.getMemoryMode = getMemoryMode || (() => "auto");
        this.getExperience = getExperience || (() => null);
        this.onStateChange = onStateChange || (() => {});
        this.onMessageAdded = onMessageAdded || (() => {});

        // State machine: idle | listening | processing | speaking
        this.state = 'idle';
        this.active = false;

        // Audio / Speech
        this.recognition = null;
        this.bargeInRecognition = null;
        this.bargeInDetected = false;
        this.pendingBargeInQuery = null;
        this.bargeInSilenceTimer = null;
        this.bargeInRestartTimer = null;
        this.bargeInRestartAttempts = 0;
        this.bargeInSpeechActive = false;
        this.bargeInSpeechRms = [];
        this.currentSpokenText = '';
        this.currentPlaybackStop = null;
        this.currentMicRms = 0;
        this.recentMicRms = [];
        this.ambientMicRms = 0.006;
        this.userVoiceRms = 0;
        this.mainSpeechActive = false;
        this.mainSpeechRmsSamples = [];
        this.ttsInFlight = 0;
        this.pendingSpeechQueue = null;
        this.audioContext = null;
        this.analyser = null;
        this.audioSource = null;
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
        this.bargeInDetected = false;
        this.bargeInSpeechActive = false;
        this.bargeInSpeechRms = [];
        this.smoothedLevel = 0;
        this.lastActiveTime = Date.now();
        this.currentMicRms = 0;
        this.recentMicRms = [];
        this.ambientMicRms = 0.006;
        this.userVoiceRms = 0;
        this.mainSpeechActive = false;
        this.mainSpeechRmsSamples = [];
        if (this.transcriptArea) this.transcriptArea.innerHTML = '';
        if (this.container) this.container.classList.remove('hidden');

        this.onStateChange(true);
        // Start the audio context in the mic button's user gesture before awaiting
        // permission, so browser autoplay rules do not suspend the level analyser.
        this._initAudioAnalyser();

        // Request microphone for audio visualizer
        try {
            const stream = await navigator.mediaDevices.getUserMedia({
                audio: {
                    echoCancellation: {ideal: true},
                    noiseSuppression: {ideal: true},
                    autoGainControl: {ideal: true}
                }
            });
            if (!this.active) { stream.getTracks().forEach(t => t.stop()); return; }
            this.micStream = stream;
            this._initAudioAnalyser();
        } catch (e) {
            console.warn('Mic visualizer stream request warning:', e);
        }

        if (!this.active) return;
        this._startOrbAnimation();
        this._startKeepAlive();
        this._listen();
    }

    stop() {
        this.active = false;
        this.queryController?.abort();
        this.pendingBargeInQuery = null;
        this.bargeInDetected = false;
        this.bargeInSpeechActive = false;
        this.bargeInSpeechRms = [];
        this.mainSpeechActive = false;
        this.mainSpeechRmsSamples = [];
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
        this._stopBargeInRecognition();

        if (this.currentPlaybackStop) this.currentPlaybackStop();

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
        if (this.audioSource) {
            try { this.audioSource.disconnect(); } catch (e) {}
            this.audioSource = null;
        }
        if (this.audioContext) {
            try { this.audioContext.close()?.catch(() => {}); } catch (e) {}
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
            if ((this.state === 'listening' || this.state === 'idle') && !this.bargeInRecognition && (!this.recognition || (now - (this.lastActiveTime || 0) > 6000))) {
                console.log('Keep-alive watchdog restarting listener...');
                this.lastActiveTime = now;
                this._listen();
            }
        }, 3000);
    }

    /* ───────────────────────── Audio Visualizer ───────────────────────── */

    _initAudioAnalyser() {
        try {
            if (!this.audioContext) {
                const AudioContextClass = window.AudioContext || window.webkitAudioContext;
                if (!AudioContextClass) return;
                this.audioContext = new AudioContextClass();
            }
            if (!this.analyser) {
                this.analyser = this.audioContext.createAnalyser();
                this.analyser.fftSize = 256;
                this.frequencyData = new Uint8Array(this.analyser.frequencyBinCount);
                this.timeDomainData = new Float32Array(this.analyser.fftSize);
            }
            if (this.micStream && !this.audioSource) {
                this.audioSource = this.audioContext.createMediaStreamSource(this.micStream);
                this.audioSource.connect(this.analyser);
            }
            if (this.audioContext.state !== 'running') {
                this.audioContext.resume()?.catch(error => {
                    console.warn('AudioContext resume failed:', error);
                });
            }
        } catch (e) {
            console.warn('AudioContext init failed:', e);
        }
    }

    _getAudioLevel() {
        if (!this.analyser) return 0;
        this.analyser.getByteFrequencyData(this.frequencyData);
        let sum = 0;
        for (let i = 0; i < this.frequencyData.length; i++) sum += this.frequencyData[i];
        return sum / this.frequencyData.length / 255; // 0..1
    }

    _getMicRms() {
        if (!this.analyser) return 0;
        this.analyser.getFloatTimeDomainData(this.timeDomainData);
        let energy = 0;
        for (let i = 0; i < this.timeDomainData.length; i++) energy += this.timeDomainData[i] * this.timeDomainData[i];
        return Math.sqrt(energy / this.timeDomainData.length);
    }

    _finishMainSpeechSample() {
        this.mainSpeechActive = false;
        if (!this.mainSpeechRmsSamples.length) return;
        const samples = this.mainSpeechRmsSamples.filter(level => level > 0.004).sort((a, b) => a - b);
        this.mainSpeechRmsSamples = [];
        if (!samples.length) return;
        const middle = Math.floor(samples.length / 2);
        const median = samples.length % 2 ? samples[middle] : (samples[middle - 1] + samples[middle]) / 2;
        this.userVoiceRms = this.userVoiceRms
            ? (this.userVoiceRms * 0.65) + (median * 0.35)
            : median;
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
            this.currentMicRms = this._getMicRms();
            this.recentMicRms.push(this.currentMicRms);
            if (this.recentMicRms.length > 45) this.recentMicRms.shift();
            if (this.bargeInSpeechActive && this.bargeInRecognition) {
                this.bargeInSpeechRms.push(this.currentMicRms);
                if (this.bargeInSpeechRms.length > 45) this.bargeInSpeechRms.shift();
                if (!this.bargeInDetected && this._hasForegroundMicLevel(this.bargeInSpeechRms)) {
                    this._activateBargeIn();
                }
            }
            if (this.mainSpeechActive && this.currentMicRms > 0) this.mainSpeechRmsSamples.push(this.currentMicRms);
            if (!this.mainSpeechActive && !this.bargeInDetected && this.currentMicRms > 0 &&
                (this.state === 'listening' || this.state === 'processing')) {
                const ambientSample = Math.min(this.currentMicRms, 0.04);
                this.ambientMicRms = (this.ambientMicRms * 0.99) + (ambientSample * 0.01);
            }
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
        if (!this.active || this.bargeInRecognition || this.bargeInDetected || this.pendingBargeInQuery) return;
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
        this.recognition.lang = 'en-IN';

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
            this.mainSpeechActive = true;
            this.mainSpeechRmsSamples = [];
            this._setState('listening', '', '');
        };

        this.recognition.onspeechend = () => this._finishMainSpeechSample();

        this.recognition.onresult = (event) => {
            if (hasProcessed || !this.active) return;
            this.lastActiveTime = Date.now();
            if (!this.mainSpeechActive) {
                this.mainSpeechActive = true;
                this.mainSpeechRmsSamples = [];
            }
            if (this.currentMicRms > 0) this.mainSpeechRmsSamples.push(this.currentMicRms);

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
            this._finishMainSpeechSample();
            if (this.recognition === recognitionInstance) this.recognition = null;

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

            if (this.active && !hasProcessed && !this.bargeInDetected && !this.pendingBargeInQuery) {
                setTimeout(() => this._listen(), 350);
            }
        };

        const recognitionInstance = this.recognition;
        try {
            this.recognition.start();
        } catch (e) {
            console.error('Failed to start recognition:', e);
            if (this.active) setTimeout(() => this._listen(), 500);
        }
    }

    /* ───────────────────────── Query Processing ───────────────────────── */

    async _processQuery(query, filters = this.getFilters()) {
        if (!this.active || this.queryController) return;
        const controller = new AbortController();
        this.queryController = controller;
        const timeout = setTimeout(() => controller.abort(), 240000);
        let sources = [];
        let queryAnalysis = null;
        let savedMessageId = null;

        this._setState('processing', '', '');
        this.onMessageAdded('user', query);

        let sessionId = this.getCurrentSessionId();
        let fullAnswer = '';
        let textBuffer = '';
        let answerAdded = false;
        const activeVoiceResponse = {
            commit: () => {
                if (answerAdded || !fullAnswer.trim()) return;
                answerAdded = true;
                this.onMessageAdded('assistant', fullAnswer, sources, queryAnalysis, savedMessageId);
            }
        };
        this.activeVoiceResponse = activeVoiceResponse;
        const speechQueue = [];
        this.pendingSpeechQueue = speechQueue;
        let isQueueProcessing = false;

        const prefetchSpeech = () => {
            for (const item of speechQueue) {
                if (this.ttsInFlight >= 2) break;
                if (item.audioPromise) continue;
                this.ttsInFlight++;
                item.audioPromise = ApiService.fetchTTS(item.text.slice(0, 2500), controller.signal)
                    .catch(err => {
                        if (!controller.signal.aborted) console.warn('Streaming TTS request failed:', err);
                        return null;
                    });
                item.audioPromise.then(audio => Promise.resolve(audio?.done).catch(() => {}))
                    .catch(() => {})
                    .finally(() => {
                        this.ttsInFlight = Math.max(0, this.ttsInFlight - 1);
                        if (this.pendingSpeechQueue === speechQueue) prefetchSpeech();
                    });
            }
        };

        const processQueue = async () => {
            if (isQueueProcessing) return;
            isQueueProcessing = true;

            try {
                while (speechQueue.length > 0 && this.active && !controller.signal.aborted) {
                    const item = speechQueue.shift();
                    if (item) {
                        if (!item.audioPromise) {
                            speechQueue.unshift(item);
                            prefetchSpeech();
                            await new Promise(resolve => setTimeout(resolve, 25));
                            continue;
                        }
                        try {
                            await this._speakItem(item);
                        } catch (error) {
                            console.warn('Voice playback failed:', error);
                        }
                        prefetchSpeech();
                    }
                }
            } finally {
                isQueueProcessing = false;
            }
        };

        const enqueueSentence = (sentence) => {
            const clean = this._cleanSpeechText(sentence);
            if (clean.length > 0) {
                speechQueue.push({text: clean, audioPromise: null, signal: controller.signal});
                prefetchSpeech();
                processQueue();
            }
        };

        const responseStartedAt = performance.now();
        try {
            await ApiService.queryStream(
                query,
                sessionId,
                null, null, // Adaptive retrieval for voice queries too
                (meta) => {
                    sources = meta.sources || [];
                    queryAnalysis = meta.query_analysis || null;
                    if (meta.session_id) {
                        this.onSessionCreated(meta.session_id, meta.session_title);
                    }
                },
                (token) => {
                    if (controller.signal.aborted || !this.active) return;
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
                    const responseTimeMs = Number.isFinite(queryAnalysis?.response_time_ms)
                        ? queryAnalysis.response_time_ms
                        : performance.now() - responseStartedAt;
                    queryAnalysis = {...(queryAnalysis || {}), response_time_ms: responseTimeMs};
                    activeVoiceResponse.commit();
                    if (this.bargeInDetected || this.pendingBargeInQuery) return;

                    // Flush remaining text
                    if (textBuffer.trim()) {
                        enqueueSentence(textBuffer);
                        textBuffer = '';
                    }

                    // Wait until all queued pre-fetched speech sentences finish playing seamlessly
                    while ((speechQueue.length > 0 || isQueueProcessing) && this.active && !controller.signal.aborted) {
                        await new Promise(r => setTimeout(r, 100));
                    }

                    // Minimal latency loop back to listening
                    if (this.active && !this.bargeInDetected && !this.pendingBargeInQuery) {
                        setTimeout(() => this._listen(), 200);
                    }
                },
                (err) => {
                    console.error('Voice query error:', err);
                    controller.abort();
                    if (this.active && !this.bargeInDetected && !this.pendingBargeInQuery) {
                        this._setState('listening', '', '');
                        setTimeout(() => this._listen(), 500);
                    }
                }, controller.signal, filters, this.getArchitecture(), this.getMemoryMode(), (messageId,_evaluation,_userMessageId,responseTimeMs)=>{
                    savedMessageId=messageId;
                    if(Number.isFinite(responseTimeMs))queryAnalysis={...(queryAnalysis||{}),response_time_ms:responseTimeMs};
                }, this.getExperience(), null, true
            );
        } catch (err) {
            console.error('Voice query exception:', err);
            if (this.active && !this.bargeInDetected && !this.pendingBargeInQuery) {
                setTimeout(() => this._listen(), 500);
            }
        } finally {
            clearTimeout(timeout);
            if (this.queryController === controller) this.queryController = null;
            if (this.activeVoiceResponse === activeVoiceResponse) this.activeVoiceResponse = null;
            for (const item of speechQueue) {
                item.audioPromise?.then(audio => { if (audio?.url) URL.revokeObjectURL(audio.url); }).catch(() => {});
            }
            if (this.pendingSpeechQueue === speechQueue) this.pendingSpeechQueue = null;
            this._drainPendingBargeInQuery();
        }
    }

    /* ───────────────────────── TTS Playback ───────────────────────── */

    _cleanSpeechText(value) {
        return String(value || '')
            .replace(/```[\s\S]*?```/g, ' ')
            .replace(/`[^`]*`/g, ' ')
            .replace(/\[([^\]]+)\]\((?:https?:\/\/|\/)[^)]+\)/gi, '$1')
            .replace(/https?:\/\/\S+/gi, ' ')
            .replace(/\bwww\.\S+/gi, ' ')
            .replace(/\[[A-Z]\d+\]/gi, ' ')
            .replace(/\b(?:GET|POST|PUT|DELETE)\s+\/[^\s)]+/gi, ' ')
            .replace(/\/(?:api|v\d+|static|docs|users|admin|tts)(?:\/[\w.-]+)*/gi, ' ')
            .replace(/([A-Za-z0-9])\/([A-Za-z0-9])/g, '$1 or $2')
            .replace(/\/+|[|<>]/g, ' ')
            .replace(/[*#_~`\[\]{}=]/g, ' ')
            .replace(/^\s*(?:[-•]|\d+[.)])\s+/, '')
            .replace(/\s+/g, ' ')
            .trim();
    }

    async _speakItem(item) {
        if (!this.active) return;
        const {text, signal} = item;
        this._setState('speaking', '', '');

        let audio = null;
        try {
            audio = await item.audioPromise;
        } catch (err) {
            if (!signal?.aborted) console.warn('TTS stream failed:', err);
        }

        if (!this.active || signal?.aborted) return;

        if (audio?.url) {
            let playback;
            try {
                playback = await this._playAudioUrl(audio, text, signal);
            } catch (err) {
                audio.cancel?.();
                try { URL.revokeObjectURL(audio.url); } catch (_) {}
                console.warn('TTS audio could not be played:', err);
                playback = {status: 'failed', seconds: 0};
            }
            if (playback.status === 'played' || playback.status === 'stopped' || signal?.aborted) return;

            let retryText = this._remainingSpeechText(text, playback.seconds);
            if (!retryText) return;
            if (audio.streaming) {
                try {
                    const bufferedAudio = await ApiService.fetchTTSBuffered(retryText, signal);
                    const backupPlayback = await this._playAudioUrl(bufferedAudio, retryText, signal);
                    if (backupPlayback.status === 'played' || backupPlayback.status === 'stopped' || signal?.aborted) return;
                    retryText = this._remainingSpeechText(retryText, backupPlayback.seconds);
                } catch (err) {
                    if (!signal?.aborted) console.warn('Buffered TTS fallback failed:', err);
                }
            }
            if (this.active && !signal?.aborted && retryText) await this._speakBrowserFallback(retryText);
            return;
        }

        if (this.active && !signal?.aborted) await this._speakBrowserFallback(text);
    }

    _playAudioUrl(audio, text, signal) {
        return new Promise(resolve => {
            if (!this.active || signal?.aborted) {
                audio.cancel?.();
                URL.revokeObjectURL(audio.url);
                resolve({status: 'stopped', seconds: 0});
                return;
            }

            let settled = false;
            let started = false;
            let timeoutId = null;
            let startupTimeoutId = null;
            let stallTimeoutId = null;
            let bufferTimeoutId = null;
            let playbackRequested = false;
            let player;
            try {
                player = audio.player || new Audio(audio.url);
            } catch (_) {
                audio.cancel?.();
                URL.revokeObjectURL(audio.url);
                resolve({status: 'failed', seconds: 0, started: false});
                return;
            }
            player.preload = 'auto';
            const finish = status => {
                if (settled) return;
                settled = true;
                const seconds = Number.isFinite(player.currentTime) ? player.currentTime : 0;
                clearTimeout(timeoutId);
                clearTimeout(startupTimeoutId);
                clearTimeout(stallTimeoutId);
                clearTimeout(bufferTimeoutId);
                if (this.currentPlaybackStop === stopPlayback) this.currentPlaybackStop = null;
                if (status !== 'played') audio.cancel?.();
                try { URL.revokeObjectURL(audio.url); } catch (_) {}
                if (this.audioPlayer === player) this.audioPlayer = null;
                this.currentSpokenText = '';
                if (status !== 'stopped' && !this.bargeInDetected) this._stopBargeInRecognition();
                resolve({status, seconds, started});
            };
            const stopPlayback = () => {
                try { player.pause(); } catch (_) {}
                finish('stopped');
            };

            this.audioPlayer = player;
            this.currentSpokenText = text;
            player.onplaying = () => {
                started = true;
                clearTimeout(startupTimeoutId);
                clearTimeout(stallTimeoutId);
                stallTimeoutId = null;
            };
            player.onwaiting = player.onstalled = () => {
                if (!started || stallTimeoutId) return;
                stallTimeoutId = setTimeout(() => {
                    if (!settled && player.readyState < HTMLMediaElement.HAVE_FUTURE_DATA) finish('failed');
                }, 1000);
            };
            player.onended = () => finish(started ? 'played' : 'failed');
            player.onerror = () => finish('failed');
            timeoutId = setTimeout(() => finish('failed'), Math.max(45000, text.length * 180));
            startupTimeoutId = setTimeout(() => finish('failed'), 6000);
            this.currentPlaybackStop = stopPlayback;
            this._startBargeInRecognition();
            const beginPlayback = () => {
                if (settled || playbackRequested) return;
                playbackRequested = true;
                clearTimeout(bufferTimeoutId);
                try { Promise.resolve(player.play()).catch(() => finish('failed')); }
                catch (_) { finish('failed'); }
            };
            if (audio.streaming) {
                player.addEventListener('canplay', beginPlayback, {once: true});
                bufferTimeoutId = setTimeout(beginPlayback, 850);
                audio.done?.then(beginPlayback).catch(() => finish('failed'));
            } else {
                beginPlayback();
            }
        });
    }

    _remainingSpeechText(text, seconds) {
        if (!Number.isFinite(seconds) || seconds < 0.75) return text;
        const offset = Math.min(text.length - 1, Math.floor(seconds * 14));
        const boundary = text.indexOf(' ', offset);
        return boundary < 0 ? '' : text.slice(boundary + 1).trim();
    }

    async _speak(text) {
        return this._speakItem({
            text,
            signal: null,
            audioPromise: ApiService.fetchTTS(text.slice(0, 2500)).catch(() => null)
        });
    }

    _speakBrowserFallback(text) {
        return new Promise(resolve => {
            if (!('speechSynthesis' in window) || !this.active) {
                resolve();
                return;
            }

            let settled = false;
            const utterance = new SpeechSynthesisUtterance(text.slice(0, 2500));
            const finish = naturalEnd => {
                if (settled) return;
                settled = true;
                if (this.currentPlaybackStop === stopPlayback) this.currentPlaybackStop = null;
                this.currentSpokenText = '';
                if (naturalEnd && !this.bargeInDetected) this._stopBargeInRecognition();
                resolve();
            };
            const stopPlayback = () => {
                try { window.speechSynthesis.cancel(); } catch (_) {}
                finish(false);
            };

            try {
                window.speechSynthesis.cancel();
                utterance.rate = 1.0;
                utterance.pitch = 1.0;
                utterance.onend = () => finish(true);
                utterance.onerror = () => finish(true);
                this.currentSpokenText = text;
                this.currentPlaybackStop = stopPlayback;
                this._startBargeInRecognition();
                window.speechSynthesis.speak(utterance);
            } catch (e) {
                console.error('Browser speech fallback error:', e);
                finish(true);
            }
        });
    }

    _scheduleBargeInRecognitionRestart() {
        if (!this.active || !this.currentPlaybackStop || this.bargeInRecognition || this.bargeInDetected ||
            this.bargeInRestartTimer || this.bargeInRestartAttempts >= 5) return;

        const delay = Math.min(250 * (2 ** this.bargeInRestartAttempts), 1500);
        this.bargeInRestartAttempts += 1;
        this.bargeInRestartTimer = setTimeout(() => {
            this.bargeInRestartTimer = null;
            if (this.active && this.currentPlaybackStop && !this.bargeInRecognition && !this.bargeInDetected) {
                this._startBargeInRecognition();
            }
        }, delay);
    }

    _startBargeInRecognition() {
        const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
        if (!this.active || this.bargeInRecognition || !SpeechRecognition) return;

        let recognition;
        try { recognition = new SpeechRecognition(); }
        catch (_) {
            this._scheduleBargeInRecognitionRestart();
            return;
        }
        recognition.continuous = true;
        recognition.interimResults = true;
        recognition.lang = 'en-IN';
        let finalTranscript = '';
        let interimTranscript = '';
        let latestConfidence = 0;
        let recognitionStartedAt = 0;
        let canRestart = true;
        const spokenTextAtStart = this.currentSpokenText;
        this.bargeInRecognition = recognition;

        recognition.onstart = () => {
            recognitionStartedAt = Date.now();
        };

        recognition.onspeechstart = () => {
            if (!this.active || this.bargeInRecognition !== recognition || this.bargeInDetected) return;
            this.bargeInSpeechRms = [];
            this.bargeInSpeechActive = true;
        };

        recognition.onresult = event => {
            if (!this.active || this.bargeInRecognition !== recognition) return;
            this.bargeInRestartAttempts = 0;
            let nextFinal = '';
            let nextInterim = '';
            const confidenceSamples = [];
            for (let i = event.resultIndex; i < event.results.length; i++) {
                const transcript = event.results[i][0]?.transcript || '';
                const userWords = this.bargeInDetected
                    ? transcript
                    : this._removePlaybackEcho(transcript, spokenTextAtStart);
                if (!userWords) continue;
                if (event.results[i].isFinal) nextFinal += ` ${userWords}`;
                else nextInterim += ` ${userWords}`;
                const confidence = Number(event.results[i][0]?.confidence);
                if (Number.isFinite(confidence) && confidence > 0) confidenceSamples.push(confidence);
            }
            latestConfidence = confidenceSamples.length
                ? confidenceSamples.reduce((sum, value) => sum + value, 0) / confidenceSamples.length
                : 0;
            const newCandidate = `${nextFinal} ${nextInterim}`.trim();
            if (!newCandidate) return;

            if (nextFinal) finalTranscript = `${finalTranscript} ${nextFinal}`.trim();
            interimTranscript = nextInterim;
            const candidate = `${finalTranscript} ${interimTranscript}`.trim();
            if (!candidate) return;

            if (!this.bargeInDetected && !this._isForegroundInterruption(candidate, latestConfidence)) return;

            if (!this.bargeInDetected) this._activateBargeIn();

            if (this.bargeInDetected) {
                if (this.bargeInSilenceTimer) clearTimeout(this.bargeInSilenceTimer);
                this.bargeInSilenceTimer = setTimeout(() => {
                    if (this.bargeInRecognition === recognition) {
                        try { recognition.stop(); } catch (_) {}
                    }
                }, 900);
            }
        };

        recognition.onspeechend = () => {
            if (this.bargeInRecognition !== recognition) return;
            this.bargeInSpeechActive = false;
            if (!this.bargeInDetected) {
                finalTranscript = '';
                interimTranscript = '';
                return;
            }
            if (this.bargeInSilenceTimer) clearTimeout(this.bargeInSilenceTimer);
            this.bargeInSilenceTimer = setTimeout(() => {
                if (this.bargeInRecognition === recognition) {
                    try { recognition.stop(); } catch (_) {}
                }
            }, 900);
        };

        recognition.onend = () => {
            if (this.bargeInRecognition !== recognition) return;
            this.bargeInRecognition = null;
            this.bargeInSpeechActive = false;
            this.bargeInSpeechRms = [];
            if (this.bargeInSilenceTimer) clearTimeout(this.bargeInSilenceTimer);
            this.bargeInSilenceTimer = null;
            if (!this.active) return;
            if (!this.bargeInDetected) {
                if (recognitionStartedAt && Date.now() - recognitionStartedAt >= 5000) {
                    this.bargeInRestartAttempts = 0;
                }
                if (canRestart) this._scheduleBargeInRecognitionRestart();
                return;
            }

            const query = `${finalTranscript} ${interimTranscript}`.trim();
            this.bargeInDetected = false;
            this.currentSpokenText = '';
            if (query) {
                this.pendingBargeInQuery = query;
                this._drainPendingBargeInQuery();
            } else {
                this._listen();
            }
        };
        recognition.onerror = event => {
            if (['not-allowed', 'service-not-allowed', 'audio-capture'].includes(event.error)) {
                canRestart = false;
            }
            if (event.error !== 'no-speech' && event.error !== 'aborted') {
                console.warn('Barge-in recognition error:', event.error);
            }
        };

        try {
            recognition.start();
        } catch (error) {
            if (this.bargeInRecognition === recognition) this.bargeInRecognition = null;
            this._scheduleBargeInRecognitionRestart();
        }
    }

    _removePlaybackEcho(candidate, spokenReference = this.currentSpokenText) {
        const normalize = value => String(value || '').toLowerCase().replace(/[^\p{L}\p{N}\s]/gu, ' ').split(/\s+/).filter(Boolean);
        const candidateWords = normalize(candidate);
        const spokenWords = normalize(spokenReference);
        if (!candidateWords.length || !spokenWords.length) return candidate;
        const spokenSet = new Set(spokenWords);
        const shared = candidateWords.filter(word => spokenSet.has(word)).length;
        if (candidateWords.length === 1) return shared === 1 ? '' : candidate;

        const fillerWords = new Set(['a', 'an', 'and', 'are', 'as', 'be', 'for', 'he', 'i', 'in', 'is', 'it', 'of', 'on', 'or', 'the', 'to', 'was', 'we', 'with', 'you']);
        let longestEchoRun = 0;
        for (let i = 0; i < candidateWords.length - 1; i++) {
            const hasContentWord = !fillerWords.has(candidateWords[i]) || !fillerWords.has(candidateWords[i + 1]);
            if (!hasContentWord) continue;
            for (let j = 0; j < spokenWords.length - 1; j++) {
                let run = 0;
                while (i + run < candidateWords.length && j + run < spokenWords.length &&
                       candidateWords[i + run] === spokenWords[j + run]) run++;
                longestEchoRun = Math.max(longestEchoRun, run);
            }
        }
        // Speech recognition often hears the speaker output as short, imperfect fragments.
        // Treat substantial lexical overlap as echo, including interruption words.
        if (shared / candidateWords.length >= 0.7 || longestEchoRun >= 3) return '';

        let prefixLength = 0;
        while (prefixLength < candidateWords.length && prefixLength < spokenWords.length &&
               candidateWords[prefixLength] === spokenWords[prefixLength]) prefixLength++;
        if (prefixLength >= 2) return candidateWords.slice(prefixLength).join(' ');
        return candidate;
    }

    _isForegroundInterruption(candidate, confidence = 0) {
        const words = String(candidate || '').trim().split(/\s+/).filter(Boolean);
        if (!words.length || (confidence > 0 && confidence < 0.55)) return false;

        return this._hasForegroundMicLevel();
    }

    _hasForegroundMicLevel(samples = this.recentMicRms) {
        const threshold = Math.max(0.012, this.ambientMicRms * 2.2, this.userVoiceRms * 0.5);
        let consecutiveLoudFrames = 0;
        for (const level of samples.slice(-45)) {
            consecutiveLoudFrames = level >= threshold ? consecutiveLoudFrames + 1 : 0;
            if (consecutiveLoudFrames >= 4) return true;
        }
        // Require a sustained signal above 50% of the calibrated voice level; never
        // accept a recognized phrase when the microphone level is unavailable.
        return false;
    }

    _activateBargeIn() {
        if (!this.active || this.bargeInDetected) return;
        this.bargeInDetected = true;
        this.bargeInSpeechActive = false;
        this.lastActiveTime = Date.now();
        this._setState('listening', 'Listening', '');
        this.activeVoiceResponse?.commit();
        this.queryController?.abort();
        this.currentPlaybackStop?.();
        if ('speechSynthesis' in window) window.speechSynthesis.cancel();
    }

    _stopBargeInRecognition() {
        if (this.bargeInSilenceTimer) clearTimeout(this.bargeInSilenceTimer);
        this.bargeInSilenceTimer = null;
        this.bargeInSpeechActive = false;
        this.bargeInSpeechRms = [];
        if (this.bargeInRestartTimer) clearTimeout(this.bargeInRestartTimer);
        this.bargeInRestartTimer = null;
        this.bargeInRestartAttempts = 0;
        const recognition = this.bargeInRecognition;
        this.bargeInRecognition = null;
        if (!recognition) return;
        recognition.onstart = null;
        recognition.onspeechstart = null;
        recognition.onspeechend = null;
        recognition.onresult = null;
        recognition.onend = null;
        recognition.onerror = null;
        try { recognition.abort(); } catch (_) {}
    }

    _drainPendingBargeInQuery() {
        if (!this.active || this.queryController || !this.pendingBargeInQuery) return;
        const query = this.pendingBargeInQuery;
        this.pendingBargeInQuery = null;
        this._processQuery(query);
    }
}

