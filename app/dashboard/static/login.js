'use strict';
const form = document.querySelector('#login');
form.addEventListener('submit', async e => {
  e.preventDefault(); const button = form.querySelector('button'); const message = document.querySelector('#message');
  button.disabled = true; message.textContent = '';
  try {
    const response = await fetch('/admin/api/login', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:form.password.value})});
    if(response.ok) { location.replace('/admin'); return; }
    const data = await response.json(); message.textContent = data.error || 'Accesso non riuscito.';
  } catch { message.textContent = 'Connessione non disponibile.'; }
  finally {button.disabled = false; form.password.value='';}
});
