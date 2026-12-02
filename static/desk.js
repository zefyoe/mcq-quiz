(() => {
  const dialog=document.getElementById('desk-schedule'), form=dialog.querySelector('form');
  const day=form.elements.week_date, slot=form.elements.slot_start, fields=form.querySelector('fieldset');
  const error=document.getElementById('desk-error'), trash=form.querySelector('[data-trash-button]');
  let booking,version=0;
  async function loadSlots(){
    const n=++version;
    slot.replaceChildren(new Option('Chargement…',''));
    try{
      const response=await fetch(form.dataset.slots+'?date='+day.value,{cache:'no-store'});
      const data=await response.json();
      if(n!==version)return;
      slot.replaceChildren(new Option(data.slots.length?'Choisir une heure':'Aucun créneau libre',''));
      for(const stamp of data.slots)slot.add(new Option(stamp.slice(11),stamp));
    }catch{if(n===version)error.textContent='Créneaux indisponibles. Rechargez la page.';}
  }
  day.addEventListener('change',loadSlots);
  document.addEventListener('click',event=>{
    const button=event.target.closest('[data-book],[data-manage]');if(!button)return;
    booking=button.hasAttribute('data-manage')?button.dataset:null;
    form.reset();error.textContent='';
    fields.hidden=fields.disabled=Boolean(booking);trash.hidden=!booking;
    document.getElementById('desk-patient').textContent=booking?booking.name+' · '+booking.time.slice(11):'';
    form.querySelector('[type=submit]').textContent=booking?'Déplacer':'Confirmer';
    dialog.showModal();loadSlots();
  });
  form.querySelector('[data-close]').onclick=()=>dialog.close();
  async function change(remove){
    if(!confirm(remove?'Annuler le rendez-vous de '+booking.name+' ?':'Confirmer le déplacement au '+day.value+' à '+slot.value.slice(11)+' ?'))return;
    const body=new URLSearchParams({csrf_token:form.elements.csrf_token.value,appointment_id:booking.id,
      reservation_start:booking.hold,expected_key:booking.key,expected_start:booking.time,
      target_start:slot.value,move_token:crypto.randomUUID()});
    form.inert=true;
    try{
      const r=await fetch(remove?form.dataset.trash:form.dataset.move,{method:'POST',body});
      const data=await r.json();
      if(!r.ok||!data.ok)error.textContent=data.error||'Action non confirmée.';
      else location.assign('?date='+(remove?booking.time.slice(0,10):day.value));
    }catch{error.textContent='Vérifiez l’agenda avant de réessayer.';}
    finally{form.inert=false;}
  }
  trash.onclick=()=>change(true);
  form.onsubmit=e=>{if(booking){e.preventDefault();change(false);}};
})();
