import ApiService from '../services/api.js?v=chat-attachments-1';
import { Toast, ThemeManager } from './utils.js';
import {ExperienceUI} from './experience.js?v=on-demand-models-1';

// Use a distinct Sarvam persona from the Simran voice used by Voice Assistant.
const READ_ALOUD_SPEAKER = 'ishita_enhi_companion';
const CHAT_ATTACHMENT_EXTENSIONS = new Set(['.jpg','.jpeg','.png','.webp','.bmp','.tif','.tiff','.pdf','.xlsx','.csv','.txt','.docx']);
const CHAT_ATTACHMENT_MAX_FILES = 5;
const CHAT_ATTACHMENT_MAX_BYTES = Number(document.querySelector('meta[name="rag-upload-limit"]')?.content) || 20 * 1024 * 1024;
const CHAT_ATTACHMENT_MAX_LABEL = CHAT_ATTACHMENT_MAX_BYTES === 20 * 1024 * 1024
    ? '20 MB' : `${CHAT_ATTACHMENT_MAX_BYTES / 1_000_000} MB`;

export class ChatUI {
    constructor() {
        this.chatBox = document.getElementById('chat-history');
        this.input = document.getElementById('chat-input');
        this.sendBtn = document.getElementById('send-btn');
        this.micBtn = document.getElementById('mic-btn');
        this.micPulse = document.getElementById('mic-pulse');
        this.isGenerating = false;
        this.recognition = null;
        this.isListening = false;
        this.isDictationActive = false;
        this.lastDictationValue = '';
        this.resetDictationTranscript = () => {};
        this._renderScheduled = false;
        this.loadingMessageSequence = 0;

        // Session states
        this.currentSessionId = null;
        this.attachments = [];

        this.init();
    }

