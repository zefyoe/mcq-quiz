
const modal=document.getElementById('booking-modal'), form=document.getElementById('booking-form');
const confirmationModal=document.getElementById('confirmation-modal');
const confirmationPreview=document.getElementById('confirmation-preview');
const printConfirmationButton=document.getElementById('print-confirmation');
let confirmationUrl=null;
confirmationPreview.addEventListener('load',()=>{printConfirmationButton.disabled=false;});
let lastSlotButton;
let bookingInProgress=false;
const examSelect=form.elements.inami_code;
const patientName=form.elements.patient_name;
function validPatientName(value){const letters=[...value].filter(character=>character.toLowerCase()!==character.toUpperCase());return value.trim().split(/\s+/).length>=2 && letters.length>=5;}
patientName.addEventListener('input',()=>{patientName.setCustomValidity('');document.getElementById('booking-error').textContent='';});
examSelect.addEventListener('change',()=>{document.getElementById('booking-error').textContent='';});
form.addEventListener('invalid',event=>{
 if(event.target===examSelect)document.getElementById('booking-error').textContent='Choisissez un examen pour confirmer le rendez-vous.';
 else if(event.target===patientName)document.getElementById('booking-error').textContent='Indiquez le prénom et le nom complets (au moins 5 lettres).';
},true);
const calendar = document.getElementById('appointment-calendar');
const alternatives = document.getElementById('alternatives');
const errorBox = document.getElementById('booking-error');
const selectedSlot = document.getElementById('selected-slot');
const statusBox = document.getElementById('calendar-status');
let alternativeRequest = 0;
let refreshing = false;
let weekRequest = 0;
const changeTime = document.getElementById('change-time');
const keepTime = document.getElementById('keep-time');

function selectDay(week, date) {
  week.querySelectorAll('[data-day]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.day === date));
  });
  week.querySelectorAll('[data-panel]').forEach(panel => {
    panel.hidden = panel.dataset.panel !== date;
  });
  week.querySelector('input[type=date]').value = date;
}

async function loadWeek(date) {
  const url = new URL(location.pathname, location.origin);
  url.searchParams.set('date', date);
  url.searchParams.set('fragment', '1');
  const response = await fetch(url, {signal: AbortSignal.timeout(15000)});
  if (!response.ok) throw new Error();
  const page = new DOMParser().parseFromString(await response.text(), 'text/html');
  const week = page.querySelector('#public-week');
  if (!week) throw new Error();
  return week;
}

async function navigateWeek(date, save = true) {
  const request = ++weekRequest;
  const current = calendar.querySelector('[data-week]');
  calendar.setAttribute('aria-busy', 'true');
  current.inert = true;
  try {
    const fresh = await loadWeek(date);
    if (request !== weekRequest) return;
    if (save) history.pushState(null, '', location.pathname + '?date=' + encodeURIComponent(date));
    current.replaceWith(fresh);
    fresh.querySelector('[aria-pressed=true], .week-toolbar a').focus({preventScroll:true});
    statusBox.textContent = '';
  } catch {
    if (request === weekRequest) location.assign(location.pathname + '?date=' + encodeURIComponent(date));
  } finally {
    if (request === weekRequest) {
      current.inert = false;
      calendar.removeAttribute('aria-busy');
    }
  }
}
if (changeTime) window.addEventListener('popstate', () => {
  if (!confirmationModal.hidden) return;
  navigateWeek(new URL(location.href).searchParams.get('date') || '', false);
});

// Keep unchanged controls in place, including keyboard focus and the date picker.
function updateWeek(current, fresh) {
  if (current.isEqualNode(fresh)) return;
  if (current.nodeType !== Node.ELEMENT_NODE || current.nodeName !== fresh.nodeName ||
      current.childNodes.length !== fresh.childNodes.length || current.matches('button') ||
      current.dataset.panel !== fresh.dataset.panel) {
    current.replaceWith(fresh);
    return;
  }
  if (current.matches('input')) return;
  current.hidden = fresh.hidden;
  Array.from(fresh.childNodes).forEach((child, index) => updateWeek(current.childNodes[index], child));
}

