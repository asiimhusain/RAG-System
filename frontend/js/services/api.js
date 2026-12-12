const API_BASE = '/api/v1';

class ApiService {
    static async request(endpoint, options = {}) {
        try {
            const response = await fetch(`${API_BASE}${endpoint}`, {signal: AbortSignal.timeout(30000), ...options});
            if (!response.ok) {
                const errorData = await response.json().catch(() => ({}));
                const detail = typeof errorData.detail === 'object' ? JSON.stringify(errorData.detail) : errorData.detail;
                throw new Error(detail || `API Error: ${response.status}`);
            }

            return await response.json();
        } catch (error) {
            console.error(`[API Error] ${endpoint}:`, error);
            throw error;
        }
    }

    static async getPerformance() { return this.request('/performance'); }

    static async getStatus() {
        return this.request('/status');
    }

    static async getDocumentVersions() {
        return this.request('/document-versions');
    }

    static knowledgePath(endpoint, base=null, folder=null) {
        const params=new URLSearchParams();
        if(base)params.set('base_id',base);
        if(folder!==null && folder!==undefined)params.set('folder',folder);
        return endpoint+(params.size?'?'+params.toString():'');
    }
    static async getKnowledgeBases(){return this.request('/knowledge/bases');}
    static async createKnowledgeBase(name){return this.knowledgeWrite('/knowledge/bases','POST',{name});}
    static async renameKnowledgeBase(id,name){return this.knowledgeWrite('/knowledge/bases/'+encodeURIComponent(id),'PUT',{name});}
    static async createKnowledgeFolder(id,path){return this.knowledgeWrite('/knowledge/bases/'+encodeURIComponent(id)+'/folders','POST',{path});}
    static async getKnowledgeCatalog(base,folder=null){return this.request(this.knowledgePath('/knowledge/catalog',base,folder));}
    static async getKnowledgeGraph(base,folder=null){return this.request(this.knowledgePath('/knowledge/graph',base,folder),{signal:AbortSignal.timeout(60000)});}
    static async getKnowledgeGaps(base){return this.request(this.knowledgePath('/knowledge/gaps',base));}
    static async updateKnowledgeDocument(id,category){return this.knowledgeWrite('/knowledge/documents/'+encodeURIComponent(id),'PUT',{category});}
    static async getKnowledgeSources(){return this.request('/knowledge/sources');}
    static async createKnowledgeSource(data){return this.knowledgeWrite('/knowledge/sources','POST',data);}
    static async scheduleKnowledgeSource(id,enabled,interval_minutes){return this.knowledgeWrite('/knowledge/sources/'+encodeURIComponent(id),'PUT',{enabled,interval_minutes});}
    static async syncKnowledgeSource(id){return this.knowledgeWrite('/knowledge/sources/'+encodeURIComponent(id)+'/sync','POST',{});}
    static async deleteKnowledgeSource(id){return this.request('/knowledge/sources/'+encodeURIComponent(id),{method:'DELETE'});}
    static async knowledgeWrite(endpoint,method,data){return this.request(endpoint,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});}

    static async query(text, sessionId = null, topK = null, topN = null, filters = null, architecture = null, memoryMode = null, externalTools = false) {
        const body = { query: text };
        if (sessionId) body.session_id = sessionId;
        if (topK !== null) body.top_k = topK;
        if (topN !== null) body.top_n = topN;
        if (filters && Object.keys(filters).length) body.filters = filters;
        if (architecture && architecture !== "auto") body.architecture = architecture;
        if (memoryMode && memoryMode !== "auto") body.memory_mode = memoryMode;
        if (externalTools === true) body.external_tools = true;
        return this.request('/query', {
            signal: AbortSignal.timeout(240000),
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(body)
        });
    }

    static async queryStream(text, sessionId = null, topK = null, topN = null, onMetadata, onToken, onDone, onError, signal = AbortSignal.timeout(240000), filters = null, architecture = null, memoryMode = null, onSaved = null, externalTools = false, experience = null, onProgress = null, voiceMode = false) {
        const body = {query: text};
        if (sessionId) body.session_id = sessionId;
        if (topK !== null) body.top_k = topK;
        if (topN !== null) body.top_n = topN;
        if (filters && Object.keys(filters).length) body.filters = filters;
        if (architecture && architecture !== "auto") body.architecture = architecture;
        if (memoryMode && memoryMode !== "auto") body.memory_mode = memoryMode;
        if (externalTools === true) body.external_tools = true;
        if (experience) Object.assign(body, experience);
        if (voiceMode) body.voice_mode = true;
        // Start the SSE response before retrieval begins so the UI gets prompt
        // progress events instead of waiting for the full RAG phase.
        body.progress = true;
        let reader;
        try {
            const response = await fetch(`${API_BASE}/query/stream`, {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body), signal
            });
            if (!response.ok) {
                const errorData = await response.json().catch(() => ({}));
                throw new Error(typeof errorData.detail === 'string' ? errorData.detail : `API Error: ${response.status}`);
            }
            reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            while (true) {
                const {value, done} = await reader.read();
                if (done) throw new Error('Response stream disconnected before completion');
                buffer += decoder.decode(value, {stream: true});
                const lines = buffer.split('\n');
                buffer = lines.pop();
                for (const raw of lines) {
                    const line = raw.trim();
                    if (!line.startsWith('data:')) continue;
                    const data = line.slice(5).trim();
                    if (data === '[DONE]') {
                        await onDone?.();
                        return;
                    }
                    const event = JSON.parse(data);
                    if (event.type === 'error') throw new Error(event.content || 'Generation failed');
                    if (event.type === 'metadata') onMetadata?.(event);
                    if (event.type === 'token') onToken?.(event.content);
                    if (event.type === 'saved') onSaved?.(event.message_id,event.evaluation,event.user_message_id,event.response_time_ms);
                    if (event.type === 'progress') onProgress?.(event);
                }
            }
        } catch (error) {
            console.error('[API Error] /query/stream:', error);
            if (onError) onError(error);
            else throw error;
        } finally {
            if (reader) await reader.cancel().catch(() => {});
        }
    }

    static async experienceOptions(){return this.request('/experience/options');}
    static async previewDocument(id,offset=0,focus=null){return this.request('/experience/preview/'+encodeURIComponent(id)+'?offset='+offset+(focus?'&focus='+encodeURIComponent(focus):''));}
    static async branchSession(sessionId,messageId){return this.knowledgeWrite('/sessions/'+encodeURIComponent(sessionId)+'/branch','POST',{message_id:messageId});}
    static async responseFeedback(messageId,helpful){return this.knowledgeWrite('/experience/feedback/'+encodeURIComponent(messageId),'PUT',{helpful});}
    static async downloadAnswer(messageId,format){
        const response=await fetch(API_BASE+'/experience/export/'+encodeURIComponent(messageId)+'/'+encodeURIComponent(format),{signal:AbortSignal.timeout(60000)});
        if(!response.ok)throw new Error('Export failed ('+response.status+')');
        const url=URL.createObjectURL(await response.blob());
        const link=document.createElement('a');link.href=url;link.download='rag-answer-'+messageId+'.'+format;
        document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),2000);
    }
    static async getAgentTools() { return this.request('/agent/tools'); }
    static async labelGrounding(messageId,correct) { return this.request("/grounding/feedback/"+encodeURIComponent(messageId),{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({correct})}); }
    static async getGroundingCalibration() { return this.request("/grounding/calibration"); }
    static async getMemorySettings() { return this.request('/memory/settings'); }
    static async saveMemorySettings(enabled,crossSession) {
        return this.request('/memory/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled,cross_session:crossSession})});
    }
    static async listMemory(offset=0,limit=50) { return this.request('/memory?offset='+encodeURIComponent(offset)+'&limit='+encodeURIComponent(limit)); }
    static async savePreference(text) { return this.request('/memory/preferences',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})}); }
    static async forgetMemoryItem(id) { return this.request('/memory/items/'+encodeURIComponent(id),{method:'DELETE'}); }
    static async clearMemory(sessionId=null) { return this.request('/memory'+(sessionId?'?session_id='+encodeURIComponent(sessionId):''),{method:'DELETE'}); }

    static async getSessions() {
        return this.request('/sessions');
    }

    static async getSessionMessages(sessionId) {
        return this.request(`/sessions/${encodeURIComponent(sessionId)}/messages`);
    }

    static async deleteSession(sessionId) {
        return this.request(`/sessions/${encodeURIComponent(sessionId)}`, {
            method: 'DELETE'
        });
    }

    static async renameSession(sessionId, title) {
        return this.request(`/sessions/${encodeURIComponent(sessionId)}`, {
            method: 'PUT',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ title })
        });
    }

    static async fetchTTS(text, signal = null, speaker = null) {
        if (signal?.aborted) throw signal.reason || new DOMException('Aborted', 'AbortError');
        if (window.MediaSource && MediaSource.isTypeSupported('audio/mpeg')) {
            const mediaSource = new MediaSource();
            const url = URL.createObjectURL(mediaSource);
            let player = null;
            const streamController = new AbortController();
            const headersTimeout = setTimeout(() => streamController.abort(), 8000);
            let streamTimeout = null;
            const abortFromCaller = () => streamController.abort(signal.reason);
            signal?.addEventListener('abort', abortFromCaller, {once: true});
            let upstreamReader = null;
            let response = null;
            try {
                // sourceopen fires only after the MediaSource is attached to a media element.
                player = new Audio();
                player.preload = 'auto';
                player.src = url;
                player.load();
                response = await fetch(`${API_BASE}/tts/stream`, {
                    method: 'POST',
                    signal: streamController.signal,
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({text, ...(speaker ? {speaker} : {})})
                });
                clearTimeout(headersTimeout);
                streamTimeout = setTimeout(() => streamController.abort(), 35000);
                if (!response.ok) throw new Error('Streaming TTS unavailable');

                const contentType = (response.headers.get('Content-Type') || 'audio/mpeg').split(';')[0];
                if (!MediaSource.isTypeSupported(contentType)) throw new Error('Streaming audio format unsupported');
                if (mediaSource.readyState !== 'open') {
                    await new Promise((resolve, reject) => {
                        mediaSource.addEventListener('sourceopen', resolve, {once: true});
                        mediaSource.addEventListener('sourceclose', () => reject(new Error('Audio stream closed')), {once: true});
                        streamController.signal.addEventListener('abort', () => reject(streamController.signal.reason || new DOMException('Aborted', 'AbortError')), {once: true});
                    });
                }

                const sourceBuffer = mediaSource.addSourceBuffer(contentType);
                upstreamReader = response.body.getReader();
                const done = (async () => {
                    try {
                        while (true) {
                            const {value, done: ended} = await upstreamReader.read();
                            if (ended) break;
                            if (!value?.byteLength) continue;
                            if (sourceBuffer.updating) {
                                await new Promise(resolve => sourceBuffer.addEventListener('updateend', resolve, {once: true}));
                            }
                            sourceBuffer.appendBuffer(value);
                            await new Promise((resolve, reject) => {
                                sourceBuffer.addEventListener('updateend', resolve, {once: true});
                                sourceBuffer.addEventListener('error', () => reject(new Error('Audio stream decode failed')), {once: true});
                            });
                        }
                        if (mediaSource.readyState === 'open' && !sourceBuffer.updating) mediaSource.endOfStream();
                    } catch (error) {
                        if (!signal?.aborted) console.warn('TTS audio stream ended early:', error);
                        if (mediaSource.readyState === 'open' && !sourceBuffer.updating) {
                            try { mediaSource.endOfStream('decode'); } catch (_) {}
                        }
                        throw error;
                    } finally {
                        clearTimeout(streamTimeout);
                        signal?.removeEventListener('abort', abortFromCaller);
                        upstreamReader?.releaseLock();
                    }
                })();
                return {url, player, done, streaming: true, cancel: () => streamController.abort()};
            } catch (error) {
                clearTimeout(headersTimeout);
                clearTimeout(streamTimeout);
                signal?.removeEventListener('abort', abortFromCaller);
                if (!streamController.signal.aborted) streamController.abort();
                try { await upstreamReader?.cancel(); } catch (_) {}
                if (!upstreamReader) {
                    try { await response?.body?.cancel(); } catch (_) {}
                }
                if (player) {
                    try { player.pause(); player.removeAttribute('src'); player.load(); } catch (_) {}
                }
                URL.revokeObjectURL(url);
                if (signal?.aborted) throw error;
                console.warn('Streaming TTS unavailable; using buffered audio:', error);
            }
        }

        return this.fetchTTSBuffered(text, signal, speaker);
    }

    static async fetchTTSBuffered(text, signal = null, speaker = null) {
        const requestSignal = signal && AbortSignal.any
            ? AbortSignal.any([signal, AbortSignal.timeout(35000)])
            : (signal || AbortSignal.timeout(35000));
        const response = await fetch(`${API_BASE}/tts`, {
            method: 'POST',
            signal: requestSignal,
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({text, ...(speaker ? {speaker} : {})})
        });
        if (!response.ok) throw new Error('TTS audio generation failed');
        const url = URL.createObjectURL(await response.blob());
        return {url, done: Promise.resolve(), streaming: false};
    }
}

export default ApiService;

