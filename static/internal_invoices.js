/* Private billing UI. No patient, bank or invoice data is stored in the browser. */
(() => {
  const script=document.currentScript, base=script.dataset.endpoint, csrf=script.dataset.csrf;
  const $=id=>document.getElementById(id), editor=$('invoice-editor'), form=$('invoice-form');
  const settingsDialog=$('invoice-settings-dialog'), settingsForm=$('invoice-settings-form');
  const preview=$('invoice-pdf-preview');
  const searchSheet=$('invoice-patient-sheet');
  const deskPane=$('desk-invoice-pane');
  const stepTabs=$('invoice-step-tabs');
  function showPane(name) {
    editor.dataset.activePane = name;
    editor.querySelectorAll('[data-pane]').forEach(button => {
      button.setAttribute('aria-pressed',String(button.dataset.pane === name));
    });
  }
  function syncReportAmount() {
    if (!editor.classList.contains('with-report') || !$('report-retry').hidden) return;
    window.internalReporting.displayBilling({id:invoice.id, state:invoice.state,
      patient_cents:invoice.state==='issued' ? invoice.data.patient_cents :
        form.elements.patient_amount.value === '' ? null : cents(form.elements.patient_amount.value)});
  }
  if (deskPane) {
    $('desk-amount-link').onclick=()=>{
      if (busy) return;
      selectStep('amounts');
      form.elements.patient_amount.focus();
      form.elements.patient_amount.select();
    };
    editor.querySelectorAll('[data-pane]').forEach(button => button.onclick=()=>showPane(button.dataset.pane));
    editor.querySelector('[data-close-workspace]').onclick=()=>close();
    editor.addEventListener('report-loaded',syncReportAmount);
    editor.addEventListener('show-invoice',()=>{
      if (busy) return;
      showPane('invoice');
      if (invoice.state==='draft') {
        selectStep('amounts',true);
        if (dirty) run(save);
      } else deskPane.scrollTop=0;
    });
    editor.addEventListener('input',event=>{
      if (!editor.classList.contains('with-report') || event.target.name!=='patient_amount' || invoice.state!=='draft') return;
      const left=$('report-billing').elements.patient_amount, right=form.elements.patient_amount;
      if (event.target===left) {
        right.value=left.value.replace(',','.');
        paintPresets(right);
        dirty=true;
        amounts();
        feedback('Modifications non enregistrées.');
      } else if (event.target===right) {
        left.value=right.value.replace('.',',');
        paintPresets(left);
      }
    });
  }
  const steps=['patient','exam','amounts'];let currentStep='patient';
  let invoice=null, dirty=false, busy=false, settingsRevision=0, gmailReady=false, attempt=null, missingSettings=[];
  let listChanged=false, opening=false;
  let listController=null,listVersion=0;
  let settingsDirty=false,settingsSaving=false;
  const currency=cents=>new Intl.NumberFormat('fr-BE',{style:'currency',currency:'EUR'}).format(cents/100);
  const cents=value=>Math.round(Number(String(value).replace(',','.'))*100);
  function paintPresets(input) {
    const value = input.value.trim().replace(',', '.');
    input.form.querySelectorAll('[data-patient-amount]').forEach(button => {
      button.setAttribute('aria-pressed', String(value !== '' && Number(value) === Number(button.dataset.patientAmount)));
    });
  }
  document.addEventListener('input', event => {
    if (event.target.name === 'patient_amount') paintPresets(event.target);
  });
  document.addEventListener('amount-loaded', event => paintPresets(event.target));
  document.addEventListener('click', event => {
    const preset = event.target.closest('[data-patient-amount]');
    if (!preset) return;
    const input = preset.form.elements.patient_amount;
    input.value = input.type === 'number' ? preset.dataset.patientAmount : preset.dataset.patientAmount.replace('.', ',');
    input.dispatchEvent(new Event('input', {bubbles:true}));
  });
  function feedback(message,error=false){$('invoice-feedback').textContent=message;$('invoice-feedback').classList.toggle('is-error',error);}
  async function request(url,body=null,signal=null) {
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),25000);
    const abort=()=>controller.abort();
    if(signal){signal.addEventListener('abort',abort,{once:true});if(signal.aborted)controller.abort();}
    try {
      const response=await fetch(url,{method:body?'POST':'GET',body,cache:'no-store',signal:controller.signal,headers:{'X-Requested-With':'XMLHttpRequest'}});
      if(response.redirected || [401,403].includes(response.status))throw new Error('Votre session a expiré. Gardez ce formulaire ouvert et reconnectez-vous dans un autre onglet.');
      const result=await response.json().catch(()=>({}));
      if(!response.ok || result.ok===false || result.error)throw new Error(result.error || 'Action non confirmée. Vos saisies restent dans le formulaire.');
      return result;
    }catch(error){if(error.name==='AbortError')throw new Error('Réponse trop lente. Vos saisies restent ici. Rechargez la facture avant de réessayer une émission ou un envoi.');throw error;}
    finally{clearTimeout(timer);signal?.removeEventListener('abort',abort);}
  }
  function body(fields={}){const result=new FormData();result.set('csrf_token',csrf);for(const [key,value] of Object.entries(fields))result.set(key,value??'');return result;}
  function amounts() {
    const patient = form.elements.patient_amount;
    const insurance = form.elements.insurance_amount;
    const valid = input => input.value !== '' && input.validity.valid;
    $('invoice-balance').textContent = valid(patient) ? currency(cents(patient.value)) : '—';
    const free = valid(patient) && cents(patient.value) === 0;
    const note=form.querySelector('.invoice-issue-note');
    if(note) note.textContent = free ? 'Aucun paiement demandé au patient.' :
      'Reprenez les montants du justificatif. Paiement à 30 jours.';
    if (deskPane) {
      $('desk-amount-link').hidden = invoice.state !== 'draft';
      $('desk-amount-link').textContent = free ? 'Gratuit · 0,00 €' : 'Part patient · ' + $('invoice-balance').textContent;
    }
    $('invoice-total').textContent = valid(patient) && valid(insurance)
      ? currency(cents(patient.value) + cents(insurance.value)) : '—';
  }
  function selectStep(step,focus=false){
    if(!stepTabs){
      if(focus && step==='amounts')form.elements.patient_amount.focus();
      return;
    }
    currentStep=step;
    form.querySelectorAll('[data-invoice-step]').forEach(panel=>{panel.hidden=panel.dataset.invoiceStep!==step;});
    $('invoice-step-tabs').querySelectorAll('button').forEach(button=>{if(button.dataset.invoiceStepTab===step)button.setAttribute('aria-current','step');else button.removeAttribute('aria-current');});
    $('invoice-next').hidden=step==='amounts';$('invoice-issue').hidden=invoice?.state==='issued'||step!=='amounts';
    if(focus)form.querySelector('[data-invoice-step="'+step+'"] input, [data-invoice-step="'+step+'"] select')?.focus();
  }
  stepTabs?.addEventListener('click',event=>{const tab=event.target.closest('[data-invoice-step-tab]');if(tab&&!busy)selectStep(tab.dataset.invoiceStepTab,true);});
  $('invoice-next')?.addEventListener('click',()=>{if(!busy)selectStep(steps[Math.min(2,steps.indexOf(currentStep)+1)],true);});
  function state() {
    const issued=invoice.state==='issued';
    if (issued && editor.open) syncReportAmount();
    const correction = $('invoice-amount-correction');
    if(correction)correction.hidden=!issued||Boolean(invoice.paid_on);
    const qr = $('invoice-payment-qr');
    if (qr) {
      const payable = invoice.data.patient_cents > 0 && !invoice.paid_on;
      qr.hidden = !issued || !payable || Boolean(invoice.qr_error);
      qr.href = base + '/' + encodeURIComponent(invoice.id) + '/qr';
      $('invoice-qr-error').textContent = invoice.qr_error || '';
      $('invoice-qr-error').hidden = !issued || !payable || !invoice.qr_error;
    }
    $('invoice-title').textContent=invoice.number || invoice.data.patient_name || 'Nouvelle facture';
    $('invoice-document-meta').textContent=issued?'Émise le '+invoice.invoice_date+
      (invoice.data.patient_cents ? ' · Échéance '+invoice.due_date : ' · Gratuit pour le patient'):'Brouillon';
    $('invoice-fields').disabled=issued;
    $('invoice-save').hidden=issued;$('invoice-issue').hidden=issued;
    $('invoice-mail-panel').hidden=!issued;$('invoice-payment-panel').hidden=!issued;
    $('invoice-settings-note').hidden=issued || !missingSettings.length;
    form.hidden=issued;if(stepTabs)stepTabs.hidden=issued;$('invoice-issued-summary').hidden=!issued;
    $('invoice-summary-name').textContent=invoice.data.patient_name;
    $('invoice-summary-amount').textContent=currency(invoice.data.patient_cents);
    $('invoice-summary-exam').textContent=invoice.data.examination;
    selectStep(currentStep);
    $('invoice-email-status').textContent=invoice.email_state==='sent'?'Dernier envoi confié à Gmail : '+invoice.last_recipient:
      ['sending','uncertain'].includes(invoice.email_state)?'Envoi en cours ou non confirmé. Vérifiez Gmail avant tout nouvel essai.':gmailReady?'Gmail connecté.':'Connectez Gmail depuis l’agenda pour activer l’envoi.';
    $('invoice-send').disabled=!gmailReady || ['sending','uncertain'].includes(invoice.email_state);
    $('invoice-send').textContent=invoice.email_state==='sent'?'Renvoyer la facture PDF':'Envoyer la facture PDF';
    $('invoice-resend-check').hidden=invoice.email_state!=='sent';
    $('invoice-mail-form').elements.resend_confirmed.required=invoice.email_state==='sent';
    $('invoice-reset-delivery').hidden=!['sending','uncertain'].includes(invoice.email_state);
    tracking(issued);
    $('invoice-download').href=invoice.pdf_url+'?download=1';
    if($('invoice-open-pdf'))$('invoice-open-pdf').href=invoice.pdf_url;
    amounts();
  }
  async function open(id,focus,patientButton=null) {
    if(busy)return;
    const result=await request(base+'/'+encodeURIComponent(id));
    invoice=result.invoice;gmailReady=result.gmail_ready;missingSettings=result.missing||[];attempt=null;currentStep='patient';
    editor.classList.remove('has-preview');editor.querySelector('.invoice-preview-column').hidden=true;
    form.reset();
    for(const node of [pay,receipt,insurer,$('receipt-review')])node.reset();
    editor.querySelectorAll('details').forEach(d=>d.open=false);
    $('desk-events').replaceChildren();
    const correctionForm = $('invoice-correction-form');
    if(correctionForm){
      correctionForm.reset();
      correctionForm.elements.patient_amount.value=(invoice.data.patient_cents/100).toFixed(2);
      paintPresets(correctionForm.elements.patient_amount);
    }
    receipt.elements.recipient.value=invoice.last_recipient||invoice.data.patient_email||'';
    for(const [name,value] of Object.entries(invoice.data))if(form.elements.namedItem(name))form.elements.namedItem(name).value=value??'';
    if(form.elements.patient_first_name && !invoice.data.patient_first_name){
      const [first, ...last]=invoice.data.patient_name.trim().split(/\s+/);
      form.elements.patient_first_name.value=first;
      form.elements.patient_last_name.value=last.join(' ');
    }
    if(invoice.state==='draft'){
      for(const field of ['doctor_name','doctor_inami']){
        if(!form.elements[field].value)form.elements[field].value=invoice.issuer[field] || '';
      }
    }
    for(const name of ['patient','insurance']){form.elements[name+'_amount'].value=(invoice.data[name+'_cents']/100).toFixed(2);}
    paintPresets(form.elements.patient_amount);
    $('invoice-mail-form').reset();$('invoice-mail-form').elements.recipient.value=invoice.last_recipient || invoice.data.patient_email || '';
    $('invoice-pdf-actions').hidden=true;preview.hidden=true;preview.removeAttribute('src');$('invoice-preview-empty').hidden=false;
    $('invoice-unsaved').hidden=true;dirty=false;feedback('');state();
    if (patientButton) {
      deskPane.dataset.invoiceId=invoice.id;
      editor.classList.add('with-report');
      showPane('report');
      deskPane.scrollTop=0;
      await window.internalReporting.openPatient(patientButton);
    }
    if(!editor.open)editor.showModal();
    editor.scrollTop=0;
    if(invoice.state==='issued')showPdf();
    if(patientButton) {
      $('report-title').setAttribute('tabindex','-1');
      $('report-title').focus({preventScroll:true});
      return;
    }
    if(invoice.state==='draft'){
      if(focus==='issue')selectStep('amounts',true);
      else if(focus==='perform')$('desk-perform').focus();
      else (staff ? form.elements.billing_code : form.elements.patient_first_name || form.elements.patient_name).focus();
    }else{
      const panel=$(({amount:'invoice-amount-correction',payment:invoice.data.patient_cents?'invoice-payment-panel':'insurer-panel',mail:'invoice-mail-panel',review:'receipt-panel',receipt:'receipt-panel'})[focus]);
      if(panel&&!panel.hidden){panel.open=true;panel.scrollIntoView({block:'nearest'});if(focus==='amount')panel.querySelector('input').select();}
    }
  }
  function close(force=false){
    if(busy)return;
    if(dirty&&!force){
      showPane('invoice');
      $('invoice-unsaved').hidden=false;
      if(deskPane)deskPane.scrollTop=0;
      return;
    }
    if(editor.classList.contains('with-report') && !window.internalReporting.close())return;
    editor.close();
    editor.classList.remove('with-report');
    invoice=null;dirty=false;preview.removeAttribute('src');
    if(listChanged && document.body.classList.contains('invoice-page')){listChanged=false;refreshList();}
  }
  async function refreshList(url=location.href,replaceUrl=false,notice=''){
    const workspace=$('invoice-list-workspace');if(!workspace)return;
    listController?.abort();listController=new AbortController();const version=++listVersion;
    workspace.classList.add('is-loading');workspace.setAttribute('aria-busy','true');
    try{const target=new URL(url,location.href);target.searchParams.set('fragment','1');const result=await request(target.href,null,listController.signal);if(version!==listVersion)return;workspace.innerHTML=result.html;target.searchParams.delete('fragment');if(replaceUrl)history.replaceState(null,'',target.href);$('invoice-list-feedback').textContent=notice;}
    catch(error){if(version===listVersion)$('invoice-list-feedback').textContent=[notice,error.message].filter(Boolean).join(' ');}
    finally{if(version===listVersion){workspace.classList.remove('is-loading');workspace.removeAttribute('aria-busy');}}
  }
  editor.addEventListener('cancel',event=>{event.preventDefault();close();});
  document.querySelector('[data-invoice-close]').addEventListener('click',()=>close());
  $('invoice-discard-close').addEventListener('click',()=>close(true));$('invoice-keep-editing').addEventListener('click',()=>{$('invoice-unsaved').hidden=true;});
  form.addEventListener('input',event=>{dirty=true;
    feedback('Modifications non enregistrées.');amounts();});
  form.addEventListener('change',()=>{dirty=true;});
  form.elements.billing_code.addEventListener('change',()=>run(async()=>{
    if(!form.elements.billing_code.value)return;
    const result=await request(base+'/tariff/'+encodeURIComponent(form.elements.billing_code.value));
    form.elements.examination.value=result.label;
    form.elements.insurance_amount.value=(result.insurance_cents/100).toFixed(2);
    dirty=true;amounts();feedback('Référence 2026 chargée pour ce code. Vérifiez les tarifs applicables avant émission.');
  }));
  async function save() {
    if(invoice.state!=='draft')return;
    const data=new FormData(form);data.set('csrf_token',csrf);data.set('revision',invoice.revision);
    const result=await request(base+'/'+invoice.id,data);invoice=result.invoice;form.elements.reason.value='';dirty=false;listChanged=true;state();feedback('Brouillon enregistré.');
  }
  async function run(action){if(busy)return;busy=true;editor.setAttribute('aria-busy','true');editor.querySelector('[data-invoice-close]').disabled=true;editor.querySelector('.invoice-editor-grid').inert=true;for(const id of ['invoice-save','invoice-issue','invoice-preview-button'])$(id).disabled=true;
    if(deskPane)$('report-billing').inert=true;
    try{await action();}catch(error){feedback(error.message,true);if(deskPane)deskPane.scrollTop=0;}finally{busy=false;editor.removeAttribute('aria-busy');editor.querySelector('[data-invoice-close]').disabled=false;editor.querySelector('.invoice-editor-grid').inert=false;for(const id of ['invoice-save','invoice-issue','invoice-preview-button'])$(id).disabled=false;
      if(deskPane)$('report-billing').inert=false;
    }
  }
  form.addEventListener('submit',event=>{event.preventDefault();run(save);});
  preview.addEventListener('load',()=>{$('invoice-print').disabled=false;});
  function showPdf(){editor.classList.add('has-preview');editor.querySelector('.invoice-preview-column').hidden=false;$('invoice-print').disabled=true;preview.src=invoice.pdf_url+'?v='+invoice.revision;preview.hidden=false;$('invoice-preview-empty').hidden=true;$('invoice-pdf-actions').hidden=false;}
  $('invoice-preview-button').addEventListener('click',()=>run(async()=>{
    if(invoice.state==='draft')await save();
    showPdf();
    if(editor.classList.contains('with-report'))preview.scrollIntoView({block:'center'});
  }));
  $('invoice-print').addEventListener('click',()=>{try{preview.contentWindow.focus();preview.contentWindow.print();}catch(error){window.open(invoice.pdf_url,'_blank','noopener');}});
  $('invoice-issue').addEventListener('click',()=>{const invalid=form.querySelector('input:invalid,select:invalid,textarea:invalid');if(invalid){if(stepTabs)selectStep(invalid.closest('[data-invoice-step]').dataset.invoiceStep);const disclosure=invalid.closest('details');if(disclosure)disclosure.open=true;invalid.reportValidity();return;}run(async()=>{
    await save();
    if($('desk-perform')&&!invoice.data.performed){
      if(!confirm('Confirmez-vous que cet examen a été réalisé ?'))return;
      await track('flow',{field:'performed',value:'yes'});
    }
    const result=await request(base+'/'+invoice.id+'/issue',body({revision:invoice.revision}));
    invoice=result.invoice;listChanged=true;dirty=false;state();showPdf();feedback('Facture émise : '+invoice.number+'. Le document est figé.');
  });});
  $('invoice-mail-form').addEventListener('submit',event=>{event.preventDefault();run(async()=>{
    $('invoice-send').disabled=true;attempt??=crypto.randomUUID();
    try{
      const result=await request(base+'/'+invoice.id+'/email',body({document_version:invoice.data.document_version||1,recipient:event.target.elements.recipient.value,patient_agreement:event.target.elements.patient_agreement.checked?'1':'0',resend_confirmed:event.target.elements.resend_confirmed.checked?'1':'0',delivery_token:attempt}));
      invoice=result.invoice;attempt=null;state();event.target.elements.patient_agreement.checked=false;event.target.elements.resend_confirmed.checked=false;listChanged=true;feedback(result.message);
    }catch(error){
      try{const result=await request(base+'/'+invoice.id);invoice=result.invoice;state();}catch(ignored){}
      throw error;
    }finally{if(invoice.email_state!=='sending'&&invoice.email_state!=='uncertain')$('invoice-send').disabled=!gmailReady;}
  });});
  $('invoice-reset-delivery').addEventListener('click',()=>run(async()=>{const result=await request(base+'/'+invoice.id+'/delivery/reset',body({verified_not_sent:'1'}));invoice=result.invoice;attempt=null;state();feedback('Envoi réactivé après votre vérification.');}));
  const staff=script.dataset.secretary==='1';
  const pay=$('invoice-payment-form'),receipt=$('receipt-form'),insurer=$('insurer-form');
  const today=()=>new Intl.DateTimeFormat('sv-SE',{timeZone:'Europe/Brussels'}).format(new Date());
  function tracking(issued){
    const d=invoice.data, paid=!!invoice.paid_on, uncertain=['sending','uncertain'].includes(d.receipt);
    if($('desk-perform')){
      $('desk-perform').hidden=issued||d.examination_date>today()||(staff&&d.performed);
      $('desk-perform').textContent=d.performed?'Examen réalisé · Corriger':'Confirmer l’examen réalisé';
      if(!issued&&d.performed)$('invoice-document-meta').textContent='Brouillon · Examen réalisé';
    }
    if(staff){
      $('invoice-reset-delivery').hidden=true;
      if(!gmailReady)$('invoice-email-status').textContent='Autorisation Gmail du praticien nécessaire.';
    }
    $('invoice-payment-panel').hidden=!issued||!d.patient_cents;
    $('payment-title').textContent=paid?'Patient · Réglé le '+invoice.paid_on.split('-').reverse().join('/'):'Patient · '+currency(d.patient_cents)+' à régler';
    pay.hidden=staff&&paid;
    pay.elements.paid_on.min=invoice.invoice_date;
    pay.elements.paid_on.max=today();
    pay.elements.paid_on.value=invoice.paid_on||today();
    pay.elements.method.value=d.method||'';
    pay.elements.reason.required=paid;
    $('payment-reason').hidden=$('payment-reverse').hidden=!paid;
    $('payment-confirm').textContent=paid?'Corriger le paiement':'Confirmer la réception';
    $('desk-mode').hidden=paid;
    $('desk-collection').value=d.collection||'desk';
    $('receipt-panel').hidden=!paid;
    $('receipt-title').textContent=d.receipt==='sent'?'Reçu envoyé':'Envoyer le reçu';
    receipt.hidden=uncertain||d.receipt==='sent'||!gmailReady;
    $('receipt-review').hidden=staff||!uncertain;
    $('receipt-status').textContent=uncertain?'Envoi à vérifier dans Gmail par le praticien.':d.receipt==='sent'?'Reçu confié à Gmail.':gmailReady?'':'Connexion ou délégation Gmail nécessaire.';
    $('insurer-panel').hidden=!issued||!d.insurance_cents;
    insurer.elements.value.value=d.insurer||'pending';
    insurer.hidden=staff&&d.insurer==='received';
    $('insurer-title').textContent='Mutualité · '+insurer.elements.value.selectedOptions[0].textContent;
    $('desk-history').open=false;
  }
  async function track(endpoint,fields){
    const result=await request(base+'/'+invoice.id+'/'+endpoint,body({revision:invoice.revision,...fields}));
    invoice=result.invoice;listChanged=true;state();feedback('Enregistré.');
  }
  $('desk-perform')?.addEventListener('click',()=>run(async()=>{
    const undo=invoice.data.performed;
    const reason=undo?prompt('Motif de correction'):'';
    if(undo&&!reason?.trim())return;
    if(dirty)await save();
    await track('flow',{field:'performed',value:undo?'no':'yes',reason});
    if(!undo)feedback('Examen réalisé. Vous pouvez émettre la facture.');
  }));
  $('desk-collection').onchange=e=>run(async()=>{
    try{await track('flow',{field:'collection',value:e.target.value});}
    catch(error){e.target.value=invoice.data.collection||'desk';throw error;}
    if(invoice.data.collection==='later')$('invoice-mail-panel').open=true;
  });
  pay.onsubmit=e=>{e.preventDefault();run(async()=>{
    await track('payment',Object.fromEntries(new FormData(pay)));
    pay.elements.reason.value='';
    $('invoice-payment-panel').open=false;$('receipt-panel').open=true;
    feedback('Paiement patient confirmé.');
  });};
  $('payment-reverse').onclick=()=>{
    if(pay.elements.reason.reportValidity()&&confirm('Annuler le règlement enregistré ?'))
      run(()=>track('payment',{paid_on:'',reason:pay.elements.reason.value}));
  };
  insurer.onsubmit=e=>{e.preventDefault();run(async()=>{
    await track('flow',{field:'insurer',...Object.fromEntries(new FormData(insurer))});
    insurer.elements.reason.value='';
  });};
  receipt.onsubmit=e=>{e.preventDefault();run(async()=>{
    await track('receipt',{patient_agreement:'1',recipient:receipt.elements.recipient.value});
    receipt.querySelector('[type=checkbox]').checked=false;
    feedback($('receipt-status').textContent,invoice.data.receipt!=='sent');
  });};
  $('receipt-review').onsubmit=e=>{e.preventDefault();run(()=>track('receipt',Object.fromEntries(new FormData(e.target))));};
  $('invoice-correction-form')?.addEventListener('submit',event=>{
    event.preventDefault();
    const fields = event.currentTarget.elements;
    run(async()=>{
      await track('amount',{patient_amount:fields.patient_amount.value,reason:fields.reason.value});
      attempt=null;
      fields.reason.value='';
      $('invoice-amount-correction').open=false;
      showPdf();
      feedback('Montant corrigé · '+currency(invoice.data.patient_cents)+'.');
    });
  });
  $('desk-history').ontoggle=async()=>{
    if(!$('desk-history').open||!invoice)return;
    const current=invoice, list=$('desk-events');list.textContent='Chargement…';
    try{
      const result=await request(base+'/'+current.id+'/history');
      if(invoice!==current)return;
      list.replaceChildren();
      for(const row of result.entries){
        const li=document.createElement('li'),meta=document.createElement('small');
        meta.textContent=row.stamp+' · '+row.actor;
        li.append(meta,document.createTextNode(row.message));list.append(li);
      }
      for(const version of result.versions||[]){
        const li=document.createElement('li'),link=document.createElement('a');
        link.href=version.url;link.target='_blank';link.rel='noopener noreferrer';
        link.textContent='Afficher le PDF archivé · version '+version.version;
        li.append(link);list.append(li);
      }
      if(!list.childElementCount)list.textContent='Aucune opération enregistrée depuis la mise en place du suivi.';
    }catch(error){if(invoice===current)list.textContent=error.message;}
  };
  async function openSettings(){const result=await request(base+'/settings');settingsForm.reset();settingsRevision=result.revision;
    for(const [name,value]of Object.entries(result.settings))if(settingsForm.elements.namedItem(name))settingsForm.elements.namedItem(name).value=value??'';
    settingsForm.elements.default_patient_amount.value=(result.settings.default_patient_cents/100).toFixed(2);
    settingsDirty=false;$('invoice-settings-discard').hidden=true;
    $('invoice-settings-feedback').textContent='';settingsDialog.showModal();
  }
  settingsForm.addEventListener('input',()=>{settingsDirty=true;});
  function closeSettings(){if(settingsSaving)return;if(settingsDirty){$('invoice-settings-feedback').textContent='Vos modifications ne sont pas enregistrées.';$('invoice-settings-discard').hidden=false;return;}settingsDialog.close();}
  $('invoice-settings-close').addEventListener('click',closeSettings);
  settingsDialog.addEventListener('cancel',event=>{event.preventDefault();closeSettings();});
  $('invoice-settings-discard').addEventListener('click',()=>{settingsDirty=false;settingsDialog.close();});
  settingsForm.addEventListener('submit',async event=>{event.preventDefault();const button=event.submitter;button.disabled=true;settingsSaving=true;settingsForm.inert=true;
    try{const data=new FormData(settingsForm);data.set('csrf_token',csrf);data.set('revision',settingsRevision);const result=await request(base+'/settings',data);settingsRevision=result.revision;
      if(invoice?.state==='draft'){if(!form.elements.doctor_name.value)form.elements.doctor_name.value=result.settings.doctor_name;if(!form.elements.doctor_inami.value)form.elements.doctor_inami.value=result.settings.doctor_inami;dirty=true;}
      if (invoice?.state === 'draft') invoice.qr_error = result.qr_error;
      missingSettings=result.missing;settingsDirty=false;$('invoice-settings-discard').hidden=true;if(invoice)state();
      if(!result.missing.length){document.querySelector('.invoice-setup-chip')?.remove();document.querySelector('.invoice-settings-action i')?.remove();}
      $('invoice-settings-feedback').textContent=result.missing.length?'Coordonnées enregistrées. Certains champs restent à compléter.':'Coordonnées et IBAN enregistrés.';
    }catch(error){$('invoice-settings-feedback').textContent=error.message;}finally{button.disabled=false;settingsSaving=false;settingsForm.inert=false;}
  });
  document.addEventListener('click',async event=>{
    const settings=event.target.closest('[data-invoice-settings]');
    const existing=event.target.closest('[data-invoice-open]');
    const create=event.target.closest('[data-invoice-create], [data-invoice-current-patient]');
    if(!settings&&!existing&&!create)return;
    if(opening)return;opening=true;
    event.preventDefault();const clicked=settings||existing||create;clicked.disabled=true;
    try{
      if(settings){await openSettings();return;}
      if(existing){searchSheet?.close();await open(existing.dataset.invoiceOpen,existing.dataset.focus);return;}
      let fields={source_key:create.dataset.sourceKey,appointment_id:create.dataset.invoiceAppointment,reservation_start:create.dataset.invoiceReservation,historical_id:create.dataset.invoiceHistorical};
      if(create.hasAttribute('data-invoice-current-patient')){const context=$('report-form');fields={appointment_id:context.elements.appointment_id.value,reservation_start:context.elements.reservation_start.value};}
      const result=await request(base,body(fields));listChanged=true;
      searchSheet?.close();
      if(!$('report-modal')?.hidden)$('report-close')?.click();
      await open(result.invoice.id,create.dataset.focus,create.hasAttribute('data-desk-workspace') ? create : null);
    }catch(error){if(editor.open)feedback(error.message,true);else{let box=$('invoice-list-feedback')||$('availability-feedback');if(box){box.hidden=false;box.textContent=error.message;}}}
    finally{clicked.disabled=false;opening=false;}
  });
  window.addEventListener('beforeunload',event=>{if(editor.open&&dirty){event.preventDefault();event.returnValue='';}});
  const patientSearch=$('invoice-patient-search-form');
  if($('desk-schedule')){
    const sync=()=>{
      if(document.hidden||document.querySelector('dialog[open], .desk-close details[open], #report-modal:not([hidden])')||
         $('invoice-list-workspace').contains(document.activeElement))return;
      refreshList();
    };
    setInterval(sync,60000);
    document.addEventListener('visibilitychange',sync);
  }
  if(patientSearch){
    const handoff = location.hash.match(/^#invoice=([0-9a-f-]{36})$/);
    if (handoff) {
      history.replaceState(null, '', location.pathname + location.search);
      opening = true;
      open(handoff[1], 'issue').catch(error => {
        $('invoice-list-feedback').textContent = error.message;
      }).finally(() => { opening = false; });
    }
    const workspace = $('invoice-list-workspace');
    let settling = false;
    workspace.addEventListener('click', async event => {
      const button = event.target.closest('[data-settle]');
      if (!button || settling) return;
      const actions = button.parentElement;
      const notice = $('invoice-list-feedback');
      settling = true;
      workspace.inert = true;
      notice.textContent = 'Enregistrement du paiement…';
      let message;
      try {
        const result = await request(actions.dataset.paymentUrl, body({
          revision: actions.dataset.revision,
          method: button.dataset.settle,
          received_today: '1'
        }));
        const method = button.textContent.trim();
        message = result.invoice.number + ' · ' + method + ' · Facture réglée.';
        actions.querySelectorAll('button').forEach(action => { action.disabled = true; });
      } catch (error) {
        message = error.message;
      } finally {
        await refreshList(location.href, false, message);
        workspace.inert = false;
        settling = false;
        if (document.activeElement === document.body) {
          workspace.querySelector('[aria-current="page"]')?.focus({preventScroll:true});
        }
      }
    });
    let polling = false;
    const canRefresh = () => !settling && !document.hidden && !editor.open && !settingsDialog.open &&
      !searchSheet.open && !workspace.classList.contains('is-loading') &&
      !workspace.contains(document.activeElement);
    async function refreshBookings() {
      if (polling || !canRefresh()) return;
      const version = listVersion;
      polling = true;
      try {
        const url = new URL(location.href);
        url.searchParams.set('fragment', '1');
        const result = await request(url.href);
        if (version !== listVersion || !canRefresh()) return;
        const updated = document.createElement('template');
        updated.innerHTML = result.html;
        if (workspace.innerHTML.trim() !== updated.innerHTML.trim()) {
          workspace.replaceChildren(updated.content);
        }
      } catch {
        // Keep the current list and retry on the next refresh.
      } finally {
        polling = false;
      }
    }
    setInterval(refreshBookings, 60000);
    document.addEventListener('visibilitychange', refreshBookings);
    const query=$('invoice-patient-query'),results=$('invoice-patient-results'),status=$('invoice-search-status');
    const empty=$('invoice-search-empty');
    let timer=null,controller=null,generation=0;
    const reset=()=>{clearTimeout(timer);controller?.abort();controller=null;generation++;results.replaceChildren();results.hidden=true;results.removeAttribute('aria-busy');};
    async function search(){
      reset();const term=query.value.trim().replace(/\s+/g,' '),current=generation;
      empty.hidden=term.length>=2;
      if(term.length<2){status.textContent='';return;}
      controller=new AbortController();status.textContent='Recherche…';results.setAttribute('aria-busy','true');
      try{
        const data=await request(base+'/patients/search',body({q:term}),controller.signal);
        if(current!==generation)return;
        for(const patient of data.patients){
          const row=document.createElement('li'),identity=document.createElement('div');
          const name=document.createElement('strong'),details=document.createElement('span'),exam=document.createElement('p');
          name.textContent=patient.patient_name;
          const date=new Date(patient.starts_at.length===10?patient.starts_at+'T12:00':patient.starts_at);
          const options={day:'2-digit',month:'2-digit',year:'numeric'};
          if(patient.starts_at.length>10)Object.assign(options,{hour:'2-digit',minute:'2-digit'});
          details.textContent=patient.kind+' · '+new Intl.DateTimeFormat('fr-BE',options).format(date);
          exam.textContent=patient.examination;identity.append(name,details,exam);
          const button=document.createElement('button');button.type='button';button.className='invoice-search-result';
          if(patient.invoice_id){button.dataset.invoiceOpen=patient.invoice_id;}
          else{
            button.dataset.invoiceCreate='';
            if(patient.appointment_id)button.dataset.invoiceAppointment=patient.appointment_id;
            if(patient.historical_id)button.dataset.invoiceHistorical=patient.historical_id;
            if(patient.reservation_start)button.dataset.invoiceReservation=patient.reservation_start;
          }
          const avatar=document.createElement('span');avatar.className='invoice-avatar';avatar.setAttribute('aria-hidden','true');avatar.textContent=patient.patient_name.trim().split(/\s+/).slice(0,2).map(word=>word[0]).join('');
          button.append(avatar,identity);row.append(button);results.append(row);
        }
        results.hidden=!data.patients.length;
        status.textContent=data.patients.length?data.patients.length+' résultat(s)'+(data.limited?' · Précisez le nom':''):'Aucun patient trouvé';
      }catch(error){if(current===generation)status.textContent=error.message;}
      finally{if(current===generation){results.removeAttribute('aria-busy');controller=null;}}
    }
    query.addEventListener('input',()=>{reset();empty.hidden=query.value.trim().length>=2;status.textContent=query.value.trim().length<2?'':'Recherche…';timer=setTimeout(search,300);});
    patientSearch.addEventListener('submit',event=>{event.preventDefault();search();});
    document.addEventListener('click',event=>{if(event.target.closest('[data-invoice-new]')){reset();query.value='';status.textContent='';empty.hidden=false;searchSheet.showModal();query.focus();}});
    $('invoice-search-close').addEventListener('click',()=>searchSheet.close());
    searchSheet.addEventListener('close',reset);
    window.addEventListener('pagehide',reset);
  }
  const workspace=$('invoice-list-workspace');
  if(workspace){
    document.addEventListener('click',event=>{const link=event.target.closest('[data-invoice-list-url]');if(!link||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;event.preventDefault();refreshList(link.href,true);});
  }
  if(location.hash==='#settings')openSettings().catch(error=>{$('invoice-list-feedback').textContent=error.message;});
})();