async function refreshAvailability() {
  if (refreshing || calendar.hasAttribute('aria-busy') || !modal.hidden || !confirmationModal.hidden || document.hidden) return;
  const request = weekRequest;
  refreshing = true;
  try {
    const week = calendar.querySelector('[data-week]');
    const fresh = await loadWeek(week.dataset.week);
    if (request !== weekRequest || !modal.hidden || !confirmationModal.hidden || week.querySelector('input') === document.activeElement) return;
    const active = week.querySelector('[aria-pressed=true]')?.dataset.day;
    if (active && fresh.querySelector('[data-panel="' + active + '"]')) selectDay(fresh, active);
    const focused = document.activeElement;
    updateWeek(week, fresh);
    if (!focused.isConnected) calendar.querySelector('[aria-pressed=true], .week-toolbar a')?.focus({preventScroll:true});
    statusBox.textContent = '';
  } catch {
    if (request === weekRequest) statusBox.textContent = 'Actualisation impossible. Les horaires seront vérifiés à la confirmation.';
  } finally {
    refreshing = false;
  }
}

function showBookingForm() {
  alternativeRequest++;
  alternatives.replaceChildren();
  alternatives.hidden = true;
  if (keepTime) keepTime.hidden = true;
  if (changeTime) changeTime.hidden = false;
  selectedSlot.hidden = false;
  document.getElementById('booking-title').textContent = 'Vos informations';
  errorBox.textContent = '';
  form.hidden = false;
  modal.hidden = false;
  document.body.classList.add('appointment-modal-open');
  modal.querySelector('.appointment-modal-card').scrollTop = 0;
  examSelect.focus({preventScroll:true});
}
changeTime?.addEventListener('click', () => {
  if (bookingInProgress) return;
  keepTime.hidden = false;
  offerAlternatives(form.elements.slot_start.value.slice(0,10));
});
keepTime?.addEventListener('click', showBookingForm);

async function offerAlternatives(date, findNext = false) {
  const request = ++alternativeRequest;
  form.hidden = true;
  selectedSlot.hidden = true;
  if (changeTime) changeTime.hidden = true;
  document.getElementById('booking-title').textContent = 'Choisir un autre horaire';
  alternatives.hidden = false;
  alternatives.textContent = 'Recherche des disponibilités…';
  errorBox.textContent = keepTime && !keepTime.hidden ? '' :
    'Cet horaire n’est plus disponible. Choisissez un autre créneau. Vos informations sont conservées.';
  modal.querySelector('.appointment-modal-card').scrollTop = 0;
  try {
    let week = await loadWeek(date);
    if (findNext && !week.querySelector('[data-slot]')) week = await loadWeek(week.dataset.next);
    if (request !== alternativeRequest) return;
    week.removeAttribute('id');
    week.querySelector('.wirc-first, .wirc-next-help')?.remove();
    if (findNext) {
      const choices = Array.from(week.querySelectorAll('[data-slot]'));
      const first = choices.find(button => button.dataset.slot > form.elements.slot_start.value) || choices[0];
      if (first) selectDay(week, first.dataset.slot.slice(0, 10));
    }
    alternatives.replaceChildren(week);
    (week.querySelector('[aria-pressed=true]') || week.querySelector('a')).focus({preventScroll:true});
  } catch {
    if (request !== alternativeRequest) return;
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.textContent = 'Réessayer';
    retry.onclick = () => offerAlternatives(date, findNext);
    alternatives.replaceChildren('Chargement impossible. ', retry);
    retry.focus();
  }
}

for (const area of [calendar, alternatives]) {
  area.addEventListener('change', event => {
    if (!event.target.matches('input[type=date]') || !event.target.value) return;
    if (area === alternatives) offerAlternatives(event.target.value);
    else if (changeTime) navigateWeek(event.target.value);
    else location.assign(location.pathname + '?date=' + event.target.value);
  });
  area.addEventListener('click', event => {
    const target = event.target.closest('a, button, input');
    if (!target || target.disabled) return;
    if (target.type === 'date') {
      try { target.showPicker?.(); } catch {}
    } else if (target.matches('a[href*="?date="]') && (area === alternatives || changeTime)) {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      const date = new URL(target.href).searchParams.get('date');
      if (area === alternatives) offerAlternatives(date);
      else navigateWeek(date);
    } else if (target.dataset.day) {
      selectDay(target.closest('[data-week]'), target.dataset.day);
    } else if (target.dataset.slot || target.dataset.firstTime) {
      if (area === calendar) {
        form.reset();
        patientName.setCustomValidity('');
        lastSlotButton = target;
      }
      form.elements.slot_start.value = target.dataset.slot || target.dataset.firstTime;
      selectedSlot.textContent = target.dataset.label;
      showBookingForm();
    }
  });
}

