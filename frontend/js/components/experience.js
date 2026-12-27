import ApiService from '../services/api.js?v=chat-attachments-1';
import {Toast} from './utils.js';

const $=id=>document.getElementById(id);

export class ExperienceUI {
    constructor(chat){
        this.chat=chat;
        this.replay=null;
        this.initComposerMenu();
        $('stop-generation')?.addEventListener('click',()=>{if(chat.generationController)chat.generationController.abort();});
        const settingsDialog=$('retrieval-filters');
        $('open-research-settings')?.addEventListener('click', () => {
            this.closeComposerMenu(true);
            settingsDialog.showModal();
            if (!this.modelChoices) this.modelChoices = this.loadModels();
        });
        $('close-research-settings')?.addEventListener('click',()=>settingsDialog.close());
        $('done-research-settings')?.addEventListener('click',()=>settingsDialog.close());
        settingsDialog?.addEventListener('change',()=>{this.replay=null;this.refreshSettingsIndicator();});
        settingsDialog?.addEventListener('close',()=>this.refreshSettingsIndicator());
        this.refreshSettingsIndicator();
    }

    initComposerMenu(){
        const trigger=$('composer-menu-toggle'),menu=$('composer-menu');
        trigger?.addEventListener('click',()=>{
            const opening=menu.hidden;
            if(opening){menu.hidden=false;trigger.setAttribute('aria-expanded','true');$('attach-file-btn')?.focus();}
            else this.closeComposerMenu(true);
        });
        $('attach-file-btn')?.addEventListener('click',()=>{
            this.closeComposerMenu();
            this.chat.openAttachmentPicker();
        });
        document.addEventListener('click',event=>{
            if(menu&&!menu.hidden&&!menu.contains(event.target)&&!trigger?.contains(event.target))this.closeComposerMenu();
        });
        document.addEventListener('keydown',event=>{
            if(event.key==='Escape'&&menu&&!menu.hidden){event.preventDefault();this.closeComposerMenu(true);}
        });
    }

    closeComposerMenu(focus=false){
        const menu=$('composer-menu'),trigger=$('composer-menu-toggle');
        if(!menu||menu.hidden)return;
        menu.hidden=true;trigger?.setAttribute('aria-expanded','false');
        if(focus)trigger?.focus();
    }

    refreshSettingsIndicator(){
        const active=$('memory-mode')?.value!=='auto'||$('rag-architecture')?.value!=='auto'||$('research-mode')?.value!=='auto'||$('response-style')?.value!=='auto'||!!$('generation-model')?.value;
        const dot=$('research-settings-dot'),trigger=$('open-research-settings');
        if(dot)dot.hidden=!active;
        if(trigger)trigger.setAttribute('aria-label',active?'Research options, custom options active':'Research options');
        const indicator=$('composer-active-indicator'),add=$('composer-menu-toggle');
        if(indicator)indicator.hidden=!active;
        if(add)add.setAttribute('aria-label',active?'Add files or options, custom options active':'Add files or options');
    }

    async loadModels(){
        try{
            const {models}=await ApiService.experienceOptions();
            for(const model of models){const option=document.createElement('option');option.textContent=model;option.value=model;$('generation-model').appendChild(option);}
        } catch {
            this.modelChoices = null;
            Toast.show('Could not load model choices. Automatic selection remains available.', 'info');
        }
    }

    options(){
        return {
            research_mode:$('research-mode').value,
            response_style:$('response-style').value,
            generation_model:$('generation-model').value||null,
            progress:true,
            regenerate:!!this.replay?.regenerate
        };
    }

    restore(options){
        if(!options)return;
        $('research-mode').value=options.research_mode||'auto';
        $('response-style').value=options.response_style||'auto';
        const model=$('generation-model');model.value=options.generation_model||'';
        const modelAvailable=!options.generation_model||model.value===options.generation_model;
        if(!modelAvailable){model.value='';Toast.show('The saved model is no longer configured. Review the selected model before sending.','info');}
        this.replay={
            filters:options.filters||{},
            architecture:options.architecture||'auto',
            memoryMode:options.memory_mode||'auto',
            regenerate:!!options.regenerate
        };
        $('memory-mode').value=this.replay.memoryMode;
        $('rag-architecture').value=this.replay.architecture;
        this.refreshSettingsIndicator();
        if(Object.keys(options.filters||{}).length)Toast.show('Using the saved retrieval scope from this earlier message.','info');
        return modelAvailable;
    }

    setGeneratingControls(active){
        $('stop-generation').hidden=!active;
        this.chat.sendBtn.hidden=active;
        $('attach-file-btn').disabled=active;
        $('chat-file-input').disabled=active;
    }
}
