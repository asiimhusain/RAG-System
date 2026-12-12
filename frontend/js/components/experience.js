import ApiService from '../services/api.js';
import {Toast} from './utils.js';

const $=id=>document.getElementById(id);
const el=(tag,text,cls)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node;};
const button=(label,handler)=>{const b=el('button',label);b.type='button';b.addEventListener('click',handler);return b;};
export function groupComparison(ids,sources){
    return ids.map(id=>({id,sources:sources.filter(s=>s.metadata?.document_id===id)}));
}

export class ExperienceUI {
    constructor(chat){
        this.chat=chat;this.ids=[];this.compare=false;this.catalog=[];this.draft=new Set();
        this.initComposerMenu();
        $('document-picker-btn').addEventListener('click',()=>{this.closeComposerMenu(true);this.openPicker();});
        $('close-document-picker').addEventListener('click',()=>$('document-picker').close());
        $('document-picker-search').addEventListener('input',()=>this.renderPicker());
        $('clear-document-picker').addEventListener('click',()=>{this.draft.clear();$('compare-documents').checked=false;this.renderPicker();});
        $('apply-document-picker').addEventListener('click',()=>this.applyPicker());
        $('close-evidence-preview').addEventListener('click',()=>$('evidence-preview').close());
        $('preview-next').addEventListener('click',()=>this.loadPreview());
        $('stop-generation').addEventListener('click',()=>{if(chat.generationController)chat.generationController.abort();});
        const settingsDialog=$('retrieval-filters');
        $('open-research-settings').addEventListener('click',()=>{this.closeComposerMenu(true);settingsDialog.showModal();});
        $('close-research-settings').addEventListener('click',()=>settingsDialog.close());
        $('done-research-settings').addEventListener('click',()=>settingsDialog.close());
        settingsDialog.addEventListener('change',()=>{this.replay=null;this.refreshSettingsIndicator();});
        settingsDialog.addEventListener('close',()=>this.refreshSettingsIndicator());
        this.refreshSettingsIndicator();
        this.loadModels();
    }
    initComposerMenu(){
        const trigger=$('composer-menu-toggle'),menu=$('composer-menu');
        trigger.addEventListener('click',()=>{
            const opening=menu.hidden;
            if(opening){
                menu.hidden=false;
                trigger.setAttribute('aria-expanded','true');
                $('attach-file-btn')?.focus();
            }else this.closeComposerMenu(true);
        });
        $('attach-file-btn')?.addEventListener('click',()=>this.closeComposerMenu(true));
        document.addEventListener('click',event=>{
            if(!menu.hidden&&!menu.contains(event.target)&&!trigger.contains(event.target))this.closeComposerMenu();
        });
        document.addEventListener('keydown',event=>{
            if(event.key==='Escape'&&!menu.hidden){event.preventDefault();this.closeComposerMenu(true);}
        });
    }
    closeComposerMenu(focus=false){
        const menu=$('composer-menu'),trigger=$('composer-menu-toggle');
        if(!menu||menu.hidden)return;
        menu.hidden=true;trigger.setAttribute('aria-expanded','false');
        if(focus)trigger.focus();
    }
    refreshSettingsIndicator(){
        const fields=['filter-media-type','filter-knowledge-base','filter-knowledge-folder','filter-source-file','filter-category','filter-version','filter-sheet','filter-page','filter-date-from','filter-date-to'];
        const active=fields.some(id=>!!$(id)?.value)||$('memory-mode')?.value!=='auto'||$('rag-architecture')?.value!=='auto'||$('external-tools')?.checked||$('research-mode')?.value!=='fast'||!!$('generation-model')?.value;
        const dot=$('research-settings-dot'),trigger=$('open-research-settings');
        if(dot)dot.hidden=!active;
        if(trigger)trigger.setAttribute('aria-label',active?'Research options, custom options active':'Research options');
        const indicator=$('composer-active-indicator'),add=$('composer-menu-toggle'),custom=active||this.ids.length>0;
        if(indicator)indicator.hidden=!custom;
        if(add)add.setAttribute('aria-label',custom?'Add attachments or options, custom query options active':'Add attachments or options');
    }
    async loadModels(){
        try{const {models}=await ApiService.experienceOptions();for(const model of models){const o=el('option',model);o.value=model;$('generation-model').appendChild(o);}}
        catch(e){Toast.show('Could not load model choices. Automatic selection remains available.','info');}
    }
    async openPicker(){
        if(this.chat.isGenerating)return;
        this.draft=new Set(this.ids);$('compare-documents').checked=this.compare;
        $('document-picker-search').value='';$('document-picker-list').textContent='Loading indexed documents...';$('document-picker').showModal();
        try{const result=await ApiService.getDocumentVersions();this.catalog=(result.documents||[]).filter(d=>/^[a-f0-9]{64}$/.test(d.document_id||'')&&['current','historical'].includes(d.status));this.renderPicker();}
        catch(e){$('document-picker-list').textContent=e.message;}
    }
    renderPicker(){
        const list=$('document-picker-list'),q=$('document-picker-search').value.trim().toLowerCase();list.replaceChildren();
        const matched=this.catalog.filter(d=>[d.source_file,d.knowledge_base_id,d.folder,d.version].join(' ').toLowerCase().includes(q));
        for(const d of matched.slice(0,500)){
            const row=el('label');const check=el('input');check.type='checkbox';check.checked=this.draft.has(d.document_id);
            check.addEventListener('change',()=>{if(check.checked&&this.draft.size>=5){check.checked=false;Toast.show('Select up to five documents.','info');return;}if(check.checked)this.draft.add(d.document_id);else this.draft.delete(d.document_id);});
            row.append(check,el('span',d.source_file+' | v'+d.version+' | '+d.status+' | '+(d.folder||'Root')+' | '+(d.knowledge_base_id||'default')));list.append(row);
        }
        if(!matched.length)list.textContent='No managed document versions match. Upload a document first.';
        else if(matched.length>500)list.append(el('p','Showing 500 results. Refine your search to find other versions.'));
    }
    applyPicker(){
        if($('compare-documents').checked&&this.draft.size!==2){Toast.show('Select exactly two documents for comparison.','error');return;}
        this.replay=null;this.ids=[...this.draft];this.compare=$('compare-documents').checked;this.selectionLabel();$('document-picker').close();
        if(this.compare&&!this.chat.input.value.trim()){this.chat.input.value='Compare these two documents. Identify similarities, differences, and missing information with citations.';this.chat.input.dispatchEvent(new Event('input'));}
    }
    selectionLabel(){
        const label=this.ids.length?(this.compare?'Compare ':'')+this.ids.length+' document'+(this.ids.length===1?'':'s'):'All documents';
        $('document-selection-label').textContent=this.ids.length?(this.compare?'Compare ':'')+this.ids.length+' doc'+(this.ids.length===1?'':'s'):'All';
        $('document-picker-btn').setAttribute('aria-label',label+', change document selection');
        $('document-picker-btn').classList.toggle('is-selected',this.ids.length>0);
        this.refreshSettingsIndicator();
    }
    options(){return {research_mode:$('research-mode').value,generation_model:$('generation-model').value||null,document_ids:[...this.ids],compare_documents:this.compare,progress:true,regenerate:!!this.replay?.regenerate};}
    restore(options){
        if(!options)return;
        $('research-mode').value=options.research_mode||'fast';
        const model=$('generation-model');model.value=options.generation_model||'';
        const modelAvailable=!options.generation_model||model.value===options.generation_model;
        if(!modelAvailable){model.value='';Toast.show('The saved model is no longer configured. Review the selected model before sending.','info');}
        this.ids=[...(options.document_ids||[])];this.compare=!!options.compare_documents;
        this.selectionLabel();
        // Keep exact historical filters when replaying a saved turn, independent of current controls.
        const replay={filters:options.filters||{},architecture:options.architecture||'auto',memoryMode:options.memory_mode==='off'?'off':'session'};
        this.replay=replay;
        $('external-tools').checked=false;
        $('memory-mode').value=replay.memoryMode;
        $('rag-architecture').value=replay.architecture;
        for(const [key,id] of Object.entries({source_file:'filter-source-file',category:'filter-category',media_type:'filter-media-type',sheet:'filter-sheet',page:'filter-page',version:'filter-version',date_from:'filter-date-from',date_to:'filter-date-to'}))
            $(id).value=options.filters?.[key]??'';
        $('filter-knowledge-base').value=options.filters?.knowledge_base_id||'';
        $('filter-knowledge-base').dispatchEvent(new Event('change'));
        $('filter-knowledge-folder').value=options.filters?.folder===''?'__root__':options.filters?.folder||'';
        this.replay=replay;
        this.refreshSettingsIndicator();
        if(Object.keys(options.filters||{}).length)Toast.show('Reusing the original saved retrieval filters for the next message.','info');
        return modelAvailable;
    }
    setGeneratingControls(active){$('stop-generation').hidden=!active;this.chat.sendBtn.hidden=active;}
    appendComparison(node,sources,analysis){
        if(!node||!analysis?.experience?.compare_documents)return;
        const bubble=node.querySelector('.message-bubble');if(!bubble)return;
        const grid=el('div',undefined,'rag-comparison');
        for(const group of groupComparison(analysis.experience.document_ids,sources||[])){
            const panel=el('section');panel.append(el('h4',group.sources[0]?.metadata?.source_file ? group.sources[0].metadata.source_file+' (v'+(group.sources[0].metadata.document_version||'?')+')' : 'Selected version '+group.id.slice(0,12)));
            if(!group.sources.length)panel.append(el('p','No usable evidence retrieved for this version.'));
            for(const source of group.sources){panel.append(el('p','['+(source.metadata?.citation_id||'Evidence')+'] '+(source.content||'').slice(0,900)),button('Open evidence',()=>this.openPreview(source)));}
            grid.append(panel);
        }
        bubble.append(grid);
    }
    async openPreview(source){
        const meta=source.metadata||{},dialog=$('evidence-preview');
        this.previewVersion=(this.previewVersion||0)+1;
        this.previewId=meta.document_id;this.previewOffset=0;this.previewSource=source;
        $('evidence-preview-title').textContent=meta.source_file||'Source evidence';
        const container=$('evidence-preview-content');container.replaceChildren();
        const location=[meta.citation_id,meta.document_version?'Version '+meta.document_version:null,meta.page_start?'Page '+meta.page_start:null,meta.sheet?'Sheet '+meta.sheet:null,meta.line_start?'Line '+meta.line_start:null].filter(Boolean).join(' | ');
        container.append(el('p',location),el('p','Evidence used in this answer (saved excerpt):'));
        const highlighted=el('mark',source.content||'No excerpt available','rag-evidence-mark');container.append(highlighted);
        if(!dialog.open)dialog.showModal();
        $('preview-next').hidden=true;
        if(/^[a-f0-9]{64}$/.test(this.previewId||'')){container.append(el('p','Additional indexed passages (not the original file):'));await this.loadPreview();}
    }
    async loadPreview(){
        const version=this.previewVersion,id=this.previewId,offset=this.previewOffset;
        const next=$('preview-next');next.disabled=true;
        try{
            const data=await ApiService.previewDocument(id,offset,offset===0?this.previewSource?.metadata?.chunk_id:null);if(version!==this.previewVersion)return;
            const container=$('evidence-preview-content');
            container.append(el('p','Indexed passages '+(data.offset+1)+'–'+Math.min(data.offset+10,data.total)+' of '+data.total));
            for(const chunk of data.chunks||[]){const meta=chunk.metadata||{};container.append(el('p','Passage '+(meta.chunk_index??'')+(meta.page_start?' | Page '+meta.page_start:'')));
                const passage=el('p'),text=chunk.content||'',evidence=this.previewSource?.content||'';
                const start=evidence&&text.indexOf(evidence);
                if(evidence&&start>=0){passage.append(document.createTextNode(text.slice(0,start)),el('mark',evidence,'rag-evidence-mark'),document.createTextNode(text.slice(start+evidence.length)));}
                else passage.textContent=text;
                container.append(passage);}
            this.previewOffset=data.next_offset;next.hidden=data.next_offset===null;
        }catch(e){if(version===this.previewVersion)$('evidence-preview-content').append(el('p','Indexed preview unavailable: '+e.message));}
        finally{if(version===this.previewVersion)next.disabled=false;}
    }
}