document.getElementById('close').onclick = () => {
  if (bookingInProgress) return;
  alternativeRequest++;
  alternatives.replaceChildren();
  modal.hidden = true;
  form.reset();
  document.body.classList.remove('appointment-modal-open');
  lastSlotButton?.focus();
  refreshAvailability();
};
modal.addEventListener('keydown',event=>{
 if(event.key==='Escape'){document.getElementById('close').click();return;}
 if(event.key!=='Tab')return;
 const fields=[...modal.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea')].filter(el=>!el.disabled && !el.closest('[hidden]'));
 const first=fields[0],last=fields[fields.length-1];
 if(event.shiftKey && document.activeElement===first){event.preventDefault();last.focus();}
 else if(!event.shiftKey && document.activeElement===last){event.preventDefault();first.focus();}
});
form.addEventListener('submit',async event=>{event.preventDefault();
 if(bookingInProgress)return;
 const errorBox=document.getElementById('booking-error');
 if(!validPatientName(patientName.value)){errorBox.textContent='Indiquez le prénom et le nom complets (au moins 5 lettres).';patientName.setCustomValidity('Veuillez saisir le prénom et le nom complets (au moins 5 lettres).');patientName.reportValidity();return;}
 patientName.setCustomValidity('');errorBox.textContent='';
 const submit=form.querySelector('[type=submit]');
 const data=new FormData(form);
 bookingInProgress=true;submit.disabled=true;submit.textContent='Confirmation en cours…';
 try{const response=await fetch(form.action,{method:'POST',body:data});
 if (!response.ok) {
   const result = await response.json().catch(() => ({}));
   if (result.slot_unavailable) {
     bookingInProgress = false;
     submit.disabled = false;
     submit.textContent = 'Confirmer le rendez-vous';
     offerAlternatives(data.get('slot_start').slice(0, 10), true);
     return;
   }
   throw new Error(result.error || 'Réservation impossible. Veuillez réessayer.');
 }
 if(!response.headers.get('Content-Type')?.includes('application/pdf'))throw new Error('La confirmation PDF n’a pas pu être affichée.');
 confirmationUrl=URL.createObjectURL(await response.blob());
 printConfirmationButton.disabled=true;
 const notice=document.getElementById('confirmation-email-notice');
 if(notice){
   notice.hidden=response.headers.get('X-WIRC-Confirmation')!=='queued';
   notice.textContent=notice.hidden?'':'Une confirmation sera envoyée à '+data.get('patient_email').trim()+'.';
 }
 confirmationPreview.src=confirmationUrl;
 modal.hidden=true;confirmationModal.hidden=false;
 window.setTimeout(()=>{if(!confirmationModal.hidden)printConfirmationButton.disabled=false;},1200);
 document.getElementById('close-confirmation').focus();
 }
 catch(error){errorBox.textContent=error.message;errorBox.focus();bookingInProgress=false;submit.disabled=false;submit.textContent='Confirmer le rendez-vous';}
});
printConfirmationButton.addEventListener('click',()=>{
 const isIOS=/iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform==='MacIntel' && navigator.maxTouchPoints>1);
 if(isIOS){if(confirmationUrl)window.open(confirmationUrl,'_blank','noopener');return;}
 try{confirmationPreview.contentWindow.focus();confirmationPreview.contentWindow.print();}
 catch(error){if(confirmationUrl)window.open(confirmationUrl,'_blank','noopener');}
});
document.getElementById('close-confirmation').addEventListener('click',()=>{
 confirmationPreview.removeAttribute('src');
 if(confirmationUrl){URL.revokeObjectURL(confirmationUrl);confirmationUrl=null;}
 const date=form.elements.slot_start.value.slice(0,10);
 location.assign(location.pathname+'?date='+encodeURIComponent(date)+'&success=1');
});
window.addEventListener('pagehide',()=>{if(confirmationUrl)URL.revokeObjectURL(confirmationUrl);});
setInterval(refreshAvailability, 60000);
document.addEventListener('visibilitychange', refreshAvailability);
