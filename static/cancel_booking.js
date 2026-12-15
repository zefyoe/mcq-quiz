(() => {
  const token = location.hash.slice(1);
  const form = document.getElementById('cancel');
  const title = document.getElementById('title');
  const status = document.getElementById('status');
  const submit = form.querySelector('[type=submit]');
  const keep = document.getElementById('keep');

  function finish(heading, message) {
    form.hidden = true;
    title.textContent = heading;
    status.textContent = message;
    history.replaceState(null, '', location.pathname);
  }

  async function check(action) {
    const data = new FormData(form);
    data.set('token', token);
    data.set('action', action);
    try {
      const response = await fetch(location.pathname, {method: 'POST', body: data, cache: 'no-store'});
      const result = await response.json();
      if (!response.ok) {
        finish('Lien indisponible', result.error || 'Veuillez contacter le cabinet.');
      } else if (result.cancelled) {
        finish('Rendez-vous annulé', 'Votre annulation est enregistrée.');
        document.getElementById('book').hidden = false;
      } else if (action === 'preview' && result.moment) {
        status.textContent = 'Le ' + result.moment + ' (heure de Bruxelles)';
        form.hidden = false;
      } else {
        throw new Error();
      }
    } catch {
      form.hidden = true;
      status.textContent = 'Connexion interrompue. Rouvrez le lien ou appelez le cabinet pour vérifier votre rendez-vous.';
    }
  }

  keep.addEventListener('click', () => finish('Rendez-vous conservé', status.textContent));
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (form.hidden || submit.disabled) return;
    submit.disabled = keep.disabled = true;
    submit.textContent = 'Annulation en cours…';
    check('confirm');
  });
  check('preview');
})();