    async init() {
        lucide.createIcons();
        ThemeManager.init();
        document.getElementById('theme-toggle').addEventListener('click', () => ThemeManager.toggle());

        this.sendBtn.addEventListener('click', () => this.handleSend());
        this.input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
                e.preventDefault();
                this.handleSend();
            }
        });

        // Auto resize textarea
        this.input.addEventListener('input', () => {
            this.input.style.height = 'auto';
            this.input.style.height = (this.input.scrollHeight) + 'px';
            this.updateSendButtonState();
        });


        this.initSpeechRecognition();
        this.bindAttachments();
        this.initVoiceControls();
        this.experience=new ExperienceUI(this);
        this.initArchitecture();
        this.updateSendButtonState();

    }

    bindAttachments(){
        const input=document.getElementById('chat-file-input');
        const composer=document.getElementById('rag-composer');
        input?.addEventListener('change',()=>{
            this.addAttachments(Array.from(input.files||[]));
            input.value='';
        });
        composer?.addEventListener('dragover',event=>{
            if(!Array.from(event.dataTransfer?.types||[]).includes('Files'))return;
            event.preventDefault();composer.classList.add('is-file-dragover');
        });
        composer?.addEventListener('dragleave',event=>{
            if(!composer.contains(event.relatedTarget))composer.classList.remove('is-file-dragover');
        });
        composer?.addEventListener('drop',event=>{
            if(!Array.from(event.dataTransfer?.types||[]).includes('Files'))return;
            event.preventDefault();composer.classList.remove('is-file-dragover');
            this.addAttachments(Array.from(event.dataTransfer.files||[]));
        });
        this.input?.addEventListener('paste',event=>{
            const files=Array.from(event.clipboardData?.files||[]);
            if(files.length)this.addAttachments(files);
        });
    }

    openAttachmentPicker(){
        if(this.isGenerating)return;
        document.getElementById('chat-file-input')?.click();
    }

    addAttachments(files){
        const skipped=[];
        for(const file of files){
            const extension='.'+(file.name.split('.').pop()||'').toLowerCase();
            const duplicate=this.attachments.some(existing=>existing.name===file.name&&existing.size===file.size&&existing.lastModified===file.lastModified);
            if(!CHAT_ATTACHMENT_EXTENSIONS.has(extension)){skipped.push(file.name+' (unsupported type)');continue;}
            if(duplicate)continue;
            if(this.attachments.length>=CHAT_ATTACHMENT_MAX_FILES){skipped.push(file.name+' (up to 5 files)');continue;}
            const total=this.attachments.reduce((sum,item)=>sum+item.size,0);
            if(!file.size||total+file.size>CHAT_ATTACHMENT_MAX_BYTES){skipped.push(file.name+' (total limit is '+CHAT_ATTACHMENT_MAX_LABEL+')');continue;}
            this.attachments.push(file);
        }
        if(skipped.length)Toast.show('Could not attach: '+skipped.join(', '),'error');
        this.renderAttachments();
    }

    renderAttachments(){
        const container=document.getElementById('chat-attachments');
        if(!container)return;
        container.replaceChildren();
        container.hidden=this.attachments.length===0;
        this.attachments.forEach((file,index)=>{
            const chip=document.createElement('div');chip.className='chat-attachment-chip';
            const icon=document.createElement('i');icon.setAttribute('data-lucide',file.type?.startsWith('image/')?'image':'file-text');icon.setAttribute('aria-hidden','true');
            const label=document.createElement('span');label.textContent=file.name;label.title=file.name;
            const remove=document.createElement('button');remove.type='button';remove.className='chat-attachment-remove';remove.setAttribute('aria-label',`Remove ${file.name}`);remove.title=`Remove ${file.name}`;
            const removeIcon=document.createElement('i');removeIcon.setAttribute('data-lucide','x');removeIcon.setAttribute('aria-hidden','true');remove.appendChild(removeIcon);
            remove.addEventListener('click',()=>{this.attachments.splice(index,1);this.renderAttachments();});
            chip.append(icon,label,remove);container.appendChild(chip);
        });
        globalThis.lucide?.createIcons();
    }

    clearAttachments(){
        this.attachments=[];
        this.renderAttachments();
    }

    initSpeechRecognition() {
        if ('SpeechRecognition' in window || 'webkitSpeechRecognition' in window) {
            const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
            this.recognition = new SpeechRecognition();
            this.recognition.continuous = true;
            this.recognition.interimResults = true;
            this.recognition.lang = 'en-US';

            let baseInputText = '';
            let currentInterim = '';
            this.resetDictationTranscript = () => {
                baseInputText = '';
                currentInterim = '';
                this.lastDictationValue = '';
            };

            this.recognition.onstart = () => {
                if (!this.isDictationActive) {
                    this.recognition.stop();
                    return;
                }
                this.isListening = true;
                baseInputText = this.input.value ? this.input.value.trim() + ' ' : '';
                currentInterim = '';
                this.micPulse.classList.remove('hidden');
                const micIcon = this.micBtn.querySelector('i');
                if (micIcon) micIcon.classList.add('mic-listening');
            };

            this.recognition.onend = () => {
                this.isListening = false;
                if (currentInterim) {
                    baseInputText += currentInterim + ' ';
                    this.input.value = baseInputText.trim();
                    currentInterim = '';
                }
                this.lastDictationValue = this.input.value.trim();
                this.micPulse.classList.add('hidden');
                const micIcon = this.micBtn.querySelector('i');
                if (micIcon) micIcon.classList.remove('mic-listening');
                this.updateSendButtonState();

                // Some browsers end dictation after a pause even in continuous mode.
                if (this.isDictationActive) {
                    clearTimeout(this.dictationRestartTimer);
                    this.dictationRestartTimer = setTimeout(() => {
                        if (!this.isDictationActive || this.isListening) return;
                        try { this.recognition.start(); } catch (error) {
                            if (error.name !== 'InvalidStateError') console.warn('Could not resume dictation:', error);
                        }
                    }, 250);
                }
            };

            this.recognition.onresult = (event) => {
                let interimTranscript = '';
                let finalTranscript = '';

                for (let i = event.resultIndex; i < event.results.length; ++i) {
                    if (event.results[i].isFinal) {
                        finalTranscript += event.results[i][0].transcript;
                    } else {
                        interimTranscript += event.results[i][0].transcript;
                    }
                }

                if (finalTranscript) {
                    baseInputText += finalTranscript + ' ';
                }
                currentInterim = interimTranscript;

                this.input.value = baseInputText + interimTranscript;
                this.lastDictationValue = this.input.value.trim();
                this.input.style.height = 'auto';
                this.input.style.height = (this.input.scrollHeight) + 'px';
                this.updateSendButtonState();
            };

            this.recognition.onerror = (event) => {
                console.error('Speech recognition error:', event.error);
                this.isListening = false;
                this.micPulse.classList.add('hidden');
                const micIcon = this.micBtn.querySelector('i');
                if (micIcon) micIcon.classList.remove('mic-listening');

                if (event.error === 'not-allowed' || event.error === 'service-not-allowed') {
                    this.isDictationActive = false;
                    this.setDictationButtonState(false);
                    Toast.show('Microphone access blocked. Please allow microphone access in your browser.', 'error');
                } else if (event.error !== 'no-speech' && event.error !== 'aborted') {
                    this.isDictationActive = false;
                    this.setDictationButtonState(false);
                    Toast.show('Speech recognition error: ' + event.error, 'error');
                }
            };

        }

        this.micBtn.addEventListener('click', () => {
            if (this.isDictationActive) {
                this.stopDictation();
            } else this.startDictation();
        });
    }

    startDictation() {
        if (!this.recognition) {
            Toast.show('Speech recognition is not supported in this browser.', 'error');
            return;
        }
        if (this.isDictationActive || this.isListening) return;
        if (this.voiceAssistant?.active) this.voiceAssistant.stop();

        // A new dictation session starts a fresh query if the field still holds
        // the transcript produced by the previous dictation session.
        if (this.lastDictationValue && this.input.value.trim() === this.lastDictationValue) {
            this.input.value = '';
            this.input.style.height = 'auto';
            this.lastDictationValue = '';
            this.resetDictationTranscript();
            this.updateSendButtonState();
        }

        this.isDictationActive = true;
        this.setDictationButtonState(true);
        clearTimeout(this.dictationRestartTimer);
        try {
            this.recognition.start();
            Toast.show('Dictate mode active. Speak to type.', 'info');
        } catch (error) {
            this.isDictationActive = false;
            this.setDictationButtonState(false);
            console.warn('Could not start dictation:', error);
            Toast.show('Could not start dictation. Please try again.', 'error');
        }
    }

    stopDictation() {
        this.isDictationActive = false;
        this.setDictationButtonState(false);
        clearTimeout(this.dictationRestartTimer);
        if (this.recognition && this.isListening) {
            try { this.recognition.stop(); } catch (error) {
                console.warn('Could not stop dictation cleanly:', error);
            }
        }
    }

    setDictationButtonState(active) {
        this.micBtn.setAttribute('aria-label', active ? 'Stop Dictate' : 'Start Dictate');
        this.micBtn.title = active ? 'Stop dictation' : 'Dictate';
    }

    initVoiceControls() {
        this.voiceAssistantBtn = document.getElementById('voice-assistant-btn');
        this.voiceAssistantBtn?.addEventListener('click', async () => {
            if (this.voiceAssistantLoading) return;
            if (this.isDictationActive) this.stopDictation();
            if (this.voiceAssistant?.active) {
                this.voiceAssistant.stop();
                return;
            }
            if (!this.voiceAssistant) {
                this.voiceAssistantLoading = true;
                try {
                    const {default: VoiceAssistant} = await import('./voice_assistant.js?v=voice-interruption-1');
                    this._initVoiceAssistant(VoiceAssistant);
                } catch {
                    Toast.show('Could not load the voice assistant. Please try again.', 'error');
                    return;
                } finally {
                    this.voiceAssistantLoading = false;
                }
            }
            if (this.isDictationActive) this.stopDictation();
            this.voiceAssistant.start();
        });
    }

    initArchitecture() {
        let openArchitecture;
        let loading = false;
        document.getElementById('architecture-tab')?.addEventListener('click', async () => {
            if (loading) return;
            if (openArchitecture) {
                openArchitecture();
                return;
            }
            loading = true;
            try {
                const {setupArchitecture} = await import('./architecture.js?v=architecture-on-demand-1');
                openArchitecture = setupArchitecture();
                openArchitecture?.();
            } catch {
                Toast.show('Could not load the architecture diagram. Please try again.', 'error');
            } finally {
                loading = false;
            }
        });
    }

    _initVoiceAssistant(VoiceAssistant) {
        this.voiceAssistant = new VoiceAssistant({
            onSessionCreated: (sessionId) => {
                if (!this.currentSessionId) {
                    this.currentSessionId = sessionId;
                }
            },
            currentSessionId: () => this.currentSessionId,
            getFilters: () => this.getRetrievalFilters(),
            getArchitecture: () => document.getElementById("rag-architecture")?.value || "auto",
            getMemoryMode: () => document.getElementById("memory-mode")?.value || "auto",
            getExperience: () => this.experience?.options(),
            onStateChange: (active) => {
                const workspace = document.getElementById('chat-workspace');
                if (workspace) {
                    if (active) {
                        workspace.classList.add('state-voice');
                    } else {
                        workspace.classList.remove('state-voice');
                    }
                }
                if (this.voiceAssistantBtn) {
                    this.voiceAssistantBtn.setAttribute('aria-label', active ? 'End Voice Assistant' : 'Start Voice Assistant');
                    this.voiceAssistantBtn.title = active ? 'End Voice Assistant' : 'Voice Assistant';
                }
            },
            onMessageAdded: (role, content, sources, analysis, messageId) => {
                const workspace = document.getElementById('chat-workspace');
                if (workspace && workspace.classList.contains('state-initial')) {
                    workspace.classList.remove('state-initial');
                    workspace.classList.add('state-active');
                }
                this.appendMessage(role, content, sources, true, analysis, messageId);
            }
        });
    }

    updateSendButtonState() {
        const text = this.input.value.trim();
        if (this.sendBtn) this.sendBtn.disabled = !text || this.isGenerating;
    }

    getRetrievalFilters() {
        return {};
    }

    async handleSend() {
        const text = this.input.value.trim();
        if (!text || this.isGenerating) return;

        // Immediately set isGenerating to prevent double-click race window
        this.isGenerating = true;

        let queryText = text;
        let filters = this.experience?.replay?.filters ?? this.getRetrievalFilters();
        const experience=this.experience?.options();
        const replay=this.experience?.replay;
        if ((filters.page !== undefined && (!Number.isInteger(filters.page) || filters.page < 1)) ||
            (filters.version !== undefined && (!Number.isInteger(filters.version) || filters.version < 1 || !filters.source_file)) ||
            (filters.date_from && filters.date_to && filters.date_from > filters.date_to)) {
            this.isGenerating = false;
            Toast.show('Check the page, version (with filename), and document date filters.', 'error');
            this.updateSendButtonState();
            return;
        }
        // If Voice Assistant Mode is active, send typed query directly to Voice Assistant to process and speak
        if (this.voiceAssistant && this.voiceAssistant.active) {
            if(this.attachments.length){
                this.isGenerating=false;
                Toast.show('End voice mode to ask a question about attached files.','info');
                this.updateSendButtonState();
                return;
            }
            this.input.value = '';
            this.input.style.height = 'auto';
            this.resetDictationTranscript();
            this.updateSendButtonState();
            if (this.voiceAssistant.recognition) {
                try { this.voiceAssistant.recognition.abort(); } catch (e) { }
            }
            this.voiceAssistant._processQuery(queryText, filters);
            this.isGenerating = false;
            return;
        }

        // Transition layout from initial to active state on first message
        const workspace = document.getElementById('chat-workspace');
        if (workspace && workspace.classList.contains('state-initial')) {
            workspace.classList.remove('state-initial');
            workspace.classList.add('state-active');
        }

        this.input.value = '';
        this.input.style.height = 'auto';
        this.resetDictationTranscript();
        this.updateSendButtonState();
        const pendingAttachments=[...this.attachments];
        this.appendMessage('user', text, [], false, null, null, pendingAttachments);
        this.clearAttachments();
        if(this.experience)this.experience.replay=null;
        this.generationController=new AbortController();
        const streamSignal=AbortSignal.any([this.generationController.signal,AbortSignal.timeout(240000)]);
        this.experience?.setGeneratingControls(true);

        this.updateSendButtonState();
        this.sendBtn.innerHTML = '<i data-lucide="loader" class="w-5 h-5 animate-spin"></i>';
        if (typeof lucide !== 'undefined' && lucide.createIcons) lucide.createIcons();

        // Create the container for streaming response
        const aiMessageId = 'ai-msg-' + Date.now();
        const msgDiv = document.createElement('div');
        msgDiv.id = aiMessageId;
        msgDiv.className = 'message-row assistant';
        msgDiv.innerHTML = `
            <div class="message-bubble prose dark:prose-invert">
                <div class="stream-text answer-content">
                    <div class="assistant-progress" role="status" aria-live="polite">
                        <span class="assistant-progress-label">Thinking</span>
                    </div>
                </div>
            </div>
        `;
        this.chatBox.appendChild(msgDiv);
        this.scrollToBottom();

        const streamTextSpan = msgDiv.querySelector('.stream-text');
        const progressLabel = msgDiv.querySelector('.assistant-progress-label');

        let accumulatedAnswer = '';
        let sources = [];
        let queryAnalysis = null;
        let renderFrame = null;
        let isStreaming = true;
        let renderedThrough = 0;
        let committedContent = null;
        let pendingContent = null;
        const stableBlockBoundary = text => {
            let inCode = false, boundary = 0;
            for (let i = 0; i < text.length; i++) {
                if (text.startsWith('```', i)) { inCode = !inCode; i += 2; continue; }
                if (!inCode && text[i] === '\n') {
                    let next=i+1;
                    if(text[next]==='\r')next++;
                    while(text[next]===' '||text[next]==='\t')next++;
                    if(text[next]==='\n'){boundary=next+1;i=next;}
                }
            }
            return boundary;
        };
        const render = () => {
            if (renderFrame !== null) cancelAnimationFrame(renderFrame);
            renderFrame = null;
            if (!committedContent) {
                streamTextSpan.innerHTML = '';
                committedContent = document.createElement('div');
                pendingContent = document.createElement('div');
                streamTextSpan.append(committedContent,pendingContent);
            }
            const boundary=stableBlockBoundary(accumulatedAnswer);
            if(boundary>renderedThrough){
                const template=document.createElement('template');
                template.innerHTML=this.formatMarkdown(this.stripCitationMarkers(accumulatedAnswer.slice(renderedThrough,boundary)));
                committedContent.append(template.content);
                renderedThrough=boundary;
            }
            pendingContent.innerHTML=this.formatMarkdown(this.stripCitationMarkers(accumulatedAnswer.slice(renderedThrough)));
            if(isStreaming){
                const caret=document.createElement('span');
                caret.className='stream-caret';
                caret.setAttribute('aria-hidden','true');
                const lastBlock=pendingContent.lastElementChild;
                if(lastBlock&&['P','H1','H2','H3','H4','H5','H6','DIV'].includes(lastBlock.tagName))lastBlock.appendChild(caret);
                else pendingContent.appendChild(caret);
            }
            this.scrollToBottom(false);
        };
        const scheduleRender = () => {
            if(renderFrame!==null)return;
            renderFrame=requestAnimationFrame(()=>{
                renderFrame=null;
                render();
            });
        };

        const responseStartedAt = performance.now();
        let savedMessageId = null;
        try {
            await ApiService.queryStream(
                queryText,
                this.currentSessionId,
                null,
                null,
                (metadata) => {
                    sources = metadata.sources || [];
                    queryAnalysis = metadata.query_analysis || null;
                    for(const attachment of queryAnalysis?.experience?.attachments||[]){
                        for(const warning of attachment.warnings||[])Toast.show(`${attachment.name}: ${warning}`,'info');
                    }
                    // onMetadata
                    if (!this.currentSessionId) {
                        this.currentSessionId = metadata.session_id;
                    }
                },
                (token) => {
                    // onToken
                    accumulatedAnswer += token;
                    // Batch incoming chunks once per paint to keep text motion fluid without per-token DOM work.
                    scheduleRender();
                },
                () => {
                    // onDone
                    isStreaming=false;
                    render();
                    const responseTimeMs = Number.isFinite(queryAnalysis?.response_time_ms)
                        ? queryAnalysis.response_time_ms
                        : performance.now() - responseStartedAt;
                    queryAnalysis = {...(queryAnalysis || {}), response_time_ms: responseTimeMs};
                    this.appendResponseDuration(msgDiv,responseTimeMs);
                    this.appendMessageActions(msgDiv, accumulatedAnswer, savedMessageId);
                    this.experience?.setGeneratingControls(false);
                    this.isGenerating = false;
                    this.updateSendButtonState();
                    this.sendBtn.innerHTML = '<i data-lucide="arrow-up" class="w-5 h-5"></i>';
                    lucide.createIcons();
                    this.scrollToBottom();
                },
                (error) => {
                    // onError: flush partial text and display a safe error message.
                    isStreaming=false;
                    render();
                    const errorText = document.createElement('div');
                    const stopped=this.generationController?.signal.aborted;
                    errorText.textContent = stopped ? 'Generation stopped. A completed answer may already have been saved; reopen the chat to check.' : `Error generating response: ${error.message}`;
                    this.experience?.setGeneratingControls(false);
                    streamTextSpan.appendChild(errorText);
                    if(!stopped)Toast.show(error.message||'Could not process the request.','error');
                    this.isGenerating = false;
                    this.updateSendButtonState();
                    this.sendBtn.innerHTML = '<i data-lucide="arrow-up" class="w-5 h-5"></i>';
                    lucide.createIcons();
                },
                streamSignal, filters, replay?.architecture || document.getElementById("rag-architecture")?.value || "auto", replay?.memoryMode || document.getElementById("memory-mode")?.value || "auto", (messageId,_evaluation,_userMessageId,responseTimeMs)=>{
                    savedMessageId=messageId;
                    if(Number.isFinite(responseTimeMs))queryAnalysis={...(queryAnalysis||{}),response_time_ms:responseTimeMs};
                }, experience,event=>{
                    if(!this.currentSessionId&&event.session_id){
                        this.currentSessionId=event.session_id;
                    }
                    if(progressLabel){
                        const status=event.stage==='generation'?'Working':'Thinking';
                        if(progressLabel.textContent!==status)progressLabel.textContent=status;
                    }
                }, false, pendingAttachments
            );
        } catch (error) {
            if (renderTimer !== null) clearTimeout(renderTimer);
            if (renderFrame !== null) cancelAnimationFrame(renderFrame);
            renderTimer=null;renderFrame=null;
            streamTextSpan.textContent = 'Error generating response: ' + error.message;
            this.experience?.setGeneratingControls(false);
            this.isGenerating = false;
            this.updateSendButtonState();
            this.sendBtn.innerHTML = '<i data-lucide="arrow-up" class="w-5 h-5"></i>';
            lucide.createIcons();
        } finally {this.generationController=null;}
    }

    stripCitationMarkers(text = '') {
        return String(text)
            .replace(/\s*\[S[1-9]\d*\]/g, '')
            .replace(/\s*\[S\d*$/g, '');
    }

    appendResponseDuration(messageNode, durationMs) {
        if (!messageNode || !Number.isFinite(Number(durationMs)) || messageNode.querySelector('.response-duration')) return;
        const bubble = messageNode.querySelector('.message-bubble');
        if (!bubble) return;

        let remaining = Math.max(0, Math.round(Number(durationMs) / 1000));
        const hours = Math.floor(remaining / 3600);
        remaining %= 3600;
        const minutes = Math.floor(remaining / 60);
        const seconds = remaining % 60;
        const elapsed = hours
            ? `${hours}h ${minutes}m ${seconds}s`
            : minutes
                ? `${minutes}m ${seconds}s`
                : seconds ? `${seconds}s` : '<1s';

        const details = document.createElement('details');
        details.className = 'response-duration';
        const summary = document.createElement('summary');
        summary.setAttribute('aria-label', `Worked for ${elapsed}. Show timing details`);
        const label = document.createElement('span');
        label.textContent = `Worked for ${elapsed}`;
        const chevron = document.createElement('i');
        chevron.setAttribute('data-lucide', 'chevron-right');
        chevron.setAttribute('aria-hidden', 'true');
        summary.append(label, chevron);

        const note = document.createElement('span');
        note.className = 'response-duration-note';
        note.textContent = 'Includes query planning, retrieval, and answer generation.';
        details.append(summary, note);
        bubble.prepend(details);
        if (typeof lucide !== 'undefined' && lucide.createIcons) lucide.createIcons();
    }

    appendMessageActions(messageNode, text, messageId = null) {
        if (!messageNode || messageNode.querySelector('.message-actions')) return;
        const answer = this.stripCitationMarkers(text).trim();
        if (!answer) return;

        const actions = document.createElement('div');
        actions.className = 'message-actions';
        actions.setAttribute('aria-label', 'Answer actions');

        const makeButton = (icon, label, onClick) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'message-action-button';
            button.title = label;
            button.setAttribute('aria-label', label);
            button.innerHTML = `<i data-lucide="${icon}" aria-hidden="true"></i>`;
            button.addEventListener('click', onClick);
            actions.appendChild(button);
            return button;
        };

        const copyAnswer = async (button) => {
            try {
                await navigator.clipboard.writeText(answer);
                button.innerHTML = '<i data-lucide="check" aria-hidden="true"></i>';
                button.title = 'Copied';
                button.setAttribute('aria-label', 'Copied');
                lucide.createIcons();
                setTimeout(() => {
                    if (!button.isConnected) return;
                    button.innerHTML = '<i data-lucide="copy" aria-hidden="true"></i>';
                    button.title = 'Copy answer';
                    button.setAttribute('aria-label', 'Copy answer');
                    lucide.createIcons();
                }, 1600);
                return true;
            } catch (error) {
                Toast.show('Could not copy the answer. Check browser clipboard permissions.', 'error');
                return false;
            }
        };

        const copyButton = makeButton('copy', 'Copy answer', (event) => copyAnswer(event.currentTarget));
        makeButton('volume-2', 'Read aloud', (event) => this.toggleReadAloud(event.currentTarget, answer));
        const feedbackButtons = [];
        const feedbackReasonMenu = document.createElement('div');
        feedbackReasonMenu.className = 'message-feedback-reasons';
        feedbackReasonMenu.id = `feedback-reasons-${messageId || Date.now()}`;
        feedbackReasonMenu.hidden = true;
        feedbackReasonMenu.setAttribute('role', 'group');
        feedbackReasonMenu.setAttribute('aria-label', 'What should improve?');
        const feedbackReasonButtons = [];
        const saveFeedback = async (helpful, reason, selectedButton) => {
            if (!messageId) return;
            [...feedbackButtons, ...feedbackReasonButtons].forEach(item => { item.disabled = true; });
            try {
                await ApiService.responseFeedback(messageId, helpful, reason);
                feedbackButtons.forEach(item => {
                    const isSelected = item === selectedButton;
                    item.classList.toggle('is-selected', isSelected);
                    item.setAttribute('aria-pressed', String(isSelected));
                });
                feedbackReasonMenu.hidden = true;
                feedbackButtons[1]?.setAttribute('aria-expanded', 'false');
                Toast.show(helpful ? 'Thanks for your feedback.' : 'Feedback saved. Automatic settings can use it to improve future answers in this chat.', 'success');
            } catch (error) {
                Toast.show(error.message || 'Could not save your feedback.', 'error');
            } finally {
                [...feedbackButtons, ...feedbackReasonButtons].forEach(item => { item.disabled = false; });
            }
        };
        const addFeedbackButton = (icon, label, helpful) => {
            const button = makeButton(icon, label, event => {
                if (!messageId) return;
                if (helpful) {
                    saveFeedback(true, null, event.currentTarget);
                    return;
                }
                const opening = feedbackReasonMenu.hidden;
                feedbackReasonMenu.hidden = !opening;
                event.currentTarget.setAttribute('aria-expanded', String(opening));
                if (opening) feedbackReasonButtons[0]?.focus();
            });
            button.disabled = !messageId;
            button.setAttribute('aria-pressed', 'false');
            if (!messageId) button.title = 'Feedback is available after this answer is saved';
            feedbackButtons.push(button);
            return button;
        };
        addFeedbackButton('thumbs-up', 'Good response', true);
        const downVoteButton = addFeedbackButton('thumbs-down', 'Not helpful', false);
        downVoteButton.setAttribute('aria-haspopup', 'true');
        downVoteButton.setAttribute('aria-controls', feedbackReasonMenu.id);
        downVoteButton.setAttribute('aria-expanded', 'false');
        [
            ['incorrect', 'Factual error'],
            ['wrong_sources', 'Wrong sources'],
            ['off_topic', 'Off topic'],
            ['missing_details', 'Missing details'],
            ['too_verbose', 'Too long'],
            ['hard_to_understand', 'Hard to understand'],
            ['other', 'Other'],
        ].forEach(([reason, label]) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'message-feedback-reason';
            button.textContent = label;
            button.addEventListener('click', () => saveFeedback(false, reason, downVoteButton));
            feedbackReasonButtons.push(button);
            feedbackReasonMenu.appendChild(button);
        });
        makeButton('upload', 'Share answer', async () => {
            if (navigator.share) {
                try {
                    await navigator.share({ title: 'RAG Pipeline answer', text: answer });
                } catch (error) {
                    if (error.name !== 'AbortError') Toast.show('Could not share the answer.', 'error');
                }
                return;
            }
            if (await copyAnswer(copyButton)) {
                Toast.show('Sharing is unavailable here; answer copied instead.', 'info');
            }
        });
        actions.appendChild(feedbackReasonMenu);

        const bubble = messageNode.querySelector('.message-bubble');
        if (bubble) bubble.appendChild(actions);
        if (typeof lucide !== 'undefined' && lucide.createIcons) lucide.createIcons();
    }

    toggleReadAloud(button, text) {
        if (this.activeReadAloudPlayback?.button === button) {
            this.stopReadAloud();
            return;
        }
        this.stopReadAloud();
        const playback = {button, controller: new AbortController(), audio: null, request: null, url: null};
        this.activeReadAloudPlayback = playback;
        button.innerHTML = '<i data-lucide="volume-x" aria-hidden="true"></i>';
        button.title = 'Stop reading';
        button.setAttribute('aria-label', 'Stop reading');
        lucide.createIcons();
        this.playReadAloud(text, playback).catch(error => {
            const shouldNotify = this.activeReadAloudPlayback === playback && error?.name !== 'AbortError';
            this.stopReadAloud(playback);
            if (shouldNotify) Toast.show('Could not read this answer. Check speech settings and try again.', 'error');
        });
    }

    async playReadAloud(text, playback) {
        const chunks = [];
        let remaining = String(text).trim();
        while (remaining.length > 2300) {
            let splitAt = remaining.lastIndexOf('\n', 2300);
            if (splitAt < 1200) splitAt = remaining.lastIndexOf('. ', 2300) + 1;
            if (splitAt < 1200) splitAt = remaining.lastIndexOf(' ', 2300);
            if (splitAt < 1) splitAt = 2300;
            chunks.push(remaining.slice(0, splitAt).trim());
            remaining = remaining.slice(splitAt).trim();
        }
        if (remaining) chunks.push(remaining);

        for (const chunk of chunks) {
            if (playback.controller.signal.aborted) return;
            const request = await ApiService.fetchTTS(chunk, playback.controller.signal, READ_ALOUD_SPEAKER);
            if (playback.controller.signal.aborted) {
                request.cancel?.();
                URL.revokeObjectURL(request.url);
                return;
            }
            const audio = request.player || new Audio(request.url);
            playback.request = request;
            playback.audio = audio;
            playback.url = request.url;

            try {
                await new Promise((resolve, reject) => {
                    let settled = false;
                    const finish = callback => {
                        if (settled) return;
                        settled = true;
                        playback.controller.signal.removeEventListener('abort', onAbort);
                        callback();
                    };
                    const onAbort = () => {
                        audio.pause();
                        finish(resolve);
                    };
                    const onError = () => finish(() => reject(new Error('Audio playback failed')));
                    audio.addEventListener('ended', () => finish(resolve), {once: true});
                    audio.addEventListener('error', onError, {once: true});
                    playback.controller.signal.addEventListener('abort', onAbort, {once: true});
                    request.done?.catch(onError);
                    audio.play().catch(onError);
                });
            } finally {
                if (playback.request === request) playback.request = null;
                if (playback.audio === audio) playback.audio = null;
                if (playback.url === request.url) playback.url = null;
                URL.revokeObjectURL(request.url);
            }
        }
        this.stopReadAloud(playback);
    }

    stopReadAloud(playback = this.activeReadAloudPlayback) {
        if (!playback) return;
        playback.controller?.abort();
        playback.request?.cancel?.();
        playback.audio?.pause();
        if (playback.url) URL.revokeObjectURL(playback.url);
        if (this.activeReadAloudPlayback === playback) this.activeReadAloudPlayback = null;
        if (!playback.button?.isConnected) return;
        playback.button.innerHTML = '<i data-lucide="volume-2" aria-hidden="true"></i>';
        playback.button.title = 'Read aloud';
        playback.button.setAttribute('aria-label', 'Read aloud');
        lucide.createIcons();
    }

    formatMarkdown(text, structured = true) {
        // Simple code block and basic markdown formatter
        let workText = text;
        const fenceCount = (workText.match(/```/g) || []).length;
        if (fenceCount % 2 !== 0) {
            workText += '\n```';
        }
        let parts = workText.split(/(```[\s\S]*?```)/g);
        let html = parts.map(part => {
            if (part.startsWith('```') && part.endsWith('```')) {
                let lines = part.slice(3, -3).trim().split('\n');
                let language = 'text';
                if (lines.length > 0 && /^[a-zA-Z0-9+#-]+$/.test(lines[0].trim())) {
                    language = lines.shift().trim();
                }
                let code = lines.join('\n');
                let escapedCode = code.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

                // Return styled code block with copy button
                return `
                    <div class="relative my-4">
                        <pre><div class="code-header">
                            <span>${language}</span>
                            <button class="copy-btn" onclick="navigator.clipboard.writeText(this.getAttribute('data-code')).then(() => { this.innerText = 'Copied!'; setTimeout(() => this.innerHTML = '<i data-lucide=\\'copy\\' class=\\'w-3.5 h-3.5\\'></i> Copy code', 2000) })" data-code="${escapedCode.replace(/"/g, '&quot;')}">
                                <i data-lucide="copy" class="w-3.5 h-3.5"></i> Copy code
                            </button>
                        </div><code>${escapedCode}</code></pre>
                    </div>
                `;
            } else {
                const escape = value => value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                const escapeAttr = value => escape(value).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
                const emphasis = value => escape(value)
                    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
                    .replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, '<em>$1</em>')
                    .replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
                // Work on raw text and escape each token before rendering. Never
                // interpret model-supplied HTML or unsafe URL schemes as markup.
                const inline = value => {
                    const tokens = /(`[^`\n]+`|\[[^\]\n]+\]\([^\s<>\n]+\))/g;
                    return value.split(tokens).map(piece => {
                        if (piece.startsWith('`') && piece.endsWith('`'))
                            return `<code class="inline-code">${escape(piece.slice(1, -1))}</code>`;
                        if (structured) {
                            const link = piece.match(/^\[([^\]\n]+)\]\(([^\s<>\n]+)\)$/);
                            if (link && !/^S\d+$/.test(link[1]) && !/\[S\d+\]/.test(link[1])) {
                                try {
                                    const url = new URL(link[2]);
                                    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password)
                                        return `<a class="answer-link" href="${escapeAttr(url.href)}" target="_blank" rel="noopener noreferrer">${emphasis(link[1])}</a>`;
                                } catch { /* Invalid or relative links stay plain text. */ }
                            }
                        }
                        return emphasis(piece);
                    }).join('');
                };
                if (!structured) return inline(part).replace(/\n/g, '<br/>');
                const blocks = [];
                let paragraph = [], list = null, quote = [];
                const flushParagraph = () => {
                    if (paragraph.length) blocks.push(`<p>${paragraph.map(inline).join(' ')}</p>`);
                    paragraph = [];
                };
                const flushList = () => {
                    if (list) blocks.push(`<${list.tag}${list.tag === 'ol' && list.start !== 1 ? ` start="${list.start}"` : ''}>${list.items.map(item => `<li>${inline(item)}</li>`).join('')}</${list.tag}>`);
                    list = null;
                };
                const flushQuote = () => {
                    if (quote.length) blocks.push(`<blockquote>${quote.map(inline).join('<br/>')}</blockquote>`);
                    quote = [];
                };
                const tableSeparator = line => /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
                const tableCells = line => line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(cell => cell.trim());
                const lines = part.replace(/\r\n?/g, '\n').split('\n');
                for (let lineIndex = 0; lineIndex < lines.length; lineIndex++) {
                    const raw = lines[lineIndex];
                    const line = raw.trim();
                    if (!line) { flushParagraph(); flushList(); flushQuote(); continue; }
                    if (line.includes('|') && lineIndex + 1 < lines.length && tableSeparator(lines[lineIndex + 1].trim())) {
                        flushParagraph(); flushList(); flushQuote();
                        const headers = tableCells(line);
                        const rows = [];
                        lineIndex++;
                        while (lineIndex + 1 < lines.length && lines[lineIndex + 1].trim() && lines[lineIndex + 1].includes('|')) {
                            lineIndex++;
                            rows.push(tableCells(lines[lineIndex]));
                        }
                        const renderRow = (cells, tag) => `<tr>${headers.map((_, i) => `<${tag}>${inline(cells[i] || '')}</${tag}>`).join('')}</tr>`;
                        blocks.push(`<div class="answer-table-wrap"><table><thead>${renderRow(headers, 'th')}</thead><tbody>${rows.map(row => renderRow(row, 'td')).join('')}</tbody></table></div>`);
                        continue;
                    }
                    const heading = line.match(/^(#{1,6})\s+(.+?)\s*#*$/);
                    const boldHeading = line.match(/^\*\*([^*:\n]{2,75}):?\*\*:?$/);
                    const item = line.match(/^(?:([-*+])|(\d+)[.)])\s+(.+)$/);
                    if (heading || boldHeading) {
                        flushParagraph(); flushList(); flushQuote();
                        const level = heading ? Math.min(4, Math.max(2, heading[1].length)) : 3;
                        blocks.push(`<h${level}>${inline(heading ? heading[2] : boldHeading[1])}</h${level}>`);
                    } else if (item) {
                        flushParagraph(); flushQuote();
                        const tag = item[2] ? 'ol' : 'ul';
                        if (list?.tag !== tag) { flushList(); list = {tag, start: Number(item[2] || 1), items: []}; }
                        list.items.push(item[3]);
                    } else if (/^>\s?/.test(line)) {
                        flushParagraph(); flushList(); quote.push(line.replace(/^>\s?/, ''));
                    } else if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(line)) {
                        flushParagraph(); flushList(); flushQuote(); blocks.push('<hr/>');
                    } else if (list && /^\s{2,}/.test(raw)) {
                        list.items[list.items.length - 1] += ' ' + line;
                    } else {
                        flushList(); flushQuote(); paragraph.push(line);
                    }
                }
                flushParagraph(); flushList(); flushQuote();
                return blocks.join('');
            }
        }).join('');
        return html;
    }

    appendMessage(role, text, sources = [], refresh = true, analysis = null, messageId = null, attachments = []) {
        const msgDiv = document.createElement('div');
        msgDiv.className = `message-row ${role === 'user' ? 'user' : 'assistant'}`;

        const responseText = role === 'user' ? text : this.stripCitationMarkers(text);
        const formatText = this.formatMarkdown(responseText, role !== 'user');

        if (role === 'user') {
            msgDiv.innerHTML = `
                <div class="message-bubble">
                    ${formatText}
                </div>
            `;
        } else {
            msgDiv.innerHTML = `
                <div class="message-bubble prose dark:prose-invert">
                    <div class="answer-content">${formatText}</div>
                </div>
            `;
        }

        if (role !== 'user') {
            this.appendResponseDuration(msgDiv,analysis?.response_time_ms);
            this.appendMessageActions(msgDiv, text, messageId);
        } else if(attachments.length){
            const bubble=msgDiv.querySelector('.message-bubble');
            const files=document.createElement('div');files.className='message-attachment-list';
            attachments.forEach(file=>{
                const chip=document.createElement('span');chip.className='message-attachment-chip';
                const icon=document.createElement('i');icon.setAttribute('data-lucide',file.type?.startsWith('image/')?'image':'file-text');icon.setAttribute('aria-hidden','true');
                const name=document.createElement('span');name.textContent=file.name;
                chip.append(icon,name);files.appendChild(chip);
            });
            bubble?.appendChild(files);
        }
        this.chatBox.appendChild(msgDiv);
        if (refresh) {
            if (typeof lucide !== 'undefined' && lucide.createIcons) lucide.createIcons();
            this.scrollToBottom();
        }
        return msgDiv;
    }

    appendLoading() {
        const id = 'loading-' + ++this.loadingMessageSequence;
        const msgDiv = document.createElement('div');
        msgDiv.id = id;
        msgDiv.className = 'message-row assistant';

        msgDiv.innerHTML = `
            <div class="message-bubble flex items-center">
                <div class="typing-indicator flex gap-1">
                    <span></span><span></span><span></span>
                </div>
            </div>
        `;
        this.chatBox.appendChild(msgDiv);
        this.scrollToBottom();
        return id;
    }

    scrollToBottom(force = true) {
        const scrollContainer = document.getElementById('chat-history-scroll');
        if (scrollContainer && (force || scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < 160)) {
            const scrollBehavior = this.isGenerating ? 'auto' : 'smooth';
            scrollContainer.scrollTo({ top: scrollContainer.scrollHeight, behavior: scrollBehavior });
        }
    }
}

document.addEventListener('DOMContentLoaded', () => {
    new ChatUI();
});

